"""Render review cards in a reusable, isolated Chromium worker."""

import hashlib
import io
import ipaddress
import json
import logging
import re
import socket
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from urllib.parse import urljoin, urlsplit

from jinja2 import Environment, FileSystemLoader, select_autoescape
from PIL import Image
from playwright.sync_api import Error as PlaywrightError, TimeoutError as PlaywrightTimeoutError, sync_playwright

from review_formatting import first_paragraph


logger = logging.getLogger(__name__)
TEMPLATE = Path(__file__).parent / "templates" / "review_card.html"
DEVICE_SCALE_FACTOR = 2
MAX_PNG_BYTES = 1_950_000
environment = Environment(loader=FileSystemLoader(TEMPLATE.parent), autoescape=select_autoescape(["html"]))
executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="review-card")
_playwright = None
_browser = None
ACCENTS = {
    "letterboxd": "#00e054", "serializd": "#8b5cf6",
    "hardcover": "#f59e0b", "backloggd": "#ef4444", "goodreads": "#f59e0b",
}
FIT_QUOTE_SCRIPT = """() => {
  const body = document.querySelector('.body');
  const title = document.querySelector('h1');
  const quote = document.querySelector('.quote');
  let titleLow = 0.1, titleHigh = 48;
  const titleLimit = body.clientHeight * (quote ? 0.45 : 1);
  for (let i = 0; i < 20; i++) {
    const size = (titleLow + titleHigh) / 2;
    title.style.fontSize = size + 'px';
    if (title.offsetHeight <= titleLimit) titleLow = size;
    else titleHigh = size;
  }
  title.style.fontSize = titleLow + 'px';
  if (!quote) return;
  let low = 0.1, high = 29;
  for (let i = 0; i < 20; i++) {
    const size = (low + high) / 2;
    quote.style.fontSize = size + 'px';
    if (body.scrollHeight <= body.clientHeight) low = size;
    else high = size;
  }
  quote.style.fontSize = low + 'px';
  if (body.scrollHeight > body.clientHeight) throw new Error('Review text does not fit on the card');
}"""


def card_cache_key(review_data):
    payload = json.dumps(review_data, sort_keys=True, ensure_ascii=False, default=str)
    settings = f"{TEMPLATE.stat().st_mtime_ns}:{DEVICE_SCALE_FACTOR}:{MAX_PNG_BYTES}"
    return hashlib.sha256((payload + settings).encode("utf-8")).hexdigest()


def _public_image_url(url):
    parsed = urlsplit(url)
    if parsed.scheme not in ("http", "https") or not parsed.hostname or parsed.username or parsed.password:
        return False
    try:
        addresses = socket.getaddrinfo(parsed.hostname, parsed.port or (443 if parsed.scheme == "https" else 80))
        return bool(addresses) and all(ipaddress.ip_address(address[4][0]).is_global for address in addresses)
    except (OSError, ValueError):
        return False


def _route_image(route):
    request = route.request
    url = request.url
    for _ in range(4):
        if request.resource_type != "image" or not _public_image_url(url):
            logger.warning("Blocked review card resource: %s", url)
            route.abort()
            return
        try:
            response = route.fetch(url=url, max_redirects=0, timeout=8000)
        except PlaywrightError as exc:
            logger.warning("Could not fetch review card image %s: %s", url, exc)
            route.abort()
            return
        if response.status not in (301, 302, 303, 307, 308):
            route.fulfill(response=response)
            return
        location = response.headers.get("location")
        if not location:
            logger.warning("Review card image redirect has no location: %s", url)
            route.abort()
            return
        url = urljoin(url, location)
    logger.warning("Too many redirects for review card image: %s", request.url)
    route.abort()


def _render(review_data):
    global _playwright, _browser
    if _browser is None or not _browser.is_connected():
        if _playwright is None:
            _playwright = sync_playwright().start()
        _browser = _playwright.chromium.launch(headless=True)
    source = str(review_data.get("source") or "").lower()
    rating = review_data.get("rating")
    if rating is not None:
        rating = max(0, min(5, float(rating) / (2 if source in ("serializd", "backloggd") else 1)))
        whole = int(rating)
        fraction = rating - whole
        rating_text = "★" * whole + ("½" if fraction == .5 else (f" {fraction:g}" if fraction else ""))
    else:
        rating_text = ""
    color = review_data.get("accent_color") or ACCENTS.get(source, "#f97316")
    if not re.fullmatch(r"#[0-9a-fA-F]{6}", color):
        raise ValueError("Invalid review card accent color")
    html = environment.get_template(TEMPLATE.name).render(
        title=review_data.get("card_title") or review_data.get("title") or "Untitled", year=review_data.get("year"),
        review_text=review_data.get("card_review_text", first_paragraph(review_data.get("review_text"))),
        rating_text=rating_text,
        poster_url=review_data.get("poster_url"), backdrop_url=review_data.get("backdrop_url"),
        accent_color=color,
    )
    context = _browser.new_context(
        viewport={"width": 1200, "height": 675}, device_scale_factor=DEVICE_SCALE_FACTOR,
    )
    try:
        context.route("**/*", _route_image)
        page = context.new_page()
        page.on("response", lambda response: logger.warning(
            "Review card image returned HTTP %s: %s", response.status, response.url
        ) if response.status >= 400 else None)
        page.on("requestfailed", lambda request: logger.warning(
            "Review card image failed: %s (%s)", request.url, request.failure
        ))
        try:
            page.set_content(html, wait_until="networkidle", timeout=10000)
        except PlaywrightTimeoutError:
            logger.warning("Timed out waiting for review card images for %s", review_data.get("url"))
        page.evaluate(FIT_QUOTE_SCRIPT)
        poster_loaded = page.evaluate("""async () => {
          const background = document.querySelector('img.background');
          const poster = document.querySelector('img.poster');
          if (background && background.complete && !background.naturalWidth &&
              poster && poster.complete && poster.naturalWidth) {
            background.src = poster.currentSrc;
            await Promise.race([
              new Promise(resolve => { background.onload = resolve; background.onerror = resolve; }),
              new Promise(resolve => setTimeout(resolve, 1500))
            ]);
          }
          for (const image of document.images) {
            if (!image.complete || !image.naturalWidth) image.style.visibility = 'hidden';
          }
          return !poster || (poster.complete && poster.naturalWidth > 0);
        }""")
        if not poster_loaded:
            raise ValueError(f"Review card poster failed to load: {review_data.get('poster_url')}")
        png = page.screenshot(type="png", timeout=15000)
    finally:
        context.close()
    return _limit_png_size(png)


def _limit_png_size(png):
    if len(png) <= MAX_PNG_BYTES:
        return png
    image = Image.open(io.BytesIO(png)).convert("RGB")
    for colors in (256, 128, 64, 32, 16):
        output = io.BytesIO()
        image.quantize(colors=colors).save(output, format="PNG", optimize=True)
        png = output.getvalue()
        if len(png) <= MAX_PNG_BYTES:
            return png
    raise ValueError("Review card exceeds Bluesky's image size limit")


def render_review_card(review_data: dict, output_path: str | None = None) -> bytes:
    """Render a PNG; calls share one Chromium process on its own thread."""
    png = executor.submit(_render, dict(review_data)).result()
    if output_path is not None:
        Path(output_path).write_bytes(png)
    return png
