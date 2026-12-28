import calendar
import json
import logging
import math
import os
import threading
import tempfile
from collections import OrderedDict
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from pathlib import Path
from time import monotonic
from typing import Literal

import feedparser
import requests
from fastapi import FastAPI, Request
from fastapi.responses import HTMLResponse, JSONResponse, Response
from jinja2 import TemplateError

import Auth
from hardcover import fetch_reads
from review_card_renderer import card_cache_key, load_card_settings, render_review_card, save_card_settings
from review_formatting import (
    format_backloggd_entry,
    format_goodreads_entry,
    format_hardcover_entry,
    format_letterboxd_entry,
    format_serializd_entry,
)


logger = logging.getLogger(__name__)
app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None)
SOURCES = ("letterboxd", "serializd", "goodreads", "hardcover", "backloggd")
Source = Literal["all", "letterboxd", "serializd", "goodreads", "hardcover", "backloggd"]
FEED_CACHE_SECONDS = 300
BLOCKED_FEED_COOLDOWN_SECONDS = 1800
feed_cache = {}
feed_locks = {source: threading.Lock() for source in SOURCES}
card_registry = OrderedDict()
card_registry_lock = threading.Lock()
card_render_lock = threading.Lock()
CARD_CACHE_DIR = Path(tempfile.gettempdir()) / "preview_media" / "cards"


class FeedFetchError(Exception):
    pass


def preview_enabled():
    return os.getenv("ENABLE_PREVIEW_UI", "").strip().lower() in ("1", "true", "yes", "on")


@app.middleware("http")
async def require_preview_enabled(request: Request, call_next):
    if not preview_enabled():
        return JSONResponse({"detail": "Not found"}, status_code=404)
    return await call_next(request)


def rss_entries(url):
    response = requests.get(url, timeout=15)
    response.raise_for_status()
    feed = feedparser.parse(response.content)
    if feed.bozo:
        raise ValueError(f"Invalid RSS feed: {feed.bozo_exception}")
    return feed.entries


def serializd_reviews(account):
    response = requests.get(
        f"https://serializd.onrender.com/api/user/{account}/diary",
        headers={"X-Requested-With": "serializd_vercel",
                 "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64)"},
        timeout=15,
    )
    response.raise_for_status()
    return response.json().get("reviews", [])


def retry_delay(exc):
    delay = FEED_CACHE_SECONDS
    response = exc.response if isinstance(exc, requests.HTTPError) else None
    if response is not None and response.status_code in (403, 429):
        delay = BLOCKED_FEED_COOLDOWN_SECONDS
        retry_after = response.headers.get("Retry-After")
        if retry_after:
            try:
                delay = max(delay, int(retry_after))
            except ValueError:
                try:
                    retry_date = parsedate_to_datetime(retry_after)
                    if retry_date.tzinfo is None:
                        retry_date = retry_date.replace(tzinfo=timezone.utc)
                    delay = max(delay, math.ceil((retry_date - datetime.now(timezone.utc)).total_seconds()))
                except (TypeError, ValueError, OverflowError):
                    logger.warning("Ignoring invalid Retry-After header for blocked feed")
    return delay


def cached_entries(source, account, fetch):
    with feed_locks[source]:
        cached = feed_cache.get(source)
        now = monotonic()
        if cached is None or cached["account"] != account or now >= cached["expires"]:
            try:
                entries = fetch()
            except Exception as exc:
                logger.exception("Could not load %s feed", source)
                cached = {
                    "account": account, "entries": None, "error": str(exc),
                    "expires": monotonic() + retry_delay(exc),
                }
            else:
                cached = {
                    "account": account, "entries": entries, "error": None,
                    "expires": monotonic() + FEED_CACHE_SECONDS,
                }
            feed_cache[source] = cached
        if cached["error"] is not None:
            seconds = max(0, math.ceil(cached["expires"] - monotonic()))
            raise FeedFetchError(f'{cached["error"]} (next preview retry in {seconds} seconds)')
        return cached["entries"]


def entry_date(item):
    parsed = item.get("published_parsed")
    if parsed:
        return calendar.timegm(parsed)
    date = item.get("dateAdded")
    if date:
        return datetime.fromisoformat(date.replace("Z", "+00:00")).timestamp()
    return float("-inf")


def backloggd_states():
    path = Path("Data") / "Configs" / "backloggd-registry.json"
    if not path.exists():
        return {}
    with path.open(encoding="utf-8") as file:
        return json.load(file).get("state_map", {})


def reviews_for_source(source, limit):
    configs = {
        "letterboxd": ("LETTERBOXD_ACCOUNT", "https://letterboxd.com/{}/rss", format_letterboxd_entry),
        "serializd": ("SERIALIZD_ACCOUNT", None, format_serializd_entry),
        "goodreads": ("GOODREADS_ID", "https://www.goodreads.com/review/list_rss/{}", format_goodreads_entry),
        "hardcover": ("HARDCOVER_APP_KEY", None, format_hardcover_entry),
        "backloggd": ("BACKLOGGD_ACCOUNT", "https://backloggd.com/u/{}/reviews/rss/", format_backloggd_entry),
    }
    config_name, feed_url, formatter = configs[source]
    account = getattr(Auth, config_name, None) if source == "hardcover" else (
        os.getenv(config_name) or getattr(Auth, config_name, None))
    if not account:
        raise ValueError(f"{config_name} is not configured")
    if source == "hardcover":
        entries = cached_entries(source, (account, limit), lambda: fetch_reads(account, limit))
    elif source == "serializd":
        entries = cached_entries(source, account, lambda: serializd_reviews(account))
    else:
        entries = cached_entries(source, account, lambda: rss_entries(feed_url.format(account)))
    if source == "goodreads":
        entries = [item for item in entries if str(item.get("user_rating", "0")).isdigit()
                   and int(item.get("user_rating", "0")) > 0]
    if source != "hardcover":
        entries = sorted(entries, key=entry_date, reverse=True)[:limit]
    states = backloggd_states() if source == "backloggd" else {}
    reviews = []
    for item in entries:
        review = (formatter(item, states.get(item.get("id"))) if source == "backloggd"
                  else formatter(item))
        del review["text_builder"]
        reviews.append(review)
    return reviews


@app.get("/", response_class=HTMLResponse)
def home():
    return rss_preview_page()


@app.get("/rss-preview", response_class=HTMLResponse)
def rss_preview_page():
    return HTMLResponse(Path(__file__).with_name("rss_preview.html").read_text(encoding="utf-8"))


@app.get("/api/rss-preview")
def rss_preview(source: Source = "all", limit: int = 5):
    limit = max(1, min(25, limit))
    reviews = []
    errors = {}
    settings = load_card_settings()
    for name in SOURCES if source == "all" else (source,):
        try:
            source_reviews = reviews_for_source(name, limit)
            for review in source_reviews:
                # Only serve cards for reviews returned by this read-only API.
                if "url" in review:
                    key = card_cache_key(review, settings)
                    with card_registry_lock:
                        card_registry[key] = (review.copy(), settings)
                        card_registry.move_to_end(key)
                        while len(card_registry) > 1000:
                            card_registry.popitem(last=False)
                    review["card_url"] = f"/api/rss-preview/card?key={key}"
            reviews.extend(source_reviews)
        except FeedFetchError as exc:
            errors[name] = str(exc)
        except Exception as exc:
            logger.exception("Could not load %s reviews", name)
            errors[name] = str(exc)
    return {"reviews": reviews, "errors": errors}


@app.get("/api/bluesky-profile")
def bluesky_profile():
    handle = getattr(Auth, "BLUESKY_USERNAME", None)
    if not handle:
        return JSONResponse({"detail": "BLUESKY_USERNAME is not configured"}, status_code=503)
    try:
        response = requests.get(
            "https://public.api.bsky.app/xrpc/app.bsky.actor.getProfile",
            params={"actor": handle}, timeout=10,
        )
        response.raise_for_status()
        profile = response.json()
        if not isinstance(profile.get("handle"), str) or not profile["handle"]:
            raise ValueError("Bluesky profile has no handle")
    except (requests.RequestException, ValueError, AttributeError):
        logger.exception("Could not load Bluesky profile")
        return JSONResponse({"detail": "Could not load Bluesky profile"}, status_code=503)
    return {
        "handle": profile["handle"],
        "display_name": profile.get("displayName") or profile["handle"],
        "avatar": profile.get("avatar"),
    }


@app.get("/api/review-card-settings")
def get_review_card_settings():
    return load_card_settings()


@app.put("/api/review-card-settings")
async def put_review_card_settings(request: Request):
    if request.headers.get("content-type", "").split(";")[0].strip().lower() != "application/json":
        return JSONResponse({"detail": "Content-Type must be application/json"}, status_code=415)
    origin = request.headers.get("origin")
    if origin and origin.rstrip("/") != str(request.base_url).rstrip("/"):
        return JSONResponse({"detail": "Origin does not match this server"}, status_code=403)
    try:
        settings = await request.json()
        if not isinstance(settings, dict):
            raise ValueError("Settings must be an object")
        save_card_settings(settings)
    except (ValueError, TemplateError) as exc:
        return JSONResponse({"detail": str(exc)}, status_code=400)
    return {"saved": True}


@app.get("/api/rss-preview/card")
def rss_preview_card(key: str, latest: bool = False, refresh: bool = False):
    with card_registry_lock:
        entry = card_registry.get(key)
    if entry is None:
        return JSONResponse({"detail": "Review card not found"}, status_code=404)
    review, settings = entry
    try:
        cache_key = key
        if latest:
            settings = load_card_settings()
            cache_key = card_cache_key(review, settings)
        with card_render_lock:
            path = CARD_CACHE_DIR / f"{cache_key}.png"
            if path.exists() and not refresh:
                png = path.read_bytes()
            else:
                png = render_review_card(review, settings=settings)
                CARD_CACHE_DIR.mkdir(parents=True, exist_ok=True)
                temporary = None
                try:
                    with tempfile.NamedTemporaryFile(dir=CARD_CACHE_DIR, suffix=".tmp", delete=False) as file:
                        temporary = Path(file.name)
                        file.write(png)
                    temporary.replace(path)
                finally:
                    if temporary is not None:
                        temporary.unlink(missing_ok=True)
        cache_control = "no-store" if latest or refresh else "private, max-age=300"
        return Response(png, media_type="image/png", headers={"Cache-Control": cache_control})
    except Exception:
        logger.exception("Could not render preview card %s", key)
        return JSONResponse({"detail": "Could not render review card"}, status_code=503)
