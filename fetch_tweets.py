#!/usr/bin/env python3
"""Fetch recent posts from accounts followed by a configured X username."""

from __future__ import annotations

import html
import json
import os
import sqlite3
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import Request, urlopen


BASE_URL = "https://api.twitterapi.io"
DATA_DIR = Path(__file__).resolve().parent / "tweet_archive"
DB_PATH = DATA_DIR / "index.sqlite3"
OUTPUT_DIR = DATA_DIR / "batches"
MAX_PAGES = int(os.getenv("MAX_TIMELINE_PAGES", "100"))


def api_get(path: str, params: dict[str, str]) -> dict:
    key = os.getenv("TWITTERAPI_IO_KEY")
    if not key:
        raise RuntimeError("Set TWITTERAPI_IO_KEY in your environment first.")
    url = f"{BASE_URL}{path}?{urlencode(params)}"
    request = Request(url, headers={"X-API-Key": key, "Accept": "application/json"})
    try:
        with urlopen(request, timeout=45) as response:
            payload = json.loads(response.read().decode("utf-8"))
    except HTTPError as exc:
        detail = exc.read().decode("utf-8", errors="replace")
        raise RuntimeError(f"API returned HTTP {exc.code}: {detail}") from exc
    except URLError as exc:
        raise RuntimeError(f"Could not reach TwitterAPI.io: {exc.reason}") from exc
    if payload.get("status") == "error":
        raise RuntimeError(payload.get("msg", "Provider reported an error"))
    return payload


def fetch_followings(username: str) -> list[dict]:
    users: list[dict] = []
    cursor = ""
    while True:
        page = api_get("/twitter/user/followings", {
            "userName": username, "cursor": cursor, "pageSize": "200"
        })
        users.extend(page.get("followings", []))
        if not page.get("has_next_page"):
            return users
        next_cursor = page.get("next_cursor", "")
        if not next_cursor or next_cursor == cursor:
            raise RuntimeError("Following list pagination stopped returning a new cursor.")
        cursor = next_cursor


def parse_created_at(value: str) -> datetime:
    return datetime.strptime(value, "%a %b %d %H:%M:%S %z %Y").astimezone(timezone.utc)


def fetch_recent(user: dict, cutoff: datetime) -> list[dict]:
    username = user.get("userName") or user.get("username") or user.get("screen_name")
    if not username:
        return []
    cursor = ""
    results: list[dict] = []
    seen_cursors: set[str] = set()
    for _ in range(MAX_PAGES):
        page = api_get("/twitter/user/last_tweets", {
            "userName": username, "cursor": cursor, "includeReplies": "true"
        })
        tweets = page.get("data", {}).get("tweets", [])
        if not tweets:
            break
        older_page = True
        for tweet in tweets:
            created = parse_created_at(tweet["createdAt"])
            if created >= cutoff:
                older_page = False
                tweet["_parsed_created_at"] = created.isoformat()
                results.append(tweet)
        if older_page or not page.get("has_next_page"):
            break
        cursor = page.get("next_cursor", "")
        if not cursor or cursor in seen_cursors:
            break
        seen_cursors.add(cursor)
    else:
        print(f"Warning: reached MAX_TIMELINE_PAGES={MAX_PAGES} for @{username}.", file=sys.stderr)
    return results


def init_db(db: sqlite3.Connection) -> None:
    db.execute("""CREATE TABLE IF NOT EXISTS tweets (
        tweet_id TEXT PRIMARY KEY,
        first_seen REAL NOT NULL,
        created_at TEXT NOT NULL,
        author TEXT,
        payload TEXT NOT NULL
    )""")
    db.execute("CREATE INDEX IF NOT EXISTS idx_tweets_first_seen ON tweets(first_seen)")
    db.commit()


def store_new(tweets: list[dict], now: float) -> list[dict]:
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    fresh: list[dict] = []
    with sqlite3.connect(DB_PATH) as db:
        init_db(db)
        # Suppress duplicates during a rolling 24-hour window, even across runs.
        db.execute("DELETE FROM tweets WHERE first_seen < ?", (now - 86400,))
        for tweet in tweets:
            tweet_id = str(tweet.get("id", ""))
            if not tweet_id:
                continue
            author = tweet.get("author", {})
            cursor = db.execute(
                "INSERT OR IGNORE INTO tweets(tweet_id, first_seen, created_at, author, payload) VALUES(?,?,?,?,?)",
                (tweet_id, now, tweet.get("_parsed_created_at", ""),
                 author.get("userName", ""), json.dumps(tweet, ensure_ascii=False)),
            )
            if cursor.rowcount:
                fresh.append(tweet)
        db.commit()
    return fresh


def render_html(tweets: list[dict], generated: datetime) -> str:
    cards = []
    for tweet in tweets:
        author = tweet.get("author", {})
        name = html.escape(str(author.get("name") or author.get("userName") or "Unknown"))
        handle = html.escape(str(author.get("userName") or "unknown"))
        text = html.escape(str(tweet.get("text", ""))).replace("\n", "<br>")
        created = html.escape(str(tweet.get("createdAt", "")))
        url = html.escape(str(tweet.get("url") or f"https://x.com/{handle}/status/{tweet.get('id', '')}"), quote=True)
        avatar_url = author.get("profilePicture") or ""
        avatar = (f'<img class="avatar" src="{html.escape(str(avatar_url), quote=True)}" alt="">'
                  if avatar_url.startswith("https://") else '<div class="avatar placeholder">@</div>')
        cards.append(f"""<article class="post">
          <div class="top">{avatar}<div><strong>{name}</strong> <span class="muted">@{handle} · {created}</span></div></div>
          <div class="body">{text}</div>
          <div class="stats"><span>↩ {tweet.get('replyCount', 0)}</span><span>↻ {tweet.get('retweetCount', 0)}</span><span>♡ {tweet.get('likeCount', 0)}</span><span>◉ {tweet.get('viewCount', 0)}</span></div>
          <a class="source" href="{url}" target="_blank" rel="noopener">Open original post ↗</a>
        </article>""")
    if not cards:
        cards.append('<p class="empty">No new posts found in the last 24 hours.</p>')
    return f"""<!doctype html><html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"><title>Local Tweet Archive</title>
<style>
*{{box-sizing:border-box}}body{{margin:0;background:#f4f7f9;color:#17202a;font:15px/1.5 system-ui,-apple-system,Segoe UI,sans-serif}}header{{max-width:720px;margin:28px auto 16px;padding:0 18px}}h1{{font-size:23px;margin:0}}.notice{{color:#5b6570;font-size:13px;margin-top:5px}}main{{max-width:720px;margin:auto;padding:0 18px 40px}}.post{{background:#fff;border:1px solid #dce3e8;border-radius:14px;padding:18px;margin:12px 0;box-shadow:0 1px 2px #17202a0b}}.top{{display:flex;align-items:center;gap:11px}}.avatar{{width:42px;height:42px;border-radius:50%;object-fit:cover;background:#d9e2e8}}.placeholder{{display:grid;place-items:center;font-weight:700;color:#596773}}.muted{{color:#66737e;font-size:13px}}.body{{margin:15px 0 18px;white-space:normal;overflow-wrap:anywhere}}.stats{{display:flex;justify-content:space-between;border-top:1px solid #edf0f2;padding-top:12px;color:#63717c;font-size:13px}}.source{{display:inline-block;margin-top:12px;color:#136b8a;text-decoration:none;font-size:13px}}.empty{{background:white;border-radius:12px;padding:24px;color:#596773}}
</style></head><body><header><h1>Local Tweet Archive</h1><div class="notice">Unofficial local archive · independent rendering, not an X screenshot · generated {html.escape(generated.astimezone().strftime('%Y-%m-%d %H:%M %Z'))} · {len(tweets)} new posts</div></header><main>{''.join(cards)}</main></body></html>"""


def main() -> int:
    username = os.getenv("TWITTER_USERNAME", "").strip().lstrip("@")
    if not username:
        print("Set TWITTER_USERNAME to your X username (without @).", file=sys.stderr)
        return 2
    try:
        now = datetime.now(timezone.utc)
        cutoff = now - timedelta(hours=24)
        users = fetch_followings(username)
        tweets: list[dict] = []
        total = len(users)
        for index, user in enumerate(users, start=1):
            handle = user.get("userName") or user.get("username") or "?"
            print(f"[{index}/{total}] Checking @{handle}…")
            tweets.extend(fetch_recent(user, cutoff))
            time.sleep(0.06)
        unique = {str(tweet.get("id")): tweet for tweet in tweets if tweet.get("id")}
        ordered = sorted(unique.values(), key=lambda t: t.get("_parsed_created_at", ""), reverse=True)
        fresh = store_new(ordered, now.timestamp())
        OUTPUT_DIR.mkdir(parents=True, exist_ok=True)
        stamp = now.astimezone().strftime("%Y%m%d-%H%M%S")
        output = OUTPUT_DIR / f"batch-{stamp}.html"
        output.write_text(render_html(fresh, now), encoding="utf-8")
        print(f"Fetched {len(ordered)} recent posts; {len(fresh)} not seen in the last 24 hours.")
        print(f"Saved: {output}")
        return 0
    except (RuntimeError, KeyError, ValueError) as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
