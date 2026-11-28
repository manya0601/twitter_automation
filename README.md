# Local Tweet Archive

Fetches posts from accounts followed by your X username using the independent [TwitterAPI.io](https://docs.twitterapi.io/) provider. Each run builds a local HTML archive batch and stores tweet IDs in SQLite so a tweet is emitted at most once during the following 24 hours.

## Setup (PowerShell)

1. Create an API key with TwitterAPI.io.
2. Set the key and the X username whose following list you want to read:

   ```powershell
   $env:TWITTERAPI_IO_KEY = "your-provider-key"
   $env:TWITTER_USERNAME = "your_username"
   ```

3. Run:

   ```powershell
   python .\fetch_tweets.py
   ```

Open the printed HTML file in `tweet_archive\batches`. The SQLite index is `tweet_archive\index.sqlite3`. Each batch remains available locally; IDs expire from the deduplication index after 24 hours. Keep `tweet_archive` private because it contains copies of post text.

## Scope and limits

- Includes original posts and replies created within the rolling 24 hours before the run.
- Reads public timelines available to the provider; protected accounts and unavailable posts cannot be included.
- Pages timelines until it reaches older posts, up to 100 pages per account by default. Set `MAX_TIMELINE_PAGES` higher if needed; this can increase provider charges.
- The provider charges per returned post and account-following entry; see its [current pricing](https://twitterapi.io/pricing/details). Costs and endpoint behavior can change.
- The cards use a clean feed-like layout with an explicit unofficial archive label. They are not official X UI screenshots.
