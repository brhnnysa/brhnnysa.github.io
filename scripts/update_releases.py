#!/usr/bin/env python3
"""Refresh Brhn Nysa releases from SoundCloud RSS and Apple's public catalogue."""
from __future__ import annotations

import json
import re
import xml.etree.ElementTree as ET
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from pathlib import Path
from time import time_ns

import requests

ROOT = Path(__file__).resolve().parents[1]
FEED = ROOT / "data" / "releases.json"
SOUNDCLOUD_RSS = "https://feeds.soundcloud.com/users/soundcloud:users:1559781363/sounds.rss"
APPLE_LOOKUP = "https://itunes.apple.com/lookup"
APPLE_ARTIST_ID = "6815074671"
HEADERS = {
    "User-Agent": "Mozilla/5.0 (compatible; BRHNNYSAReleaseBot/1.0; +https://brhnnysa.com/)",
    "Cache-Control": "no-cache, no-store, max-age=0",
    "Pragma": "no-cache",
}
PROFILE_LINKS = {
    "audiomack": "https://audiomack.com/brhnnysa",
    "boomplay": "https://www.boomplay.com/artists/EQJZtA_A5BuhoOCxLVWDxWpn",
    "mdundo": "https://play.mdundo.com/artist/717441/Brhn-Nysa",
    "genius": "https://genius.com/Brhn-nysa",
}


def release_key(title: str) -> str:
    return re.sub(r"[^a-z0-9]+", " ", str(title or "").lower()).strip()


def child_text(element: ET.Element, name: str) -> str:
    for child in element:
        if child.tag.rsplit("}", 1)[-1].lower() == name.lower():
            return (child.text or "").strip()
    return ""


def soundcloud_releases() -> list[dict]:
    response = requests.get(
        SOUNDCLOUD_RSS,
        params={"_": time_ns()},
        headers=HEADERS,
        timeout=30,
    )
    response.raise_for_status()
    root = ET.fromstring(response.content)
    channel = next((node for node in root.iter() if node.tag.rsplit("}", 1)[-1].lower() == "channel"), root)
    items = [node for node in channel if node.tag.rsplit("}", 1)[-1].lower() == "item"]
    releases = []
    seen = set()

    for item in items:
        title = child_text(item, "title")
        link = child_text(item, "link")
        guid = child_text(item, "guid")
        if not title or not link:
            continue
        link = link.strip()
        if link in seen:
            continue
        seen.add(link)

        published = child_text(item, "pubDate")
        release_date = ""
        if published:
            try:
                parsed = parsedate_to_datetime(published)
                if parsed.tzinfo is None:
                    parsed = parsed.replace(tzinfo=timezone.utc)
                release_date = parsed.date().isoformat()
            except (TypeError, ValueError, OverflowError):
                pass

        artwork = ""
        for node in item.iter():
            if node.tag.rsplit("}", 1)[-1].lower() in {"image", "thumbnail"}:
                artwork = node.attrib.get("href") or node.attrib.get("url") or ""
                if artwork:
                    break
        if not artwork:
            match = re.search(r'<img[^>]+src=["\']([^"\']+)["\']', child_text(item, "description"), re.I)
            if match:
                artwork = match.group(1)

        clean_title = re.sub(r"\s+by\s+BRHN\s+NYSA\s*$", "", title, flags=re.I).strip()
        # Playlists are collections, not individual music releases.
        if re.search(r"\bplaylist\b", clean_title, flags=re.I):
            print(f"Skipping SoundCloud playlist: {clean_title}")
            continue
        releases.append({
            "id": guid or link.rstrip("/").split("/")[-1],
            "title": clean_title or title,
            "artist": "Brhn Nysa",
            "releaseDate": release_date,
            "artwork": artwork,
            "links": {"soundcloud": link, **PROFILE_LINKS},
        })

    if not releases:
        raise RuntimeError("SoundCloud RSS returned no public tracks; keeping the existing releases feed.")
    releases.sort(key=lambda song: song.get("releaseDate") or "", reverse=True)
    print(f"SoundCloud RSS returned {len(releases)} public tracks.")
    return releases


def apple_releases() -> list[dict]:
    """Fetch Apple's public catalogue independently of whether fans visit the site."""
    response = requests.get(
        APPLE_LOOKUP,
        params={"id": APPLE_ARTIST_ID, "entity": "song", "limit": 200, "country": "ng"},
        headers=HEADERS,
        timeout=30,
    )
    response.raise_for_status()
    payload = response.json()
    tracks = []
    for item in payload.get("results", []):
        if item.get("wrapperType") != "track" or not item.get("trackName") or not item.get("releaseDate"):
            continue
        if str(item.get("artistName", "")).strip().lower() != "brhn nysa":
            continue
        tracks.append({
            "title": item["trackName"],
            "artist": "Brhn Nysa",
            "album": item.get("collectionName", ""),
            "releaseDate": str(item["releaseDate"])[:10],
            "artwork": item.get("artworkUrl100", ""),
            "appleMusic": item.get("trackViewUrl", ""),
            "trackId": item.get("trackId"),
        })
    print(f"Apple catalogue returned {len(tracks)} Brhn Nysa tracks.")
    return tracks


def merge_catalogues(soundcloud: list[dict], apple: list[dict]) -> list[dict]:
    apple_by_key = {release_key(track["title"]): track for track in apple}
    sc_keys = set()
    leals_index = next(
        (i for i, song in enumerate(soundcloud) if release_key(song.get("title")) == "leals talk"),
        -1,
    )
    merged = []
    for index, song in enumerate(soundcloud):
        key = release_key(song.get("title"))
        sc_keys.add(key)
        track = apple_by_key.get(key)
        # Apple is authoritative whenever it lists the track. If it does not,
        # retain SoundCloud's publication date during the 7-day catalogue wait
        # and keep that SoundCloud date afterward for independent releases.
        if track:
            song = {
                **song,
                "releaseDate": track["releaseDate"],
                "dateSource": "apple",
                "appleReleaseDetails": track,
                "artwork": song.get("artwork") or track.get("artwork", ""),
                "links": {**song.get("links", {}), "applemusic": track.get("appleMusic", "")},
            }
        else:
            song = {**song, "dateSource": "soundcloud"}
        merged.append(song)

    leals_apple = apple_by_key.get("leals talk")
    leals_sc = next((s for s in soundcloud if release_key(s.get("title")) == "leals talk"), None)
    boundary = (leals_apple or {}).get("releaseDate") or (leals_sc or {}).get("releaseDate") or ""
    for track in apple:
        key = release_key(track["title"])
        if not key or key in sc_keys or not boundary or track["releaseDate"] < boundary:
            continue
        merged.append({
            "id": "apple:" + str(track.get("trackId") or key),
            "title": track["title"],
            "artist": "Brhn Nysa",
            "releaseDate": track["releaseDate"],
            "artwork": track.get("artwork", ""),
            "appleReleaseDetails": track,
            "links": {
                "applemusic": track.get("appleMusic") or "https://music.apple.com/us/artist/brhn-nysa/6815074671",
                **PROFILE_LINKS,
            },
        })
        sc_keys.add(key)

    merged.sort(key=lambda song: song.get("releaseDate") or "", reverse=True)
    return merged


def main():
    soundcloud = soundcloud_releases()
    try:
        apple = apple_releases()
    except (requests.RequestException, ValueError) as exc:
        print(f"Apple catalogue check failed; continuing with SoundCloud only: {exc}")
        apple = []

    releases = merge_catalogues(soundcloud, apple) if apple else soundcloud
    payload = {
        "artist": "Brhn Nysa",
        "source": "SoundCloud RSS + Apple Music catalogue",
        "sourceUrl": SOUNDCLOUD_RSS,
        "appleArtistId": APPLE_ARTIST_ID,
        "updatedAt": datetime.now(timezone.utc).isoformat(),
        "releases": releases,
    }
    FEED.parent.mkdir(parents=True, exist_ok=True)
    FEED.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(f"Updated release feed with {len(releases)} combined releases.")


if __name__ == "__main__":
    main()
