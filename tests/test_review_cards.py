import io
import json
import os
import random
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch
from urllib.parse import urlsplit

from atproto import client_utils, models
from atproto_client.models.blob_ref import BlobRef
from fastapi.testclient import TestClient
from feedparser import FeedParserDict
from PIL import Image, ImageChops
from playwright.sync_api import sync_playwright

import app
import preview_ui
import review_card_renderer
from BlueSky import BlueSky
from review_formatting import build_post, first_paragraph, format_backloggd_entry, format_serializd_entry


REVIEW = {
    "source": "letterboxd", "title": "A film", "year": 2024,
    "rating": 3.5, "review_text": "A review", "url": "https://letterboxd.com/review/1",
    "poster_url": None, "backdrop_url": None,
}


class ReviewCardTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        settings = patch.object(review_card_renderer, "SETTINGS_PATH", Path(directory.name) / "settings.json")
        settings.start()
        self.addCleanup(settings.stop)

    def test_bluesky_profile_uses_public_api_without_password(self):
        response = Mock()
        response.json.return_value = {
            "handle": "example.bsky.social", "displayName": "Example",
            "avatar": "https://cdn.example/avatar.jpg", "other": "not returned",
        }
        with patch.dict(os.environ, {"ENABLE_PREVIEW_UI": "true"}), \
             patch.object(preview_ui.Auth, "BLUESKY_USERNAME", "example.bsky.social"), \
             patch("preview_ui.requests.get", return_value=response) as get, \
             TestClient(preview_ui.app) as client:
            result = client.get("/api/bluesky-profile")
        self.assertEqual(result.status_code, 200)
        self.assertEqual(result.json(), {
            "handle": "example.bsky.social", "display_name": "Example",
            "avatar": "https://cdn.example/avatar.jpg",
        })
        get.assert_called_once_with(
            "https://public.api.bsky.app/xrpc/app.bsky.actor.getProfile",
            params={"actor": "example.bsky.social"}, timeout=10,
        )

    def test_bluesky_profile_failure_is_reported(self):
        with patch.dict(os.environ, {"ENABLE_PREVIEW_UI": "true"}), \
             patch.object(preview_ui.Auth, "BLUESKY_USERNAME", "example.bsky.social"), \
             patch("preview_ui.requests.get", side_effect=preview_ui.requests.Timeout), \
             TestClient(preview_ui.app) as client, \
             self.assertLogs("preview_ui", level="ERROR"):
            result = client.get("/api/bluesky-profile")
        self.assertEqual(result.status_code, 503)
        self.assertEqual(result.json(), {"detail": "Could not load Bluesky profile"})

    def test_preview_card_is_lazy_cached_and_changes_with_review(self):
        with tempfile.TemporaryDirectory() as directory, \
             patch.dict(os.environ, {"ENABLE_PREVIEW_UI": "true"}), \
             patch.object(preview_ui, "CARD_CACHE_DIR", Path(directory)), \
             patch.object(preview_ui, "reviews_for_source", return_value=[REVIEW.copy()]), \
             patch.object(preview_ui, "render_review_card", return_value=b"png") as render, \
             TestClient(preview_ui.app) as client:
            response = client.get("/api/rss-preview?source=letterboxd")
            card_url = response.json()["reviews"][0]["card_url"]
            render.assert_not_called()
            first = client.get(card_url)
            self.assertEqual(first.content, b"png")
            self.assertEqual(first.headers["content-type"], "image/png")
            self.assertEqual(client.get(card_url).content, b"png")
            render.assert_called_once()
            self.assertEqual(client.get("/api/rss-preview/card?key=../../escape").status_code, 404)
            self.assertNotEqual(review_card_renderer.card_cache_key(REVIEW),
                                review_card_renderer.card_cache_key({**REVIEW, "review_text": "Edited"}))

    def test_preview_render_failure_is_reported(self):
        with patch.dict(os.environ, {"ENABLE_PREVIEW_UI": "true"}), \
             patch.object(preview_ui, "reviews_for_source", return_value=[REVIEW.copy()]), \
             patch.object(preview_ui, "render_review_card", side_effect=RuntimeError("failed")), \
             tempfile.TemporaryDirectory() as directory, \
             patch.object(preview_ui, "CARD_CACHE_DIR", Path(directory)), \
             TestClient(preview_ui.app) as client:
            url = client.get("/api/rss-preview?source=letterboxd").json()["reviews"][0]["card_url"]
            with self.assertLogs("preview_ui", level="ERROR"):
                self.assertEqual(client.get(url).status_code, 503)

    def test_force_refresh_regenerates_cached_card_with_latest_settings(self):
        with tempfile.TemporaryDirectory() as directory, \
             patch.dict(os.environ, {"ENABLE_PREVIEW_UI": "true"}), \
             patch.object(preview_ui, "CARD_CACHE_DIR", Path(directory)), \
             patch.object(preview_ui, "reviews_for_source", return_value=[REVIEW.copy()]), \
             patch.object(preview_ui, "render_review_card", side_effect=[b"old", b"new", b"regenerated"]) as render, \
             TestClient(preview_ui.app) as client:
            url = client.get("/api/rss-preview?source=letterboxd").json()["reviews"][0]["card_url"]
            self.assertEqual(client.get(url).content, b"old")
            settings = client.get("/api/review-card-settings").json()
            settings["colors"]["letterboxd"] = "#123456"
            self.assertEqual(client.put("/api/review-card-settings", json=settings).status_code, 200)
            self.assertEqual(client.get(url + "&latest=true").content, b"new")
            self.assertEqual(render.call_args.kwargs["settings"], settings)
            self.assertEqual(client.get(url + "&latest=true").content, b"new")
            forced = client.get(url + "&latest=true&refresh=true")
            self.assertEqual(forced.content, b"regenerated")
            self.assertEqual(forced.headers["cache-control"], "no-store")
            self.assertEqual(render.call_count, 3)
            self.assertEqual(client.get(url + "&latest=true").content, b"regenerated")

    def test_live_flag_and_renderer_failure_use_text_without_link_embed(self):
        post = {"text_builder": client_utils.TextBuilder().text("Review"),
                "link": REVIEW["url"], "review_data": REVIEW}
        client = Mock()
        with patch.dict(os.environ, {"ENABLE_REVIEW_CARD_IMAGES": "false"}), \
             patch.object(app, "render_review_card") as render:
            app.post_review(client, post)
            render.assert_not_called()
            client.post_review_text.assert_called_once()
            client.post_with_link_embed.assert_not_called()
        client.reset_mock()
        with patch.dict(os.environ, {"ENABLE_REVIEW_CARD_IMAGES": "true"}), \
             patch.object(app, "render_review_card", return_value=b"png"):
            app.post_review(client, post)
            client.post_with_review_card.assert_called_once()
            client.post_with_link_embed.assert_not_called()
        client.reset_mock()
        with patch.dict(os.environ, {"ENABLE_REVIEW_CARD_IMAGES": "true"}), \
             patch.object(app, "render_review_card", side_effect=RuntimeError("failed")), \
             self.assertLogs("app", level="ERROR"):
            app.post_review(client, post)
            client.post_review_text.assert_called_once()
            client.post_with_review_card.assert_not_called()

    def test_image_post_includes_url_and_preserves_original_builder(self):
        client = BlueSky.__new__(BlueSky)
        client.client = Mock()
        blob = BlobRef(mime_type="image/png", size=3, ref="bafk-test")
        client.client.upload_blob.return_value = SimpleNamespace(blob=blob)
        original = client_utils.TextBuilder().text("A review ").tag("#Film", "Film").text(" " + "x" * 280)
        before = original.build_text()
        png = io.BytesIO()
        Image.new("RGB", (2400, 1350)).save(png, format="PNG")
        client.post_with_review_card(original, REVIEW["url"], png.getvalue(), "Review card")
        sent = client.client.send_post.call_args.kwargs
        text = sent["text"]
        self.assertLessEqual(len(text.build_text()), 300)
        self.assertTrue(text.build_text().endswith(REVIEW["url"]))
        self.assertEqual(original.build_text(), before)
        self.assertTrue(any(isinstance(f.features[0], models.AppBskyRichtextFacet.Tag)
                            for f in text.build_facets()))
        self.assertTrue(any(isinstance(f.features[0], models.AppBskyRichtextFacet.Link)
                            for f in text.build_facets()))
        self.assertIsInstance(sent["embed"], models.AppBskyEmbedImages.Main)
        self.assertEqual(sent["embed"].images[0].image, blob)
        self.assertEqual(sent["embed"].images[0].aspect_ratio.width, 2400)
        self.assertEqual(sent["embed"].images[0].aspect_ratio.height, 1350)

    def test_square_image_post_uses_actual_dimensions(self):
        client = BlueSky.__new__(BlueSky)
        client.client = Mock()
        client.client.upload_blob.return_value = SimpleNamespace(
            blob=BlobRef(mime_type="image/png", size=3, ref="bafk-test"))
        png = io.BytesIO()
        Image.new("RGB", (1200, 1200)).save(png, format="PNG")
        client.post_with_review_card(client_utils.TextBuilder().text("Review"), REVIEW["url"], png.getvalue(), "Card")
        ratio = client.client.send_post.call_args.kwargs["embed"].images[0].aspect_ratio
        self.assertEqual((ratio.width, ratio.height), (1200, 1200))

    def test_serializd_card_title_includes_season_and_optional_episode(self):
        item = {"id": 1, "showName": "Show", "seasonId": 2,
                "showSeasons": [{"id": 2, "name": "Season 2"}],
                "reviewText": "First paragraph.\n\nSecond paragraph."}
        self.assertEqual(format_serializd_entry(item)["card_title"], "Show - Season 2")
        item.update(episodeNumber=7, episodeName="Finale")
        formatted = format_serializd_entry(item)
        self.assertEqual(formatted["card_title"], "Show - Season 2 (Ep 7: Finale)")
        self.assertEqual(formatted["card_review_text"], "First paragraph.")

    def test_backloggd_card_extracts_only_a_trailing_year(self):
        examples = (
            ("The Jetsons: Cogswell's Caper (1993)", "The Jetsons: Cogswell's Caper", "1993"),
            ("Game (1993) - Review", "Game", "1993"),
            ("Game (1993) Remastered", "Game (1993) Remastered", None),
            ("Game (Director's Cut)", "Game (Director's Cut)", None),
            ("Game (123)", "Game (123)", None),
            ("Game", "Game", None),
        )
        for feed_title, title, year in examples:
            with self.subTest(feed_title=feed_title):
                item = FeedParserDict(title=feed_title, link="https://backloggd.com/review/1")
                formatted = format_backloggd_entry(item)
                self.assertEqual((formatted["title"], formatted["year"]), (title, year))
                original_title = feed_title.rsplit(" - ", 1)[0]
                self.assertTrue(formatted["formatted_post"].startswith(f"I reviewed {original_title} and rated it"))

    def test_backloggd_year_reaches_card_template(self):
        item = FeedParserDict(title="Game (1993)", link="https://backloggd.com/review/1")
        formatted = format_backloggd_entry(item)
        template = review_card_renderer.environment.from_string(review_card_renderer.load_card_settings()["template"])
        wrapped = Mock(wraps=template)
        with patch.object(review_card_renderer.environment, "from_string", return_value=wrapped):
            review_card_renderer.render_review_card(formatted)
        html = template.render(**wrapped.render.call_args.kwargs)
        self.assertIn('<h1>Game <span class="year">1993</span></h1>', html)

    def test_first_paragraph_handles_html_and_plain_text(self):
        self.assertEqual(first_paragraph('<p><img src="cover"></p><p>First <b>full</b> paragraph.</p><p>Second.</p>'),
                         "First full paragraph.")
        self.assertEqual(first_paragraph("First line\ncontinues.\n\nSecond."), "First line\ncontinues.")

    def test_quote_character_limit_uses_sentence_or_word_boundary(self):
        examples = (
            ("Short quote.", 12, "Short quote."),
            ("First sentence. Second one! Third continues", 30, "First sentence. Second one!"),
            ('He said "Great!" Then continued speaking', 20, 'He said "Great!"'),
            ("No punctuation in this longer passage", 19, "No punctuation in…"),
            ("Supercalifragilistic", 6, "Super…"),
            ("More than one", 1, "…"),
            ("猫 😺 words beyond here", 8, "猫 😺…"),
            ("Version 1.2 has no sentence ending", 20, "Version 1.2 has no…"),
            ("a" * 200, 200, "a" * 200),
            ("a" * 201, 200, "a" * 199 + "…"),
            ("a" * 199 + ". More text", 200, "a" * 199 + "."),
        )
        for text, limit, expected in examples:
            with self.subTest(text=text, limit=limit):
                result = review_card_renderer.truncate_quote(text, limit)
                self.assertEqual(result, expected)
                self.assertLessEqual(len(result), limit)

    def test_saved_settings_without_quote_limit_default_to_200(self):
        settings = review_card_renderer.load_card_settings()
        del settings["quote_character_limit"]
        review_card_renderer.SETTINGS_PATH.write_text(json.dumps(settings), encoding="utf-8")
        self.assertEqual(review_card_renderer.load_card_settings()["quote_character_limit"], 200)
        review_card_renderer.save_card_settings({**settings, "quote_character_limit": 75})
        self.assertEqual(review_card_renderer.load_card_settings()["quote_character_limit"], 75)

    def test_existing_settings_default_star_colors_to_saved_tints(self):
        settings = review_card_renderer.load_card_settings()
        del settings["star_colors"]
        settings["colors"]["letterboxd"] = "#123456"
        review_card_renderer.SETTINGS_PATH.write_text(json.dumps(settings), encoding="utf-8")
        loaded = review_card_renderer.load_card_settings()
        self.assertEqual(loaded["star_colors"], settings["colors"])
        self.assertEqual(loaded["template"], settings["template"])
        review_card_renderer.save_card_settings(settings)
        self.assertEqual(review_card_renderer.load_card_settings()["star_colors"], settings["colors"])

    def test_existing_settings_default_card_size_and_square_renders_legacy_template(self):
        settings = review_card_renderer.load_card_settings()
        del settings["card_width"]
        del settings["card_height"]
        settings["template"] = """<style>html, body {width:1200px;height:675px;margin:0}
          .fill {height:100%;background:#123456}</style><div class="fill"></div>"""
        review_card_renderer.SETTINGS_PATH.write_text(json.dumps(settings), encoding="utf-8")
        settings = review_card_renderer.load_card_settings()
        self.assertEqual((settings["card_width"], settings["card_height"]), (1200, 675))
        settings["card_width"] = settings["card_height"] = 900
        review_card_renderer.save_card_settings(settings)
        image = Image.open(io.BytesIO(review_card_renderer.render_review_card(REVIEW))).convert("RGB")
        self.assertEqual(image.size, (1800, 1800))
        self.assertEqual(image.getpixel((1700, 1700)), (18, 52, 86))

    def test_default_template_renders_square_png(self):
        settings = review_card_renderer.load_card_settings()
        settings["card_height"] = settings["card_width"]
        png = review_card_renderer.render_review_card(REVIEW, settings=settings)
        image = Image.open(io.BytesIO(png))
        self.assertEqual(image.size, (2400, 2400))
        self.assertLessEqual(len(png), review_card_renderer.MAX_PNG_BYTES)

    def test_star_color_changes_rating_without_changing_background(self):
        settings = review_card_renderer.load_card_settings()
        settings["colors"]["letterboxd"] = "#123456"
        settings["star_colors"]["letterboxd"] = "#ff0000"
        first = Image.open(io.BytesIO(review_card_renderer.render_review_card(REVIEW, settings=settings))).convert("RGB")
        settings["star_colors"]["letterboxd"] = "#00ff00"
        second = Image.open(io.BytesIO(review_card_renderer.render_review_card(REVIEW, settings=settings))).convert("RGB")
        difference = ImageChops.difference(first, second)
        self.assertIsNotNone(difference.getbbox())
        self.assertEqual(first.getpixel((10, 10)), second.getpixel((10, 10)))
        self.assertEqual(first.getpixel((1000, 1000)), second.getpixel((1000, 1000)))

    def test_star_color_override_and_legacy_settings_fallback(self):
        settings = review_card_renderer.load_card_settings()
        template = review_card_renderer.environment.from_string(settings["template"])
        wrapped = Mock(wraps=template)
        with patch.object(review_card_renderer.environment, "from_string", return_value=wrapped):
            review_card_renderer.render_review_card({**REVIEW, "star_color": "#abcdef"}, settings=settings)
            self.assertEqual(wrapped.render.call_args.kwargs["star_color"], "#abcdef")
            del settings["star_colors"]
            review_card_renderer.render_review_card({**REVIEW, "accent_color": "#123456"}, settings=settings)
            self.assertEqual(wrapped.render.call_args.kwargs["star_color"], "#123456")
            with self.assertRaisesRegex(ValueError, "Invalid review card star color"):
                review_card_renderer.render_review_card({**REVIEW, "star_color": "red"}, settings=settings)

    def test_renderer_limits_card_quote_without_changing_review(self):
        settings = review_card_renderer.load_card_settings()
        settings["quote_character_limit"] = 20
        review = {**REVIEW, "review_text": "The original review remains complete.",
                  "card_review_text": "A first sentence. A second sentence continues."}
        template = review_card_renderer.environment.from_string(settings["template"])
        wrapped = Mock(wraps=template)
        with patch.object(review_card_renderer.environment, "from_string", return_value=wrapped):
            review_card_renderer.render_review_card(review, settings=settings)
        self.assertEqual(wrapped.render.call_args.kwargs["review_text"], "A first sentence.")
        self.assertEqual(review["card_review_text"], "A first sentence. A second sentence continues.")
        self.assertEqual(review["review_text"], "The original review remains complete.")

    def test_quote_limit_changes_rendered_card(self):
        settings = review_card_renderer.load_card_settings()
        review = {**REVIEW, "review_text": "The movie was absolutely wonderful and very moving " * 8}
        settings["quote_character_limit"] = 40
        short = Image.open(io.BytesIO(review_card_renderer.render_review_card(review, settings=settings))).convert("RGB")
        settings["quote_character_limit"] = 150
        long = Image.open(io.BytesIO(review_card_renderer.render_review_card(review, settings=settings))).convert("RGB")
        self.assertGreater(sum(ImageChops.difference(short, long).convert("L").histogram()[1:]), 1000)

    def test_long_quote_keeps_font_size_and_is_truncated(self):
        paragraph = "An extended review paragraph with several words. " * 25
        html = review_card_renderer.environment.get_template("review_card.html").render(
            title="Show - Season 2 (Ep 7: Finale)", rating_text="★★★★",
            review_text=paragraph, accent_color="#8b5cf6",
        ).replace("font-size: 29px", "font-size: 44px")
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch(headless=True)
            try:
                page = browser.new_page(viewport={"width": 1200, "height": 675})
                page.set_content(html)
                page.evaluate(review_card_renderer.FIT_QUOTE_SCRIPT)
                result = page.evaluate("""() => {
                  const body = document.querySelector('.body');
                  const quote = document.querySelector('.quote');
                  return {text: quote.textContent, bodyHeight: body.clientHeight,
                          contentHeight: body.scrollHeight, fontSize: parseFloat(getComputedStyle(quote).fontSize),
                          quoteHeight: quote.clientHeight, fullHeight: quote.scrollHeight,
                          lines: getComputedStyle(quote).webkitLineClamp,
                          overflow: getComputedStyle(quote).overflow};
                }""")
            finally:
                browser.close()
        self.assertEqual(result["text"], f'"{paragraph}"')
        self.assertLessEqual(result["contentHeight"], result["bodyHeight"])
        self.assertEqual(result["fontSize"], 44)
        self.assertGreater(result["fullHeight"], result["quoteHeight"])
        self.assertGreater(int(result["lines"]), 0)
        self.assertEqual(result["overflow"], "hidden")

    def test_text_fitting_respects_template_font_sizes(self):
        html = """<style>.body { height: 500px; } h1 { font-size: 24px; }
                  .quote { font-size: 18px; }</style>
                  <section class="body"><h1>Title</h1><p class="quote">Review</p></section>"""
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch(headless=True)
            try:
                page = browser.new_page()
                page.set_content(html)
                page.evaluate(review_card_renderer.FIT_QUOTE_SCRIPT)
                title_size = page.locator("h1").evaluate("element => parseFloat(getComputedStyle(element).fontSize)")
                quote_size = page.locator(".quote").evaluate("element => parseFloat(getComputedStyle(element).fontSize)")
                clamp = page.locator(".quote").evaluate("element => getComputedStyle(element).webkitLineClamp")
            finally:
                browser.close()
        self.assertAlmostEqual(title_size, 24, places=1)
        self.assertAlmostEqual(quote_size, 18, places=1)
        self.assertEqual(clamp, "none")

    def test_quote_truncates_without_title_and_hides_when_no_line_fits(self):
        html = """<style>.body { height: 110px; width: 200px; }
                  .quote { margin: 0; font-size: 40px !important; line-height: normal;
                           overflow-wrap: anywhere; }</style>
                  <section class="body"><p class="quote">""" + ("longword" * 100) + "</p></section>"
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch(headless=True)
            try:
                page = browser.new_page()
                page.set_content(html)
                page.evaluate(review_card_renderer.FIT_QUOTE_SCRIPT)
                result = page.locator(".quote").evaluate("""element => ({
                    size: parseFloat(getComputedStyle(element).fontSize),
                    lines: getComputedStyle(element).webkitLineClamp,
                    height: element.clientHeight, fullHeight: element.scrollHeight
                })""")
                self.assertEqual(result["size"], 40)
                self.assertGreater(int(result["lines"]), 0)
                self.assertGreater(result["fullHeight"], result["height"])
                self.assertLessEqual(result["height"], 110)
                page.set_content(html.replace("height: 110px", "height: 10px"))
                page.evaluate(review_card_renderer.FIT_QUOTE_SCRIPT)
                self.assertEqual(page.locator(".quote").evaluate(
                    "element => getComputedStyle(element).display"), "none")
            finally:
                browser.close()

    def test_long_quote_font_edits_change_rendered_card(self):
        settings = review_card_renderer.load_card_settings()
        review = {**REVIEW, "review_text": "A detailed review with plenty to say. " * 50}
        settings["template"] = settings["template"].replace("font-size: 29px", "font-size: 40px")
        smaller = Image.open(io.BytesIO(review_card_renderer.render_review_card(review, settings=settings))).convert("RGB")
        settings["template"] = settings["template"].replace("font-size: 40px", "font-size: 56px")
        larger = Image.open(io.BytesIO(review_card_renderer.render_review_card(review, settings=settings))).convert("RGB")
        difference = ImageChops.difference(smaller, larger).convert("L")
        self.assertGreater(sum(difference.histogram()[1:]), 1000)

    def test_text_fallback_includes_link_without_embed(self):
        client = BlueSky.__new__(BlueSky)
        client.client = Mock()
        original = client_utils.TextBuilder().text("Review\n").tag("#Film", "Film")
        client.post_review_text(original, REVIEW["url"])
        sent = client.client.send_post.call_args.kwargs
        self.assertEqual(sent["text"].build_text(), f'Review\nFull Review: {REVIEW["url"]}\n#Film')
        self.assertNotIn("embed", sent)
        self.assertEqual(original.build_text(), "Review\n#Film")

    def test_long_post_keeps_link_and_complete_hashtag_facets(self):
        url = REVIEW["url"]
        builder = build_post("A very long title " * 40, ["Film", "Movie"], url)
        text = builder.build_text()
        self.assertLessEqual(len(text), 300)
        self.assertIn(f"\nFull Review: {url}\n#Film #Movie", text)
        self.assertEqual([feature.tag for facet in builder.build_facets() for feature in facet.features
                          if isinstance(feature, models.AppBskyRichtextFacet.Tag)], ["Film", "Movie"])
        self.assertEqual([feature.uri for facet in builder.build_facets() for feature in facet.features
                          if isinstance(feature, models.AppBskyRichtextFacet.Link)], [url])

    def test_preview_displays_profile_text_then_card_and_preserves_footer(self):
        url = "https://letterboxd.com/stephenrberg/film/thor-the-dark-world/"
        review = {**REVIEW, "url": url, "formatted_post": f"Review\nFull Review: {url}\n#Film",
                  "char_count": 1, "card_url": "/card.png"}
        html = Path("rss_preview.html").read_text(encoding="utf-8")
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch(headless=True)
            try:
                page = browser.new_page()
                def respond(route):
                    if "/api/rss-preview?" in route.request.url:
                        route.fulfill(json={"reviews": [review], "errors": {}})
                    elif "/api/bluesky-profile" in route.request.url:
                        route.fulfill(json={"handle": "example.bsky.social", "display_name": "Example", "avatar": None})
                    elif route.request.url.endswith("/card.png"):
                        image = io.BytesIO()
                        Image.new("RGB", (16, 9)).save(image, format="PNG")
                        route.fulfill(body=image.getvalue(), content_type="image/png")
                    else:
                        route.fulfill(body=html, content_type="text/html")
                page.route("**/*", respond)
                page.goto("http://preview.test/rss-preview")
                page.locator(".post a").wait_for()
                page.get_by_text("Example", exact=True).wait_for()
                self.assertEqual(page.locator(".author-handle").inner_text(), "@example.bsky.social")
                self.assertLess(page.locator(".post").bounding_box()["y"],
                                page.locator(".review-image").bounding_box()["y"])
                self.assertEqual(page.locator(".post a").get_attribute("href"), url)
                self.assertIn("Full Review: letterboxd.com/stephenrberg...\n#Film", page.locator(".post").inner_text())
                self.assertEqual(page.locator(".destination a").get_attribute("href"), url)
                self.assertEqual(page.locator("details summary").inner_text(), "Raw Parsed Data")
                examples = page.evaluate("""() => {
                    const post = document.createElement('p');
                    renderPost(post, [
                        'https://example.com/',
                        'https://example.com/12345678901234',
                        'https://example.com/123456789012345',
                        'https://example.com/short?longquery=123'
                    ].join(' '));
                    return [...post.querySelectorAll('a')].map(a => [a.textContent, a.href]);
                }""")
                self.assertEqual(examples, [
                    ["example.com", "https://example.com/"],
                    ["example.com/12345678901234", "https://example.com/12345678901234"],
                    ["example.com/123456789012...", "https://example.com/123456789012345"],
                    ["example.com/short?longqu...", "https://example.com/short?longquery=123"],
                ])
                page.set_viewport_size({"width": 360, "height": 800})
                self.assertTrue(page.evaluate("document.documentElement.scrollWidth <= window.innerWidth"))
            finally:
                browser.close()

    def test_public_image_validation(self):
        self.assertFalse(review_card_renderer._public_image_url("http://127.0.0.1/image"))
        self.assertFalse(review_card_renderer._public_image_url("file:///etc/passwd"))
        self.assertFalse(review_card_renderer._public_image_url("https://user@example.com/image"))

    def test_template_and_color_changes_invalidate_cache(self):
        with tempfile.TemporaryDirectory() as directory:
            template = Path(directory) / "card.html"
            template.write_text("first", encoding="utf-8")
            with patch.object(review_card_renderer, "TEMPLATE", template):
                first = review_card_renderer.card_cache_key(REVIEW)
                with patch.object(review_card_renderer, "DEVICE_SCALE_FACTOR", 1):
                    self.assertNotEqual(first, review_card_renderer.card_cache_key(REVIEW))
                template.write_text("second", encoding="utf-8")
                self.assertNotEqual(first, review_card_renderer.card_cache_key(REVIEW))
                settings = review_card_renderer.load_card_settings()
                before_color = review_card_renderer.card_cache_key(REVIEW, settings)
                settings["colors"]["letterboxd"] = "#123456"
                self.assertNotEqual(before_color, review_card_renderer.card_cache_key(REVIEW, settings))
                before_star_color = review_card_renderer.card_cache_key(REVIEW, settings)
                settings["star_colors"]["letterboxd"] = "#fedcba"
                self.assertNotEqual(before_star_color, review_card_renderer.card_cache_key(REVIEW, settings))
                before_limit = review_card_renderer.card_cache_key(REVIEW, settings)
                settings["quote_character_limit"] = 50
                self.assertNotEqual(before_limit, review_card_renderer.card_cache_key(REVIEW, settings))
                before_size = review_card_renderer.card_cache_key(REVIEW, settings)
                settings["card_height"] = 1200
                self.assertNotEqual(before_size, review_card_renderer.card_cache_key(REVIEW, settings))

    def test_source_ratings_are_normalized(self):
        template = review_card_renderer.environment.from_string(review_card_renderer.load_card_settings()["template"])
        wrapped = Mock(wraps=template)
        with patch.object(review_card_renderer.environment, "from_string", return_value=wrapped):
            for source, rating in (("letterboxd", 3.5), ("serializd", 7), ("backloggd", 7)):
                with self.subTest(source=source):
                    review_card_renderer.render_review_card({**REVIEW, "source": source, "rating": rating})
                    self.assertEqual(wrapped.render.call_args.kwargs["rating_text"], "★★★½")

    def test_settings_persist_validate_and_apply_to_card_snapshots(self):
        with patch.dict(os.environ, {"ENABLE_PREVIEW_UI": "true"}), \
             patch.object(preview_ui, "reviews_for_source", return_value=[REVIEW.copy()]), \
             patch.object(preview_ui, "render_review_card", return_value=b"png") as render, \
             tempfile.TemporaryDirectory() as directory, \
             patch.object(preview_ui, "CARD_CACHE_DIR", Path(directory)), \
             TestClient(preview_ui.app) as client:
            settings = client.get("/api/review-card-settings").json()
            self.assertEqual(settings["colors"]["letterboxd"], "#00e054")
            self.assertEqual(settings["quote_character_limit"], 200)
            old_url = client.get("/api/rss-preview?source=letterboxd").json()["reviews"][0]["card_url"]
            settings["template"] += "\n<!-- edited -->"
            settings["colors"]["letterboxd"] = "#123456"
            settings["star_colors"]["letterboxd"] = "#fedcba"
            settings["quote_character_limit"] = 80
            settings["card_width"] = settings["card_height"] = 900
            self.assertEqual(client.put("/api/review-card-settings", json=settings).status_code, 200)
            self.assertEqual(client.get("/api/review-card-settings").json(), settings)
            new_url = client.get("/api/rss-preview?source=letterboxd").json()["reviews"][0]["card_url"]
            self.assertNotEqual(old_url, new_url)
            self.assertEqual(client.get(old_url).status_code, 200)
            self.assertNotEqual(render.call_args.kwargs["settings"], settings)
            self.assertEqual(client.get(new_url).status_code, 200)
            self.assertEqual(render.call_args.kwargs["settings"], settings)
            for invalid in ({**settings, "template": "{% if %}"},
                            {**settings, "colors": {**settings["colors"], "letterboxd": "red"}},
                            {**settings, "star_colors": {**settings["star_colors"], "letterboxd": "red"}},
                            {**settings, "star_colors": {}},
                            *({**settings, dimension: size}
                              for dimension in ("card_width", "card_height")
                              for size in (319, 2001, 3.5, True, None, "900")),
                            *({**settings, "quote_character_limit": limit}
                              for limit in (0, -1, 200001, 3.5, True, None, "200"))):
                self.assertEqual(client.put("/api/review-card-settings", json=invalid).status_code, 400)
                self.assertEqual(client.get("/api/review-card-settings").json(), settings)
            self.assertEqual(client.put("/api/review-card-settings", json=settings,
                                        headers={"origin": "http://evil.test"}).status_code, 403)
            self.assertEqual(client.put("/api/review-card-settings", content="{}").status_code, 415)

    def test_custom_template_and_tint_render_in_png(self):
        settings = review_card_renderer.load_card_settings()
        settings["template"] = """<html><body style="margin:0;background:{{ accent_color }}">
          <div class="body"><h1>{{ title }}</h1></div>
          <script>document.body.style.background = '#ff0000';</script></body></html>"""
        settings["colors"]["letterboxd"] = "#123456"
        review_card_renderer.save_card_settings(settings)
        image = Image.open(io.BytesIO(review_card_renderer.render_review_card(REVIEW))).convert("RGB")
        self.assertEqual(image.getpixel((2000, 1000)), (18, 52, 86))

    def test_editor_saves_and_refreshes_cards_without_replacing_them(self):
        settings = review_card_renderer.load_card_settings()
        html = Path("rss_preview.html").read_text(encoding="utf-8")
        review = {**REVIEW, "formatted_post": "Review", "char_count": 6}
        saved = []
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch(headless=True)
            try:
                page = browser.new_page()
                def respond(route):
                    request = route.request
                    if request.url.endswith("/api/review-card-settings"):
                        if request.method == "PUT":
                            saved.append(request.post_data_json)
                            route.fulfill(json={"saved": True})
                        else:
                            route.fulfill(json=settings)
                    elif "/api/rss-preview?" in request.url:
                        route.fulfill(json={"reviews": [{**review, "card_url": f"/card-{len(saved)}.png"}],
                                            "errors": {"serializd": "Unavailable"}})
                    elif "/api/bluesky-profile" in request.url:
                        route.fulfill(json={"handle": "example.bsky.social", "display_name": "Example", "avatar": None})
                    elif "/card-" in request.url:
                        image = io.BytesIO()
                        Image.new("RGB", (16, 16)).save(image, format="PNG")
                        route.fulfill(body=image.getvalue(), content_type="image/png")
                    else:
                        route.fulfill(body=html, content_type="text/html")
                page.route("**/*", respond)
                page.goto("http://preview.test/rss-preview")
                page.locator(".review-image").wait_for()
                editor = page.locator("#card-template")
                editor.fill(settings["template"] + "\n<!-- changed -->")
                self.assertEqual(page.get_by_label("Quote character limit").input_value(), "200")
                self.assertEqual(page.get_by_label("Card width (layout pixels)").input_value(), "1200")
                self.assertEqual(page.get_by_label("Card height (layout pixels)").input_value(), "675")
                image_box = page.locator(".review-image").bounding_box()
                self.assertAlmostEqual(image_box["width"], image_box["height"], places=1)
                page.get_by_label("Card height (layout pixels)").fill("1200")
                page.get_by_label("Quote character limit").fill("75")
                page.get_by_label("Letterboxd background tint").fill("#123456")
                page.get_by_label("Letterboxd star color").fill("#abcdef")
                page.get_by_text("Saved. Future posts will use these settings.").wait_for()
                self.assertEqual(len(saved), 1)
                self.assertEqual(saved[0]["colors"]["letterboxd"], "#123456")
                self.assertEqual(saved[0]["star_colors"]["letterboxd"], "#abcdef")
                self.assertEqual(saved[0]["quote_character_limit"], 75)
                self.assertEqual((saved[0]["card_width"], saved[0]["card_height"]), (1200, 1200))
                self.assertTrue(saved[0]["template"].endswith("<!-- changed -->"))
                self.assertIn("/card-0.png?latest=true", page.locator(".review-image").get_attribute("src"))
                self.assertEqual(page.locator(".error").count(), 1)
                page.get_by_label("Card height (layout pixels)").fill("319")
                page.get_by_text("Unable to save or update cards: Card dimensions must be integers from 320 to 2000").wait_for()
                self.assertEqual(len(saved), 1)
            finally:
                browser.close()

    def test_refresh_cards_saves_pending_edits_and_bypasses_cache(self):
        settings = review_card_renderer.load_card_settings()
        html = Path("rss_preview.html").read_text(encoding="utf-8")
        review = {**REVIEW, "formatted_post": "Review", "char_count": 6,
                  "card_url": "/api/rss-preview/card?key=first"}
        saved, card_requests = [], []
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch(headless=True)
            try:
                page = browser.new_page()
                def respond(route):
                    request = route.request
                    if request.url.endswith("/api/review-card-settings"):
                        if request.method == "PUT":
                            saved.append(request.post_data_json)
                            route.fulfill(json={"saved": True})
                        else:
                            route.fulfill(json=settings)
                    elif "/api/rss-preview?" in request.url:
                        route.fulfill(json={"reviews": [review], "errors": {}})
                    elif "/api/bluesky-profile" in request.url:
                        route.fulfill(json={"handle": "example.bsky.social", "display_name": "Example", "avatar": None})
                    elif "/api/rss-preview/card?" in request.url:
                        card_requests.append(request.url)
                        image = io.BytesIO()
                        Image.new("RGB", (16, 9)).save(image, format="PNG")
                        route.fulfill(body=image.getvalue(), content_type="image/png")
                    else:
                        route.fulfill(body=html, content_type="text/html")
                page.route("**/*", respond)
                page.goto("http://preview.test/rss-preview")
                page.locator(".review-image").wait_for()
                page.locator("#card-template").fill(settings["template"] + "\n<!-- pending -->")
                page.locator("#source").select_option("serializd")
                page.get_by_role("button", name="Refresh cards").click()
                page.get_by_text("Cards refreshed.").wait_for()
                self.assertEqual(len(saved), 1)
                self.assertTrue(saved[0]["template"].endswith("<!-- pending -->"))
                self.assertIn("latest=true", card_requests[-1])
                self.assertIn("refresh=true", card_requests[-1])
            finally:
                browser.close()

    def test_refresh_cards_renders_saved_color_and_reports_invalid_template(self):
        settings = review_card_renderer.load_card_settings()
        settings["template"] = '<html><body style="margin:0;background:{{ accent_color }}"></body></html>'
        review_card_renderer.save_card_settings(settings)
        html = Path("rss_preview.html").read_text(encoding="utf-8")
        review = {**REVIEW, "formatted_post": "Review", "char_count": 6}
        card_requests = []
        with tempfile.TemporaryDirectory() as directory, \
             patch.dict(os.environ, {"ENABLE_PREVIEW_UI": "true"}), \
             patch.object(preview_ui, "CARD_CACHE_DIR", Path(directory)), \
             patch.object(preview_ui, "reviews_for_source",
                          side_effect=lambda source, limit: [review.copy()] if source == "letterboxd" else []), \
             TestClient(preview_ui.app, base_url="http://preview.test") as client, \
             sync_playwright() as playwright:
            browser = playwright.chromium.launch(headless=True)
            try:
                page = browser.new_page()
                def respond(route):
                    request = route.request
                    parsed = urlsplit(request.url)
                    if parsed.path == "/api/bluesky-profile":
                        route.fulfill(json={"handle": "example.bsky.social", "display_name": "Example", "avatar": None})
                        return
                    if not parsed.path.startswith("/api/"):
                        route.fulfill(body=html, content_type="text/html")
                        return
                    path = parsed.path + (f"?{parsed.query}" if parsed.query else "")
                    if parsed.path.endswith("/card"):
                        card_requests.append(path)
                    response = client.request(request.method, path, content=request.post_data,
                                              headers={"content-type": request.headers.get("content-type", "")})
                    route.fulfill(status=response.status_code, body=response.content,
                                  headers={"content-type": response.headers["content-type"]})
                page.route("**/*", respond)
                page.goto("http://preview.test/rss-preview")
                page.locator(".review-image").wait_for()
                page.get_by_label("Letterboxd background tint").fill("#123456")
                page.get_by_role("button", name="Refresh cards").click()
                page.get_by_text("Cards refreshed.").wait_for(timeout=30000)
                color = page.locator(".review-image").evaluate("""image => {
                    const canvas = document.createElement('canvas');
                    canvas.width = canvas.height = 1;
                    const context = canvas.getContext('2d');
                    context.drawImage(image, 0, 0, 1, 1);
                    return Array.from(context.getImageData(0, 0, 1, 1).data).slice(0, 3);
                }""")
                self.assertEqual(color, [18, 52, 86])
                self.assertIn("refresh=true", card_requests[-1])
                request_count = len(card_requests)
                page.locator("#card-template").fill("{% if %}")
                page.get_by_role("button", name="Refresh cards").click()
                page.get_by_text("Unable to refresh cards:", exact=False).wait_for()
                self.assertEqual(len(card_requests), request_count)
                self.assertEqual(client.get("/api/review-card-settings").json()["colors"]["letterboxd"], "#123456")
            finally:
                browser.close()

    def test_rendered_png_dimensions(self):
        try:
            png = review_card_renderer.render_review_card(REVIEW)
        except Exception as exc:
            if "Executable doesn't exist" in str(exc):
                self.skipTest("Playwright Chromium is not installed")
            raise
        self.assertEqual(Image.open(io.BytesIO(png)).size, (2400, 1350))
        self.assertLessEqual(len(png), 1_950_000)

    def test_png_size_cap_preserves_images_under_limit_and_compresses_larger_ones(self):
        random_bytes = random.Random(42).randbytes(2400 * 1350)
        image = Image.frombytes("L", (2400, 1350), random_bytes)
        output = io.BytesIO()
        image.save(output, format="PNG")
        large_png = output.getvalue()
        self.assertGreater(len(large_png), 1_950_000)
        result = review_card_renderer._limit_png_size(large_png)
        self.assertGreater(len(result), 1_000_000)
        self.assertLessEqual(len(result), 1_950_000)
        self.assertEqual(Image.open(io.BytesIO(result)).size, (2400, 1350))
        self.assertIs(review_card_renderer._limit_png_size(result), result)

    def test_broken_backdrop_falls_back_to_poster(self):
        image_bytes = io.BytesIO()
        Image.new("RGB", (40, 60), (220, 30, 30)).save(image_bytes, format="PNG")

        class Images(BaseHTTPRequestHandler):
            def do_GET(self):
                if self.path == "/missing":
                    self.send_response(404)
                    self.end_headers()
                else:
                    self.send_response(200)
                    self.send_header("Content-Type", "image/png")
                    self.end_headers()
                    self.wfile.write(image_bytes.getvalue())

            def log_message(self, format, *args):
                pass

        server = ThreadingHTTPServer(("127.0.0.1", 0), Images)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            base = f"http://127.0.0.1:{server.server_port}"
            with patch.object(review_card_renderer, "_public_image_url", return_value=True), \
                 self.assertLogs("review_card_renderer", level="WARNING"):
                png = review_card_renderer.render_review_card({
                    **REVIEW, "poster_url": base + "/poster", "backdrop_url": base + "/missing",
                    "accent_color": "#000000",
                })
            image = Image.open(io.BytesIO(png)).convert("RGB")
            red, green, blue = image.getpixel((400, 600))
            self.assertGreater(red, green * 2)
            self.assertGreater(red, blue * 2)
            red, green, blue = image.getpixel((2300, 200))
            self.assertGreater(red, green)
            with patch.object(review_card_renderer, "_public_image_url", return_value=True), \
                 self.assertLogs("review_card_renderer", level="WARNING"), \
                 self.assertRaisesRegex(ValueError, "poster failed to load"):
                review_card_renderer.render_review_card({**REVIEW, "poster_url": base + "/missing"})
        finally:
            server.shutdown()
            thread.join()
            server.server_close()


if __name__ == "__main__":
    unittest.main()
