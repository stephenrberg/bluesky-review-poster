"""Format review posts without invoking the state-mutating feed handlers."""

import re

from atproto import client_utils, models
from bs4 import BeautifulSoup


SOURCE_TAGS = {
    "letterboxd": ["Letterboxd", "NowWatching", "Film", "FilmSky", "Movie", "MovieSky"],
    "serializd": ["Serializd", "NowWatching", "TV", "TVSky"],
    "goodreads": ["Goodreads", "Comics", "#Comicbooks", "Comicsky"],
    "hardcover": ["Hardcover", "Comics", "ComicBooks"],
    "backloggd": ["Backloggd", "Gaming", "Gamingsky", "VideoGames"],
}


def build_post(intro, tags, url):
    link_line = f"Full Review: {url}"
    if len(link_line) > 300:
        raise ValueError("Review URL is too long to include in a Bluesky post")
    kept_tags = []
    remaining = 300 - len(link_line)
    for tag in tags:
        if len(tag) + 2 > remaining:
            break
        kept_tags.append(tag)
        remaining -= len(tag) + 2
    available = max(0, remaining - 1)
    if len(intro) > available:
        intro = intro[:max(0, available - 1)].rstrip() + ("…" if available else "")
    builder = client_utils.TextBuilder()
    if intro:
        builder.text(f"{intro}\n")
    builder.text("Full Review: ").link(url, url)
    for index, tag in enumerate(kept_tags):
        builder.text("\n" if index == 0 else " ")
        builder.tag(f"#{tag}", tag)
    return builder


def add_review_link(contents, url):
    for facet in contents.build_facets():
        if any(isinstance(feature, models.AppBskyRichtextFacet.Link) and feature.uri == url
               for feature in facet.features):
            return contents
    text = contents.build_text()
    intro, separator, last_line = text.rpartition("\n")
    facets = contents.build_facets()
    tags = [feature.tag for facet in facets for feature in facet.features
            if isinstance(feature, models.AppBskyRichtextFacet.Tag)]
    if separator and last_line == " ".join(f"#{tag}" for tag in tags):
        return build_post(intro, tags, url)

    formatted = build_post(text, [], url).build_text()
    prefix = formatted.rsplit("\nFull Review: ", 1)[0] if "\nFull Review: " in formatted else ""
    truncated = prefix.endswith("…") and prefix != text
    retained = prefix[:-1] if truncated else prefix
    data = retained.encode("utf-8")
    builder = client_utils.TextBuilder()
    offset = 0
    for facet in facets:
        start, end = facet.index.byte_start, facet.index.byte_end
        if end > len(data):
            break
        builder.text(data[offset:start].decode("utf-8"))
        value = data[start:end].decode("utf-8")
        feature = facet.features[0]
        if isinstance(feature, models.AppBskyRichtextFacet.Tag):
            builder.tag(value, feature.tag)
        elif isinstance(feature, models.AppBskyRichtextFacet.Link):
            builder.link(value, feature.uri)
        elif isinstance(feature, models.AppBskyRichtextFacet.Mention):
            builder.mention(value, feature.did)
        else:
            builder.text(value)
        offset = end
    builder.text(data[offset:].decode("utf-8"))
    if truncated:
        builder.text("…")
    if prefix:
        builder.text("\n")
    return builder.text("Full Review: ").link(url, url)


def first_paragraph(text):
    text = text or ""
    soup = BeautifulSoup(text, "html.parser")
    for paragraph in soup.find_all("p"):
        value = paragraph.get_text(" ", strip=True)
        if value:
            return value
    plain = soup.get_text(" ", strip=True) if soup.find() else text.strip()
    return re.split(r"\n\s*\n", plain, maxsplit=1)[0].strip()


def stars(value):
    return "★" * int(value) + ("½" if value % 1 else "")


def result(source, item, title, year, rating, review_text, url, poster_url, intro, tags, card_text=None):
    builder = build_post(intro, tags, url)
    return {
        "source": source,
        "title": title,
        "year": year,
        "rating": rating,
        "review_text": review_text,
        "card_review_text": first_paragraph(review_text if card_text is None else card_text),
        "published_at": item.get("published") or item.get("dateAdded"),
        "updated_at": item.get("updated_at") or item.get("updatedAt") or dict(item).get("updated"),
        "url": url,
        "poster_url": poster_url,
        "backdrop_url": item.get("backdrop_url"),
        "formatted_post": builder.build_text(),
        "hashtags": [f"#{feature.tag}" for facet in builder.build_facets() for feature in facet.features
                     if isinstance(feature, models.AppBskyRichtextFacet.Tag)],
        "char_count": len(builder.build_text()),
        "text_builder": builder,
    }


def format_letterboxd_entry(item):
    title = item.get("letterboxd_filmtitle", item.get("title", "Unknown Title"))
    year = item.get("letterboxd_filmyear")
    raw_rating = item.get("letterboxd_memberrating")
    rating = float(raw_rating) if raw_rating else None
    soup = BeautifulSoup(item.get("description", ""), "html.parser")
    image = soup.find("img")
    poster = image.get("src") if image else None
    review = soup.get_text().strip()
    tags = re.findall(r"#(\w+)", review) + SOURCE_TAGS["letterboxd"]
    verb = "I rewatched" if item.get("letterboxd_rewatch", "No") == "Yes" else "I watched"
    display_title = f"{title} ({year})" if year else title
    rating_text = stars(rating) if rating is not None else "No rating"
    return result("letterboxd", item, title, year, rating, review, item.link, poster,
                  f"{verb} {display_title} and gave it {rating_text}", tags,
                  card_text=item.get("description", ""))


def format_serializd_entry(item):
    title = item.get("showName")
    raw_rating = item.get("rating")
    rating = float(raw_rating) if raw_rating is not None else None
    star_rating = rating / 2 if rating is not None else 0
    raw_season_id = item.get("seasonId")
    season_id = int(raw_season_id) if raw_season_id is not None else None
    season = next((s for s in item.get("showSeasons", []) if s.get("id") == season_id), None)
    display_title = f"{title}"
    if season and season.get("name"):
        display_title += f" - {season['name']}"
    episode = item.get("episodeNumber")
    episode_name = item.get("episodeName")
    if episode and episode_name:
        display_title += f" (Ep {episode}: {episode_name})"
    elif episode:
        display_title += f" (Ep {episode})"
    review = item.get("reviewText") or ""
    defaults = SOURCE_TAGS["serializd"]
    tags = [tag for tag in re.findall(r"#(\w+)", review) if tag not in defaults] + defaults
    verb = "I rewatched" if item.get("isRewatch") == True else "I watched"
    rating_text = stars(star_rating) if star_rating > 0 else "No rating"
    poster_path = (season or {}).get("posterPath") or item.get("showBannerImage")
    poster = f"https://image.tmdb.org/t/p/w780{poster_path}" if poster_path else None
    url = f"https://www.serializd.com/review/{item.get('id')}"
    formatted = result("serializd", item, title, item.get("year"), rating, review, url, poster,
                       f"{verb} {display_title} and gave it {rating_text}", tags)
    formatted["card_title"] = display_title
    backdrop = item.get("backdropPath") or item.get("showBackdropPath")
    if backdrop:
        formatted["backdrop_url"] = (f"https://image.tmdb.org/t/p/w1280{backdrop}"
                                     if backdrop.startswith("/") else backdrop)
    return formatted


def format_goodreads_entry(item):
    title = item.get("title", "Unknown Title")
    raw_rating = item.get("user_rating", "0")
    rating = int(raw_rating) if str(raw_rating).isdigit() else 0
    review = item.get("user_review", "")
    tags = re.findall(r"#(\w+)", review) + SOURCE_TAGS["goodreads"]
    url = item.link.split("?")[0]
    return result("goodreads", item, title, item.get("book_published"), rating, review, url,
                  item.get("book_large_image_url") or item.get("book_image_url"),
                  f"I read '{title}' and gave it  {stars(rating)}", tags)


def format_hardcover_entry(item):
    book = item["book"]
    title = book.get("title") or "Unknown Title"
    rating = float(item["rating"]) if item.get("rating") is not None else None
    review = BeautifulSoup(item.get("review") or "", "html.parser").get_text().strip()
    defaults = SOURCE_TAGS["hardcover"]
    custom_tags = [tag for tag in re.findall(r"#(\w+)", review)
                   if tag.lower() not in {default.lower() for default in defaults}]
    rating_text = stars(rating) if rating is not None else "No rating"
    prefix, suffix = "I read '", f"' and gave it {rating_text}"
    default_text = " ".join(f"#{tag}" for tag in defaults)
    url = f'https://hardcover.app/id/book/{book["id"]}'
    max_intro = 300 - len(f"\nFull Review: {url}\n") - len(default_text)
    title_limit = max_intro - len(prefix) - len(suffix)
    display_title = title if len(title) <= title_limit else title[:title_limit - 1] + "…"
    intro = f"{prefix}{display_title}{suffix}"
    tags = []
    remaining = max_intro - len(intro)
    for tag in custom_tags:
        if len(tag) + 2 > remaining:
            break
        tags.append(tag)
        remaining -= len(tag) + 2
    tags.extend(defaults)
    published = {"published": item.get("last_read_date") or item.get("updated_at"),
                 "updated_at": item.get("updated_at")}
    return result("hardcover", published, title, book.get("release_year"), rating, review, url,
                  (book.get("image") or {}).get("url"), intro, tags, card_text=item.get("review") or "")


def extract_backloggd_status(description):
    desc = description.lower()
    for keywords, status in (
        (("#finished", "#completed"), "completed"),
        (("#abandoned", "#dropped"), "abandoned"),
        (("#played",), "played"),
    ):
        if any(keyword in desc for keyword in keywords):
            return status
    return "reviewed"


def format_backloggd_entry(item, previous_state=None):
    title_string = item.get("title", "Unknown Title")
    title = title_string.rsplit(" - ", 1)[0] if " - " in title_string else title_string
    year_match = re.fullmatch(r"(.+?)\s+\(([0-9]{4})\)\s*", title)
    card_title, year = year_match.groups() if year_match else (title, None)
    review = item.get("description", "")
    status = extract_backloggd_status(review)
    rating = float(item.get("backloggd_user_rating", "0"))
    tags = SOURCE_TAGS["backloggd"].copy()
    status_keywords = {"finished", "completed", "abandoned", "dropped", "played", "reviewed"}
    for tag in re.findall(r"#(\w+)", review):
        if tag.lower() not in status_keywords and tag.lower() not in [t.lower() for t in tags]:
            tags.append(tag)
    verb = "rated it"
    if previous_state:
        old_rating = float(previous_state.get("rating", 0))
        if rating > old_rating:
            verb = "increased my rating to"
        elif rating < old_rating:
            verb = "reduced my rating to"
    image = BeautifulSoup(review, "html.parser").find("img")
    poster = item.get("href") or (image.get("src") if image else None)
    if poster and "igdb.com" in poster:
        poster = poster.replace("t_cover_big", "t_1080p")
    return result("backloggd", item, card_title, year, rating, BeautifulSoup(review, "html.parser").get_text().strip(),
                  item.link, poster, f"I {status} {title} and {verb} {stars(rating / 2)}", tags, card_text=review)
