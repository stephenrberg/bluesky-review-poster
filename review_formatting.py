"""Format review posts without invoking the state-mutating feed handlers."""

import re

from atproto import client_utils
from bs4 import BeautifulSoup


SOURCE_TAGS = {
    "letterboxd": ["Letterboxd", "NowWatching", "Film", "FilmSky", "Movie", "MovieSky"],
    "serializd": ["Serializd", "NowWatching", "TV", "TVSky"],
    "goodreads": ["Goodreads", "Comics", "#Comicbooks", "Comicsky"],
    "hardcover": ["Hardcover", "Comics", "ComicBooks"],
    "backloggd": ["Backloggd", "Gaming", "Gamingsky", "VideoGames"],
}


def build_post(intro, tags):
    builder = client_utils.TextBuilder()
    builder.text(f"{intro}\n")
    for index, tag in enumerate(tags):
        if index:
            builder.text(" ")
        builder.tag(f"#{tag}", tag)
    return builder


def stars(value):
    return "★" * int(value) + ("½" if value % 1 else "")


def result(source, item, title, year, rating, review_text, url, poster_url, intro, tags):
    builder = build_post(intro, tags)
    return {
        "source": source,
        "title": title,
        "year": year,
        "rating": rating,
        "review_text": review_text,
        "published_at": item.get("published") or item.get("dateAdded"),
        "url": url,
        "poster_url": poster_url,
        "formatted_post": builder.build_text(),
        "hashtags": [f"#{tag}" for tag in tags],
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
                  f"{verb} {display_title} and gave it {rating_text}", tags)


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
    return result("serializd", item, title, item.get("year"), rating, review, url, poster,
                  f"{verb} {display_title} and gave it {rating_text}", tags)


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
    max_intro = 300 - 1 - len(default_text)
    title_limit = max_intro - len(prefix) - len(suffix)
    display_title = title if len(title) <= title_limit else title[:title_limit - 1] + "…"
    intro = f"{prefix}{display_title}{suffix}"
    tags = []
    remaining = 300 - len(intro) - 1 - len(default_text)
    for tag in custom_tags:
        if len(tag) + 2 > remaining:
            break
        tags.append(tag)
        remaining -= len(tag) + 2
    tags.extend(defaults)
    url = f'https://hardcover.app/id/book/{book["id"]}'
    published = {"published": item.get("last_read_date") or item.get("updated_at")}
    return result("hardcover", published, title, book.get("release_year"), rating, review, url,
                  (book.get("image") or {}).get("url"), intro, tags)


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
    return result("backloggd", item, title, None, rating, BeautifulSoup(review, "html.parser").get_text().strip(),
                  item.link, poster, f"I {status} {title} and {verb} {stars(rating / 2)}", tags)
