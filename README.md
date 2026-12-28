# Updated to support Serializd, Backloggd and Goodreads!
I hacked on the original letterboxd poster and added backloggd, goodreads and serializd to it. use the branch add-serializd+backloggd
Now you can review pretty much all media and post your reviews to your followers on Bluesky.
Use [The modiified branch of the Bluesky crossposter](https://github.com/stephenrberg/bluesky-crossposter) and it sends those posts to twitter, instagram, threads and mastodon! use the branch stephenrberg-features
this branch also cuts out bluesky exclusive hashtags and will use your first hashtag as the topic on threads. It also resizes images right for instagram

# Letterboxd-BlueSky-Poster
[![Docker Hub](https://img.shields.io/static/v1.svg?color=086dd7&labelColor=555555&logoColor=ffffff&label=&message=docker%20hub&logo=Docker)](https://hub.docker.com/r/finiteui/letterboxd-bluesky-poster)

This is a simple self hosted project to tweet out your Letterboxd diary entries.

The project reads Letterboxd's RSS feed using [feedparser](https://github.com/kurtmckee/feedparser) to find new diary entries for a givern user, and posts them to Twitter using the [official atproto python package](https://github.com/MarshalX/atproto).

## Example
![image](https://github.com/user-attachments/assets/2e6b5f61-a024-4262-b3df-a32fed99a972)

## Deployment
The project can be run locally, but was designed to be run on Docker.

The image is hosted on [Docker Hub](https://hub.docker.com/r/finiteui/letterboxd-bluesky-poster) and can be deployed from there.
To deploy the project on docker:
- Create a new directory and download the included [docker-compose](docker-compose.yml) file into it.
- In the directory, create a file named .env with the contents defined below.
- In the terminal, navigate to this directory, and run ```docker compose up -d```

If the Letterboxd-Tweeter.env file variables are correct, you should be up and running.
![image](https://github.com/user-attachments/assets/a207a86b-bfef-43be-9709-217fd3a1c726)

### Rebuild from local source (Windows)

Run `.\REBUILD.ps1` from this repository. It builds using `source-compose.yml`,
stops the current container, backs up `/app/Data` and any pending queue and
alert cooldown files under `backups`, then restores them into a stopped
replacement before starting it. The first run migrates the standalone
`bluesky-review-poster` container; the original is left stopped. Later runs use
the Compose container. Keep the backup private and retain it until you have
verified the replacement.

The script requires Docker Compose 2.24 or newer and a local `Auth.py`. That
file is mounted read-only rather than included in the image. An `.env` file
is used if present. The local Python source replaces the old container's code;
only runtime data is restored. If a step fails after stopping the container,
inspect the backup and container state before manually restarting anything.
An unfinished rebuild leaves `backups\.rebuild-in-progress` in place to block
another attempt; after recovering the correct state, remove that marker to
retry. Do not run both containers at once, as they could post duplicates.

## ENV File
This project relies on an env file named .env with configuration variables to run. An example can be found [here](.env.example).
The file needs the following:
```
LETTERBOXD_ACCOUNT = Your Letterboxd account name
BLUESKY_USERNAME = Your full BlueSky user name (no @)
BLUESKY_APP_PASSWORD = A valid BlueSky app password
ENABLE_REVIEW_CARD_IMAGES = false
```

Set `ENABLE_REVIEW_CARD_IMAGES=true` to attach generated review cards as native
Bluesky images. Each post includes the canonical review URL before its hashtags,
without a link embed; long post text or hashtags may be shortened to make room.
The default is `false`, producing text-only posts. Older queued posts without
review data and posts whose card cannot be rendered are also text-only.
The separate Bluesky crossposter is responsible for
forwarding images to other platforms; this repository does not post to them directly.
Cards are rendered at 2400×1350 pixels as PNGs, with a 1.95 MB size cap for Bluesky.
For local use, install the Python requirements and run `playwright install chromium`;
on Linux, also run `playwright install-deps chromium`.

Hardcover uses a personal API token from https://hardcover.app/account/api, supplied
through `HARDCOVER_APP_KEY` in `Auth.py`. Grant access to your
profile, library and catalog. It posts read-status books updated since the last
poll (or within the last day on first run); edits to a read entry may post again.
Goodreads remains available independently: disable its `GOODREADS_ID` in `Auth.py`
when switching sources to avoid posting the same book twice.

## Preview UI

The local source Docker container automatically runs the preview alongside the poster.
After rebuilding with `.\REBUILD.ps1`, visit `http://127.0.0.1:1098/`.
The preview is read-only and does not trigger the posting loop. The API uses the configured source
accounts from environment variables or `Auth.py`. It shows current post text exactly,
including the review URL. Review cards load asynchronously and are cached
under the system temporary directory in `preview_media/cards`; a template or review
change or render-size change invalidates the cached image. Card rendering does not upload or post anything.
Serializd uses
its existing diary API rather than RSS. Hardcover uses its GraphQL API and sorts by
finish date, then update date; books without a finish date follow dated books.
Backloggd's existing registry is read (never
written) to reflect rating-change wording.

Preview feed responses are cached in memory for five minutes per source, including
when Refresh is clicked. A 403 or 429 pauses preview requests to that source for at
least 30 minutes and honors longer `Retry-After` values. Other feed failures retry
after five minutes. These limits apply only to the preview, not the poster.

The Docker port is bound to localhost. Do not expose it publicly: the preview has no
authentication. Set `ENABLE_PREVIEW_UI=false` in `.env` to disable it. Outside Docker,
set `ENABLE_PREVIEW_UI=true` and run `uvicorn preview_ui:app --host 127.0.0.1 --port 8000`;
otherwise its routes return 404.

## BlueSky App Passwords
A BlueSky app password is used to access the BlueSky API. These can be generated here: https://bsky.app/settings/app-passwords
