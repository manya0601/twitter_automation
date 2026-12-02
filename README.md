# Local Tweet Archive

Fetches posts from accounts followed by your X username using the independent [TwitterAPI.io](https://docs.twitterapi.io/) provider. Each run builds local HTML and Word (`.docx`) archive batches with attached images/videos and stores tweet IDs in SQLite so a tweet is emitted at most once during the following 24 hours.

## Setup (PowerShell)

1. Create an API key with TwitterAPI.io.
2. Install the optional Word export dependencies (if you want `.docx` output):

   ```powershell
   pip install python-docx pillow
   ```

3. Copy `.env.example` to `.env` and fill in your credentials (or set them in PowerShell):

   ```powershell
   Copy-Item .env.example .env
   ```

   Edit `.env`:
   - `TWITTERAPI_IO_KEY` — your TwitterAPI.io API key
   - `TWITTER_USERNAME` — the X username whose following list you want to read (without `@`)
   - `MAX_TIMELINE_PAGES` — max pages (up to 20 posts/page) per followed account (default: `100`; set to `1` for trial keys)
   - `INCLUDE_REPLIES` — `"true"` or `"false"` to include/exclude replies (default: `true`)
   - `MAX_ACCOUNTS` — max number of followed accounts to check (`0` = all, default: `0`; set to `1` to test with one account)

4. Run:

   ```powershell
   python .\fetch_tweets.py
   ```

## Outputs

- `latest_tweets.html` and `latest_tweets.docx` — saved directly in the project root for quick access
- `tweet_archive\batches\batch-YYYYMMDD-HHMMSS.html` and `.docx` — timestamped archive batches
- `tweet_archive\index.sqlite3` — SQLite deduplication index (IDs expire after 24 hours)

Keep `.env`, `tweet_archive`, and `latest_tweets.*` private because they contain your API key or copies of post text.

## Reprinting Saved Tweets (No API Calls)

To regenerate `latest_tweets.html`, `latest_tweets.docx`, and timestamped `reprint-*` files from the tweets already stored in `tweet_archive\index.sqlite3` without spending API credits:

```powershell
python .\reprint_tweets.py
```

## Scope and limits

- Includes original posts (and optionally replies) created within the rolling 24 hours before the run.
- Includes attached photos and videos/GIFs (`extendedEntities.media` / `entities.media`) in HTML, and embeds photos/video thumbnails in `.docx` tweet cards.
- Reads public timelines available to the provider; protected or unavailable accounts are skipped with a warning.
- Pages timelines until it reaches older posts, up to `MAX_TIMELINE_PAGES` per account.
- The provider charges per returned post and account-following entry; see its [current pricing](https://twitterapi.io/pricing/details). Costs and endpoint behavior can change.
- The cards use a clean feed-like layout with an explicit unofficial archive label. They are not official X UI screenshots.
