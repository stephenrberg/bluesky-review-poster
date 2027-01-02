"""Fetch Hardcover library entries and queue recently updated reads."""

from datetime import datetime, timedelta, timezone

import requests

from ConfigurationFile import ConfigurationFile
from review_formatting import format_hardcover_entry


API_URL = "https://api.hardcover.app/v1/graphql"
FIELDS = """
    id rating review last_read_date updated_at
    book { id title release_year image { url } }
"""
PREVIEW_QUERY = """
query RecentReads($limit: Int!) {
  me {
    user_books(where: {status_id: {_eq: 3}},
               order_by: [{last_read_date: desc_nulls_last}, {updated_at: desc_nulls_last}],
               limit: $limit) {
      %s
    }
  }
}
""" % FIELDS
UPDATES_QUERY = """
query UpdatedReads($since: timestamptz!, $limit: Int!, $offset: Int!) {
  me {
    user_books(where: {status_id: {_eq: 3}, updated_at: {_gt: $since}},
               order_by: [{updated_at: asc}, {id: asc}],
               limit: $limit, offset: $offset) {
      %s
    }
  }
}
""" % FIELDS


def fetch_reads(token, limit, since=None, offset=0):
    variables = {"limit": limit}
    if since is None:
        query = PREVIEW_QUERY
    else:
        query = UPDATES_QUERY
        variables.update({"since": since, "offset": offset})
    response = requests.post(
        API_URL,
        headers={"Authorization": f"Bearer {token}", "User-Agent": "bluesky-review-poster"},
        json={"query": query, "variables": variables},
        timeout=30,
    )
    response.raise_for_status()
    payload = response.json()
    if payload.get("errors"):
        raise ValueError("Hardcover GraphQL error: " + "; ".join(
            error.get("message", "Unknown error") for error in payload["errors"]
        ))
    users = payload["data"]["me"]
    if len(users) != 1:
        raise ValueError("Hardcover did not return an authenticated user")
    return users[0]["user_books"]


def check_hardcover_feed(token):
    registry = ConfigurationFile("hardcover-registry")
    last_post = registry.getValue("last_post", None)
    if last_post is None:
        last_post = (datetime.now(timezone.utc) - timedelta(days=1)).isoformat()

    entries = []
    page_size = 100
    while True:
        page = fetch_reads(token, page_size, since=last_post, offset=len(entries))
        entries.extend(page)
        if len(page) < page_size:
            break

    posts = []
    for item in entries:
        review = format_hardcover_entry(item)
        rating = review["rating"]
        if rating is None or not review["review_text"].strip():
            continue
        rating_text = f" | {rating} stars"
        posts.append({
            "text_builder": review["text_builder"],
            "review_data": {key: value for key, value in review.items() if key != "text_builder"},
            "link": review["url"],
            "image_url": review["poster_url"],
            "padding": True,
            "title": f'{review["title"]}{rating_text}',
            "description": review["review_text"][:150],
        })

    if entries:
        registry.setValue("last_post", entries[-1]["updated_at"])
    elif registry.getValue("last_post", None) is None:
        registry.setValue("last_post", last_post)
    if posts:
        registry.setValue("last_post_contents", posts[-1]["text_builder"].build_text())
        registry.setValue("total_posts", registry.getValue("total_posts", 0) + len(posts))
    registry.setValue("last_process", datetime.now(timezone.utc).isoformat())
    return posts
