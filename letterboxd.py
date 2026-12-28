import feedparser
from ConfigurationFile import ConfigurationFile
from datetime import datetime, timezone, timedelta
from review_formatting import format_letterboxd_entry

def check_letterboxd_feed(letterboxd_account):
    pending_posts = []
    registry = ConfigurationFile('letterboxd-registry')

    #now grab rss feed
    rss_url = f'https://letterboxd.com/{letterboxd_account}/rss'
    rss_feed = feedparser.parse(rss_url)

    last_post_raw = registry.getValue('last_post', None)
    if last_post_raw is None:
        # If fresh start, only look at posts from the last day
        last_post = datetime.now(timezone.utc) - timedelta(days=1)
        registry.setValue('last_post', last_post.isoformat())
    else:
        last_post = datetime.fromisoformat(last_post_raw)

    #check for any new diary entries on letterboxd
    posted = False
    for item in rss_feed.entries:
        item_date = datetime.strptime(item.published, '%a, %d %b %Y %H:%M:%S %z')
        if item_date > last_post:
            print('New Entry Found...')
            posted = True
            review = format_letterboxd_entry(item)
            post_text = review['formatted_post']
            registry.setValue('last_post_contents', post_text)
            print(f'Sending post: [{post_text}]')
            
            # --- PASS FALLBACK TITLE, DESCRIPTION, AND POSTER URL ---
            fallback_desc = review['review_text'][:200] or f"Review of {item.letterboxd_filmtitle} on Letterboxd."
            
            pending_posts.append({
                'text_builder': review['text_builder'],
                'review_data': {key: value for key, value in review.items() if key != 'text_builder'},
                'link': item.link,
                'title': f"{item.letterboxd_filmtitle} ({item.letterboxd_filmyear})",
                'description': fallback_desc,
                'image_url': review['poster_url'],
                'padding': False
            })

            registry.setValue('total_posts', registry.getValue('total_posts', 0) + 1)
        else:
            break

    if posted:
        registry.setValue('last_post', datetime.now().astimezone())
    registry.setValue('last_process', datetime.now().astimezone())
    return pending_posts