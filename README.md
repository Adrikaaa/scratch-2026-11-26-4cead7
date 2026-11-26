# Spotify → YouTube

Paste a public Spotify playlist / album / song link and get the same music as a YouTube playlist.
No API keys and no sign-in required.

## Run locally
```powershell
python -m venv .venv
.venv\Scripts\python -m pip install -r requirements.txt
.venv\Scripts\python -m uvicorn app:app --port 8000
```
Open http://localhost:8000

Command-line version: `.venv\Scripts\python converter.py <spotify link>`

## How it works
- **Spotify:** reads the public embed page (no keys). For playlists over ~100 songs, set
  `SPOTIFY_CLIENT_ID` / `SPOTIFY_CLIENT_SECRET` (free at developer.spotify.com) and the
  official API is used instead.
- **YouTube:** searches YouTube Music (via `ytmusicapi`, no quota) and scores matches by title,
  artist and duration.
- **Output:** `youtube.com/watch_videos?video_ids=…` links (50 songs each) that open as a playlist
  the user can save.

## Music videos vs audio
- **Music videos (default):** searches youtube.com and prefers official full videos from verified
  label channels (T-Series, Sony Music India, …); lyric videos, covers, slowed/reverb, live, etc. are down-ranked.
- **Audio only:** YouTube Music audio tracks.

## "Save full playlist to my YouTube" (no 50-song limit)
Quick links are capped at 50 songs by YouTube. To create one real playlist with every song:
1. console.cloud.google.com → new project → enable **YouTube Data API v3**.
2. OAuth consent screen → External → add scope `.../auth/youtube` → add yourself as a test user.
3. Credentials → Create **OAuth client ID** → Web application →
   Authorised JavaScript origins: `http://localhost:8000` (and your live site URL later).
4. Run with the client ID (no secret needed):
   ```powershell
   $env:GOOGLE_CLIENT_ID = "xxxx.apps.googleusercontent.com"
   .venv\Scripts\python -m uvicorn app:app --port 8000
   ```
Quota: 10,000 units/day free; each song added costs 50 → ~200 songs/day across all users.
Request a quota increase from Google once people use it.

## Files
- `converter.py` – all the logic
- `app.py` – FastAPI web server
- `static/index.html` – the page
