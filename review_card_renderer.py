"""Render review cards in a reusable, isolated Chromium worker."""

import hashlib
import io
import ipaddress
import json
import logging
import re
import socket
import tempfile
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from urllib.parse import urljoin, urlsplit

from jinja2 import FileSystemLoader, select_autoescape
from jinja2.sandbox import SandboxedEnvironment
from PIL import Image
from playwright.sync_api import Error as PlaywrightError, TimeoutError as PlaywrightTimeoutError, sync_playwright

from review_formatting import first_paragraph


logger = logging.getLogger(__name__)
TEMPLATE = Path(__file__).parent / "templates" / "review_card.html"
SETTINGS_PATH = Path("Data") / "Configs" / "review-card.json"
DEVICE_SCALE_FACTOR = 2
MAX_PNG_BYTES = 1_950_000
RENDER_VERSION = 5
DEFAULT_CARD_WIDTH = 1200
DEFAULT_CARD_HEIGHT = 675
MIN_CARD_DIMENSION = 320
MAX_CARD_DIMENSION = 2000
DEFAULT_QUOTE_CHARACTER_LIMIT = 200
MAX_QUOTE_CHARACTER_LIMIT = 200_000
environment = SandboxedEnvironment(loader=FileSystemLoader(TEMPLATE.parent), autoescape=select_autoescape(["html"], default_for_string=True))
executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="review-card")
_playwright = None
_browser = None
ACCENTS = {
    "letterboxd": "#00e054", "serializd": "#8b5cf6",
    "hardcover": "#f59e0b", "backloggd": "#ef4444", "goodreads": "#f59e0b",
}
FIT_QUOTE_SCRIPT = """() => {
  const body = document.querySelector('.body');
  if (!body) return;
  const title = body.querySelector('h1');
  const quote = body.querySelector('.quote');
  if (title) {
    let titleLow = 0.1, titleHigh = parseFloat(getComputedStyle(title).fontSize);
    const titleLimit = body.clientHeight * (quote ? 0.45 : 1);
    if (titleHigh > titleLow) {
      for (let i = 0; i < 20; i++) {
        const size = (titleLow + titleHigh) / 2;
        title.style.fontSize = size + 'px';
        if (title.offsetHeight <= titleLimit) titleLow = size;
        else titleHigh = size;
      }
      title.style.fontSize = titleLow + 'px';
    }
  }
  if (!quote) return;
  const bodyStyle = getComputedStyle(body);
  const quoteStyle = getComputedStyle(quote);
  const bottom = body.getBoundingClientRect().top + body.clientTop + body.clientHeight -
    parseFloat(bodyStyle.paddingBottom);
  const marginBottom = Math.max(0, parseFloat(quoteStyle.marginBottom));
  const fits = () => quote.getBoundingClientRect().bottom + marginBottom <= bottom + 0.1;
  if (fits()) return;

  quote.style.setProperty('display', '-webkit-box', 'important');
  quote.style.setProperty('-webkit-box-orient', 'vertical', 'important');
  quote.style.setProperty('overflow', 'hidden', 'important');
  if (fits()) return;
  quote.style.setProperty('-webkit-line-clamp', '1', 'important');
  if (!fits()) {
    quote.style.setProperty('display', 'none', 'important');
    return;
  }
  let low = 1, high = quote.textContent.length + quote.querySelectorAll('br').length + 1;
  while (low < high) {
    const lines = Math.ceil((low + high) / 2);
    quote.style.setProperty('-webkit-line-clamp', String(lines), 'important');
    if (fits()) low = lines;
    else high = lines - 1;
  }
  quote.style.setProperty('-webkit-line-clamp', String(low), 'important');
}"""


def load_card_settings():
    if SETTINGS_PATH.exists():
        settings = json.loads(SETTINGS_PATH.read_text(encoding="utf-8"))
        settings.setdefault("quote_character_limit", DEFAULT_QUOTE_CHARACTER_LIMIT)
        settings.setdefault("star_colors", dict(settings["colors"]))
        settings.setdefault("card_width", DEFAULT_CARD_WIDTH)
        settings.setdefault("card_height", DEFAULT_CARD_HEIGHT)
        return settings
    return {"template": TEMPLATE.read_text(encoding="utf-8"), "colors": dict(ACCENTS), "star_colors": dict(ACCENTS),
            "quote_character_limit": DEFAULT_QUOTE_CHARACTER_LIMIT,
            "card_width": DEFAULT_CARD_WIDTH, "card_height": DEFAULT_CARD_HEIGHT}


def save_card_settings(settings):
    template = settings.get("template")
    colors = settings.get("colors")
    star_colors = settings.get("star_colors", colors)
    quote_limit = settings.get("quote_character_limit", DEFAULT_QUOTE_CHARACTER_LIMIT)
    card_width = settings.get("card_width", DEFAULT_CARD_WIDTH)
    card_height = settings.get("card_height", DEFAULT_CARD_HEIGHT)
    if not isinstance(template, str) or not template.strip() or len(template) > 200_000:
        raise ValueError("Template must be between 1 and 200,000 characters")
    for palette in (colors, star_colors):
        if not isinstance(palette, dict) or set(palette) != set(ACCENTS) or any(
            not isinstance(color, str) or not re.fullmatch(r"#[0-9a-fA-F]{6}", color)
            for color in palette.values()
        ):
            raise ValueError("Provide a valid hex color for each platform")
    if type(quote_limit) is not int or not 1 <= quote_limit <= MAX_QUOTE_CHARACTER_LIMIT:
        raise ValueError(f"Quote character limit must be an integer from 1 to {MAX_QUOTE_CHARACTER_LIMIT}")
    if any(type(size) is not int or not MIN_CARD_DIMENSION <= size <= MAX_CARD_DIMENSION
           for size in (card_width, card_height)):
        raise ValueError(f"Card dimensions must be integers from {MIN_CARD_DIMENSION} to {MAX_CARD_DIMENSION}")
    environment.from_string(template)
    SETTINGS_PATH.parent.mkdir(parents=True, exist_ok=True)
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=SETTINGS_PATH.parent,
                                         suffix=".tmp", delete=False) as file:
            temporary = Path(file.name)
            json.dump({"template": template, "colors": colors, "star_colors": star_colors,
                       "quote_character_limit": quote_limit, "card_width": card_width, "card_height": card_height},
                      file, ensure_ascii=False)
        temporary.replace(SETTINGS_PATH)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


def card_cache_key(review_data, settings=None):
    settings = load_card_settings() if settings is None else settings
    payload = json.dumps(review_data, sort_keys=True, ensure_ascii=False, default=str)
    config = json.dumps(settings, sort_keys=True, ensure_ascii=False)
    return hashlib.sha256((payload + config + f"{DEVICE_SCALE_FACTOR}:{MAX_PNG_BYTES}:{RENDER_VERSION}").encode("utf-8")).hexdigest()


def truncate_quote(text, limit):
    text = text or ""
    if len(text) <= limit:
        return text
    sentence_end = 0
    for match in re.finditer(r"""[.!?…]+["'’”»)\]]*""", text[:limit]):
        end = match.end()
        if end == len(text) or text[end].isspace():
            sentence_end = end
    if sentence_end:
        return text[:sentence_end]
    prefix = text[:limit - 1].rstrip()
    if prefix and not text[len(prefix)].isspace():
        boundary = re.search(r"\s+\S+$", prefix)
        if boundary:
            prefix = prefix[:boundary.start()]
    return prefix + "…"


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


def _render(review_data, settings):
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
    color = review_data.get("accent_color") or settings["colors"].get(source, "#f97316")
    if not re.fullmatch(r"#[0-9a-fA-F]{6}", color):
        raise ValueError("Invalid review card accent color")
    star_color = review_data.get("star_color") or settings.get("star_colors", {}).get(source, color)
    if not isinstance(star_color, str) or not re.fullmatch(r"#[0-9a-fA-F]{6}", star_color):
        raise ValueError("Invalid review card star color")
    html = environment.from_string(settings["template"]).render(
        title=review_data.get("card_title") or review_data.get("title") or "Untitled", year=review_data.get("year"),
        review_text=truncate_quote(
            review_data.get("card_review_text", first_paragraph(review_data.get("review_text"))),
            settings.get("quote_character_limit", DEFAULT_QUOTE_CHARACTER_LIMIT),
        ),
        rating_text=rating_text,
        poster_url=review_data.get("poster_url"), backdrop_url=review_data.get("backdrop_url"),
        accent_color=color, star_color=star_color,
    )
    card_width = settings.get("card_width", DEFAULT_CARD_WIDTH)
    card_height = settings.get("card_height", DEFAULT_CARD_HEIGHT)
    if (card_width, card_height) != (DEFAULT_CARD_WIDTH, DEFAULT_CARD_HEIGHT):
        html += "<style>html, body { width: 100vw !important; height: 100vh !important; }</style>"
    context = _browser.new_context(
        viewport={"width": card_width, "height": card_height}, device_scale_factor=DEVICE_SCALE_FACTOR,
        java_script_enabled=False,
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
        fallback = page.evaluate("""() => {
          const background = document.querySelector('img.background');
          const poster = document.querySelector('img.poster');
          if (background && background.complete && !background.naturalWidth &&
              poster && poster.complete && poster.naturalWidth) {
            background.src = poster.currentSrc;
            return true;
          }
          return false;
        }""")
        if fallback:
            try:
                page.wait_for_function(
                    "() => document.querySelector('img.background').complete",
                    polling=100, timeout=3000,
                )
            except PlaywrightTimeoutError:
                logger.warning("Timed out waiting for review card background fallback for %s", review_data.get("url"))
        poster_loaded = page.evaluate("""() => {
          const poster = document.querySelector('img.poster');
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


def render_review_card(review_data: dict, output_path: str | None = None, *, settings=None) -> bytes:
    """Render a PNG; calls share one Chromium process on its own thread."""
    settings = load_card_settings() if settings is None else settings
    png = executor.submit(_render, dict(review_data), settings).result()
    if output_path is not None:
        Path(output_path).write_bytes(png)
    return png
