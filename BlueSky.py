from atproto import Client, Session, SessionEvent, models
from atproto.exceptions import BadRequestError, UnauthorizedError
from bs4 import BeautifulSoup
import os
from pathlib import Path
import requests
import tempfile
import time
from requests.exceptions import HTTPError
from PIL import Image, ImageFilter, ImageEnhance
import io
from review_formatting import add_review_link

SESSION_FILE = Path("Data") / "session.cache"


def save_bluesky_session(session):
    SESSION_FILE.parent.mkdir(parents=True, exist_ok=True)
    fd, temporary_path = tempfile.mkstemp(prefix=".bluesky-session-", dir=SESSION_FILE.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as file:
            file.write(session.export())
        os.replace(temporary_path, SESSION_FILE)
    finally:
        if os.path.exists(temporary_path):
            os.unlink(temporary_path)


def create_bluesky_client():
    client = Client()

    def on_session_change(event, session):
        if event in (SessionEvent.CREATE, SessionEvent.REFRESH):
            save_bluesky_session(session)

    client.on_session_change(on_session_change)
    return client


class BlueSky:
    def __init__(self, username, password):
        try:
            session_string = SESSION_FILE.read_text(encoding="utf-8").strip()
        except FileNotFoundError:
            session_string = None

        if session_string is not None:
            try:
                saved_session = Session.decode(session_string)
            except ValueError:
                raise ValueError(f"Invalid Bluesky session in {SESSION_FILE}; replace or remove it.") from None
            if not all((saved_session.handle, saved_session.did, saved_session.access_jwt, saved_session.refresh_jwt)):
                raise ValueError(f"Invalid Bluesky session in {SESSION_FILE}; replace or remove it.")
            if username.casefold() not in (saved_session.handle.casefold(), saved_session.did.casefold()):
                raise ValueError(f"Bluesky session in {SESSION_FILE} does not match the configured account.")

        self.client = create_bluesky_client()
        if session_string is None:
            self.client.login(username, password)
        else:
            try:
                self.client.login(session_string=session_string)
            except (BadRequestError, UnauthorizedError) as error:
                response = error.response
                code = getattr(response.content, "error", None) if response else None
                # Bluesky reports rejected tokens as 400 as well as 401.
                if not response or response.status_code not in (400, 401) or code not in ("ExpiredToken", "InvalidToken"):
                    raise
                self.client.request.close()
                self.client = create_bluesky_client()
                self.client.login(username, password)
        # Initialize the session once to reuse connections
        self.session = requests.Session()
        self.session.headers.update({
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36",
            "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,image/avif,image/webp,image/apng,*/*;q=0.8",
            "Accept-Language": "en-US,en;q=0.9",
            "Sec-Ch-Ua": '"Chromium";v="124", "Google Chrome";v="124", "Not-A.Brand";v="99"',
            "Sec-Ch-Ua-Mobile": "?0",
            "Sec-Ch-Ua-Platform": '"Windows"',
            "Sec-Fetch-Dest": "document",
            "Sec-Fetch-Mode": "navigate",
            "Sec-Fetch-Site": "none",
            "Sec-Fetch-User": "?1",
            "Upgrade-Insecure-Requests": "1"
        })

    def __enter__(self):
        return self
    
    def __exit__(self, exc_type, exc_val, exc_tb):
        self.session.close()
        self.session = None
        self.client = None

    def post_with_review_card(self, contents, link, png, alt):
        builder = add_review_link(contents, link)
        with Image.open(io.BytesIO(png)) as image:
            width, height = image.size
        blob = self.client.upload_blob(png).blob
        embed = models.AppBskyEmbedImages.Main(images=[
            models.AppBskyEmbedImages.Image(
                image=blob, alt=alt,
                aspect_ratio=models.AppBskyEmbedDefs.AspectRatio(width=width, height=height),
            )
        ])
        self.client.send_post(text=builder, embed=embed)

    def post_review_text(self, contents, link):
        self.client.send_post(text=add_review_link(contents, link))
        
    def post_with_link_embed(self, contents, link, image_url=None, padding=False, title="", description=""):
        thumbnail = None

        # Always scrape details first
        scraped_title, scraped_description, embedded_thumbnail = self.get_embed_details(link)
        if(scraped_title != ''):
            title = scraped_title
        if(scraped_description != ''):
            description = scraped_description

        if embedded_thumbnail:
            thumbnail = embedded_thumbnail  # Use scraped thumbnail if it exists
        elif image_url:
            try:
                img_response = requests.get(image_url, timeout=10)
                img_response.raise_for_status()
                
                if padding:
                    try: 
                        # --- PILLOW PADDING LOGIC (BLURRED BACKGROUND) ---
                        img = Image.open(io.BytesIO(img_response.content))
                        img = img.convert("RGB") 
                        w, h = img.size
                        
                        target_width = int(h * 1.91) # Keep standard widescreen ratio aspect
                        
                        background = img.resize((target_width, int(target_width / w * h)), Image.Resampling.LANCZOS)
                        background = background.filter(ImageFilter.GaussianBlur(radius=40))

                        enhancer = ImageEnhance.Color(background)
                        background = enhancer.enhance(0.4) # Saturation to 40%
                        
                        bg_w, bg_h = background.size
                        top = (bg_h - h) // 2
                        background = background.crop((0, top, target_width, top + h))
                        
                        paste_x = (target_width - w) // 2
                        background.paste(img, (paste_x, 0))
                        
                        img_byte_arr = io.BytesIO()
                        background.save(img_byte_arr, format='JPEG', quality=85)
                        thumbnail = self.client.upload_blob(img_byte_arr.getvalue()).blob
                        
                    except Exception as e:
                        print(f"Force image/padding failed: {e}")
                else:
                    img_byte_arr = io.BytesIO(img_response.content)
                    thumbnail = self.client.upload_blob(img_byte_arr.getvalue()).blob
            except Exception as e:
                print(f"Failed pulling backup image URL: {e}")

        embed = models.AppBskyEmbedExternal.Main(
            external=models.AppBskyEmbedExternal.External(
                title=title,
                description=description,
                uri=link,
                thumb=thumbnail,
            )
        )

        self.client.send_post(text=contents, embed=embed)
        # print(f"Sent post {title} with link embed: {link} and contents: {contents.build_text()}")

    def get_embed_details(self, link):
        title = ''
        description = ''
        thumbnail = None

        try:
            link = link.strip().replace('\u200b', '').replace('\u2060', '')
            response = self.session.get(link, timeout=10)
            
            if response.status_code == 429:
                print("Rate limited on page fetch. Sleeping 10s...")
                time.sleep(10)
                response = self.session.get(link, timeout=10)
                
            response.raise_for_status()
            data = BeautifulSoup(response.text, "html.parser")

            title_tag = data.find("meta", property="og:title")
            if title_tag:
                title = title_tag['content']

            description_tag = data.find("meta", property="og:description")
            if description_tag:
                description = description_tag["content"]
            
            image_tag = data.find("meta", property="og:image")
            if image_tag:
                img_url = image_tag["content"]
                img_headers = {"Referer": link}
                img_response = self.session.get(img_url, headers=img_headers, timeout=10)
                
                if img_response.status_code == 200:
                    thumbnail = self.client.upload_blob(img_response.content).blob

        except HTTPError as e:
            print(f"HTTP Error: {e}")
            return title, description, None
        except Exception as e:
            print(f"Unexpected scraping error: {e}")
            return title, description, None
            
        return title, description, thumbnail