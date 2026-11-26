"""Spotify playlist -> YouTube playlist converter (core logic, no web stuff).

Usage as a script:
    python converter.py https://open.spotify.com/playlist/<id>
"""
from __future__ import annotations

import base64
import json
import os
import re
import sys
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, asdict
from difflib import SequenceMatcher

import requests
from ytmusicapi import YTMusic

UA = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                    "(KHTML, like Gecko) Chrome/130.0 Safari/537.36"}
YT_LINK_LIMIT = 50  # watch_videos links accept about 50 ids each


@dataclass
class Track:
    title: str
    artists: str
    duration_s: int


@dataclass
class Match:
    track: Track
    video_id: str | None
    yt_title: str | None
    yt_artists: str | None
    yt_duration_s: int | None
    confidence: float  # 0..1


# ---------------------------------------------------------------- Spotify
def parse_spotify_url(url: str) -> tuple[str, str]:
    """Return (kind, id) from a Spotify URL/URI. kind is playlist|album|track."""
    m = re.search(r"(playlist|album|track)[/:]([A-Za-z0-9]{22})", url.strip())
    if not m:
        raise ValueError("That doesn't look like a Spotify playlist, album or track link.")
    return m.group(1), m.group(2)


def _spotify_api_tracks(kind: str, sid: str) -> tuple[str, list[Track]] | None:
    """Full track list via the official API, if keys are configured (handles >100 tracks)."""
    cid, secret = os.getenv("SPOTIFY_CLIENT_ID"), os.getenv("SPOTIFY_CLIENT_SECRET")
    if not (cid and secret):
        return None
    auth = base64.b64encode(f"{cid}:{secret}".encode()).decode()
    tok = requests.post("https://accounts.spotify.com/api/token",
                        data={"grant_type": "client_credentials"},
                        headers={"Authorization": f"Basic {auth}"}, timeout=15)
    tok.raise_for_status()
    h = {"Authorization": f"Bearer {tok.json()['access_token']}"}
    base = f"https://api.spotify.com/v1/{kind}s/{sid}"
    meta = requests.get(base, headers=h, timeout=15)
    if meta.status_code != 200:
        return None  # e.g. editorial playlist blocked for new apps -> fall back to embed
    meta = meta.json()
    if kind == "track":
        return meta["name"], [_api_track(meta)]
    tracks: list[Track] = []
    url = f"{base}/tracks?limit=100" if kind == "playlist" else f"{base}/tracks?limit=50"
    while url:
        page = requests.get(url, headers=h, timeout=15).json()
        for it in page.get("items", []):
            t = it.get("track", it) if kind == "playlist" else it
            if t and t.get("name"):
                tracks.append(_api_track(t))
        url = page.get("next")
    return meta["name"], tracks


def _api_track(t: dict) -> Track:
    return Track(t["name"], ", ".join(a["name"] for a in t.get("artists", [])),
                 round(t.get("duration_ms", 0) / 1000))


def _spotify_embed_tracks(kind: str, sid: str) -> tuple[str, list[Track]]:
    """No-key method: read the public embed page (may cap around 100 tracks)."""
    r = requests.get(f"https://open.spotify.com/embed/{kind}/{sid}", headers=UA, timeout=15)
    r.raise_for_status()
    m = re.search(r'<script id="__NEXT_DATA__" type="application/json">(.*?)</script>', r.text, re.S)
    if not m:
        raise RuntimeError("Couldn't read that Spotify link (is the playlist public?).")
    ent = json.loads(m.group(1))["props"]["pageProps"]["state"]["data"]["entity"]
    items = ent.get("trackList") or [{"title": ent.get("title") or ent.get("name"),
                                      "subtitle": ", ".join(a["name"] for a in ent.get("artists", [])),
                                      "duration": ent.get("duration", 0)}]
    tracks = [Track(i["title"], i.get("subtitle", "").replace(" ", " "),
                    round(i.get("duration", 0) / 1000)) for i in items if i.get("title")]
    return ent.get("name") or ent.get("title", "Spotify playlist"), tracks


def get_spotify_tracks(url: str) -> tuple[str, list[Track]]:
    kind, sid = parse_spotify_url(url)
    try:
        got = _spotify_api_tracks(kind, sid)
    except requests.RequestException:
        got = None
    return got or _spotify_embed_tracks(kind, sid)


# ---------------------------------------------------------------- YouTube
_yt = YTMusic()
_NOISE = re.compile(r"\s*[\(\[](feat\.?|ft\.?|with|from|remaster|official)[^\)\]]*[\)\]]", re.I)


def _clean(s: str) -> str:
    return re.sub(r"\s+", " ", _NOISE.sub("", s)).strip().lower()


def _score(track: Track, res: dict) -> float:
    title_sim = SequenceMatcher(None, _clean(track.title), _clean(res.get("title", ""))).ratio()
    res_artists = " ".join(a["name"] for a in res.get("artists") or []).lower()
    first_artist = track.artists.split(",")[0].strip().lower()
    artist_ok = 1.0 if first_artist and first_artist in res_artists else \
        SequenceMatcher(None, track.artists.lower(), res_artists).ratio()
    dur = res.get("duration_seconds")
    dur_score = 0.5 if not dur or not track.duration_s else max(0.0, 1 - abs(dur - track.duration_s) / 30)
    return round(0.45 * title_sim + 0.35 * artist_ok + 0.20 * dur_score, 3)


# ---- video mode: regular YouTube search, prefers official music videos
_BAD_WORDS = {"lyric": .12, "lyrics": .12, "lyrical": .12, "cover": .5, "slowed": .5, "reverb": .5,
              "lofi": .4, "lo-fi": .4, "8d": .5, "karaoke": .6, "instrumental": .5, "mashup": .5,
              "unplugged": .35, "live": .3, "concert": .35, "sad version": .4, "status": .5,
              "ringtone": .6, "remix": .35, "reaction": .6, "dance cover": .6, "piano": .4,
              "guitar": .4, "edit": .2, "#shorts": .6, "teaser": .4, "jukebox": .6, "nonstop": .6,
              "audio": .12, "visualiser": .05, "visualizer": .05, "sub": .4, "subtitles": .4,
              "alt yazılı": .5, "türkçe": .5, "español": .4, "translation": .4, "whatsapp": .5,
              "ऑडियो": .12, "लिरिकल": .12, "लयात्मक": .12, "vocals only": .5, "acapella": .5,
              "a cappella": .5, "without music": .5, "female version": .3, "male version": .3}
_GOOD = re.compile(r"official|full video|music video|video song|full song|वीडियो", re.I)


def _yt_web_search(query: str) -> list[dict]:
    """Scrape youtube.com search results (videos only)."""
    for _ in range(3):  # YouTube sometimes serves a different layout; retry
        try:
            h = requests.get("https://www.youtube.com/results",
                             params={"search_query": query, "sp": "EgIQAQ==", "hl": "en", "gl": "US"},
                             headers={**UA, "Accept-Language": "en-US,en"},
                             cookies={"CONSENT": "YES+1"}, timeout=15).text
            i = h.index("var ytInitialData = ") + len("var ytInitialData = ")
            data = json.JSONDecoder().raw_decode(h, i)[0]
        except (requests.RequestException, ValueError):
            continue
        found: list[dict] = []

        def walk(o):
            if isinstance(o, dict):
                if "videoRenderer" in o:
                    found.append(o["videoRenderer"])
                    return
                for v in o.values():
                    walk(v)
            elif isinstance(o, list):
                for v in o:
                    walk(v)
        walk(data)
        if found:
            return [_parse_video(v) for v in found[:10]]
    return []


def _parse_video(v: dict) -> dict:
    length = v.get("lengthText", {}).get("simpleText", "")
    secs = 0
    for part in length.split(":"):
        secs = secs * 60 + int(part) if part.isdigit() else secs
    views = re.sub(r"\D", "", v.get("viewCountText", {}).get("simpleText", "") or "0") or "0"
    badges = [b.get("metadataBadgeRenderer", {}).get("style", "") for b in v.get("ownerBadges", [])]
    return {"videoId": v["videoId"],
            "title": "".join(r["text"] for r in v["title"]["runs"]),
            "artists": [{"name": v.get("ownerText", {}).get("runs", [{}])[0].get("text", "")}],
            "duration_seconds": secs or None,
            "views": int(views),
            "verified": any("VERIFIED" in b for b in badges)}


def _video_score(track: Track, res: dict) -> float:
    import math
    want = _clean(re.split(r" - |\(|\|", track.title)[0])
    got = res["title"].lower()
    segments = [s.strip() for s in got.split("|")]
    latin = sum(ch.isascii() for ch in segments[0] if ch.isalpha()) / max(1, sum(ch.isalpha() for ch in segments[0]))
    if want and want in segments[0]:
        title_s = 1.0                       # song name leads the title
    elif latin < 0.5 and res.get("verified"):
        title_s = 0.75                      # title in another script (e.g. Hindi) from an official channel
    elif want and any(want in s for s in segments[1:]):
        title_s = 0.45                      # probably a film/album name -> different song
    else:
        title_s = 0.6 * SequenceMatcher(None, want, segments[0][:len(want) + 10]).ratio()
    hay = got + " " + res["artists"][0]["name"].lower()
    names = [a.strip().lower() for a in track.artists.split(",") if a.strip()]
    film = re.search(r'from\s+[“"]([^”"]+)', track.title, re.I)
    if film:
        names.append(film.group(1).lower())
    artist_s = 1.0 if any(n in hay for n in names) else 0.0
    pop = min(1.0, math.log10(res.get("views", 0) + 1) / 9)
    dur, want_d = res.get("duration_seconds"), track.duration_s
    dur_s = 0.5 if not dur or not want_d else max(0.0, 1 - max(0, abs(dur - want_d) - 45) / 90)
    orig = track.title.lower()
    penalty = sum(p for w, p in _BAD_WORDS.items() if re.search(rf"(?<!\w){re.escape(w)}(?!\w)", got)
                  and w not in orig)
    score = (0.35 * title_s + 0.1 * artist_s + 0.2 * pop + 0.15 * res.get("verified", False)
             + 0.1 * dur_s + 0.1 * bool(_GOOD.search(got)) - penalty)
    return round(max(0.0, min(1.0, score)), 3)


def _find_video(track: Track) -> Match:
    first = track.artists.split(",")[0]
    cands = _yt_web_search(f"{_clean(track.title)} {first} official video")
    if not cands:  # fall back to YouTube Music's video search
        return _find_audio(track, filters=("videos", "songs"))
    best = max(cands, key=lambda r: _video_score(track, r))
    return Match(track, best["videoId"], best["title"], best["artists"][0]["name"],
                 best.get("duration_seconds"), _video_score(track, best))


def find_on_youtube(track: Track, mode: str = "video") -> Match:
    return _find_video(track) if mode == "video" else _find_audio(track)


def _find_audio(track: Track, filters=("songs", "videos")) -> Match:
    query = f"{_clean(track.title)} {track.artists.split(',')[0]}"
    candidates = []
    for flt in filters:
        try:
            candidates += [r for r in _yt.search(query, filter=flt, limit=5)[:5] if r.get("videoId")]
        except Exception:
            pass
    if not candidates:
        return Match(track, None, None, None, None, 0.0)
    best = max(candidates, key=lambda r: _score(track, r))
    return Match(track, best["videoId"], best.get("title"),
                 ", ".join(a["name"] for a in best.get("artists") or []),
                 best.get("duration_seconds"), _score(track, best))


def match_all(tracks: list[Track], mode: str = "video", workers: int = 8) -> list[Match]:
    with ThreadPoolExecutor(workers) as pool:
        return list(pool.map(lambda t: find_on_youtube(t, mode), tracks))


def youtube_links(video_ids: list[str]) -> list[str]:
    """Instant YouTube playlists (no login needed), 50 videos per link."""
    ids = [v for v in video_ids if v]
    return ["https://www.youtube.com/watch_videos?video_ids=" + ",".join(ids[i:i + YT_LINK_LIMIT])
            for i in range(0, len(ids), YT_LINK_LIMIT)]


def convert(url: str, mode: str = "video") -> dict:
    name, tracks = get_spotify_tracks(url)
    matches = match_all(tracks, mode)
    return {"name": name, "mode": mode,
            "matches": [asdict(m) for m in matches],
            "links": youtube_links([m.video_id for m in matches])}


if __name__ == "__main__":
    if len(sys.argv) < 2:
        sys.exit("usage: python converter.py <spotify playlist url>")
    out = convert(sys.argv[1], sys.argv[2] if len(sys.argv) > 2 else "video")
    print(f"\n{out['name']}  ({len(out['matches'])} tracks)\n")
    for m in out["matches"]:
        t = m["track"]
        flag = "  " if m["confidence"] >= 0.7 else "? "
        print(f"{flag}{t['title']} - {t['artists']}\n    -> {m['yt_title']} - {m['yt_artists']} "
              f"({m['confidence']:.2f})")
    print("\nYouTube playlist link(s):")
    for link in out["links"]:
        print(" ", link)
