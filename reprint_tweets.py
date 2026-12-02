#!/usr/bin/env python3
"""Reprint all tweets saved in the local SQLite log to HTML and Word (.docx) without calling the API."""

from __future__ import annotations

import json
import sqlite3
import sys
from contextlib import closing
from datetime import datetime, timezone

from fetch_tweets import BASE_DIR, DB_PATH, OUTPUT_DIR, render_docx, render_html


def load_saved_tweets() -> list[dict]:
    """Load all tweets stored in the local SQLite index, newest first."""
    if not DB_PATH.is_file():
        raise FileNotFoundError(f"No tweet log found at {DB_PATH}. Run fetch_tweets.py first.")
    with closing(sqlite3.connect(DB_PATH)) as db:
        has_table = db.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='tweets'"
        ).fetchone()
        if not has_table:
            return []
        rows = db.execute("SELECT payload FROM tweets ORDER BY created_at DESC").fetchall()
    tweets: list[dict] = []
    for (raw_payload,) in rows:
        try:
            tweets.append(json.loads(raw_payload))
        except json.JSONDecodeError:
            continue
    return tweets


def main() -> int:
    try:
        tweets = load_saved_tweets()
    except (FileNotFoundError, sqlite3.Error) as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1

    now = datetime.now(timezone.utc)
    OUTPUT_DIR.mkdir(parents=True, exist_ok=True)
    stamp = now.astimezone().strftime("%Y%m%d-%H%M%S")

    html_batch = OUTPUT_DIR / f"reprint-{stamp}.html"
    latest_html = BASE_DIR / "latest_tweets.html"
    rendered_html = render_html(tweets, now)
    html_batch.write_text(rendered_html, encoding="utf-8")
    latest_html.write_text(rendered_html, encoding="utf-8")

    docx_batch = OUTPUT_DIR / f"reprint-{stamp}.docx"
    latest_docx = BASE_DIR / "latest_tweets.docx"
    render_docx(tweets, now, [docx_batch, latest_docx])

    print(f"Reprinted {len(tweets)} saved posts from {DB_PATH}.")
    print(f"Saved HTML: {html_batch}")
    print(f"Saved Word: {docx_batch}")
    print(f"Latest HTML: {latest_html}")
    print(f"Latest Word: {latest_docx}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
