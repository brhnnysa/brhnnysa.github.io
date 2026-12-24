#!/usr/bin/env python3
"""Refresh Brhn Nysa website news cards from available public RSS feeds."""
from __future__ import annotations

import html
import json
import os
import re
import subprocess
import sys
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from html.parser import HTMLParser
from pathlib import Path
from urllib.parse import parse_qs, urlparse

FEEDS = [
    ("Blogger", "https://lealsnews.blogspot.com/feeds/posts/default?alt=rss&max-results=50"),
    ("YouTube Shorts", "https://www.youtube.com/feeds/videos.xml?playlist_id=UUSHNfMS_6zj6fZCWA5rKfkaxw"),
    ("TikTok", "https://openrss.org/feed/www.tiktok.com/@brhnnysa"),
    ("Instagram", "https://openrss.org/feed/www.instagram.com/heisbrhn"),
]
OUTPUT = Path("data/news.json")
MAX_POSTS = 50
# Social platforms throttle public feed bridges; check these less often than native feeds.
SOURCE_MIN_INTERVAL_SECONDS = {"TikTok": 3600, "Instagram": 3600, "Telegram": 0, "YouTube Mentions": 900}
YOUTUBE_API_KEY = os.environ.get("YOUTUBE_API_KEY", "").strip()
YOUTUBE_CHANNEL_ID = "UCNfMS_6zj6fZCWA5rKfkaxw"


class ContentParser(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self.parts: list[str] = []
        self.image: str | None = None
        self.video: str | None = None
        self.embed: str | None = None

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        values = dict(attrs)
        if tag.lower() == "img" and self.image is None:
            self.image = values.get("src") or values.get("data-src")
        if tag.lower() in ("video", "source") and self.video is None:
            self.video = values.get("src")
        if tag.lower() == "iframe" and self.embed is None:
            candidate = values.get("src", "")
            host = urlparse(candidate).hostname or ""
            allowed = ("youtube.com", "youtube-nocookie.com", "youtu.be",
                       "player.vimeo.com")
            if candidate.startswith("https://") and any(
                host == domain or host.endswith("." + domain) for domain in allowed
            ):
                self.embed = candidate

    def handle_data(self, data: str) -> None:
        value = data.strip()
        if value:
            self.parts.append(value)


def local_text(element: ET.Element, names: tuple[str, ...]) -> str:
    for child in element.iter():
        tag = child.tag.rsplit("}", 1)[-1].lower()
        if tag in names and child.text:
            return child.text.strip()
    return ""


def post_url(item: ET.Element) -> str:
    link = local_text(item, ("link",))
    if link:
        return link
    for child in item.iter():
        if child.tag.rsplit("}", 1)[-1].lower() == "link":
            href = child.attrib.get("href", "")
            if href:
                return href
    return ""


def parse_date(value: str) -> tuple[str, float]:
    if not value:
        return "", 0.0
    try:
        parsed = parsedate_to_datetime(value)
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=timezone.utc)
        return parsed.strftime("%b %d, %Y").upper(), parsed.timestamp()
    except (TypeError, ValueError, OverflowError):
        try:
            parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
            if parsed.tzinfo is None:
                parsed = parsed.replace(tzinfo=timezone.utc)
            return parsed.strftime("%b %d, %Y").upper(), parsed.timestamp()
        except (TypeError, ValueError, OverflowError):
            return value, 0.0


def fetch_feed(source: str, feed_url: str) -> list[tuple[float, dict[str, str]]]:
    request = urllib.request.Request(
        feed_url,
        headers={
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                          "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36",
            "Accept": "application/rss+xml, application/atom+xml, application/xml, text/xml, */*",
            "Accept-Language": "en-US,en;q=0.9",
        },
    )
    with urllib.request.urlopen(request, timeout=25) as response:
        root = ET.fromstring(response.read())

    results: list[tuple[float, dict[str, str]]] = []
    entries = root.findall(".//item") or root.findall(".//{*}entry")
    for item in entries:
        title = re.sub(
            r"(?i)brhn\s*nysa", "Brhn Nysa",
            html.unescape(local_text(item, ("title",)))
        )
        url = post_url(item)
        raw_date = local_text(item, ("pubdate", "published", "updated"))
        raw_content = local_text(item, ("encoded", "content", "description", "summary"))
        if not title or not url:
            continue

        parser = ContentParser()
        parser.feed(raw_content)
        summary = re.sub(
            r"(?i)brhn\s*nysa", "Brhn Nysa",
            re.sub(r"\s+", " ", " ".join(parser.parts)).strip()
        )
        if len(summary) > 230:
            summary = summary[:227].rsplit(" ", 1)[0] + "…"
        date_label, timestamp = parse_date(raw_date)
        post = {
            "title": title,
            "url": url,
            "published": date_label,
            "published_at": datetime.fromtimestamp(
                timestamp, timezone.utc
            ).isoformat() if timestamp else "",
            "summary": summary,
            "source": source,
        }
        image = parser.image
        if not image:
            image = local_text(item, ("thumbnail",))
        # YouTube Shorts RSS entries often omit media thumbnails. Build the
        # official YouTube thumbnail URL from the Shorts/video ID so each
        # post shows a visual preview alongside its caption and hashtags.
        if not image and source == "YouTube Shorts":
            video_id = ""
            parsed_url = urlparse(url)
            path_parts = [part for part in parsed_url.path.split("/") if part]
            if len(path_parts) >= 2 and path_parts[0] in ("shorts", "embed", "live"):
                video_id = path_parts[1]
            elif parsed_url.hostname and parsed_url.hostname.endswith("youtu.be") and path_parts:
                video_id = path_parts[0]
            else:
                query_id = parse_qs(parsed_url.query).get("v", [])
                video_id = query_id[0] if query_id else ""
            if re.fullmatch(r"[A-Za-z0-9_-]{6,}", video_id):
                image = f"https://i.ytimg.com/vi/{video_id}/hqdefault.jpg"
        if image and image.startswith(("https://", "http://")):
            post["image"] = image
        if parser.video and parser.video.startswith(("https://", "http://")):
            post["video"] = parser.video
        if parser.embed:
            post["embed"] = parser.embed
        for child in item.iter():
            if child.tag.rsplit("}", 1)[-1].lower() == "enclosure":
                media_url = child.attrib.get("url", "")
                media_type = child.attrib.get("type", "")
                if media_url.startswith("https://") and media_type.startswith("video/"):
                    post["video"] = media_url
                    break
        results.append((timestamp, post))
    return results




class TelegramChannelParser(HTMLParser):
    """Extract each Telegram post's own text and media, never channel avatars."""
    VOID_TAGS = {
        "area", "base", "br", "col", "embed", "hr", "img", "input",
        "link", "meta", "param", "source", "track", "wbr",
    }

    def __init__(self) -> None:
        super().__init__()
        self.posts: list[tuple[float, dict[str, str]]] = []
        self.current: dict[str, str] | None = None
        self.tag_stack: list[str] = []
        self.class_stack: list[set[str]] = []
        self.text_depth = 0
        self.text_parts: list[str] = []

    @staticmethod
    def css_url(style: str) -> str:
        match = re.search(r"""url\(["']?(https?://[^)"']+)["']?\)""", style or "", re.I)
        return html.unescape(match.group(1)) if match else ""

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        values = dict(attrs)
        classes = set((values.get("class") or "").split())
        if self.current is None:
            if tag == "div" and "tgme_widget_message" in classes:
                self.current = {"post_id": values.get("data-post", "")}
                self.tag_stack = ["div"]
                self.class_stack = [classes]
                self.text_depth = 0
                self.text_parts = []
            return

        if tag not in self.VOID_TAGS:
            self.tag_stack.append(tag)
            self.class_stack.append(classes)
        ancestors = set().union(*self.class_stack) if self.class_stack else set()

        if tag == "div" and "tgme_widget_message_text" in classes:
            self.text_depth += 1
        if tag == "a" and "tgme_widget_message_date" in classes:
            self.current["date_href"] = values.get("href", "")
        if tag == "time" and values.get("datetime"):
            self.current["datetime"] = values["datetime"] or ""

        # Telegram photos are commonly CSS background images on photo-wrap links.
        if "tgme_widget_message_photo_wrap" in classes:
            media = self.css_url(values.get("style") or "")
            if media:
                self.current.setdefault("image", media)
        # Video posts expose a per-post thumbnail and a Telegram embed player.
        if "tgme_widget_message_video_thumb" in classes or "tgme_widget_message_video" in classes:
            self.current["has_video"] = "1"
            media = self.css_url(values.get("style") or "")
            if media:
                self.current.setdefault("image", media)
        if tag in ("video", "source"):
            media = values.get("src") or values.get("data-src") or ""
            if media.startswith("https://"):
                self.current.setdefault("video", media)
        # Intentionally do not use generic <img> tags as media: Telegram places
        # channel and author avatars in the same message container. Actual post
        # photos/video thumbnails are extracted from their dedicated media wraps.

    def handle_startendtag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        self.handle_starttag(tag, attrs)
        if tag not in self.VOID_TAGS:
            self.handle_endtag(tag)

    def handle_data(self, data: str) -> None:
        if self.current is not None and self.text_depth:
            value = data.strip()
            if value:
                self.text_parts.append(value)

    def handle_endtag(self, tag: str) -> None:
        if self.current is None:
            return
        if tag == "div" and self.text_depth:
            self.text_depth -= 1
        if tag in self.tag_stack:
            index = len(self.tag_stack) - 1 - self.tag_stack[::-1].index(tag)
            del self.tag_stack[index:]
            del self.class_stack[index:]

        if not self.tag_stack:
            raw_id = self.current.get("post_id", "")
            if not raw_id:
                raw_id = self.current.get("date_href", "").strip("/")
            if raw_id and "/" not in raw_id:
                raw_id = "brhnnysa/" + raw_id
            if raw_id.startswith("brhnnysa/"):
                text = re.sub(r"\s+", " ", " ".join(self.text_parts)).strip()
                date_value = self.current.get("datetime", "")
                date_label, timestamp = parse_date(date_value)
                summary = text[:227].rsplit(" ", 1)[0] + "…" if len(text) > 230 else text
                is_service_update = text.lower() in {"channel photo updated", "channel title updated", "channel description updated", "channel created"}
                if (text or self.current.get("image") or self.current.get("has_video")) and not is_service_update:
                    post = {
                        "title": (summary[:90] or "Brhn Nysa on Telegram"),
                        "url": "https://t.me/" + raw_id,
                        "published": date_label,
                        "published_at": datetime.fromtimestamp(timestamp, timezone.utc).isoformat() if timestamp else "",
                        "summary": summary,
                        "source": "Telegram",
                    }
                    image_url = self.current.get("image", "")
                    if image_url.startswith("https://"):
                        post["image"] = image_url
                    video_url = self.current.get("video", "")
                    if video_url.startswith("https://"):
                        post["video"] = video_url
                    elif self.current.get("has_video"):
                        post["embed"] = "https://t.me/" + raw_id + "?embed=1"
                    self.posts.append((timestamp, post))
            self.current = None
            self.tag_stack = []
            self.class_stack = []
            self.text_depth = 0
            self.text_parts = []


def fetch_telegram_channel() -> list[tuple[float, dict[str, str]]]:
    """Fetch the newest posts and paginate backwards to recover older posts."""
    headers = {
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/131.0.0.0 Safari/537.36",
        "Accept": "text/html,application/xhtml+xml",
        "Accept-Language": "en-US,en;q=0.9",
    }
    all_posts: dict[str, tuple[float, dict[str, str]]] = {}
    before = ""
    for page_number in range(10):
        url = "https://t.me/s/brhnnysa" + (f"?before={before}" if before else "")
        request = urllib.request.Request(url, headers=headers)
        with urllib.request.urlopen(request, timeout=25) as response:
            page = response.read().decode("utf-8", errors="replace")
        parser = TelegramChannelParser()
        parser.feed(page)
        for timestamp, post in parser.posts:
            all_posts[post["url"]] = (timestamp, post)

        # Telegram's load-more control supplies the next older message cursor.
        cursors = re.findall(r'data-before=["\'](\d+)["\']', page)
        if not cursors:
            cursors = re.findall(r'(?:\?|&)before=(\d+)', page)
        if not cursors:
            break
        next_before = cursors[-1]
        if next_before == before:
            break
        before = next_before
        if len(all_posts) >= 50:
            break

    if not all_posts:
        raise RuntimeError("public channel preview returned no readable posts")
    return sorted(all_posts.values(), key=lambda item: item[0], reverse=True)[:50]



def fetch_tiktok_profile() -> list[tuple[float, dict[str, str]]]:
    """Fetch full public TikTok video metadata and render each post with TikTok's player."""
    command = [
        sys.executable, "-m", "yt_dlp",
        "--dump-single-json", "--playlist-end", "30",
        "--no-warnings", "--ignore-errors", "--skip-download",
        "--extractor-retries", "2",
        "https://www.tiktok.com/@brhnnysa",
    ]
    result = subprocess.run(
        command, capture_output=True, text=True, timeout=180, check=True
    )
    payload = json.loads(result.stdout)
    entries = payload.get("entries") or []
    posts: list[tuple[float, dict[str, str]]] = []
    for entry in entries:
        if not isinstance(entry, dict):
            continue
        video_id = str(entry.get("id") or "").strip()
        if not video_id:
            continue
        url = str(entry.get("webpage_url") or entry.get("original_url") or "")
        if not url.startswith("https://www.tiktok.com/"):
            url = f"https://www.tiktok.com/@brhnnysa/video/{video_id}"

        # Full extraction (not --flat-playlist) supplies the actual caption
        # and thumbnail. Embed the original TikTok player rather than relying
        # on an expiring media URL or showing caption text alone.
        caption = str(
            entry.get("description") or entry.get("title") or
            entry.get("alt_title") or ""
        ).strip()
        caption = re.sub(r"\\s+", " ", html.unescape(caption)).strip()
        caption = re.sub(r"(?i)brhn\\s*nysa", "Brhn Nysa", caption)
        if not caption or caption.lower() in {"tiktok", "video"}:
            caption = "Brhn Nysa on TikTok"
        title = caption.splitlines()[0].strip()[:90] or "Brhn Nysa on TikTok"

        date_value = entry.get("timestamp") or entry.get("release_timestamp") or 0
        try:
            timestamp = float(date_value)
        except (TypeError, ValueError):
            timestamp = 0.0
        date_label = datetime.fromtimestamp(timestamp, timezone.utc).strftime("%b %d, %Y").upper() if timestamp else ""
        post = {
            "title": title,
            "url": url,
            "published": date_label,
            "published_at": datetime.fromtimestamp(timestamp, timezone.utc).isoformat() if timestamp else "",
            "summary": caption[:227].rsplit(" ", 1)[0] + "…" if len(caption) > 230 else caption,
            "source": "TikTok",
            "embed": f"https://www.tiktok.com/player/v1/{video_id}",
        }
        thumbnail = str(entry.get("thumbnail") or "")
        if thumbnail.startswith("https://"):
            post["image"] = thumbnail
        posts.append((timestamp, post))
    if not posts:
        raise RuntimeError("yt-dlp returned no public TikTok videos with full metadata")
    return posts
def fetch_youtube_mentions() -> list[tuple[float, dict[str, str]]]:
    """Find recent public videos from other channels mentioning Brhn Nysa."""
    if not YOUTUBE_API_KEY:
        raise RuntimeError("YOUTUBE_API_KEY is not configured")
    # Fetch the newest 50 public matches each 15-minute refresh.
    # One search.list request per run keeps the daily API quota within the default budget.
    items: list[dict] = []
    page_token = ""
    for _ in range(1):
        query = {
            "part": "snippet",
            "type": "video",
            "order": "date",
            "maxResults": "50",
            "q": '"Brhn Nysa" | @brhnnysa | BrhnNysa | #BrhnNysa | #brhnnysa | #heisbrhn | heisbrhn',
            "key": YOUTUBE_API_KEY,
        }
        if page_token:
            query["pageToken"] = page_token
        params = urllib.parse.urlencode(query)
        request = urllib.request.Request(
            "https://www.googleapis.com/youtube/v3/search?" + params,
            headers={"Accept": "application/json", "User-Agent": "BrhnNysaWebsiteNews/1.0"},
        )
        with urllib.request.urlopen(request, timeout=30) as response:
            payload = json.loads(response.read().decode("utf-8"))
        items.extend(payload.get("items", []))
        page_token = str(payload.get("nextPageToken") or "")
        if not page_token:
            break

    results: list[tuple[float, dict[str, str]]] = []
    for item in items:
        video_id = str((item.get("id") or {}).get("videoId") or "").strip()
        snippet = item.get("snippet") or {}
        channel_id = str(snippet.get("channelId") or "")
        if not video_id or channel_id == YOUTUBE_CHANNEL_ID:
            continue
        title = re.sub(r"(?i)brhn\s*nysa", "Brhn Nysa", html.unescape(str(snippet.get("title") or ""))).strip()
        description = re.sub(r"\s+", " ", html.unescape(str(snippet.get("description") or ""))).strip()
        if not title:
            continue
        summary = description[:227].rsplit(" ", 1)[0] + "…" if len(description) > 230 else description
        published_raw = str(snippet.get("publishedAt") or "")
        date_label, timestamp = parse_date(published_raw)
        post = {
            "title": title,
            "url": f"https://www.youtube.com/watch?v={video_id}",
            "published": date_label,
            "published_at": datetime.fromtimestamp(timestamp, timezone.utc).isoformat() if timestamp else published_raw,
            "summary": summary,
            "source": "YouTube Mentions",
            "image": f"https://i.ytimg.com/vi/{video_id}/hqdefault.jpg",
        }
        results.append((timestamp, post))
    return results




def extract_balanced_json(source: str, opening: int) -> str | None:
    """Extract one JSON object while respecting quoted strings and escapes."""
    depth = 0
    in_string = False
    escaped = False
    for pos in range(opening, len(source)):
        char = source[pos]
        if in_string:
            if escaped:
                escaped = False
            elif char == "\\":
                escaped = True
            elif char == '"':
                in_string = False
            continue
        if char == '"':
            in_string = True
        elif char == "{":
            depth += 1
        elif char == "}":
            depth -= 1
            if depth == 0:
                return source[opening:pos + 1]
    return None


def yt_text(value: object) -> str:
    """Read YouTube's simpleText/runs text shapes."""
    if isinstance(value, dict):
        if isinstance(value.get("simpleText"), str):
            return value["simpleText"].strip()
        runs = value.get("runs") or []
        return "".join(str(run.get("text") or "") for run in runs if isinstance(run, dict)).strip()
    return ""


def parse_yt_relative_time(value: str) -> float:
    """Convert common YouTube relative publication labels to an approximate timestamp."""
    text = (value or "").strip().lower()
    match = re.search(r"(\d+)\s*(second|minute|hour|day|week|month|year)s?\s*ago", text)
    if not match:
        return 0.0
    amount = int(match.group(1))
    unit = match.group(2)
    seconds = {
        "second": 1, "minute": 60, "hour": 3600, "day": 86400,
        "week": 604800, "month": 2592000, "year": 31536000,
    }[unit]
    return datetime.now(timezone.utc).timestamp() - amount * seconds


def fetch_youtube_community_posts() -> list[tuple[float, dict[str, str]]]:
    """Fetch public Community posts from Brhn Nysa's YouTube Posts tab."""
    channel_url = f"https://www.youtube.com/channel/{YOUTUBE_CHANNEL_ID}/community"
    request = urllib.request.Request(
        channel_url,
        headers={
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                          "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36",
            "Accept-Language": "en-US,en;q=0.9",
        },
    )
    with urllib.request.urlopen(request, timeout=35) as response:
        page = response.read().decode("utf-8", errors="replace")

    initial_match = re.search(r"(?:var\s+)?ytInitialData\s*=\s*", page)
    if not initial_match:
        initial_match = re.search(r'"ytInitialData"\s*:\s*', page)
    if not initial_match:
        raise RuntimeError("YouTube Community page did not expose ytInitialData")
    opening = page.find("{", initial_match.end())
    raw_json = extract_balanced_json(page, opening) if opening >= 0 else None
    if not raw_json:
        raise RuntimeError("Could not extract YouTube Community page data")
    data = json.loads(raw_json)

    threads: list[dict] = []
    def walk(node: object) -> None:
        if isinstance(node, dict):
            renderer = node.get("backstagePostThreadRenderer")
            if isinstance(renderer, dict):
                threads.append(renderer)
            for value in node.values():
                walk(value)
        elif isinstance(node, list):
            for value in node:
                walk(value)
    walk(data)

    posts: dict[str, tuple[float, dict[str, str]]] = {}
    for thread in threads:
        item = thread.get("post") if isinstance(thread.get("post"), dict) else thread
        post_id = str(item.get("postId") or thread.get("postId") or "").strip()
        if not post_id:
            continue
        content_text = yt_text(item.get("contentText"))
        published_text = yt_text(item.get("publishedTimeText"))
        attachment = item.get("backstageAttachment") or {}
        image_url = ""
        video_url = ""
        embed_url = ""
        # Community photos are exposed through backstageImageRenderer.
        def find_media(node: object) -> None:
            nonlocal image_url, video_url, embed_url
            if isinstance(node, dict):
                image_renderer = node.get("backstageImageRenderer")
                if isinstance(image_renderer, dict) and not image_url:
                    image = image_renderer.get("image") or {}
                    thumbnails = image.get("thumbnails") or []
                    if thumbnails:
                        image_url = str(thumbnails[-1].get("url") or "")
                video_renderer = node.get("videoRenderer") or node.get("backstageVideoRenderer")
                if isinstance(video_renderer, dict) and not video_url:
                    video_id = str(video_renderer.get("videoId") or "")
                    if video_id:
                        video_url = f"https://www.youtube.com/watch?v={video_id}"
                for value in node.values():
                    find_media(value)
            elif isinstance(node, list):
                for value in node:
                    find_media(value)
        find_media(attachment)
        if not content_text and not image_url and not video_url:
            continue
        timestamp = parse_yt_relative_time(published_text)
        date_label = datetime.fromtimestamp(timestamp, timezone.utc).strftime("%b %d, %Y").upper() if timestamp else published_text.upper()
        clean_text = re.sub(r"(?i)brhn\s*nysa", "Brhn Nysa", re.sub(r"\s+", " ", content_text)).strip()
        summary = clean_text[:227].rsplit(" ", 1)[0] + "…" if len(clean_text) > 230 else clean_text
        title = summary[:90] if summary else "Brhn Nysa on YouTube Community"
        post = {
            "title": title,
            "url": f"https://www.youtube.com/post/{post_id}",
            "published": date_label,
            "published_at": datetime.fromtimestamp(timestamp, timezone.utc).isoformat() if timestamp else "",
            "summary": summary,
            "source": "YouTube Community",
        }
        if image_url.startswith("https://"):
            post["image"] = image_url
        if video_url.startswith("https://"):
            post["video"] = video_url
        posts[post["url"]] = (timestamp, post)

    if not posts:
        raise RuntimeError("No readable public Community posts were found on the Posts tab")
    return sorted(posts.values(), key=lambda pair: pair[0], reverse=True)[:50]


def is_fake_event_video(post: dict[str, str]) -> bool:
    """Exclude only the four event videos confirmed as fake by the artist."""
    parsed = urlparse(str(post.get("url") or ""))
    host = (parsed.hostname or "").lower().removeprefix("www.")
    video_id = (parse_qs(parsed.query).get("v") or [""])[0]
    if host == "youtu.be":
        video_id = parsed.path.strip("/").split("/")[0]
    elif not video_id:
        parts = [part for part in parsed.path.split("/") if part]
        if len(parts) >= 2 and parts[0] in {"shorts", "live", "embed"}:
            video_id = parts[1]
    return video_id in {
        "0GCrbNI6ZSo",
        "g11NAe9KSV8",
        "lzGZ8x9WAXU",
        "ucRbAnwtlJc",
    }

def canonical_post_key(post: dict[str, str]) -> str:
    """Normalize URLs so one original post is shown only once."""
    raw_url = str(post.get("url") or "").strip()
    parsed = urlparse(raw_url)
    host = (parsed.hostname or "").lower().removeprefix("www.")
    path = parsed.path.rstrip("/")
    if host in {"youtube.com", "m.youtube.com", "youtu.be"}:
        video_id = ""
        if host == "youtu.be":
            video_id = path.lstrip("/").split("/")[0]
        else:
            video_id = (parse_qs(parsed.query).get("v") or [""])[0]
            if not video_id:
                parts = [part for part in path.split("/") if part]
                if len(parts) >= 2 and parts[0] in {"shorts", "live", "embed"}:
                    video_id = parts[1]
        if video_id:
            return f"youtube:{video_id}"
    # Remove tracking parameters while retaining meaningful post identifiers.
    query = [
        (key, value)
        for key, value in parse_qs(parsed.query, keep_blank_values=True).items()
        if not key.lower().startswith("utm_")
        and key.lower() not in {"fbclid", "gclid", "igshid", "si", "feature"}
    ]
    normalized_query = urllib.parse.urlencode(sorted(
        (key, value)
        for key, values in query
        for value in values
    ))
    return urllib.parse.urlunparse((parsed.scheme.lower(), host, path, "", normalized_query, ""))


def main() -> None:
    sortable: list[tuple[float, dict[str, str]]] = []
    cached_sources: set[str] = set()
    source_checked_at: dict[str, str] = {}
    source_attempted_at: dict[str, str] = {}
    previous_updated_at = ""
    previous_posts: list[dict[str, str]] = []
    if OUTPUT.exists():
        try:
            previous = json.loads(OUTPUT.read_text(encoding="utf-8"))
            source_checked_at = previous.get("source_checked_at", {}) if isinstance(previous.get("source_checked_at", {}), dict) else {}
            source_attempted_at = previous.get("source_attempted_at", {}) if isinstance(previous.get("source_attempted_at", {}), dict) else {}
            previous_updated_at = str(previous.get("updated_at", ""))
            previous_posts = [
                post for post in previous.get("posts", [])
                if isinstance(post, dict) and post.get("url") and not is_fake_event_video(post)
            ]
        except (OSError, json.JSONDecodeError, AttributeError):
            print("Could not read the previous news feed; continuing with live sources.")

    now = datetime.now(timezone.utc)
    for source, feed_url in FEEDS:
        # OpenRSS can rate-limit a failed Instagram/TikTok request. Record every
        # attempt, not only successful fetches, so the five-minute workflow
        # does not hammer a blocked feed on every run.
        retry_interval = 3600 if source in {"Instagram", "TikTok"} else 0
        previous_attempt = source_attempted_at.get(source, "") or previous_updated_at
        if retry_interval and previous_attempt:
            try:
                elapsed = (now - datetime.fromisoformat(previous_attempt.replace("Z", "+00:00"))).total_seconds()
            except (TypeError, ValueError):
                elapsed = retry_interval
            if elapsed < retry_interval:
                cached_sources.add(source)
                print(f"Skipping {source}: retry cooldown has about {int((retry_interval - elapsed) / 60)} minutes remaining.")
                continue

        interval = SOURCE_MIN_INTERVAL_SECONDS.get(source, 0)
        previous_check = source_checked_at.get(source, "")
        if interval and previous_check:
            try:
                elapsed = (now - datetime.fromisoformat(previous_check.replace("Z", "+00:00"))).total_seconds()
            except (TypeError, ValueError):
                elapsed = interval
            if elapsed < interval:
                cached_sources.add(source)
                print(f"Skipping {source}: next check in about {int((interval - elapsed) / 60)} minutes (rate-limit protection).")
                continue
        source_attempted_at[source] = now.isoformat()
        try:
            if source == "TikTok":
                feed_posts = fetch_tiktok_profile()
            else:
                feed_posts = fetch_feed(source, feed_url)
            if not feed_posts:
                raise RuntimeError("source returned no posts")
            accepted_posts = [post for _, post in feed_posts if not is_fake_event_video(post)]
            sortable.extend((timestamp, post) for timestamp, post in feed_posts if not is_fake_event_video(post))
            source_checked_at[source] = now.isoformat()
            print(f"Loaded {len(accepted_posts)} {source} posts (excluded {len(feed_posts) - len(accepted_posts)} confirmed fake videos)")
        except Exception as error:
            print(f"WARNING: Could not load {source}: {error}; omitting old posts so deleted content do not linger.")


    # Read the public Telegram channel preview. No bot token or approval is needed.
    telegram_source = "Telegram"
    previous_check = source_checked_at.get(telegram_source, "")
    telegram_interval = SOURCE_MIN_INTERVAL_SECONDS[telegram_source]
    should_check_telegram = True
    if previous_check:
        try:
            elapsed = (now - datetime.fromisoformat(previous_check.replace("Z", "+00:00"))).total_seconds()
            should_check_telegram = elapsed >= telegram_interval
        except (TypeError, ValueError):
            should_check_telegram = True
    if should_check_telegram:
        try:
            telegram_posts = fetch_telegram_channel()
            sortable.extend(telegram_posts)
            source_checked_at[telegram_source] = now.isoformat()
            print(f"Loaded {len(telegram_posts)} public Telegram posts")
        except Exception as error:
            print(f"WARNING: Could not load Telegram channel: {error}; omitting old posts so deleted content do not linger.")
    else:
        cached_sources.add(telegram_source)
        print("Skipping Telegram: refresh interval has not elapsed; retaining its last successful posts.")

    # Search public YouTube videos mentioning Brhn Nysa every 15 minutes.
    mention_source = "YouTube Mentions"
    mention_interval = SOURCE_MIN_INTERVAL_SECONDS[mention_source]
    previous_check = source_checked_at.get(mention_source, "")
    should_check_mentions = True
    if previous_check:
        try:
            elapsed = (now - datetime.fromisoformat(previous_check.replace("Z", "+00:00"))).total_seconds()
            should_check_mentions = elapsed >= mention_interval
        except (TypeError, ValueError):
            should_check_mentions = True
    if should_check_mentions:
        try:
            mention_posts = fetch_youtube_mentions()
            accepted_mentions = [(timestamp, post) for timestamp, post in mention_posts if not is_fake_event_video(post)]
            sortable.extend(accepted_mentions)
            source_checked_at[mention_source] = now.isoformat()
            print(f"Loaded {len(accepted_mentions)} public YouTube mention videos; excluded {len(mention_posts) - len(accepted_mentions)} confirmed fake videos")
        except Exception as error:
            print(f"WARNING: Could not load YouTube mentions: {error}; omitting old mentions so deleted content do not linger.")
    else:
        cached_sources.add(mention_source)
        print("Skipping YouTube Mentions: 15-minute refresh interval has not elapsed; retaining last successful mentions.")


    # Fetch Brhn Nysa's own YouTube Community Posts tab every 15 minutes.
    community_source = "YouTube Community"
    community_interval = 900
    previous_check = source_checked_at.get(community_source, "")
    should_check_community = True
    if previous_check:
        try:
            elapsed = (now - datetime.fromisoformat(previous_check.replace("Z", "+00:00"))).total_seconds()
            should_check_community = elapsed >= community_interval
        except (TypeError, ValueError):
            should_check_community = True
    if should_check_community:
        source_attempted_at[community_source] = now.isoformat()
        try:
            community_posts = fetch_youtube_community_posts()
            sortable.extend(community_posts)
            source_checked_at[community_source] = now.isoformat()
            print(f"Loaded {len(community_posts)} public YouTube Community posts")
        except Exception as error:
            print(f"WARNING: Could not load YouTube Community posts: {error}; omitting old Community posts so deleted content do not linger.")
    else:
        cached_sources.add(community_source)
        print("Skipping YouTube Community: 15-minute refresh interval has not elapsed; retaining last successful posts.")


    # Retain cached posts only while a source is intentionally inside its
    # rate-limit cooldown. Failed refreshes omit old posts so deleted content
    # cannot remain visible indefinitely.
    for post in previous_posts:
        if post.get("source") in cached_sources:
            try:
                timestamp = datetime.fromisoformat(
                    str(post.get("published_at", "")).replace("Z", "+00:00")
                ).timestamp()
            except (TypeError, ValueError, OverflowError):
                timestamp = 0.0
            sortable.append((timestamp, post))

    if not sortable:
        raise RuntimeError("No news feeds could be loaded and no previous posts are available")

    unique: dict[str, tuple[float, dict[str, str]]] = {}
    for timestamp, post in sortable:
        key = canonical_post_key(post)
        if not key:
            continue
        current = unique.get(key)
        # Keep the newest copy and its original-platform attribution.
        if current is None or timestamp >= current[0]:
            unique[key] = (timestamp, post)
    ordered = sorted(unique.values(), key=lambda pair: pair[0], reverse=True)
    posts = [post for _, post in ordered[:MAX_POSTS]]
    OUTPUT.parent.mkdir(parents=True, exist_ok=True)
    OUTPUT.write_text(
        json.dumps(
            {"sources": [url for _, url in FEEDS] + ["https://t.me/brhnnysa"],
             "source_checked_at": source_checked_at,
             "source_attempted_at": source_attempted_at,
             "updated_at": datetime.now(timezone.utc).isoformat(),
             "posts": posts},
            ensure_ascii=False,
            indent=2,
        ) + "\n",
        encoding="utf-8",
    )
    print(f"Saved {len(posts)} combined news posts from {len(FEEDS)} configured sources to {OUTPUT}")


if __name__ == "__main__":
    main()

# Keep scheduled YouTube mentions refresh triggerable after a stale-check reset.
