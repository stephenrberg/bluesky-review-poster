# Updated to support Serializd, Backloggd and Goodreads!
I hacked on the original letterboxd poster and added backloggd, goodreads and serializd to it. use the branch add-serializd+backloggd
Now you can review pretty much all media and it posts to your followers on bluesky with pretty embed links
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
```

## BlueSky App Passwords
A BlueSky app password is used to access the BlueSky API. These can be generated here: https://bsky.app/settings/app-passwords
