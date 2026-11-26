"""Web app: python -m uvicorn app:app --reload  ->  http://localhost:8000"""
import os
from pathlib import Path

from fastapi import FastAPI, HTTPException
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import FileResponse
from pydantic import BaseModel

import converter
import yt2spotify

app = FastAPI(title="Spotify to YouTube")
STATIC = Path(__file__).parent / "static"


class ConvertIn(BaseModel):
    url: str
    mode: str = "video"  # "video" = official music videos, "audio" = audio-only tracks


class LinksIn(BaseModel):
    video_ids: list[str]


@app.get("/")
def index():
    return FileResponse(STATIC / "index.html")


@app.post("/api/convert")
async def convert(body: ConvertIn):
    try:
        mode = "audio" if body.mode == "audio" else "video"
        return await run_in_threadpool(converter.convert, body.url, mode)
    except ValueError as e:
        raise HTTPException(400, str(e))
    except Exception as e:  # network/parse failures
        raise HTTPException(502, f"Something went wrong: {e}")


@app.get("/api/config")
def config():
    # Google OAuth client ID (public, safe to expose). Enables "Save to my YouTube".
    return {"google_client_id": os.getenv("GOOGLE_CLIENT_ID", ""),
            "spotify_ready": yt2spotify.spotify_configured()}


@app.post("/api/yt2spotify")
async def yt_to_spotify(body: ConvertIn):
    try:
        return await run_in_threadpool(yt2spotify.convert, body.url)
    except (ValueError, RuntimeError) as e:
        raise HTTPException(400, str(e))
    except Exception as e:
        raise HTTPException(502, f"Something went wrong: {e}")


@app.get("/api/spsearch")
async def sp_search(q: str):
    try:
        res = await run_in_threadpool(yt2spotify.spotify_search, q, 8)
    except RuntimeError as e:
        raise HTTPException(400, str(e))
    return [{"track_id": t["id"], "title": t["name"], "artists": ", ".join(a["name"] for a in t["artists"]),
             "duration_s": round(t.get("duration_ms", 0) / 1000)} for t in res]


@app.get("/api/search")
async def search(q: str, mode: str = "video"):
    """Alternatives so users can fix a wrong match."""
    if mode == "video":
        res = await run_in_threadpool(converter._yt_web_search, q)
    else:
        res = await run_in_threadpool(converter._yt.search, q, "songs", None, 6)
        res += await run_in_threadpool(converter._yt.search, q, "videos", None, 4)
    return [{"video_id": r["videoId"], "title": r.get("title"),
             "artists": ", ".join(a["name"] for a in r.get("artists") or []),
             "duration_s": r.get("duration_seconds")}
            for r in res if r.get("videoId")][:10]


@app.post("/api/links")
def links(body: LinksIn):
    return {"links": converter.youtube_links(body.video_ids)}
