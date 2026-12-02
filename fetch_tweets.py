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
from io import BytesIO
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import Request, urlopen


BASE_DIR = Path(__file__).resolve().parent
BASE_URL = "https://api.twitterapi.io"
DATA_DIR = BASE_DIR / "tweet_archive"
DB_PATH = DATA_DIR / "index.sqlite3"
OUTPUT_DIR = DATA_DIR / "batches"


def load_dotenv(env_path: Path) -> None:
    """Load key=value pairs from a .env file without overriding existing env vars."""
    if not env_path.is_file():
        return
    for raw_line in env_path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        key = key.strip()
        if key.startswith("export "):
            key = key[7:].strip()
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in ('"', "'"):
            value = value[1:-1]
        if key:
            os.environ.setdefault(key, value)


load_dotenv(BASE_DIR / ".env")
MAX_PAGES = int(os.getenv("MAX_TIMELINE_PAGES") or "100")
INCLUDE_REPLIES = os.getenv("INCLUDE_REPLIES", "true").strip().lower() in ("1", "true", "yes")
MAX_ACCOUNTS = int(os.getenv("MAX_ACCOUNTS") or "0")


def api_get(path: str, params: dict[str, str], retries: int = 2) -> dict:
    key = os.getenv("TWITTERAPI_IO_KEY", "").strip()
    if not key:
        raise RuntimeError("Set TWITTERAPI_IO_KEY in your environment first.")
    clean_params = {k: v for k, v in params.items() if v != ""}
    url = f"{BASE_URL}{path}?{urlencode(clean_params)}"
    request = Request(
        url,
        headers={
            "X-API-Key": key,
            "Accept": "application/json",
            "User-Agent": "twitter-archive/1.0",
        },
    )
    for attempt in range(retries + 1):
        try:
            with urlopen(request, timeout=45) as response:
                payload = json.loads(response.read().decode("utf-8"))
            break
        except HTTPError as exc:
            detail = exc.read().decode("utf-8", errors="replace")
            if exc.code in (429, 500, 502, 503, 504) and attempt < retries:
                time.sleep(1.5 * (attempt + 1))
                continue
            raise RuntimeError(f"API returned HTTP {exc.code} for {path}: {detail}") from exc
        except URLError as exc:
            if attempt < retries:
                time.sleep(1.5 * (attempt + 1))
                continue
            raise RuntimeError(f"Could not reach TwitterAPI.io ({path}): {exc.reason}") from exc
    if payload.get("status") in ("error", False):
        raise RuntimeError(payload.get("msg") or payload.get("message") or "Provider reported an error")
    return payload


def fetch_followings(username: str) -> list[dict]:
    users: list[dict] = []
    cursor = ""
    seen_cursors: set[str] = set()
    while True:
        page = api_get("/twitter/user/followings", {
            "userName": username, "cursor": cursor, "pageSize": "200"
        })
        users.extend(page.get("followings") or page.get("users") or [])
        if not page.get("has_next_page"):
            return users
        next_cursor = page.get("next_cursor") or ""
        if not next_cursor or next_cursor == cursor or next_cursor in seen_cursors:
            raise RuntimeError("Following list pagination stopped returning a new cursor.")
        seen_cursors.add(next_cursor)
        cursor = next_cursor


def parse_created_at(value: str) -> datetime:
    try:
        return datetime.strptime(value, "%a %b %d %H:%M:%S %z %Y").astimezone(timezone.utc)
    except ValueError:
        return datetime.fromisoformat(value.replace("Z", "+00:00")).astimezone(timezone.utc)


def fetch_recent(user: dict, cutoff: datetime) -> list[dict]:
    username = user.get("userName") or user.get("username") or user.get("screen_name")
    if not username:
        return []
    cursor = ""
    results: list[dict] = []
    seen_cursors: set[str] = set()
    for _ in range(MAX_PAGES):
        page = api_get("/twitter/user/last_tweets", {
            "userName": username,
            "cursor": cursor,
            "includeReplies": "true" if INCLUDE_REPLIES else "false",
        })
        data = page.get("data") or {}
        tweets = data.get("tweets") or []
        if not tweets:
            break
        older_page = True
        for tweet in tweets:
            created_raw = tweet.get("createdAt")
            if not created_raw:
                continue
            created = parse_created_at(created_raw)
            if created >= cutoff:
                older_page = False
                tweet["_parsed_created_at"] = created.isoformat()
                results.append(tweet)
        if older_page or not page.get("has_next_page"):
            break
        cursor = page.get("next_cursor") or ""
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
            author = tweet.get("author") or {}
            cursor = db.execute(
                "INSERT OR IGNORE INTO tweets(tweet_id, first_seen, created_at, author, payload) VALUES(?,?,?,?,?)",
                (tweet_id, now, tweet.get("_parsed_created_at", ""),
                 author.get("userName", ""), json.dumps(tweet, ensure_ascii=False)),
            )
            if cursor.rowcount:
                fresh.append(tweet)
        db.commit()
    return fresh


def extract_media(tweet: dict) -> list[dict]:
    """Return normalized photo/video/GIF items from a tweet payload."""
    raw_media = (
        (tweet.get("extendedEntities") or {}).get("media")
        or (tweet.get("entities") or {}).get("media")
        or []
    )
    items: list[dict] = []
    for entry in raw_media:
        if not isinstance(entry, dict):
            continue
        media_type = str(entry.get("type") or "photo")
        image_url = str(entry.get("media_url_https") or entry.get("media_url") or "")
        video_url = ""
        if media_type in ("video", "animated_gif"):
            variants = (entry.get("video_info") or {}).get("variants") or []
            mp4s = [v for v in variants if isinstance(v, dict) and v.get("content_type") == "video/mp4" and v.get("url")]
            if mp4s:
                best = max(mp4s, key=lambda v: int(v.get("bitrate") or 0))
                video_url = str(best["url"])
        if image_url.startswith("https://") or video_url.startswith("https://"):
            items.append({"type": media_type, "image_url": image_url, "video_url": video_url})
    return items


def render_html(tweets: list[dict], generated: datetime) -> str:
    cards = []
    for tweet in tweets:
        author = tweet.get("author") or {}
        name = html.escape(str(author.get("name") or author.get("userName") or "Unknown"))
        handle = html.escape(str(author.get("userName") or "unknown"))
        text = html.escape(str(tweet.get("text", ""))).replace("\n", "<br>")
        created = html.escape(str(tweet.get("createdAt", "")))
        url = html.escape(str(tweet.get("url") or f"https://x.com/{handle}/status/{tweet.get('id', '')}"), quote=True)
        avatar_url = str(author.get("profilePicture") or "")
        avatar = (f'<img class="avatar" src="{html.escape(avatar_url, quote=True)}" alt="">'
                  if avatar_url.startswith("https://") else '<div class="avatar placeholder">@</div>')
        media_tags = []
        for item in extract_media(tweet):
            img_src = html.escape(item["image_url"], quote=True)
            vid_src = html.escape(item["video_url"], quote=True)
            if item["type"] in ("video", "animated_gif") and vid_src:
                attrs = "autoplay loop muted playsinline" if item["type"] == "animated_gif" else "controls playsinline"
                poster = f' poster="{img_src}"' if img_src else ""
                media_tags.append(f'<video class="media-item" {attrs}{poster}><source src="{vid_src}" type="video/mp4"></video>')
            elif img_src:
                media_tags.append(f'<img class="media-item" src="{img_src}" alt="Attached media">')
        media_html = f'<div class="media-grid">{"".join(media_tags)}</div>' if media_tags else ""
        cards.append(f"""<article class="post">
          <div class="top">{avatar}<div><strong>{name}</strong> <span class="muted">@{handle} · {created}</span></div></div>
          <div class="body">{text}</div>{media_html}
          <div class="stats"><span>↩ {tweet.get('replyCount', 0)}</span><span>↻ {tweet.get('retweetCount', 0)}</span><span>♡ {tweet.get('likeCount', 0)}</span><span>◉ {tweet.get('viewCount', 0)}</span></div>
          <a class="source" href="{url}" target="_blank" rel="noopener">Open original post ↗</a>
        </article>""")
    if not cards:
        cards.append('<p class="empty">No new posts found in the last 24 hours.</p>')
    return f"""<!doctype html><html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"><title>Local Tweet Archive</title>
<style>
*{{box-sizing:border-box}}body{{margin:0;background:#f4f7f9;color:#17202a;font:15px/1.5 system-ui,-apple-system,Segoe UI,sans-serif}}header{{max-width:720px;margin:28px auto 16px;padding:0 18px}}h1{{font-size:23px;margin:0}}.notice{{color:#5b6570;font-size:13px;margin-top:5px}}main{{max-width:720px;margin:auto;padding:0 18px 40px}}.post{{background:#fff;border:1px solid #dce3e8;border-radius:14px;padding:18px;margin:12px 0;box-shadow:0 1px 2px #17202a0b}}.top{{display:flex;align-items:center;gap:11px}}.avatar{{width:42px;height:42px;border-radius:50%;object-fit:cover;background:#d9e2e8}}.placeholder{{display:grid;place-items:center;font-weight:700;color:#596773}}.muted{{color:#66737e;font-size:13px}}.body{{margin:15px 0 14px;white-space:normal;overflow-wrap:anywhere}}.media-grid{{display:grid;gap:8px;margin:0 0 16px}}.media-item{{width:100%;max-height:460px;object-fit:cover;border-radius:12px;border:1px solid #dce3e8;background:#000}}.stats{{display:flex;justify-content:space-between;border-top:1px solid #edf0f2;padding-top:12px;color:#63717c;font-size:13px}}.source{{display:inline-block;margin-top:12px;color:#136b8a;text-decoration:none;font-size:13px}}.empty{{background:white;border-radius:12px;padding:24px;color:#596773}}
</style></head><body><header><h1>Local Tweet Archive</h1><div class="notice">Unofficial local archive · independent rendering, not an X screenshot · generated {html.escape(generated.astimezone().strftime('%Y-%m-%d %H:%M %Z'))} · {len(tweets)} new posts</div></header><main>{''.join(cards)}</main></body></html>"""


def download_image_bytes(url: str, circular: bool = False) -> BytesIO | None:
    """Download an image for embedding into Word, optionally cropping into a circle."""
    if not url.startswith("https://"):
        return None
    try:
        req = Request(url, headers={"User-Agent": "twitter-archive/1.0"})
        with urlopen(req, timeout=15) as resp:
            raw = resp.read()
    except (HTTPError, URLError, TimeoutError, OSError):
        return None
    try:
        from PIL import Image, ImageDraw

        with Image.open(BytesIO(raw)) as img:
            img = img.convert("RGBA")
            if circular:
                size = min(img.size)
                left = (img.width - size) // 2
                top = (img.height - size) // 2
                img = img.crop((left, top, left + size, top + size)).resize((96, 96), Image.LANCZOS)
                mask = Image.new("L", (96, 96), 0)
                ImageDraw.Draw(mask).ellipse((0, 0, 96, 96), fill=255)
                img.putalpha(mask)
            out = BytesIO()
            img.save(out, format="PNG")
            out.seek(0)
            return out
    except Exception:
        buf = BytesIO(raw)
        buf.seek(0)
        return buf


def _set_card_cell_style(cell) -> None:
    from docx.oxml import OxmlElement
    from docx.oxml.ns import qn

    tc_pr = cell._tc.get_or_add_tcPr()
    borders = OxmlElement("w:tcBorders")
    for side in ("top", "left", "bottom", "right"):
        edge = OxmlElement(f"w:{side}")
        edge.set(qn("w:val"), "single")
        edge.set(qn("w:sz"), "6")
        edge.set(qn("w:space"), "0")
        edge.set(qn("w:color"), "DCE3E8")
        borders.append(edge)
    tc_pr.append(borders)
    shd = OxmlElement("w:shd")
    shd.set(qn("w:val"), "clear")
    shd.set(qn("w:color"), "auto")
    shd.set(qn("w:fill"), "FFFFFF")
    tc_pr.append(shd)
    mar = OxmlElement("w:tcMar")
    for side, val in (("top", "180"), ("bottom", "180"), ("left", "240"), ("right", "240")):
        node = OxmlElement(f"w:{side}")
        node.set(qn("w:w"), val)
        node.set(qn("w:type"), "dxa")
        mar.append(node)
    tc_pr.append(mar)


def render_docx(tweets: list[dict], generated: datetime, paths: list[Path]) -> None:
    """Render tweet cards into a shareable Word (.docx) document."""
    try:
        from docx import Document
        from docx.shared import Inches, Pt, RGBColor
    except ImportError:
        print("Warning: python-docx not installed; skipping .docx export.", file=sys.stderr)
        return

    doc = Document()
    for section in doc.sections:
        section.top_margin = Inches(0.65)
        section.bottom_margin = Inches(0.65)
        section.left_margin = Inches(0.75)
        section.right_margin = Inches(0.75)

    title_p = doc.add_paragraph()
    title_run = title_p.add_run("Local Tweet Archive")
    title_run.bold = True
    title_run.font.size = Pt(18)
    title_run.font.color.rgb = RGBColor(0x17, 0x20, 0x2A)

    sub_p = doc.add_paragraph()
    sub_run = sub_p.add_run(
        f"Generated {generated.astimezone().strftime('%Y-%m-%d %H:%M %Z')} · {len(tweets)} new posts"
    )
    sub_run.font.size = Pt(9.5)
    sub_run.font.color.rgb = RGBColor(0x5B, 0x65, 0x70)

    if not tweets:
        empty_p = doc.add_paragraph("No new posts found in the last 24 hours.")
        empty_p.runs[0].font.color.rgb = RGBColor(0x59, 0x67, 0x73)

    for tweet in tweets:
        author = tweet.get("author") or {}
        name = str(author.get("name") or author.get("userName") or "Unknown")
        handle = str(author.get("userName") or "unknown")
        created = str(tweet.get("createdAt", ""))
        text = str(tweet.get("text", ""))
        url = str(tweet.get("url") or f"https://x.com/{handle}/status/{tweet.get('id', '')}")

        table = doc.add_table(rows=1, cols=1)
        table.autofit = False
        cell = table.cell(0, 0)
        cell.width = Inches(6.5)
        _set_card_cell_style(cell)

        header_p = cell.paragraphs[0]
        header_p.paragraph_format.space_after = Pt(6)
        avatar_stream = download_image_bytes(str(author.get("profilePicture") or ""), circular=True)
        if avatar_stream:
            try:
                header_p.add_run().add_picture(avatar_stream, width=Inches(0.42))
                header_p.add_run("  ")
            except Exception:
                pass
        name_run = header_p.add_run(name)
        name_run.bold = True
        name_run.font.size = Pt(11)
        name_run.font.color.rgb = RGBColor(0x17, 0x20, 0x2A)
        meta_run = header_p.add_run(f"  @{handle} · {created}")
        meta_run.font.size = Pt(9.5)
        meta_run.font.color.rgb = RGBColor(0x66, 0x73, 0x7E)

        body_p = cell.add_paragraph()
        body_p.paragraph_format.space_after = Pt(8)
        body_run = body_p.add_run(text)
        body_run.font.size = Pt(10.5)
        body_run.font.color.rgb = RGBColor(0x17, 0x20, 0x2A)

        for item in extract_media(tweet):
            img_stream = download_image_bytes(item["image_url"], circular=False)
            if img_stream:
                media_p = cell.add_paragraph()
                media_p.paragraph_format.space_after = Pt(4)
                try:
                    media_p.add_run().add_picture(img_stream, width=Inches(4.8))
                except Exception:
                    pass
            if item["type"] in ("video", "animated_gif"):
                cap_p = cell.add_paragraph()
                cap_p.paragraph_format.space_after = Pt(6)
                cap_run = cap_p.add_run("▶ Video / GIF attached (open original post to play)")
                cap_run.italic = True
                cap_run.font.size = Pt(8.5)
                cap_run.font.color.rgb = RGBColor(0x63, 0x71, 0x7C)

        stats_p = cell.add_paragraph()
        stats_p.paragraph_format.space_before = Pt(4)
        stats_p.paragraph_format.space_after = Pt(3)
        stats_run = stats_p.add_run(
            f"↩ {tweet.get('replyCount', 0)}    "
            f"↻ {tweet.get('retweetCount', 0)}    "
            f"♡ {tweet.get('likeCount', 0)}    "
            f"◉ {tweet.get('viewCount', 0)}"
        )
        stats_run.font.size = Pt(9)
        stats_run.font.color.rgb = RGBColor(0x63, 0x71, 0x7C)

        link_p = cell.add_paragraph()
        link_p.paragraph_format.space_after = Pt(0)
        link_run = link_p.add_run(f"Original post: {url}")
        link_run.font.size = Pt(8.5)
        link_run.font.color.rgb = RGBColor(0x13, 0x6B, 0x8A)

        spacer = doc.add_paragraph()
        spacer.paragraph_format.space_before = Pt(0)
        spacer.paragraph_format.space_after = Pt(4)

    for target in paths:
        doc.save(str(target))


def main() -> int:
    username = os.getenv("TWITTER_USERNAME", "").strip().lstrip("@")
    if not username:
        print("Set TWITTER_USERNAME to your X username (without @).", file=sys.stderr)
        return 2
    try:
        now = datetime.now(timezone.utc)
        cutoff = now - timedelta(hours=24)
        users = fetch_followings(username)
        if MAX_ACCOUNTS > 0:
            users = users[:MAX_ACCOUNTS]
        tweets: list[dict] = []
        total = len(users)
        for index, user in enumerate(users, start=1):
            handle = user.get("userName") or user.get("username") or "?"
            print(f"[{index}/{total}] Checking @{handle}…")
            try:
                tweets.extend(fetch_recent(user, cutoff))
            except (RuntimeError, KeyError, ValueError) as exc:
                print(f"Warning: skipping @{handle}: {exc}", file=sys.stderr)
            time.sleep(0.06)
        unique = {str(tweet.get("id")): tweet for tweet in tweets if tweet.get("id")}
        ordered = sorted(unique.values(), key=lambda t: t.get("_parsed_created_at", ""), reverse=True)
        fresh = store_new(ordered, now.timestamp())
        OUTPUT_DIR.mkdir(parents=True, exist_ok=True)
        stamp = now.astimezone().strftime("%Y%m%d-%H%M%S")
        output = OUTPUT_DIR / f"batch-{stamp}.html"
        rendered = render_html(fresh, now)
        output.write_text(rendered, encoding="utf-8")
        latest_output = BASE_DIR / "latest_tweets.html"
        latest_output.write_text(rendered, encoding="utf-8")
        docx_output = OUTPUT_DIR / f"batch-{stamp}.docx"
        latest_docx = BASE_DIR / "latest_tweets.docx"
        render_docx(fresh, now, [docx_output, latest_docx])
        print(f"Fetched {len(ordered)} recent posts; {len(fresh)} not seen in the last 24 hours.")
        print(f"Saved: {output}")
        print(f"Latest HTML: {latest_output}")
        print(f"Latest Word: {latest_docx}")
        return 0
    except (RuntimeError, KeyError, ValueError) as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
