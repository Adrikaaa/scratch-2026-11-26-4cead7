"""YouTube playlist -> Spotify tracks.

Needs SPOTIFY_CLIENT_ID / SPOTIFY_CLIENT_SECRET (free, developer.spotify.com) for Spotify search.
Usage:  python yt2spotify.py https://www.youtube.com/playlist?list=<id>
"""
from __future__ import annotations

import base64
import os
import re
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict, dataclass
from difflib import SequenceMatcher

import requests

from converter import _yt

# words that describe the upload, not the song
_JUNK = re.compile(
    r"\b(official|full|video|song|songs|audio|lyrics?|lyrical|hd|4k|8k|hq|remastered|music|"
    r"slowed|reverb|lofi|lo-fi|8d|title track|from|feat\.?|ft\.?|with|new|latest|hit)\b", re.I)


@dataclass
class YTItem:
    video_id: str
    raw_title: str
    duration_s: int | None
    song: str          # cleaned song name (via YouTube Music when possible)
    artists: str


@dataclass
class SpMatch:
    item: YTItem
    track_id: str | None
    sp_title: str | None
    sp_artists: str | None
    sp_duration_s: int | None
    confidence: float


# ---------------------------------------------------------------- YouTube side
def parse_youtube_url(url: str) -> str:
    m = re.search(r"[?&]list=([\w-]+)", url) or re.fullmatch(r"\s*((?:PL|OLAK|RD|LL|FL|UU)[\w-]+)\s*", url)
    if not m:
        raise ValueError("That doesn't look like a YouTube playlist link (it needs ?list=…).")
    return m.group(1)


def get_youtube_tracks(url: str) -> tuple[str, list[dict]]:
    pid = parse_youtube_url(url)
    try:
        pl = _yt.get_playlist(pid, limit=None)
    except Exception as e:
        raise RuntimeError("Couldn't read that YouTube playlist (is it public or unlisted?).") from e
    return pl.get("title") or "YouTube playlist", [t for t in pl.get("tracks", []) if t.get("videoId")]


def _rough_query(title: str) -> str:
    t = re.sub(r"[\(\[][^\)\]]*[\)\]]", " ", title)        # drop (…) and […]
    t = t.split("|")[0]                                     # first part before |
    t = re.sub(r"[\"'“”#@:]", " ", t)
    t = _JUNK.sub(" ", t)
    return re.sub(r"\s+", " ", t).strip(" -,")


def identify(t: dict) -> YTItem:
    """Turn a messy YouTube video into (song, artists)."""
    raw = t.get("title", "")
    vtype = t.get("videoType") or ""
    artists = ", ".join(a["name"] for a in t.get("artists") or [] if not re.match(r"\w{3} \d", a["name"]))
    dur = t.get("duration_seconds")
    if dur and dur > 15 * 60:                      # jukebox / compilation, not one song
        return YTItem(t["videoId"], raw, dur, "", "")
    if vtype == "MUSIC_VIDEO_TYPE_ATV":            # already a clean YouTube Music song
        return YTItem(t["videoId"], raw, dur, raw, artists)
    query = _rough_query(raw) or raw
    try:
        res = _yt.search(query, filter="songs", limit=3)[:3]
    except Exception:
        res = []
    best, best_s = None, 0.0
    for r in res:
        s = SequenceMatcher(None, _norm(r.get("title", "")), _norm(query)).ratio()
        if _norm(r.get("title", "")) and _norm(r.get("title", "")) in _norm(raw):
            s = max(s, 0.9)
        if s > best_s:
            best, best_s = r, s
    if best and best_s >= 0.75:
        return YTItem(t["videoId"], raw, dur, best["title"],
                      ", ".join(a["name"] for a in best.get("artists") or []))
    return YTItem(t["videoId"], raw, dur, query, "")


# ---------------------------------------------------------------- Spotify side
_tok = {"value": None, "exp": 0.0}
_tok_lock = threading.Lock()


def spotify_configured() -> bool:
    return bool(os.getenv("SPOTIFY_CLIENT_ID") and os.getenv("SPOTIFY_CLIENT_SECRET"))


def _token() -> str:
    with _tok_lock:
        if _tok["value"] and time.time() < _tok["exp"] - 60:
            return _tok["value"]
        cid, secret = os.getenv("SPOTIFY_CLIENT_ID"), os.getenv("SPOTIFY_CLIENT_SECRET")
        if not (cid and secret):
            raise RuntimeError("Spotify search isn't set up on this server (needs SPOTIFY_CLIENT_ID "
                               "and SPOTIFY_CLIENT_SECRET).")
        auth = base64.b64encode(f"{cid}:{secret}".encode()).decode()
        r = requests.post("https://accounts.spotify.com/api/token", data={"grant_type": "client_credentials"},
                          headers={"Authorization": f"Basic {auth}"}, timeout=15)
        if r.status_code != 200:
            raise RuntimeError("Spotify rejected the client ID/secret.")
        _tok.update(value=r.json()["access_token"], exp=time.time() + r.json().get("expires_in", 3600))
        return _tok["value"]


def spotify_search(q: str, limit: int = 8) -> list[dict]:
    for attempt in range(4):
        r = requests.get("https://api.spotify.com/v1/search",
                         params={"q": q, "type": "track", "limit": limit},
                         headers={"Authorization": f"Bearer {_token()}"}, timeout=15)
        if r.status_code == 429:                       # rate limited: wait as told
            time.sleep(min(10, int(r.headers.get("Retry-After", 2))) + attempt)
            continue
        r.raise_for_status()
        return r.json().get("tracks", {}).get("items", [])
    return []


def _norm(s: str) -> str:
    s = re.sub(r"[\(\[][^\)\]]*[\)\]]|-.*$", "", s.lower())
    return re.sub(r"[^\w\s]", "", s).strip()


def _score(item: YTItem, tr: dict) -> float:
    title_s = SequenceMatcher(None, _norm(item.song), _norm(tr["name"])).ratio()
    if _norm(tr["name"]) and _norm(tr["name"]) in _norm(item.raw_title):
        title_s = max(title_s, 0.9)
    sp_artists = " ".join(a["name"].lower() for a in tr["artists"])
    names = [a.strip().lower() for a in item.artists.split(",") if a.strip()]
    if names:
        artist_s = 1.0 if any(n in sp_artists or n in item.raw_title.lower() for n in names) else 0.0
    else:  # no artist known: check if Spotify's artist appears in the video title
        artist_s = 1.0 if any(a["name"].lower() in item.raw_title.lower() for a in tr["artists"]) else 0.4
    d = round(tr.get("duration_ms", 0) / 1000)
    dur_s = 0.5 if not item.duration_s or not d else max(0.0, 1 - max(0, abs(d - item.duration_s) - 20) / 120)
    pop = tr.get("popularity", 0) / 100
    return round(0.5 * title_s + 0.3 * artist_s + 0.1 * dur_s + 0.1 * pop, 3)


def find_on_spotify(item: YTItem) -> SpMatch:
    if not item.song:  # compilation video
        return SpMatch(item, None, None, None, None, 0.0)
    first = item.artists.split(",")[0].strip()
    queries = [f'track:"{item.song}" artist:"{first}"' if first else None, f"{item.song} {first}".strip()]
    cands: dict[str, dict] = {}
    for q in filter(None, queries):
        for tr in spotify_search(q):
            cands.setdefault(tr["id"], tr)
        if cands and max(_score(item, c) for c in cands.values()) >= 0.85:
            break
    if not cands:
        return SpMatch(item, None, None, None, None, 0.0)
    best = max(cands.values(), key=lambda tr: _score(item, tr))
    return SpMatch(item, best["id"], best["name"], ", ".join(a["name"] for a in best["artists"]),
                   round(best.get("duration_ms", 0) / 1000), _score(item, best))


def convert(url: str) -> dict:
    if not spotify_configured():
        raise RuntimeError("Spotify search isn't set up on this server yet (needs SPOTIFY_CLIENT_ID "
                           "and SPOTIFY_CLIENT_SECRET).")
    _token()  # fail fast on bad keys
    name, raw = get_youtube_tracks(url)
    with ThreadPoolExecutor(6) as pool:
        items = list(pool.map(identify, raw))
        matches = list(pool.map(find_on_spotify, items))
    return {"name": name, "matches": [asdict(m) for m in matches]}


if __name__ == "__main__":
    if len(sys.argv) < 2:
        sys.exit("usage: python yt2spotify.py <youtube playlist url>")
    out = convert(sys.argv[1])
    print(f"\n{out['name']}  ({len(out['matches'])} videos)\n")
    for m in out["matches"]:
        flag = "  " if m["confidence"] >= 0.7 else "? "
        print(f"{flag}{m['item']['raw_title'][:70]}\n    [{m['item']['song']} / {m['item']['artists']}]"
              f" -> {m['sp_title']} - {m['sp_artists']} ({m['confidence']:.2f})")
    ids = [m["track_id"] for m in out["matches"] if m["track_id"]]
    print("\nPaste these into a Spotify playlist (desktop app, Ctrl+V):")
    print("\n".join(f"https://open.spotify.com/track/{i}" for i in ids))
