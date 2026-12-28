import requests
from ConfigurationFile import ConfigurationFile
from datetime import datetime, timezone, timedelta
from time import sleep
from review_formatting import format_serializd_entry

def check_serializd_feed(serializd_account):
    pending_posts = []
    registry = ConfigurationFile('serializd-registry')

    # Essential headers to avoid 403 Forbidden from Serializd
    headers = {
        "X-Requested-With": "serializd_vercel",
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64)"
    }

    diary_url = f'https://serializd.onrender.com/api/user/{serializd_account}/diary'
    
    try:
        response = requests.get(diary_url, headers=headers, timeout=15)
        response.raise_for_status()
        data = response.json()
        reviews = data.get('reviews', [])
    except Exception as e:
        print(f"Error fetching Serializd data: {e}")
        sleep(300)
        return

    # Load last_post as an aware datetime
    last_post_raw = registry.getValue('last_post', None)
    if last_post_raw is None:
        # If fresh start, only look at posts from the last 10 minutes
        last_post = datetime.now(timezone.utc) - timedelta(days=1)
        registry.setValue('last_post', last_post.isoformat())
    else:
        last_post = datetime.fromisoformat(last_post_raw)
    
    posted = False
    # Process the list (Serializd JSON is usually reverse-chronological)
    for item in reviews:
        # Parse 'dateAdded' (e.g., 2026-04-21T14:13:19Z)
        # Python 3.11+ handles the 'Z' suffix natively with fromisoformat
        item_date = datetime.fromisoformat(item['dateAdded'].replace('Z', '+00:00'))

        if item_date > last_post:
            show_name = item.get('showName')
            print(f"New Entry Found: {show_name}")
            posted = True

            review = format_serializd_entry(item)
            
            # 5. Send to BlueSky
            print(f"Sending post: [{review['formatted_post']}] {review['url']} {review['poster_url']}")
            pending_posts.append({
                'text_builder': review['text_builder'],
                'review_data': {key: value for key, value in review.items() if key != 'text_builder'},
                'link': review['url'],
                'image_url': review['poster_url'],
                'padding': True # Vertical TV posters need padding!
            })

            # Track total stats
            registry.setValue('total_posts', registry.getValue('total_posts', 0) + 1)
        else:
            # Stop processing if we reach an entry older than our baseline
            break

    # Only update the baseline if we actually processed new items
    if posted:
        registry.setValue('last_post', datetime.now(timezone.utc).isoformat())

    registry.setValue('last_process', datetime.now(timezone.utc).isoformat())
    return pending_posts