#!/usr/bin/env python3
"""
musicsync - keep a local music library in sync with a Spotify playlist.

Pipeline (one `run`):
  1. Read the playlist (Spotify Web API with a refresh token, or an Exportify CSV).
  2. Reconcile the SQLite state with what is really on disk; adopt files you already have.
  3. Soulseek pass via `sockseek` - FLAC only, at most N attempts per track, spaced >= min_gap_hours apart.
  4. spotdl fallback for tracks whose Soulseek attempts are used up (duration/version verified).
  5. Periodic Soulseek "upgrade" attempts for tracks that only have a lossy fallback copy.
  6. Failsafe "inbox": drop any file you legitimately own (Bandcamp purchase, CD rip...) into the inbox
     folder (or upload it in the web UI) and it is matched, verified and filed like everything else.
  7. Album art (embedded + folder cover) and ReplayGain loudness tags for every track.
  8. Optional lyrics script, then rebuild the .m3u8 in Spotify order + a missing-tracks report.

Every file is verified (readable, right codec, right duration, not a live/remix/karaoke
variant, decodes cleanly) in a staging dir BEFORE it is atomically moved into the library.
"""
from __future__ import annotations

import argparse
import base64
import csv
import fcntl
import json
import logging
import logging.handlers
import os
import re
import secrets
import shutil
import signal
import sqlite3
import subprocess
import sys
import time
import unicodedata
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from pathlib import Path
from types import SimpleNamespace

try:
    import tomllib
except ModuleNotFoundError:  # Python < 3.11
    import tomli as tomllib  # type: ignore

try:
    import mutagen
    from mutagen.flac import FLAC, Picture
    from mutagen.mp4 import MP4Cover, MP4FreeForm
except ModuleNotFoundError:
    sys.exit("missing dependency: apt install python3-mutagen   (or: pip install mutagen)")

log = logging.getLogger("musicsync")

AUDIO_EXTS = {".flac", ".m4a", ".mp3", ".opus", ".ogg", ".aac", ".wav"}
SPOTIFY_REDIRECT = "http://127.0.0.1:8888/callback"

DEFAULTS = {
    "paths": {
        "library": "", "staging": "", "inbox": "", "state_dir": "/var/lib/musicsync", "playlist_file": "",
        "sockseek": "sockseek", "spotdl": "spotdl", "lyrics_script": "",
    },
    "source": {"type": "spotify", "playlist_id": "", "client_id": "", "client_secret": "", "csv_path": ""},
    "discovery": {
        "enabled": False, "username": "",
        "playlists": ["weekly-exploration"],    # ListenBrainz created-for tags: weekly-exploration, daily-jams, weekly-jams
        "max_tracks": 30,
        "library": "", "playlist_file": "",     # defaults to <library>/../Discover and Discover/Discover.m3u8
    },
    "soulseek": {
        "username": "", "password": "",           # leave empty to use your existing sockseek.conf
        "max_attempts": 3, "min_gap_hours": 20, "max_tracks_per_run": 1000,
        "length_tol": 3, "run_timeout_minutes": 600,
        "concurrent_jobs": 2, "concurrent_searches": 1,
        "search_timeout_ms": 20000,               # 5s default hangs up before peers reply!
        "connect_timeout_ms": 30000,              # generous login timeout for high-latency links
        "use_daemon": True, "daemon_port": 5030,  # persistent connection for the batch
        "extra_args": ["--remove-ft"],
    },
    "fallback": {
        "enabled": True, "format": "m4a", "audio": ["youtube-music", "youtube"],
        "after_slsk_attempts": 1,   # grab a fallback copy right after the 1st Soulseek miss; Soulseek still retries to max_attempts
        "max_attempts": 5, "min_gap_hours": 20, "per_track_timeout_s": 300,
        "client_id": "", "client_secret": "", "extra_args": [],
    },
    "youtube": {
        "enabled": True, "format": "m4a", "max_diff_s": 8.0, "per_track_timeout_s": 300,
    },
    "upgrade": {"enabled": True, "every_days": 14, "max_attempts": 6},
    "hires_upgrade": {"enabled": False, "target_bit_depth": 24, "max_attempts": 3, "every_days": 7, "max_per_run": 40, "backup_days": 30},
    "verify": {"length_tol": 3, "suspect_delta": 1.5, "deep": True,
               "transcode_check": "warn", "transcode_drop_db": 35.0},   # transcode_check: off | warn | reject
    "art": {"enabled": True, "folder_cover": True, "musicbrainz_fallback": True, "timeout_s": 20, "max_tries": 5},
    "loudness": {"enabled": True, "target_lufs": -18.0, "max_per_run": 1000},
    "lyrics": {"enabled": True, "max_per_run": 1000, "throttle_s": 0.5},
    "web": {"host": "127.0.0.1", "port": 8686, "password": ""},
    "schedule": {"time": "03:30", "jitter_minutes": 10, "catch_up_hours": 26, "catch_up_delay_s": 60},
}

# Words that mark a *different recording*. A file is rejected if it contains one of these
# and the Spotify title/album does not.
VERSION_WORDS = [
    "live", "remix", "karaoke", "instrumental", "acoustic", "cover", "tribute", "demo",
    "slowed", "sped up", "speed up", "nightcore", "8d", "reverb", "mashup", "bootleg",
    "unplugged", "a cappella", "acapella", "medley", "radio edit", "extended",
]

SCHEMA = """
CREATE TABLE IF NOT EXISTS tracks (
  id TEXT PRIMARY KEY,
  position INTEGER NOT NULL,
  in_playlist INTEGER NOT NULL DEFAULT 1,
  title TEXT NOT NULL, artist TEXT NOT NULL, artists TEXT NOT NULL, album TEXT NOT NULL,
  duration_s REAL NOT NULL,
  status TEXT NOT NULL DEFAULT 'PENDING',   -- PENDING | COMPLETE_FLAC | COMPLETE_LOSSY | GAVE_UP
  slsk_attempts INTEGER NOT NULL DEFAULT 0,
  fallback_attempts INTEGER NOT NULL DEFAULT 0,
  upgrade_attempts INTEGER NOT NULL DEFAULT 0,
  next_attempt_at REAL NOT NULL DEFAULT 0,
  last_attempt_at REAL,
  last_reason TEXT,
  file_path TEXT, codec TEXT, source TEXT, verified_at REAL,
  added_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS track_lyrics (
  track_id TEXT PRIMARY KEY,
  status TEXT NOT NULL,                     -- VERIFIED | NOT_FOUND | NO_SYNCED | RETRY
  source TEXT,
  sync_type TEXT,
  lyrics_path TEXT,
  verified INTEGER NOT NULL DEFAULT 0,
  attempt_count INTEGER NOT NULL DEFAULT 0,
  last_attempt_at TEXT,
  next_attempt_at TEXT,
  provider_id TEXT,
  last_error TEXT,
  updated_at TEXT
);
"""


NEW_COLUMNS = {
    "art_url": "TEXT", "art_state": "TEXT", "art_tries": "INTEGER NOT NULL DEFAULT 0",
    "rg_done": "INTEGER NOT NULL DEFAULT 0", "lufs": "REAL",
    "bitrate_kbps": "INTEGER", "sample_rate": "INTEGER", "bit_depth": "INTEGER",
    "duration_delta": "REAL", "flags": "TEXT",
    "yt_attempted": "INTEGER NOT NULL DEFAULT 0",
    "hires_attempts": "INTEGER NOT NULL DEFAULT 0",
    "hires_done": "INTEGER NOT NULL DEFAULT 0",
    "origin": "TEXT NOT NULL DEFAULT 'main'",
}


# --------------------------------------------------------------------------- config
def _env_overrides(merged: dict) -> None:
    """MUSICSYNC__SECTION__KEY=value overrides the config file; MUSICSYNC__SECTION__KEY_FILE=/path reads the value
    from a file (Docker secrets). Lists accept JSON ('["a","b"]') or comma separated text."""
    for name, raw in os.environ.items():
        if not name.startswith("MUSICSYNC__"):
            continue
        parts = name[len("MUSICSYNC__"):].lower().split("__")
        if len(parts) != 2:
            continue
        sec, key = parts
        if key.endswith("_file") and key[:-5] in merged.get(sec, {}):
            key = key[:-5]
            raw = Path(raw).read_text().strip()
        if sec not in merged or key not in merged[sec]:
            print(f"warning: ignoring unknown setting {name}", file=sys.stderr)
            continue
        if raw == "" and merged[sec][key] not in ("", None) and not isinstance(merged[sec][key], (list, bool)):
            continue                                   # an empty env var must not wipe a configured value
        cur = merged[sec][key]
        if isinstance(cur, bool):
            val = raw.strip().lower() in ("1", "true", "yes", "on")
        elif isinstance(cur, int):
            val = int(raw)
        elif isinstance(cur, float):
            val = float(raw)
        elif isinstance(cur, list):
            val = json.loads(raw) if raw.strip().startswith("[") else [x.strip() for x in raw.split(",") if x.strip()]
        else:
            val = raw
        merged[sec][key] = val


def _apply_ui_settings(merged: dict) -> None:
    """Apply optional overrides saved from the Web UI (/data/ui_settings.json)."""
    state_dir = Path(merged["paths"].get("state_dir") or "/data")
    sf = state_dir / "ui_settings.json"
    if not sf.exists():
        return
    try:
        data = json.loads(sf.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return
    if not isinstance(data, dict):
        return
    pid = str(data.get("active_playlist_id") or "").strip()
    if pid and re.match(r"^[A-Za-z0-9]{10,40}$", pid):
        merged["source"]["playlist_id"] = pid
    p = data.get("paths") or {}
    if isinstance(p, dict):
        for k in ("library", "playlist_file", "inbox"):
            v = str(p.get(k) or "").strip()
            if v:
                merged["paths"][k] = v
    f = data.get("features") or {}
    if isinstance(f, dict):
        if "fallback_enabled" in f:
            merged["fallback"]["enabled"] = bool(f["fallback_enabled"])
        if "youtube_enabled" in f:
            merged["youtube"]["enabled"] = bool(f["youtube_enabled"])
        if "lyrics_enabled" in f:
            merged["lyrics"]["enabled"] = bool(f["lyrics_enabled"])
        if "art_mb_fallback" in f:
            merged["art"]["musicbrainz_fallback"] = bool(f["art_mb_fallback"])
        if "loudness_enabled" in f:
            merged["loudness"]["enabled"] = bool(f["loudness_enabled"])
        if "hires_upgrade_enabled" in f:
            merged["hires_upgrade"]["enabled"] = bool(f["hires_upgrade_enabled"])
        if "soulseek_max_attempts" in f:
            try:
                merged["soulseek"]["max_attempts"] = max(0, min(10, int(f["soulseek_max_attempts"])))
            except (TypeError, ValueError):
                pass
    disc = data.get("discovery") or {}
    if isinstance(disc, dict) and "discovery" in merged:
        if "enabled" in disc:
            merged["discovery"]["enabled"] = bool(disc["enabled"])
        if "username" in disc:
            merged["discovery"]["username"] = str(disc["username"] or "").strip()
        if isinstance(disc.get("playlists"), list) and disc["playlists"]:
            merged["discovery"]["playlists"] = [str(x).lower().strip() for x in disc["playlists"] if str(x).strip()]
        if "max_tracks" in disc:
            try:
                merged["discovery"]["max_tracks"] = max(1, min(100, int(disc["max_tracks"])))
            except (TypeError, ValueError):
                pass
        for k in ("library", "playlist_file"):
            v = str(disc.get(k) or "").strip()
            if v:
                merged["discovery"][k] = v


def load_config(path: str) -> SimpleNamespace:
    user = {}
    if Path(path).exists():
        with open(path, "rb") as f:
            user = tomllib.load(f)
    merged = {sec: {**vals, **user.get(sec, {})} for sec, vals in DEFAULTS.items()}
    _env_overrides(merged)
    _apply_ui_settings(merged)
    c = SimpleNamespace(**{k: SimpleNamespace(**v) for k, v in merged.items()})
    if not c.paths.library:
        sys.exit(f"config: [paths].library is required (config file: {path}, exists: {Path(path).exists()})")
    c.paths.library = Path(c.paths.library)
    c.paths.state_dir = Path(c.paths.state_dir)
    c.paths.staging = Path(c.paths.staging) if c.paths.staging else c.paths.library.parent / ".musicsync-staging"
    c.paths.inbox = Path(c.paths.inbox) if c.paths.inbox else c.paths.library.parent / "_inbox"
    c.paths.playlist_file = Path(c.paths.playlist_file) if c.paths.playlist_file else c.paths.library / "Playlist.m3u8"
    c.discovery.library = Path(c.discovery.library) if c.discovery.library else c.paths.library.parent / "Discover"
    c.discovery.playlist_file = (Path(c.discovery.playlist_file) if c.discovery.playlist_file
                                 else c.discovery.library / "Discover.m3u8")
    return c


def setup_logging(cfg, verbose: bool) -> None:
    cfg.paths.state_dir.mkdir(parents=True, exist_ok=True)
    fmt = logging.Formatter("%(asctime)s %(levelname)-7s %(message)s", "%Y-%m-%d %H:%M:%S")
    root = logging.getLogger()
    root.setLevel(logging.DEBUG if verbose else logging.INFO)
    sh = logging.StreamHandler(sys.stdout)
    sh.setFormatter(fmt)
    root.addHandler(sh)
    fh = logging.handlers.RotatingFileHandler(cfg.paths.state_dir / "musicsync.log", maxBytes=5_000_000, backupCount=5)
    fh.setFormatter(fmt)
    root.addHandler(fh)


# --------------------------------------------------------------------------- small helpers
def norm(s: str) -> str:
    s = unicodedata.normalize("NFKD", s or "")
    s = "".join(c for c in s if not unicodedata.combining(c))
    return re.sub(r"[^a-z0-9]+", " ", s.lower()).strip()


def strip_feat(s: str) -> str:
    return re.sub(r"\s*[\(\[]\s*(feat|ft|with)\b.*?[\)\]]", "", s or "", flags=re.I)


def safe(s: str, maxlen: int = 80) -> str:
    s = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", s or "").strip(" .")
    return s[:maxlen].rstrip(" .") or "_"


def atomic_write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(text, encoding="utf-8")
    os.replace(tmp, path)


def atomic_write_bytes(path: Path, data: bytes) -> None:
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_bytes(data)
    os.replace(tmp, path)


def atomic_move(src: Path, dst: Path) -> None:
    dst.parent.mkdir(parents=True, exist_ok=True)
    try:
        os.replace(src, dst)
    except OSError:  # different filesystem: copy beside the destination, then rename
        part = dst.with_name(dst.name + ".partial")
        shutil.copy2(src, part)
        os.replace(part, dst)
        src.unlink()


def run_cmd(cmd: list[str], logfile: Path, timeout: float, cwd: Path | None = None,
            on_tick=None, tick_interval_s: float = 60.0) -> tuple[int | None, bool]:
    """Run cmd, stream output to logfile. Returns (exit_code, timed_out). Kills the whole process group on timeout.
    Optional on_tick() runs roughly every tick_interval_s while the child is alive (used for live heartbeats)."""
    with open(logfile, "wb") as out:
        p = subprocess.Popen(cmd, stdout=out, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL,
                             cwd=str(cwd) if cwd else None, start_new_session=True)
        deadline = time.monotonic() + timeout
        next_tick = time.monotonic() + tick_interval_s
        while True:
            rc = p.poll()
            if rc is not None:
                return rc, False
            now_m = time.monotonic()
            if now_m >= deadline:
                os.killpg(p.pid, signal.SIGTERM)
                try:
                    p.wait(timeout=20)
                except subprocess.TimeoutExpired:
                    os.killpg(p.pid, signal.SIGKILL)
                    p.wait()
                return None, True
            if on_tick is not None and now_m >= next_tick:
                try:
                    on_tick()
                except Exception:  # noqa: BLE001
                    pass
                next_tick = now_m + tick_interval_s
            time.sleep(min(2.0, max(0.1, deadline - now_m)))


# --------------------------------------------------------------------------- database
def open_db(cfg) -> sqlite3.Connection:
    cfg.paths.state_dir.mkdir(parents=True, exist_ok=True)
    db = sqlite3.connect(cfg.paths.state_dir / "state.db")
    db.row_factory = sqlite3.Row
    db.execute("PRAGMA journal_mode=WAL")
    db.executescript(SCHEMA)
    have = {r["name"] for r in db.execute("PRAGMA table_info(tracks)")}
    for col, decl in NEW_COLUMNS.items():           # in-place upgrade of a v1 database
        if col not in have:
            db.execute(f"ALTER TABLE tracks ADD COLUMN {col} {decl}")
    db.execute("UPDATE tracks SET hires_done=1 WHERE status='COMPLETE_FLAC' AND COALESCE(bit_depth,0) >= ? AND hires_done=0",
               (cfg.hires_upgrade.target_bit_depth,))
    db.commit()
    return db


def sync_tracks(db, tracks: list[dict], now: float) -> None:
    with db:
        db.execute("UPDATE tracks SET in_playlist=0 WHERE origin='main'")
        seen = set()
        pos = 0
        for t in tracks:
            if t["id"] in seen:
                continue
            seen.add(t["id"])
            pos += 1
            db.execute(
                """INSERT INTO tracks(id,position,in_playlist,origin,title,artist,artists,album,duration_s,added_at,art_url)
                   VALUES(?,?,1,'main',?,?,?,?,?,?,?)
                   ON CONFLICT(id) DO UPDATE SET position=excluded.position, in_playlist=1, origin='main',
                     title=excluded.title, artist=excluded.artist, artists=excluded.artists, album=excluded.album,
                     duration_s=excluded.duration_s, art_url=COALESCE(excluded.art_url, tracks.art_url)""",
                (t["id"], pos, t["title"], t["artist"], t["artists"], t["album"], t["duration_s"], now, t.get("art_url")),
            )


def sync_discovery_tracks(db, tracks: list[dict], now: float) -> int:
    """Sync ListenBrainz discovery tracks under origin='discovery', skipping songs already in origin='main'."""
    main_keys = {
        (norm(r["artist"]), norm(r["title"]))
        for r in db.execute("SELECT artist, title FROM tracks WHERE origin='main'").fetchall()
    }
    added = 0
    with db:
        db.execute("UPDATE tracks SET in_playlist=0 WHERE origin='discovery'")
        seen = set()
        pos = 0
        for t in tracks:
            tid = t["id"]
            if tid in seen or (norm(t["artist"]), norm(t["title"])) in main_keys:
                continue
            seen.add(tid)
            pos += 1
            db.execute(
                """INSERT INTO tracks(id,position,in_playlist,origin,title,artist,artists,album,duration_s,added_at,art_url)
                   VALUES(?,?,1,'discovery',?,?,?,?,?,?,?)
                   ON CONFLICT(id) DO UPDATE SET position=excluded.position, in_playlist=1, title=excluded.title,
                     artist=excluded.artist, artists=excluded.artists, album=excluded.album, duration_s=excluded.duration_s,
                     art_url=COALESCE(excluded.art_url, tracks.art_url)""",
                (tid, pos, t["title"], t["artist"], t["artists"], t["album"], t["duration_s"], now, t.get("art_url")),
            )
            added += 1
    return added


# --------------------------------------------------------------------------- playlist sources
class SpotifyError(RuntimeError):
    pass


def _http_json(url, headers=None, data=None, timeout=30):
    req = urllib.request.Request(url, data=data, headers=headers or {})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.load(r)


def _token_path(cfg) -> Path:
    return cfg.paths.state_dir / "spotify_token.json"


def _write_secret(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        f.write(text)


def _basic(cfg) -> str:
    return base64.b64encode(f"{cfg.source.client_id}:{cfg.source.client_secret}".encode()).decode()


def spotify_access_token(cfg) -> str:
    p = _token_path(cfg)
    if not p.exists():
        raise SpotifyError("no Spotify token yet - run:  musicsync.py spotify-auth")
    tok = json.loads(p.read_text())
    if tok.get("expires_at", 0) > time.time() + 60:
        return tok["access_token"]
    body = urllib.parse.urlencode({"grant_type": "refresh_token", "refresh_token": tok["refresh_token"]}).encode()
    try:
        resp = _http_json("https://accounts.spotify.com/api/token",
                          {"Authorization": f"Basic {_basic(cfg)}", "Content-Type": "application/x-www-form-urlencoded"}, body)
    except urllib.error.HTTPError as e:
        raise SpotifyError(f"token refresh failed: HTTP {e.code} {e.read()[:200]!r}") from e
    tok["access_token"] = resp["access_token"]
    tok["expires_at"] = time.time() + resp.get("expires_in", 3600)
    if resp.get("refresh_token"):
        tok["refresh_token"] = resp["refresh_token"]
    _write_secret(p, json.dumps(tok))
    return tok["access_token"]


def _spotify_get(url: str, token: str) -> dict:
    last = None
    for attempt in range(5):
        try:
            return _http_json(url, {"Authorization": f"Bearer {token}"})
        except urllib.error.HTTPError as e:
            if e.code == 429:
                wait = int(e.headers.get("Retry-After", "5"))
                if wait > 120:
                    raise SpotifyError(f"rate limited by Spotify for {wait}s - will retry next run") from e
                time.sleep(wait + 1)
                continue
            if e.code == 403:
                raise SpotifyError(
                    "Spotify returned 403. Check that (1) the Spotify app's owner has an active Premium subscription "
                    "(required for the Personal tier), (2) this playlist is accessible to the account you logged in "
                    "with, and (3) you authorised playlist-read-private (re-run spotify-auth). Spotify changed these "
                    "rules several times in 2026; the latest is in its Web API changelog. No Premium? Set "
                    "SOURCE_TYPE=csv and use an Exportify export.") from e
            if e.code in (500, 502, 503, 504):
                time.sleep(2 * (attempt + 1))
                continue
            raise SpotifyError(f"HTTP {e.code} from {url}: {e.read()[:200]!r}") from e
        except urllib.error.URLError as e:
            last = e
            time.sleep(2 * (attempt + 1))
    raise SpotifyError(f"network problem talking to Spotify: {last}")


def fetch_spotify(cfg) -> list[dict]:
    token = spotify_access_token(cfg)
    pid = cfg.source.playlist_id
    if not pid:
        raise SpotifyError("[source].playlist_id is empty")
    url = f"https://api.spotify.com/v1/playlists/{pid}/items?limit=100&additional_types=track"
    out = []
    while url:
        try:
            page = _spotify_get(url, token)
        except SpotifyError as e:
            if "HTTP 404" in str(e) and "/items" in url:      # pre-2026 API fallback
                url = url.replace("/items?", "/tracks?")
                continue
            raise
        for it in page.get("items", []):
            t = it.get("item") or it.get("track")             # 'item' since Feb 2026, 'track' before
            if not t or t.get("type", "track") != "track" or t.get("is_local") or not t.get("id"):
                continue
            artists = [a["name"] for a in t.get("artists", [])]
            imgs = (t.get("album") or {}).get("images") or []
            out.append({"art_url": imgs[0]["url"] if imgs else None, "id": t["id"], "title": t["name"], "artist": artists[0] if artists else "Unknown",
                        "artists": ", ".join(artists) or "Unknown", "album": (t.get("album") or {}).get("name") or "Unknown",
                        "duration_s": t["duration_ms"] / 1000.0})
        url = page.get("next")
    return out


def fetch_csv(cfg) -> list[dict]:
    out = []
    with open(cfg.source.csv_path, newline="", encoding="utf-8-sig") as f:
        rd = csv.DictReader(f)
        cols = {(k or "").lower().strip(): k for k in (rd.fieldnames or [])}

        def col(*names):
            return next((cols[n] for n in names if n in cols), None)

        c_uri, c_name = col("track uri", "spotify uri", "uri", "track id", "id"), col("track name", "title", "name")
        c_art, c_alb = col("artist name(s)", "artist name", "artist", "artists"), col("album name", "album")
        c_dur = col("duration (ms)", "duration_ms", "duration")
        c_img = col("album image url", "image url", "cover url", "art url")
        if not (c_uri and c_name and c_art and c_dur):
            raise RuntimeError(f"CSV needs Track URI, Track Name, Artist Name(s), Duration (ms) columns; got {rd.fieldnames}")
        for row in rd:
            tid = re.split(r"[:/]", row[c_uri].strip().split("?")[0])[-1]
            if not tid:
                continue
            artists = [a.strip() for a in re.split(r"[;,]", row[c_art]) if a.strip()]
            out.append({"art_url": (row.get(c_img) or "").strip() or None if c_img else None,
                        "id": tid, "title": row[c_name].strip(), "artist": artists[0] if artists else "Unknown",
                        "artists": ", ".join(artists) or "Unknown", "album": (row.get(c_alb) or "Unknown").strip() if c_alb else "Unknown",
                        "duration_s": float(row[c_dur]) / 1000.0})
    return out


def _lb_playlist_matches(pl_obj: dict, wanted: set[str]) -> bool:
    """Match a ListenBrainz JSPF playlist object against wanted tags (e.g. 'weekly-exploration', 'daily-jams')."""
    if not wanted:
        return True
    ext = ((pl_obj.get("extension") or {}).get("https://listenbrainz.org/doc/jspf#playlist") or {})
    inner = ext.get("extension") or {}
    tags = {str(t).lower().strip() for t in (inner.get("tag") or [])}
    patch = str(((ext.get("additional_metadata") or {}).get("algorithm_metadata") or {}).get("source_patch") or "").lower().strip()
    title = str(pl_obj.get("title") or "").lower()
    for w in wanted:
        w_low = w.lower().strip()
        w_space = w_low.replace("-", " ")
        if w_low in tags or (patch and w_low in patch) or (w_space and w_space in title):
            return True
    return False


def _lb_parse_tracks(pl_obj: dict, max_tracks: int) -> list[dict]:
    import hashlib
    out = []
    for tr in (pl_obj.get("track") or []):
        title = str(tr.get("title") or "").strip()
        artist = str(tr.get("creator") or "").strip()
        dur_ms = tr.get("duration")
        if not title or not artist or not dur_ms:
            continue
        try:
            dur_s = float(dur_ms) / 1000.0
        except (TypeError, ValueError):
            continue
        if dur_s <= 0:
            continue
        mbid = ""
        for ident in (tr.get("identifier") or []):
            m = re.search(r"/recording/([0-9a-fA-F-]{36})", str(ident))
            if m:
                mbid = m.group(1).lower()
                break
        if not mbid:
            mbid = hashlib.sha1(f"{norm(artist)}|{norm(title)}".encode("utf-8")).hexdigest()[:12]
        album = str(tr.get("album") or "ListenBrainz Discover").strip() or "ListenBrainz Discover"
        out.append({
            "id": f"lb_{mbid}",
            "title": title,
            "artist": artist,
            "artists": artist,
            "album": album,
            "duration_s": dur_s,
            "art_url": None,
        })
        if len(out) >= max_tracks:
            break
    return out


def fetch_listenbrainz_discovery(cfg) -> list[dict]:
    """Fetch created-for recommendation playlists (e.g. Weekly Exploration) from ListenBrainz public JSPF API."""
    user = str(getattr(cfg.discovery, "username", "") or "").strip()
    if not user:
        return []
    wanted = {str(x).lower().strip() for x in (getattr(cfg.discovery, "playlists", None) or ["weekly-exploration"])}
    max_tracks = max(1, int(getattr(cfg.discovery, "max_tracks", 30) or 30))
    headers = {"User-Agent": "musicsync/2 (+https://github.com/satyamchanana/aaluchan-music)"}
    listing_url = f"https://api.listenbrainz.org/1/user/{urllib.parse.quote(user)}/playlists/createdfor?count=10"
    data = _http_json(listing_url, headers=headers, timeout=30)
    out: list[dict] = []
    seen_ids: set[str] = set()
    for item in (data.get("playlists") or []):
        pl = item.get("playlist") or {}
        if not _lb_playlist_matches(pl, wanted):
            continue
        mbid = item.get("playlist_mbid") or ""
        if not mbid:
            m = re.search(r"/playlist/([0-9a-fA-F-]{36})", str(pl.get("identifier") or ""))
            mbid = m.group(1) if m else ""
        if not mbid:
            continue
        full = _http_json(f"https://api.listenbrainz.org/1/playlist/{urllib.parse.quote(mbid)}", headers=headers, timeout=30)
        full_pl = full.get("playlist") or {}
        for tr in _lb_parse_tracks(full_pl, max_tracks - len(out)):
            if tr["id"] not in seen_ids:
                seen_ids.add(tr["id"])
                out.append(tr)
        if len(out) >= max_tracks:
            break
    return out


# --------------------------------------------------------------------------- verification
_TITLE_NOISE_RE = re.compile(
    r"\s*[\(\[]\s*(?:feat|ft|with|from|remaster(?:ed)?|deluxe|bonus|single|album|radio|explicit|clean|"
    r"taylor'?s\s+version|original\s+motion\s+picture|motion\s+picture|soundtrack|mono|stereo|"
    r"24[\s-]*bit|16[\s-]*bit|flac|hi[\s-]*res|\d{4}\s+remaster)[^)\]]*[\)\]]",
    re.I,
)
_TITLE_TAIL_RE = re.compile(
    r"\s*[-–—]\s*(?:\d{4}\s+remaster(?:ed)?|remaster(?:ed)?(?:\s+\d{4})?|from\s+[\"“'].*|single\s+version|"
    r"album\s+version|radio\s+edit|bonus\s+track|ultimate\s+mix|explicit|clean)\s*$",
    re.I,
)
_TRACKNUM_PREFIX_RE = re.compile(r"^\s*(?:\d{1,2}\s*[-–—.]\s*\d{1,2}|\d{1,3})\s*[-–—._)]+\s*")
_TRIVIAL_WORDS = {"the", "a", "an"}


def _core_title(s: str, is_filename: bool = False) -> str:
    s = s or ""
    if is_filename:
        s = _TRACKNUM_PREFIX_RE.sub("", s)
    s = strip_feat(s)
    prev = None
    while prev != s:
        prev = s
        s = _TITLE_NOISE_RE.sub("", s)
        s = _TITLE_TAIL_RE.sub("", s)
    return s.strip()


def _title_tokens(s: str) -> set[str]:
    s = unicodedata.normalize("NFKD", s or "").lower()
    s = "".join(c for c in s if unicodedata.category(c) != "Mn")
    toks = set(re.findall(r"[^\W_]+", s))
    core = toks - _TRIVIAL_WORDS
    return core or toks


def title_mismatch(expected_title: str, tag_title: str, fallback_stem: str = "") -> str | None:
    """Return a short reason if the candidate's title clearly doesn't match Spotify's title.
    Checks the embedded title tag when present (catches misnamed files like 'The Search' containing
    'When I Grow Up'); otherwise falls back to the peer/file stem. Unicode-safe."""
    exp_core = _core_title(expected_title)
    exp_toks = _title_tokens(exp_core)
    if not exp_toks:
        return None
    using_tag = bool((tag_title or "").strip())
    cand_raw = (tag_title or "").strip() if using_tag else (fallback_stem or "").strip()
    if not cand_raw:
        return None
    cand_core = _core_title(cand_raw, is_filename=not using_tag)
    # Ignore bare track-number stems (e.g. "01", "track 03") when there is no embedded title tag.
    if not using_tag and re.fullmatch(r"(?:track\s*)?\d{1,3}", cand_core.lower()):
        return None
    cand_toks = _title_tokens(cand_core)
    if not cand_toks:
        return None
    overlap = len(exp_toks & cand_toks) / len(exp_toks)
    if overlap >= 0.5:
        return None
    exp_main = re.sub(r"\s*[\(\[].*$", "", exp_core).strip() or exp_core
    main_toks = _title_tokens(exp_main)
    if main_toks and len(main_toks & cand_toks) / len(main_toks) >= 0.6:
        return None
    exp_flat = " ".join(re.findall(r"[^\W_]+", unicodedata.normalize("NFKD", exp_core).lower()))
    cand_flat = " ".join(re.findall(r"[^\W_]+", unicodedata.normalize("NFKD", cand_core).lower()))
    if len(exp_flat) >= 4 and exp_flat in cand_flat:
        return None
    # Mixed-script titles (e.g. Japanese + English subtitle): passing either script counts as a match.
    exp_non_ascii = {tok for tok in exp_toks if not tok.isascii()}
    exp_ascii = {tok for tok in exp_toks if tok.isascii()}
    if exp_non_ascii and exp_ascii:
        if len(exp_non_ascii & cand_toks) / len(exp_non_ascii) >= 0.5:
            return None
        if len(exp_ascii & cand_toks) / len(exp_ascii) >= 0.5:
            return None
    return f"title mismatch (got '{cand_raw[:60]}')"


def version_conflicts(spotify_title: str, spotify_album: str, *candidate_texts: str) -> list[str]:
    ref = f" {norm(spotify_title)} {norm(spotify_album)} "
    cand = f" {norm(' '.join(t for t in candidate_texts if t))} "
    return [w for w in VERSION_WORDS if f" {norm(w)} " in cand and f" {norm(w)} " not in ref]


def deep_decode_error(path: Path) -> str | None:
    ff = shutil.which("ffmpeg")
    if not ff:
        return None
    try:
        r = subprocess.run([ff, "-v", "error", "-nostdin", "-i", str(path), "-f", "null", "-"],
                           capture_output=True, text=True, timeout=300)
    except subprocess.TimeoutExpired:
        return "decode timed out"
    if r.returncode != 0 or r.stderr.strip():
        return (r.stderr.strip() or f"ffmpeg exit {r.returncode}")[:200]
    return None


@dataclass
class Verdict:
    ok: bool
    reason: str = ""
    codec: str = ""
    lossless: bool = False
    sample_rate: int = 0
    bit_depth: int = 0
    bitrate_kbps: int = 0
    delta: float = 0.0
    flags: str = ""


def band_drop_db(path: Path, dur: float) -> float | None:
    """How far the level falls from 12-15 kHz to everything above 18.5 kHz (mean level, dB), over a 60 s window.
    Real recordings roll off gradually (a few dB). A FLAC made from a <=160 kbps MP3/AAC/Opus has a cliff where the
    encoder low-passed it (40+ dB). Returns None if it can't be measured (or the reference band is silent)."""
    ff = shutil.which("ffmpeg")
    if not ff:
        return None
    start = max(0.0, min(30.0, dur / 4))

    def mean_db(chain: str) -> float | None:
        try:
            r = subprocess.run([ff, "-nostdin", "-hide_banner", "-ss", f"{start:.1f}", "-t", "60", "-i", str(path),
                                "-af", chain + ",volumedetect", "-f", "null", "-"], capture_output=True, text=True, timeout=300)
        except subprocess.TimeoutExpired:
            return None
        m = re.search(r"mean_volume:\s*(-inf|-?[\d.]+) dB", r.stderr)
        return None if not m else (-200.0 if m.group(1) == "-inf" else float(m.group(1)))

    ref = mean_db("highpass=f=12000,highpass=f=12000,lowpass=f=15000,lowpass=f=15000")
    top = mean_db(",".join(["highpass=f=18500"] * 3))
    if ref is None or top is None or ref < -70:
        return None
    return ref - top


def codec_name(audio) -> str:
    n = type(audio).__name__
    if isinstance(audio, FLAC):
        return "flac"
    codec = (getattr(audio.info, "codec", "") or "").lower()
    if codec.startswith("alac"):
        return "alac"
    return {"EasyMP4": "aac", "MP4": "aac", "OggOpus": "opus", "OggVorbis": "vorbis", "MP3": "mp3"}.get(n, n.lower())


def verify_file(path: Path, t, cfg, require_flac: bool, peer_stem: str = "", force: bool = False) -> Verdict:
    try:
        audio = mutagen.File(path, easy=True)
    except Exception as e:  # noqa: BLE001
        return Verdict(False, f"unreadable: {e}")
    if audio is None or getattr(audio, "info", None) is None:
        return Verdict(False, "unreadable: not a recognised audio file")
    codec = codec_name(audio)
    lossless = codec in ("flac", "alac")
    if require_flac and codec != "flac":
        return Verdict(False, f"not FLAC (actually {codec})", codec)
    dur = float(audio.info.length or 0)
    info = audio.info
    sr = int(getattr(info, "sample_rate", 0) or 0)
    bits = int(getattr(info, "bits_per_sample", 0) or 0)
    br = int(getattr(info, "bitrate", 0) or 0) // 1000
    if not br and dur:
        br = int(path.stat().st_size * 8 / dur / 1000)
    delta = dur - t["duration_s"]
    facts = dict(codec=codec, lossless=lossless, sample_rate=sr, bit_depth=bits, bitrate_kbps=br, delta=delta)
    flags = []
    if not force:
        if abs(delta) > cfg.verify.length_tol:
            return Verdict(False, f"duration {dur:.1f}s vs Spotify {t['duration_s']:.1f}s", **facts)
        tag_title = ((audio.tags or {}).get("title") or [""])[0] if audio.tags else ""
        bad_title = title_mismatch(t["title"], tag_title, peer_stem or path.stem)
        if bad_title:
            return Verdict(False, bad_title, **facts)
        bad = version_conflicts(t["title"], t["album"], tag_title, peer_stem or path.stem)
        if bad:
            return Verdict(False, f"different version ({', '.join(bad)})", **facts)
        if abs(delta) > cfg.verify.suspect_delta:
            flags.append("length_off")
    else:
        flags.append("forced")
    if cfg.verify.deep:
        err = deep_decode_error(path)
        if err:
            return Verdict(False, f"decode error: {err}", **facts)
    if lossless and cfg.verify.transcode_check != "off" and sr >= 44100:
        drop = band_drop_db(path, dur)
        if drop is not None and drop > cfg.verify.transcode_drop_db:
            if cfg.verify.transcode_check == "reject" and not force:
                return Verdict(False, f"looks like a lossy transcode (level falls {drop:.0f} dB above 15 kHz)", **facts)
            flags.append("suspect_transcode")
    return Verdict(True, "", flags=",".join(flags), **facts)


def fill_missing_tags(path: Path, t) -> None:
    """Only touches FLAC files whose tags are empty; never overwrites existing tags."""
    try:
        f = FLAC(path)
        changed = False
        for key, val in (("title", t["title"]), ("artist", t["artists"]), ("album", t["album"])):
            if not f.get(key):
                f[key] = val
                changed = True
        if changed:
            f.save()
    except Exception as e:  # noqa: BLE001
        log.debug("tag fill skipped for %s: %s", path, e)


# --------------------------------------------------------------------------- library placement
def _track_library(cfg, t) -> Path:
    try:
        origin = t["origin"]
    except (KeyError, IndexError):
        origin = "main"
    if origin == "discovery" and getattr(cfg, "discovery", None) and cfg.discovery.library:
        return Path(cfg.discovery.library)
    return cfg.paths.library


def _in_managed_library(cfg, path: Path) -> bool:
    roots = [cfg.paths.library]
    if getattr(cfg, "discovery", None) and cfg.discovery.library:
        roots.append(Path(cfg.discovery.library))
    return any(r in path.parents for r in roots)


def final_path(cfg, db, t, ext: str) -> Path:
    lib = _track_library(cfg, t)
    base = lib / safe(t["artist"]) / safe(t["album"]) / f"{safe(t['artist'])} - {safe(t['title'])}{ext}"
    if base.exists():
        owner = db.execute("SELECT id FROM tracks WHERE file_path=?", (str(base),)).fetchone()
        if not owner or owner["id"] != t["id"]:
            base = base.with_name(f"{base.stem} [{t['id']}]{ext}")
    return base


def mark_complete(db, cfg, tid: str, path: Path, v: Verdict, source: str, now: float) -> None:
    hires_done = 1 if (v.lossless and v.bit_depth >= cfg.hires_upgrade.target_bit_depth) else 0
    if v.lossless:
        nxt = 0
    else:
        row = db.execute("SELECT slsk_attempts FROM tracks WHERE id=?", (tid,)).fetchone()
        slsk_n = int(row["slsk_attempts"] or 0) if row else 0
        # Keep the short Soulseek retry cadence until all initial FLAC attempts are used up.
        if slsk_n < cfg.soulseek.max_attempts:
            nxt = now + cfg.soulseek.min_gap_hours * 3600
        else:
            nxt = now + cfg.upgrade.every_days * 86400
    with db:
        db.execute(
            """UPDATE tracks SET status=?, file_path=?, codec=?, source=?, verified_at=?, last_reason=NULL, next_attempt_at=?,
                 sample_rate=?, bit_depth=?, bitrate_kbps=?, duration_delta=?, flags=?, art_state=NULL, art_tries=0,
                 rg_done=0, lufs=NULL, hires_done=? WHERE id=?""",
            ("COMPLETE_FLAC" if v.lossless else "COMPLETE_LOSSY", str(path), v.codec, source, now,
             nxt, v.sample_rate, v.bit_depth, v.bitrate_kbps, round(v.delta, 2), v.flags or None, hires_done, tid))


def _prune_replaced(cfg, now: float) -> None:
    rep = cfg.paths.library / "_replaced"
    if not rep.exists():
        return
    cutoff = now - float(getattr(cfg.hires_upgrade, "backup_days", 30)) * 86400
    for p in rep.rglob("*"):
        if p.is_file() and p.name != ".ndignore":
            try:
                if p.stat().st_mtime < cutoff:
                    p.unlink()
            except OSError:
                pass


def install(cfg, db, t, staged: Path, v: Verdict, source: str, now: float, backup_replaced: bool = False) -> Path:
    if v.codec == "flac":
        fill_missing_tags(staged, t)
    dest = final_path(cfg, db, t, staged.suffix.lower())
    old = t["file_path"]
    if backup_replaced and old and Path(old).exists() and _in_managed_library(cfg, Path(old)):
        rep = _track_library(cfg, t) / "_replaced"
        rep.mkdir(parents=True, exist_ok=True)
        (rep / ".ndignore").write_text("*\n")
        bak = rep / f"{t['id']}__{Path(old).name}"
        shutil.copy2(old, bak)
        os.utime(bak, (now, now))
        log.info("    backed up replaced file to %s", bak)
    atomic_move(staged, dest)
    if old and old != str(dest) and Path(old).exists() and _in_managed_library(cfg, Path(old)):
        Path(old).unlink()
        log.info("    replaced old file %s", old)
    mark_complete(db, cfg, t["id"], dest, v, source, now)
    return dest


# --------------------------------------------------------------------------- stage: reconcile + adopt
def reconcile(db, now: float) -> None:
    rows = db.execute("SELECT id,title,file_path FROM tracks WHERE status LIKE 'COMPLETE%'").fetchall()
    with db:
        for r in rows:
            if not r["file_path"] or not Path(r["file_path"]).exists():
                log.warning("file missing on disk, reopening: %s (%s)", r["title"], r["file_path"])
                db.execute("""UPDATE tracks SET status='PENDING', slsk_attempts=0, fallback_attempts=0, upgrade_attempts=0,
                              next_attempt_at=0, last_reason='file went missing - reopened', file_path=NULL WHERE id=?""", (r["id"],))


def adopt_existing(cfg, db, now: float) -> int:
    pend = db.execute("""SELECT * FROM tracks WHERE in_playlist=1 AND status='PENDING' AND slsk_attempts=0
                         AND file_path IS NULL""").fetchall()
    if not pend or not cfg.paths.library.exists():
        return 0
    claimed = {r["file_path"] for r in db.execute("SELECT file_path FROM tracks WHERE file_path IS NOT NULL")}
    files = []
    for p in cfg.paths.library.rglob("*"):
        if p.is_file() and p.suffix.lower() in AUDIO_EXTS and not p.name.startswith(".") and str(p) not in claimed:
            try:
                a = mutagen.File(p, easy=True)
                tags = a.tags if a is not None and a.tags else {}
                files.append((p, norm(strip_feat((tags.get("title") or [""])[0])), norm((tags.get("artist") or [""])[0]), norm(p.stem)))
            except Exception:  # noqa: BLE001
                continue
    adopted = 0
    for t in pend:
        tt, ta = norm(strip_feat(t["title"])), norm(t["artist"])
        for p, ftitle, fartist, fstem in files:
            if str(p) in claimed:
                continue
            match = (ftitle == tt and ta in fartist) if ftitle else (tt in fstem and ta in fstem)
            if not match:
                continue
            v = verify_file(p, t, cfg, require_flac=False)
            if not v.ok:
                log.debug("not adopting %s for %s: %s", p, t["title"], v.reason)
                continue
            claimed.add(str(p))
            mark_complete(db, cfg, t["id"], p, v, "existing", now)
            adopted += 1
            break
    if adopted:
        log.info("adopted %d files that were already in the library", adopted)
    return adopted


# --------------------------------------------------------------------------- stage: soulseek
def _port_open(host: str, port: int, timeout: float = 0.5) -> bool:
    import socket
    try:
        with socket.create_connection((host, port), timeout=timeout):
            return True
    except OSError:
        return False


def soulseek_stage(cfg, db, batch: list, now: float, hires_mode: bool = False) -> bool:
    """Returns False if the run looked like an infrastructure failure (no attempts were consumed).
    When hires_mode=True, only requests >= target_bit_depth FLACs and replaces existing 16-bit files
    only if a strictly better, non-transcoded copy is verified. Leaves tracks alone after max_attempts."""
    ts = time.strftime("%Y%m%d-%H%M%S", time.localtime(now))
    run_dir = cfg.paths.staging / f"slsk-{ts}"
    shutil.rmtree(run_dir, ignore_errors=True)
    (run_dir / "dl").mkdir(parents=True)
    (cfg.paths.staging / ".ndignore").write_text("*\n")          # keep Navidrome out of the staging area
    csv_path = run_dir / "batch.csv"
    with open(csv_path, "w", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        w.writerow(["Artist", "Title", "Album", "Length"])
        for t in batch:
            w.writerow([t["artist"], t["title"], t["album"], int(round(t["duration_s"]))])

    conf = None
    if cfg.soulseek.username:
        conf = cfg.paths.state_dir / "sockseek.conf"
        _write_secret(conf, f"username = {cfg.soulseek.username}\npassword = {cfg.soulseek.password}\n")

    daemon_proc = None
    d_log = None
    remote_url = None
    logs = cfg.paths.state_dir / "logs"
    logs.mkdir(exist_ok=True)
    logfile = logs / f"sockseek-{ts}.log"

    if cfg.soulseek.use_daemon:
        port = int(cfg.soulseek.daemon_port)
        remote_url = f"http://127.0.0.1:{port}"
        if not _port_open("127.0.0.1", port):
            d_cmd = [cfg.paths.sockseek, "daemon", "--server-ip", "127.0.0.1", "--server-port", str(port),
                     "--connect-timeout", str(cfg.soulseek.connect_timeout_ms)]
            if conf:
                d_cmd += ["--config", str(conf)]
            d_log = open(logs / f"sockseek-daemon-{ts}.log", "wb")
            daemon_proc = subprocess.Popen(d_cmd, stdout=d_log, stderr=subprocess.STDOUT,
                                           stdin=subprocess.DEVNULL, start_new_session=True)
            deadline = time.time() + 20
            while time.time() < deadline and not _port_open("127.0.0.1", port):
                if daemon_proc.poll() is not None:
                    break
                time.sleep(0.5)
            if not _port_open("127.0.0.1", port):
                log.warning("[soulseek] daemon did not start on %s - falling back to local mode", remote_url)
                remote_url = None
                try:
                    daemon_proc.terminate()
                    daemon_proc.wait(timeout=5)
                except Exception:  # noqa: BLE001
                    pass
                daemon_proc = None
            else:
                time.sleep(5)  # let the daemon settle before searching

    cmd = [cfg.paths.sockseek]
    if remote_url:
        cmd += ["--remote", remote_url]
    elif conf:
        cmd += ["--config", str(conf)]
    cmd += [str(csv_path), "-o", str(run_dir / "dl"),
            "--format", "flac",                                    # HARD requirement (pref-format would fall back to mp3)
            "--length-tol", str(cfg.soulseek.length_tol),
            "--connect-timeout", str(cfg.soulseek.connect_timeout_ms),
            "--search-timeout", str(cfg.soulseek.search_timeout_ms),
            "--concurrent-jobs", str(cfg.soulseek.concurrent_jobs),
            "--concurrent-searches", str(cfg.soulseek.concurrent_searches),
            "--name-format", "{snum}__{slsk-filename}",            # row number -> unambiguous track mapping
            "--invalid-replace-str", "_", "--no-progress",
            "--index-path", str(run_dir / "sockseek-index.csv")]
    if hires_mode:
        cmd += ["--min-bitdepth", str(cfg.hires_upgrade.target_bit_depth)]
    cmd += list(cfg.soulseek.extra_args)

    tag = "hires" if hires_mode else "soulseek"
    log.info("[%s] %d tracks -> sockseek%s (timeout %dms, log: %s)",
             tag, len(batch), f" daemon {remote_url}" if remote_url else "", cfg.soulseek.search_timeout_ms, logfile)
    started_m = time.monotonic()
    hb_state = {"pos": 0, "succ": 0, "fail": 0, "tot": len(batch)}

    def _heartbeat() -> None:
        if not logfile.exists():
            return
        st = logfile.stat()
        with open(logfile, "rb") as f:
            if st.st_size > hb_state["pos"]:
                f.seek(hb_state["pos"])
                chunk = f.read().decode("utf-8", "replace")
                hb_state["succ"] += len(re.findall(r"SongJob:\s+succeeded:", chunk))
                hb_state["fail"] += len(re.findall(r"SongJob:\s+failed\b", chunk))
                hb_state["pos"] = st.st_size
            f.seek(max(0, st.st_size - 16_384))
            tail_lines = f.read().decode("utf-8", "replace").splitlines()[-30:]
        cur = ""
        for ln in reversed(tail_lines):
            m = re.search(r"SongJob:\s+(downloading|searching):\s+([^:]+)", ln)
            if m:
                cur = f" | {m.group(1)}: {m.group(2).strip()[:64]}"
                break
        done = hb_state["succ"] + hb_state["fail"]
        pct = int(round(done / max(1, hb_state["tot"]) * 100))
        elapsed = int((time.monotonic() - started_m) / 60)
        log.info("[%s] progress: %d ok | %d missed | %d/%d (%d%%) | %dm elapsed%s",
                 tag, hb_state["succ"], hb_state["fail"], done, hb_state["tot"], pct, elapsed, cur)

    try:
        code, timed_out = run_cmd(cmd, logfile, cfg.soulseek.run_timeout_minutes * 60,
                                  on_tick=_heartbeat, tick_interval_s=60.0)
    finally:
        if daemon_proc is not None and daemon_proc.poll() is None:
            try:
                os.killpg(daemon_proc.pid, signal.SIGTERM)
                daemon_proc.wait(timeout=10)
            except Exception:  # noqa: BLE001
                try:
                    os.killpg(daemon_proc.pid, signal.SIGKILL)
                except Exception:  # noqa: BLE001
                    pass
        if d_log is not None:
            d_log.close()
    text = logfile.read_text(errors="replace")
    completed = re.search(r"Completed: (\d+) succeeded, (\d+) failed", text)
    remote_done = bool(re.search(r"Job List:\s*(?:completed|partial|succeeded):", text))
    ran_ok = (bool(completed) or remote_done) and code in (0, 1)
    if not ran_ok:
        log.error("[soulseek] sockseek did not finish cleanly (exit=%s, timeout=%s) - attempts NOT consumed. See %s", code, timed_out, logfile)

    reasons = {m.group(2).strip(): m.group(1) for m in re.finditer(r"SongJob: failed \[(.+?)\]: (.+)$", text, re.M)}
    found = {}
    for p in (run_dir / "dl").rglob("*"):
        m = re.match(r"(\d+)__(.*)", p.name)
        if p.is_file() and m and p.suffix.lower() in AUDIO_EXTS:
            found[int(m.group(1))] = (p, Path(m.group(2)).stem)

    got = 0
    for idx, t in enumerate(batch, 1):
        # A COMPLETE_LOSSY track with slsk_attempts < max_attempts is still in its initial Soulseek retries.
        upgrading = t["status"] == "COMPLETE_LOSSY" and int(t["slsk_attempts"] or 0) >= cfg.soulseek.max_attempts
        label = f"{t['artist']} - {t['title']}"
        reason = None
        if hires_mode:
            old_q = (int(t["bit_depth"] or 0), int(t["sample_rate"] or 0))
            if idx in found:
                p, peer_stem = found[idx]
                v = verify_file(p, t, cfg, require_flac=True, peer_stem=peer_stem)
                new_q = (int(v.bit_depth or 0), int(v.sample_rate or 0))
                if v.ok and "suspect_transcode" not in (v.flags or "") and new_q > old_q:
                    try:
                        install(cfg, db, t, p, v, "soulseek", now, backup_replaced=True)
                        got += 1
                        log.info("  UPG  FLAC  %s  (%db/%dkHz -> %db/%dkHz)", label,
                                 old_q[0], old_q[1] // 1000, new_q[0], new_q[1] // 1000)
                        done = 1 if new_q[0] >= cfg.hires_upgrade.target_bit_depth else 0
                        with db:
                            db.execute("UPDATE tracks SET hires_attempts=hires_attempts+1, hires_done=?, last_attempt_at=? WHERE id=?",
                                       (done, now, t["id"]))
                        continue
                    except OSError as e:
                        log.error("  ERROR      %s  (%s)", label, e)
                else:
                    why = v.reason if not v.ok else ("suspect transcode" if "suspect_transcode" in (v.flags or "") else "not higher quality")
                    log.info("  KEEP       %s  (%s)", label, why)
            else:
                log.info("  KEEP       %s  (no %d-bit copy found)", label, cfg.hires_upgrade.target_bit_depth)
            if ran_ok:
                n = int(t["hires_attempts"] or 0) + 1
                done = 1 if n >= cfg.hires_upgrade.max_attempts else 0
                nxt = 0 if done else now + cfg.hires_upgrade.every_days * 86400
                with db:
                    db.execute("UPDATE tracks SET hires_attempts=?, hires_done=?, next_attempt_at=?, last_attempt_at=? WHERE id=?",
                               (n, done, nxt, now, t["id"]))
                if done:
                    log.info("  DONE       %s  (checked %d/%d runs - taken off hi-res list)", label, n, cfg.hires_upgrade.max_attempts)
            continue
        if idx in found:
            p, peer_stem = found[idx]
            v = verify_file(p, t, cfg, require_flac=True, peer_stem=peer_stem)
            if v.ok:
                try:
                    install(cfg, db, t, p, v, "soulseek", now)
                    got += 1
                    log.info("  OK   FLAC  %s%s", label, "  (replaced lossy copy)" if t["status"] == "COMPLETE_LOSSY" else "")
                    reason = ""
                except OSError as e:
                    reason = f"infra: could not write file ({e})"
                    log.error("  ERROR      %s  (%s)", label, e)
            else:
                reason = f"VERIFY_FAILED: {v.reason}"
                log.info("  REJECT     %s  (%s)", label, v.reason)
        else:
            reason = reasons.get(label, "NO_RESULT" if ran_ok else "NOT_RUN")
            log.info("  miss       %s  (%s)", label, reason)
        if reason == "":                                             # success
            if upgrading:
                with db:
                    db.execute("UPDATE tracks SET upgrade_attempts=upgrade_attempts+1, last_attempt_at=? WHERE id=?", (now, t["id"]))
            else:
                with db:
                    db.execute("UPDATE tracks SET slsk_attempts=slsk_attempts+1, last_attempt_at=? WHERE id=?", (now, t["id"]))
            continue
        if not ran_ok:                                               # infra failure: don't burn the retry budget
            with db:
                db.execute("UPDATE tracks SET last_reason=?, last_attempt_at=? WHERE id=?", (f"infra: {reason}", now, t["id"]))
            continue
        with db:
            if upgrading:
                db.execute("""UPDATE tracks SET upgrade_attempts=upgrade_attempts+1, last_attempt_at=?, last_reason=?,
                              next_attempt_at=? WHERE id=?""",
                           (now, f"upgrade: {reason}", now + cfg.upgrade.every_days * 86400, t["id"]))
            else:
                new_n = int(t["slsk_attempts"] or 0) + 1
                if t["status"] == "COMPLETE_LOSSY" and new_n >= cfg.soulseek.max_attempts:
                    nxt = now + cfg.upgrade.every_days * 86400
                else:
                    nxt = now + cfg.soulseek.min_gap_hours * 3600
                db.execute("""UPDATE tracks SET slsk_attempts=?, last_attempt_at=?, last_reason=?,
                              next_attempt_at=? WHERE id=?""",
                           (new_n, now, reason, nxt, t["id"]))
    log.info("[%s] got %d/%d FLAC this run", tag, got, len(batch))
    shutil.rmtree(run_dir, ignore_errors=True)
    for old in sorted(logs.glob("sockseek-*.log"))[:-14]:
        old.unlink()
    return ran_ok


# --------------------------------------------------------------------------- stage: spotdl fallback
def fallback_stage(cfg, db, batch: list, now: float) -> bool:
    spotdl = shutil.which(cfg.paths.spotdl)
    if not spotdl:
        log.error("[spotdl] '%s' not found - fallback skipped", cfg.paths.spotdl)
        return False
    logs = cfg.paths.state_dir / "logs"
    logs.mkdir(parents=True, exist_ok=True)
    log.info("[spotdl] fallback for %d track(s) without a Soulseek FLAC yet", len(batch))
    for t in batch:
        label = f"{t['artist']} - {t['title']}"
        d = cfg.paths.staging / f"fb-{t['id']}"
        shutil.rmtree(d, ignore_errors=True)
        d.mkdir(parents=True)
        target = f"{t['artist']} - {t['title']}" if str(t["id"]).startswith("lb_") else f"https://open.spotify.com/track/{t['id']}"
        cmd = [spotdl, "download", target,
               "--output", "{artist} - {title}.{output-ext}",
               "--format", cfg.fallback.format, "--audio", *cfg.fallback.audio]
        if cfg.fallback.client_id:
            cmd += ["--client-id", cfg.fallback.client_id, "--client-secret", cfg.fallback.client_secret]
        cmd += list(cfg.fallback.extra_args)
        code, timed_out = run_cmd(cmd, logs / f"spotdl-{t['id']}.log", cfg.fallback.per_track_timeout_s, cwd=d)
        files = [p for p in d.rglob("*") if p.is_file() and p.suffix.lower() in AUDIO_EXTS]
        reason = ""
        if timed_out:
            reason = "spotdl timed out"
        elif not files:
            reason = f"spotdl produced no file (exit {code})"
        else:
            v = verify_file(files[0], t, cfg, require_flac=False)
            if v.ok:
                install(cfg, db, t, files[0], v, "spotdl", now)
                log.info("  OK   %-5s %s", v.codec, label)
            else:
                reason = f"VERIFY_FAILED: {v.reason}"
        shutil.rmtree(d, ignore_errors=True)
        if not reason:
            (logs / f"spotdl-{t['id']}.log").unlink(missing_ok=True)
        with db:
            if reason:
                log.info("  FAIL       %s  (%s)", label, reason)
                n = t["fallback_attempts"] + 1
                exhausted = n >= cfg.fallback.max_attempts
                # Leave status PENDING if YouTube recovery or initial Soulseek retries still remain.
                slsk_left = int(t["slsk_attempts"] or 0) < cfg.soulseek.max_attempts
                next_status = "PENDING" if (not exhausted or slsk_left or (cfg.youtube.enabled and not t["yt_attempted"])) else "GAVE_UP"
                db.execute("""UPDATE tracks SET fallback_attempts=?, last_attempt_at=?, last_reason=?, next_attempt_at=?, status=? WHERE id=?""",
                           (n, now, f"fallback: {reason}", now + cfg.fallback.min_gap_hours * 3600, next_status, t["id"]))
            else:
                db.execute("UPDATE tracks SET fallback_attempts=fallback_attempts+1, last_attempt_at=? WHERE id=?", (now, t["id"]))
    return True


# --------------------------------------------------------------------------- stage: youtube recovery (yt-dlp)
def _yt_title_score(expected_title: str, expected_artist: str, vtitle: str) -> tuple[bool, float]:
    """Require meaningful overlap with the track title so duration alone can't pick an unrelated video."""
    t_toks = set(norm(strip_feat(expected_title)).split())
    v_toks = set(norm(vtitle).split())
    if not t_toks:
        return False, 0.0
    overlap = len(t_toks & v_toks) / len(t_toks)
    # Require >= 60% of title tokens (for 1-word titles, must contain it).
    if overlap < 0.6:
        return False, overlap
    a_toks = set(norm(expected_artist).split())
    if a_toks and (a_toks & v_toks):
        overlap += 0.2
    return True, overlap


def pick_youtube_candidate(entries: list[dict], t, max_diff_s: float) -> tuple[dict | None, float, str]:
    """Pick the best YouTube candidate: reject version conflicts, require title similarity,
    prefer '- Topic' / official channels, then closest duration."""
    ranked = []
    for e in entries:
        vid = e.get("id")
        dur = e.get("duration")
        if not vid or dur is None:
            continue
        vtitle = e.get("title") or ""
        if version_conflicts(t["title"], t["album"], vtitle):
            continue
        ok_title, _score = _yt_title_score(t["title"], t["artist"], vtitle)
        if not ok_title:
            continue
        diff = abs(float(dur) - float(t["duration_s"]))
        if diff > max_diff_s:
            continue
        ch = (e.get("channel") or e.get("uploader") or "").lower()
        # 0 = YouTube Music "- Topic" or official artist channel, 1 = Vevo / official, 2 = other
        if ch.endswith("- topic") or "official" in ch:
            ch_rank = 0
        elif "vevo" in ch or norm(t["artist"]) in norm(ch):
            ch_rank = 1
        else:
            ch_rank = 2
        ranked.append((ch_rank, diff, vtitle, vid, e))
    if not ranked:
        return None, 0.0, "no matching non-variant YouTube results within duration tolerance"
    ranked.sort(key=lambda x: (x[0], x[1]))
    _, diff, vtitle, _vid, entry = ranked[0]
    return entry, diff, ""


def youtube_stage(cfg, db, batch: list, now: float) -> bool:
    ytdlp = shutil.which("yt-dlp")
    if not ytdlp:
        log.warning("[youtube] yt-dlp not found - recovery skipped")
        return False
    logs = cfg.paths.state_dir / "logs"
    logs.mkdir(parents=True, exist_ok=True)
    log.info("[youtube] duration-verified recovery for %d track(s)", len(batch))
    got = 0
    for t in batch:
        label = f"{t['artist']} - {t['title']}"
        query = f"ytsearch5:{t['artist']} {t['title']}"
        reason = ""
        d = cfg.paths.staging / f"yt-{t['id']}"
        shutil.rmtree(d, ignore_errors=True)
        d.mkdir(parents=True)
        try:
            res = subprocess.run(
                [ytdlp, "--flat-playlist", "--dump-single-json", query],
                capture_output=True, text=True, timeout=90,
            )
            if res.returncode != 0:
                reason = f"yt-dlp search failed (exit {res.returncode})"
            else:
                entries = (json.loads(res.stdout) or {}).get("entries") or []
                best, diff, pick_err = pick_youtube_candidate(entries, t, cfg.youtube.max_diff_s)
                if not best:
                    reason = pick_err
                else:
                    vtitle = best.get("title", "")
                    vid = best["id"]
                    out_tmpl = str(d / f"{safe(t['artist'])} - {safe(t['title'])}.%(ext)s")
                    dl_cmd = [
                        ytdlp, "-f", "bestaudio[ext=m4a]/bestaudio/best",
                        "--extract-audio", "--audio-format", cfg.youtube.format, "--audio-quality", "2",
                        "--no-playlist", "--no-overwrites", "--retries", "3", "--fragment-retries", "3",
                        "-o", out_tmpl, f"https://www.youtube.com/watch?v={vid}",
                    ]
                    code, timed_out = run_cmd(dl_cmd, logs / f"yt-{t['id']}.log", cfg.youtube.per_track_timeout_s, cwd=d)
                    files = [p for p in d.rglob("*") if p.is_file() and p.suffix.lower() in AUDIO_EXTS]
                    if timed_out:
                        reason = "yt-dlp download timed out"
                    elif not files:
                        reason = f"yt-dlp produced no file (exit {code})"
                    else:
                        v = verify_file(files[0], t, cfg, require_flac=False, peer_stem=vtitle)
                        if v.ok:
                            install(cfg, db, t, files[0], v, "youtube_recovery", now)
                            log.info("  OK   %-5s %s  (yt diff %.1fs)", v.codec, label, diff)
                            got += 1
                        else:
                            reason = f"VERIFY_FAILED: {v.reason}"
        except subprocess.TimeoutExpired:
            reason = "yt-dlp search timed out"
        except Exception as e:  # noqa: BLE001
            reason = str(e)
        shutil.rmtree(d, ignore_errors=True)
        if not reason:
            (logs / f"yt-{t['id']}.log").unlink(missing_ok=True)
        with db:
            if reason:
                log.info("  FAIL       %s  (youtube: %s)", label, reason)
                slsk_left = int(t["slsk_attempts"] or 0) < cfg.soulseek.max_attempts
                next_status = "PENDING" if slsk_left else "GAVE_UP"
                db.execute("UPDATE tracks SET yt_attempted=1, last_attempt_at=?, last_reason=?, status=? WHERE id=?",
                           (now, f"youtube: {reason}", next_status, t["id"]))
            else:
                db.execute("UPDATE tracks SET yt_attempted=1, last_attempt_at=? WHERE id=?", (now, t["id"]))
    log.info("[youtube] recovered %d/%d track(s)", got, len(batch))
    return True


# --------------------------------------------------------------------------- stage: inbox (failsafe for files you own)
def _tags_of(p: Path):
    try:
        a = mutagen.File(p, easy=True)
        tags = a.tags if a is not None and a.tags else {}
        return norm(strip_feat((tags.get("title") or [""])[0])), norm((tags.get("artist") or [""])[0]), norm(p.stem)
    except Exception:  # noqa: BLE001
        return "", "", norm(p.stem)


def inbox_stage(cfg, db, now: float) -> int:
    """Files dropped in the inbox (or uploaded in the web UI as '<trackid>__name.ext') are matched to tracks,
    verified exactly like downloads, and filed. '<trackid>!__name.ext' skips the length/version checks."""
    inbox = cfg.paths.inbox
    if not inbox.exists():
        return 0
    files = [p for p in sorted(inbox.iterdir()) if p.is_file() and p.suffix.lower() in AUDIO_EXTS and not p.name.startswith(".")]
    if not files:
        return 0
    (inbox / ".ndignore").write_text("*\n")
    rejected = inbox / "_rejected"
    wanted = db.execute("SELECT * FROM tracks WHERE in_playlist=1 AND status IN ('PENDING','GAVE_UP','COMPLETE_LOSSY')").fetchall()
    log.info("[inbox] %d file(s) to look at", len(files))
    done = 0
    for p in files:
        target, explicit, force = None, False, False
        m = re.match(r"([A-Za-z0-9]{6,32})(!?)__", p.name)
        if m:
            target = db.execute("SELECT * FROM tracks WHERE id=?", (m.group(1),)).fetchone()
            explicit, force = bool(target), m.group(2) == "!"
        if target is None:
            ft, fa, fs = _tags_of(p)
            for t in wanted:
                tt, ta = norm(strip_feat(t["title"])), norm(t["artist"])
                if (ft == tt and ta in fa) if ft else (tt in fs and ta in fs):
                    target = t
                    break
        if target is None:
            log.info("  no match yet: %s (left in inbox)", p.name)
            continue
        v = verify_file(p, target, cfg, require_flac=False, force=force)
        if v.ok and not explicit and target["status"] == "COMPLETE_LOSSY" and not v.lossless:
            v = Verdict(False, "not an upgrade (still lossy)")
        label = f"{target['artist']} - {target['title']}"
        if v.ok:
            install(cfg, db, target, p, v, "inbox", now)
            done += 1
            log.info("  OK   %-5s %s  <- inbox (%s)", v.codec, label, p.name)
        else:
            rejected.mkdir(exist_ok=True)
            os.replace(p, rejected / p.name)
            with db:
                db.execute("UPDATE tracks SET last_reason=? WHERE id=?", (f"inbox: {v.reason}", target["id"]))
            log.info("  REJECT     %s  (%s) -> _rejected/", label, v.reason)
    return done


# --------------------------------------------------------------------------- stage: album art
ART_NAMES = ("cover", "folder", "front")


def _img_ext(data: bytes) -> str | None:
    if data[:8] == b"\x89PNG\r\n\x1a\n":
        return ".png"
    if data[:3] == b"\xff\xd8\xff":
        return ".jpg"
    return None


def embedded_art(path: Path) -> bytes | None:
    try:
        a = mutagen.File(path)
        if a is None:
            return None
        if isinstance(a, FLAC):
            return a.pictures[0].data if a.pictures else None
        n = type(a).__name__
        if n == "MP4":
            covr = (a.tags or {}).get("covr")
            return bytes(covr[0]) if covr else None
        if n == "MP3":
            apics = a.tags.getall("APIC") if a.tags else []
            return apics[0].data if apics else None
    except Exception:  # noqa: BLE001
        return None
    return None


def fetch_image(url: str, timeout: float) -> bytes | None:
    try:
        req = urllib.request.Request(url, headers={"User-Agent": "musicsync/2"})
        with urllib.request.urlopen(req, timeout=timeout) as r:
            data = r.read(10_000_001)
    except Exception as e:  # noqa: BLE001
        log.debug("art download failed %s: %s", url, e)
        return None
    return data if _img_ext(data) and 2000 < len(data) <= 10_000_000 else None


def _image_dimensions(data: bytes, mime: str) -> tuple[int, int]:
    if mime == "image/png" and len(data) >= 24:
        return int.from_bytes(data[16:20], "big"), int.from_bytes(data[20:24], "big")
    i = 2
    while i + 4 < len(data):
        if data[i] != 0xFF:
            i += 1
            continue
        marker = data[i + 1]
        i += 2
        if marker in (0xD8, 0xD9) or 0xD0 <= marker <= 0xD7:
            continue
        if i + 2 > len(data):
            break
        length = int.from_bytes(data[i:i + 2], "big")
        if marker in (0xC0, 0xC1, 0xC2, 0xC3, 0xC5, 0xC6, 0xC7,
                      0xC9, 0xCA, 0xCB, 0xCD, 0xCE, 0xCF) and i + 7 <= len(data):
            return int.from_bytes(data[i + 5:i + 7], "big"), int.from_bytes(data[i + 3:i + 5], "big")
        if length < 2:
            break
        i += length
    return 0, 0


def find_musicbrainz_cover(artist: str, album: str, timeout: float, mb_cache: dict) -> bytes | None:
    """Strict MusicBrainz release-group -> Cover Art Archive front-500 fallback (from fix_missing_artwork.py)."""
    key = (norm(artist), norm(album))
    if not key[0] or not key[1]:
        return None
    if key in mb_cache:
        return mb_cache[key]
    ua = "musicsync/1.0 (https://github.com/satyamchanana/aaluchan-music)"
    try:
        query = f'releasegroup:"{album}" AND artist:"{artist}"'
        url = "https://musicbrainz.org/ws/2/release-group/?" + urllib.parse.urlencode(
            {"query": query, "fmt": "json", "limit": "10"})
        data = _http_json(url, headers={"User-Agent": ua}, timeout=timeout)
        time.sleep(1.1)  # respect MusicBrainz rate limit
        exact = []
        for item in data.get("release-groups", []):
            title = item.get("title", "")
            credit = "".join(
                part.get("name", "") + part.get("joinphrase", "")
                for part in item.get("artist-credit", []) if isinstance(part, dict)
            )
            if norm(title) == norm(album) and norm(credit) == norm(artist) and int(item.get("score", 0)) >= 95:
                exact.append(item)
        if len(exact) != 1:
            mb_cache[key] = None
            return None
        art_url = f"https://coverartarchive.org/release-group/{exact[0]['id']}/front-500"
        req = urllib.request.Request(art_url, headers={"User-Agent": ua})
        with urllib.request.urlopen(req, timeout=max(timeout, 25)) as r:
            img = r.read(10_000_001)
        mb_cache[key] = img if _img_ext(img) and 2000 < len(img) <= 10_000_000 else None
        return mb_cache[key]
    except Exception as e:  # noqa: BLE001
        log.debug("MusicBrainz artwork lookup skipped for %s - %s: %s", artist, album, e)
        mb_cache[key] = None
        return None


def embed_art(path: Path, data: bytes) -> bool:
    ext = _img_ext(data)
    mime = "image/png" if ext == ".png" else "image/jpeg"
    try:
        a = mutagen.File(path)
        if isinstance(a, FLAC):
            pic = Picture()
            pic.type, pic.mime, pic.desc, pic.data = 3, mime, "Front cover", data
            pic.width, pic.height = _image_dimensions(data, mime)
            pic.depth, pic.colors = 24, 0
            a.add_picture(pic)
            a.save()
            return True
        n = type(a).__name__
        if n == "MP4":
            a["covr"] = [MP4Cover(data, imageformat=MP4Cover.FORMAT_PNG if ext == ".png" else MP4Cover.FORMAT_JPEG)]
            a.save()
            return True
        if n == "MP3":
            from mutagen.id3 import APIC
            if a.tags is None:
                a.add_tags()
            a.tags.add(APIC(encoding=3, mime=mime, type=3, desc="Cover", data=data))
            a.save()
            return True
    except Exception as e:  # noqa: BLE001
        log.warning("could not embed art in %s: %s", path, e)
    return False


def art_stage(cfg, db) -> None:
    rows = db.execute("""SELECT * FROM tracks WHERE in_playlist=1 AND status LIKE 'COMPLETE%' AND file_path IS NOT NULL
                         AND (art_state IS NULL OR (art_state='failed' AND art_tries < ?))""", (cfg.art.max_tries,)).fetchall()
    if not rows:
        return
    cache: dict[str, bytes | None] = {}
    mb_cache: dict[tuple[str, str], bytes | None] = {}
    n_embed = n_mb = n_folder = n_fail = n_none = 0
    for t in rows:
        p = Path(t["file_path"])
        if not p.exists():
            continue
        data = embedded_art(p)
        state = "embedded" if data else None
        if not data:
            url = t["art_url"]
            img = None
            if url:
                if url not in cache:
                    cache[url] = fetch_image(url, cfg.art.timeout_s)
                img = cache[url]
            used_mb = False
            if not img and cfg.art.musicbrainz_fallback:
                img = find_musicbrainz_cover(t["artist"], t["album"], cfg.art.timeout_s, mb_cache)
                used_mb = bool(img)
            if img and embed_art(p, img):
                data, state = img, "embedded"
                n_embed += 1
                n_mb += used_mb
            else:
                state = "failed" if url else "none"
        if cfg.art.folder_cover and data and p.parent != cfg.paths.library \
                and not any(next(p.parent.glob(f"{n}.*"), None) for n in ART_NAMES):
            atomic_write_bytes(p.parent / f"cover{_img_ext(data) or '.jpg'}", data)
            n_folder += 1
        n_fail += state == "failed"
        n_none += state == "none"
        with db:
            db.execute("UPDATE tracks SET art_state=?, art_tries=art_tries+? WHERE id=?", (state, 1 if state == "failed" else 0, t["id"]))
    log.info("[art] embedded %d new covers (%d via MusicBrainz), wrote %d folder covers, %d failed, %d without any source",
             n_embed, n_mb, n_folder, n_fail, n_none)


# --------------------------------------------------------------------------- stage: loudness (ReplayGain)
def measure_loudness(path: Path):
    ff = shutil.which("ffmpeg")
    try:
        r = subprocess.run([ff, "-nostdin", "-hide_banner", "-i", str(path), "-af", "ebur128=peak=true", "-f", "null", "-"],
                           capture_output=True, text=True, timeout=900)
    except subprocess.TimeoutExpired:
        return None
    i = re.findall(r"I:\s+(-?\d+(?:\.\d+)?) LUFS", r.stderr)
    pk = re.findall(r"Peak:\s+(-?\d+(?:\.\d+)?) dBFS", r.stderr)
    if not i:
        return None
    return float(i[-1]), (float(pk[-1]) if pk else 0.0)


def write_replaygain(path: Path, gain_db: float, peak_lin: float) -> bool:
    gain, peak = f"{gain_db:+.2f} dB", f"{peak_lin:.6f}"
    try:
        a = mutagen.File(path)
        if isinstance(a, FLAC):
            a["REPLAYGAIN_TRACK_GAIN"], a["REPLAYGAIN_TRACK_PEAK"] = gain, peak
            a.save()
            return True
        n = type(a).__name__
        if n == "MP4":
            a["----:com.apple.iTunes:REPLAYGAIN_TRACK_GAIN"] = [MP4FreeForm(gain.encode())]
            a["----:com.apple.iTunes:REPLAYGAIN_TRACK_PEAK"] = [MP4FreeForm(peak.encode())]
            a.save()
            return True
        if n == "MP3":
            from mutagen.id3 import TXXX
            if a.tags is None:
                a.add_tags()
            a.tags.add(TXXX(encoding=3, desc="REPLAYGAIN_TRACK_GAIN", text=gain))
            a.tags.add(TXXX(encoding=3, desc="REPLAYGAIN_TRACK_PEAK", text=peak))
            a.save()
            return True
    except Exception as e:  # noqa: BLE001
        log.warning("could not write ReplayGain to %s: %s", path, e)
    return False


def loudness_stage(cfg, db) -> None:
    if not shutil.which("ffmpeg"):
        log.warning("[loudness] ffmpeg not found - skipped")
        return
    rows = db.execute("""SELECT id,file_path FROM tracks WHERE in_playlist=1 AND status LIKE 'COMPLETE%' AND rg_done=0
                         AND file_path IS NOT NULL LIMIT ?""", (cfg.loudness.max_per_run,)).fetchall()
    if not rows:
        return
    ok = 0
    for r in rows:
        p = Path(r["file_path"])
        m = measure_loudness(p) if p.exists() else None
        lufs = None
        if m:
            lufs, peak_db = m
            if write_replaygain(p, cfg.loudness.target_lufs - lufs, 10 ** (peak_db / 20)):
                ok += 1
        with db:
            db.execute("UPDATE tracks SET rg_done=1, lufs=? WHERE id=?", (lufs, r["id"]))
    log.info("[loudness] tagged %d of %d files with ReplayGain (target %.0f LUFS)", ok, len(rows), cfg.loudness.target_lufs)


# --------------------------------------------------------------------------- stage: synced lyrics (LRCLIB)
def lyrics_stage(cfg, db) -> None:
    try:
        sys.path.insert(0, str(Path(__file__).resolve().parent))
        import lrclib
    except Exception as e:  # noqa: BLE001
        log.warning("[lyrics] could not import lrclib module: %s", e)
        return
    now_iso = lrclib.utc_now()
    rows = db.execute(
        """SELECT t.id, t.title, t.artist, t.album, t.duration_s, t.file_path
             FROM tracks t
        LEFT JOIN track_lyrics tl ON tl.track_id = t.id
            WHERE t.in_playlist=1 AND t.status LIKE 'COMPLETE%' AND t.file_path IS NOT NULL
              AND (tl.track_id IS NULL OR (tl.status IN ('RETRY','NOT_FOUND','NO_SYNCED') AND (tl.next_attempt_at IS NULL OR tl.next_attempt_at <= ?)))
            ORDER BY t.position LIMIT ?""",
        (now_iso, cfg.lyrics.max_per_run),
    ).fetchall()
    if not rows:
        return
    ok = fail = 0
    for r in rows:
        p = Path(r["file_path"])
        if not p.exists():
            continue
        if p.with_suffix(".lrc").exists():
            now_s = lrclib.utc_now()
            with db:
                db.execute(
                    """INSERT INTO track_lyrics (track_id, status, source, sync_type, lyrics_path, verified, attempt_count, updated_at)
                       VALUES (?, 'VERIFIED', 'existing', 'synced', ?, 1, 0, ?)
                       ON CONFLICT(track_id) DO UPDATE SET status='VERIFIED', lyrics_path=excluded.lyrics_path, verified=1, updated_at=excluded.updated_at""",
                    (r["id"], str(p.with_suffix(".lrc")), now_s),
                )
            ok += 1
            continue
        success, msg = lrclib.process_track(db, dict(r), throttle_s=cfg.lyrics.throttle_s)
        if success:
            ok += 1
            log.info("  LRC  %s - %s  (%s)", r["artist"], r["title"], msg)
        else:
            fail += 1
            log.debug("  no lrc  %s - %s  (%s)", r["artist"], r["title"], msg)
    log.info("[lyrics] LRCLIB synced %d ok, %d unavailable/retry (of %d checked)", ok, fail, len(rows))


# --------------------------------------------------------------------------- outputs
def _write_m3u(rows, pf: Path) -> int:
    lines = ["#EXTM3U"]
    have = 0
    for r in rows:
        if r["file_path"] and Path(r["file_path"]).exists():
            have += 1
            lines += [f"#EXTINF:{int(r['duration_s'])},{r['artists']} - {r['title']}",
                      os.path.relpath(r["file_path"], pf.parent).replace(os.sep, "/")]
    atomic_write(pf, "\n".join(lines) + "\n")
    return have


def write_outputs(cfg, db) -> dict:
    main_rows = db.execute("SELECT * FROM tracks WHERE in_playlist=1 AND origin='main' ORDER BY position").fetchall()
    disc_rows = db.execute("SELECT * FROM tracks WHERE in_playlist=1 AND origin='discovery' ORDER BY position").fetchall()
    have = _write_m3u(main_rows, cfg.paths.playlist_file)
    if (getattr(cfg, "discovery", None) and cfg.discovery.enabled) or disc_rows:
        _write_m3u(disc_rows, cfg.discovery.playlist_file)
    rows = main_rows + disc_rows
    counts = {s: n for s, n in db.execute("SELECT status, COUNT(*) FROM tracks WHERE in_playlist=1 GROUP BY status")}
    lyrics_counts = dict(db.execute(
        "SELECT tl.status, COUNT(*) FROM track_lyrics tl JOIN tracks t ON t.id=tl.track_id WHERE t.in_playlist=1 GROUP BY tl.status"
    ).fetchall())
    missing = [r for r in rows if not (r["file_path"] and Path(r["file_path"]).exists())]
    atomic_write(cfg.paths.state_dir / "missing.tsv",
                 "position\tid\tartist\ttitle\tslsk_attempts\tfallback_attempts\tlast_reason\n" +
                 "".join(f"{r['position']}\t{r['id']}\t{r['artist']}\t{r['title']}\t{r['slsk_attempts']}\t{r['fallback_attempts']}\t{r['last_reason'] or ''}\n"
                         for r in missing))
    summary = {"playlist_tracks": len(rows), "in_m3u": have, "missing": len(missing), "by_status": counts,
               "lyrics": lyrics_counts,
               "no_art": sum(1 for r in rows if r["art_state"] in ("none", "failed")),
               "flagged": sum(1 for r in rows if r["flags"]),
               "updated": time.strftime("%Y-%m-%d %H:%M:%S")}
    atomic_write(cfg.paths.state_dir / "status.json", json.dumps(summary, indent=2))
    return summary


# --------------------------------------------------------------------------- commands
def cmd_run(cfg, args) -> int:
    cfg.paths.state_dir.mkdir(parents=True, exist_ok=True)
    lock = open(cfg.paths.state_dir / "musicsync.lock", "w")
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        log.warning("another musicsync run is still in progress - exiting")
        return 0
    now = args.now or time.time()
    run_t0 = time.monotonic()
    db = open_db(cfg)
    errors = 0
    log.info("=== musicsync run start (playlist=%s, library=%s) ===", cfg.source.playlist_id or cfg.source.csv_path, cfg.paths.library)
    try:
        return _execute_run(cfg, db, args, now, run_t0)
    except Exception:  # noqa: BLE001
        log.exception("fatal error during sync run")
        return 1
    finally:
        db.close()


def select_due(cfg, db, now: float, ignore_gap: bool = False) -> tuple[list, list, list, list]:
    """Return (soulseek_due, fallback_due, yt_due, hires_due).
    Tracks that miss Soulseek get a fallback copy right after `fallback.after_slsk_attempts` (default 1),
    while still completing all `soulseek.max_attempts` (default 3) FLAC checks on the normal retry cadence."""
    gap_ok = "1=1" if ignore_gap else "next_attempt_at <= :now"
    fb_after = min(max(1, int(getattr(cfg.fallback, "after_slsk_attempts", 1))), int(cfg.soulseek.max_attempts))
    soulseek_due = db.execute(
        f"""SELECT * FROM tracks WHERE in_playlist=1 AND {gap_ok} AND (
              (status='PENDING' AND slsk_attempts < :max)
              OR (status='COMPLETE_LOSSY' AND slsk_attempts < :max)
              OR (status='COMPLETE_LOSSY' AND :upg AND slsk_attempts >= :max AND upgrade_attempts < :umax))
            ORDER BY (status='COMPLETE_LOSSY'), (slsk_attempts >= :max), slsk_attempts, position LIMIT :lim""",
        {"now": now, "max": cfg.soulseek.max_attempts, "upg": int(cfg.upgrade.enabled),
         "umax": cfg.upgrade.max_attempts, "lim": cfg.soulseek.max_tracks_per_run}).fetchall()
    # First fallback attempt runs immediately after the Soulseek miss (don't wait another 20h);
    # subsequent fallback retries still respect the normal spacing.
    fb_gap = "1=1" if ignore_gap else "(fallback_attempts=0 OR next_attempt_at <= :now)"
    fallback_due = db.execute(
        f"""SELECT * FROM tracks WHERE in_playlist=1 AND {fb_gap} AND status='PENDING'
              AND slsk_attempts >= :fb_after AND fallback_attempts < :fmax ORDER BY position""",
        {"now": now, "fb_after": fb_after, "fmax": cfg.fallback.max_attempts}).fetchall() if cfg.fallback.enabled else []
    yt_due = db.execute(
        """SELECT * FROM tracks WHERE in_playlist=1 AND status='PENDING' AND yt_attempted=0
              AND slsk_attempts >= :fb_after AND fallback_attempts >= :fmax ORDER BY position""",
        {"fb_after": fb_after, "fmax": cfg.fallback.max_attempts}).fetchall() if cfg.youtube.enabled else []
    hires_due = db.execute(
        f"""SELECT * FROM tracks WHERE in_playlist=1 AND status='COMPLETE_FLAC'
              AND COALESCE(bit_depth, 0) < :tb AND hires_done=0 AND hires_attempts < :hmax
              AND {gap_ok} ORDER BY hires_attempts, position LIMIT :hlim""",
        {"now": now, "tb": cfg.hires_upgrade.target_bit_depth, "hmax": cfg.hires_upgrade.max_attempts,
         "hlim": cfg.hires_upgrade.max_per_run}).fetchall() if cfg.hires_upgrade.enabled else []
    return soulseek_due, fallback_due, yt_due, hires_due


def _execute_run(cfg, db, args, now: float, run_t0: float) -> int:
    errors = 0
    if cfg.paths.staging.exists():                      # leftovers from a crashed run
        for leftover in cfg.paths.staging.iterdir():
            if leftover.is_dir():
                shutil.rmtree(leftover, ignore_errors=True)

    try:
        tracks = fetch_spotify(cfg) if cfg.source.type == "spotify" else fetch_csv(cfg)
        sync_tracks(db, tracks, now)
        log.info("playlist: %d tracks", len(tracks))
    except Exception as e:  # noqa: BLE001
        errors += 1
        log.error("could not read playlist (%s) - continuing with the last known state", e)

    if getattr(cfg, "discovery", None) and cfg.discovery.enabled:
        try:
            d_tracks = fetch_listenbrainz_discovery(cfg)
            n_disc = sync_discovery_tracks(db, d_tracks, now)
            log.info("[discovery] ListenBrainz (%s): %d new track(s) active (%d fetched)",
                     cfg.discovery.username, n_disc, len(d_tracks))
        except Exception as e:  # noqa: BLE001
            log.warning("[discovery] ListenBrainz fetch failed (%s) - continuing without updating discovery", e)

    reconcile(db, now)
    adopt_existing(cfg, db, now)
    if not args.dry_run:
        inbox_stage(cfg, db, now)

    soulseek_due, fallback_due, yt_due, hires_due = select_due(cfg, db, now, args.ignore_gap)
    log.info("due now: %d for Soulseek, %d for hi-res upgrade, %d for spotdl fallback, %d for YouTube recovery",
             len(soulseek_due), len(hires_due), len(fallback_due), len(yt_due))

    if args.dry_run:
        for t in soulseek_due:
            log.info("  [dry-run] soulseek  %s - %s (attempt %d)", t["artist"], t["title"], t["slsk_attempts"] + 1)
        for t in hires_due:
            log.info("  [dry-run] hires     %s - %s (currently %db, check %d/%d)",
                     t["artist"], t["title"], t["bit_depth"] or 16, (t["hires_attempts"] or 0) + 1, cfg.hires_upgrade.max_attempts)
        for t in fallback_due:
            log.info("  [dry-run] spotdl    %s - %s", t["artist"], t["title"])
        for t in yt_due:
            log.info("  [dry-run] youtube   %s - %s", t["artist"], t["title"])
        return 0

    if soulseek_due and not args.skip_soulseek:
        if not shutil.which(cfg.paths.sockseek) and not Path(cfg.paths.sockseek).exists():
            log.error("sockseek binary not found at %s", cfg.paths.sockseek)
            errors += 1
        elif not soulseek_stage(cfg, db, soulseek_due, now):
            errors += 1
        # Re-select so tracks that just missed their 1st Soulseek attempt get a fallback copy in the same run.
        _s, fallback_due, yt_due, _h = select_due(cfg, db, now, args.ignore_gap)
    if hires_due and not args.skip_soulseek:
        if not soulseek_stage(cfg, db, hires_due, now, hires_mode=True):
            errors += 1
    if fallback_due and not args.skip_fallback:
        if not fallback_stage(cfg, db, fallback_due, now):
            errors += 1
        _s, _f, yt_due, _h = select_due(cfg, db, now, args.ignore_gap)
    if yt_due and not args.skip_fallback:
        youtube_stage(cfg, db, yt_due, now)

    if cfg.art.enabled:
        art_stage(cfg, db)
    if cfg.loudness.enabled:
        loudness_stage(cfg, db)
    if cfg.lyrics.enabled:
        lyrics_stage(cfg, db)

    if cfg.paths.lyrics_script and Path(cfg.paths.lyrics_script).exists():
        log.info("[lyrics] running %s", cfg.paths.lyrics_script)
        code, _ = run_cmd([sys.executable, str(cfg.paths.lyrics_script), str(cfg.paths.library)],
                          cfg.paths.state_dir / "logs" / "lyrics.log", 3600)
        if code != 0:
            log.warning("[lyrics] script exited with %s (non-fatal)", code)

    s = write_outputs(cfg, db)
    _prune_replaced(cfg, now)
    bits = dict(db.execute(
        "SELECT COALESCE(bit_depth, 0), COUNT(*) FROM tracks WHERE in_playlist=1 AND status='COMPLETE_FLAC' GROUP BY 1"
    ).fetchall())
    elapsed_m = (time.monotonic() - run_t0) / 60.0
    log.info("=== run report (%.1f min): %d/%d in playlist | status=%s | flac_bits=%s | lyrics=%s | no_art=%d | flagged=%d | errors=%d | missing=%d (%s) ===",
             elapsed_m, s["in_m3u"], s["playlist_tracks"], s["by_status"], bits, s.get("lyrics", {}),
             s["no_art"], s["flagged"], errors, s["missing"], cfg.paths.state_dir / "missing.tsv")
    return 1 if errors else 0


def cmd_status(cfg, args) -> int:
    db = open_db(cfg)
    print("by status:", dict(db.execute("SELECT status, COUNT(*) FROM tracks WHERE in_playlist=1 GROUP BY status").fetchall()))
    hires_q = db.execute(
        "SELECT COUNT(*) FROM tracks WHERE in_playlist=1 AND status='COMPLETE_FLAC' AND COALESCE(bit_depth,0) < ? AND hires_done=0 AND hires_attempts < ?",
        (cfg.hires_upgrade.target_bit_depth, cfg.hires_upgrade.max_attempts),
    ).fetchone()[0]
    print("hi-res upgrade queue:", hires_q, f"(checking for {cfg.hires_upgrade.target_bit_depth}-bit, max {cfg.hires_upgrade.max_attempts} runs)")
    print("lyrics:", dict(db.execute(
        "SELECT tl.status, COUNT(*) FROM track_lyrics tl JOIN tracks t ON t.id=tl.track_id WHERE t.in_playlist=1 GROUP BY tl.status"
    ).fetchall()))
    print("\nsoulseek attempts used (pending tracks):",
          dict(db.execute("SELECT slsk_attempts, COUNT(*) FROM tracks WHERE in_playlist=1 AND status='PENDING' GROUP BY 1").fetchall()))
    print("\nlatest problems:")
    for r in db.execute("""SELECT artist,title,status,slsk_attempts,fallback_attempts,last_reason FROM tracks
                           WHERE in_playlist=1 AND status IN ('PENDING','GAVE_UP') AND last_reason IS NOT NULL
                           ORDER BY last_attempt_at DESC LIMIT 25"""):
        print(f"  [{r['status']}] {r['artist']} - {r['title']}  (slsk {r['slsk_attempts']}, fb {r['fallback_attempts']}): {r['last_reason']}")
    return 0


def cmd_audit(cfg, args) -> int:
    """Why might a track not sound like the Spotify version? List everything that could explain it."""
    db = open_db(cfg)
    q = lambda sql: db.execute(sql).fetchall()  # noqa: E731
    print("copies by origin:", {f"{r['source']}/{r['codec']}": r["n"] for r in q(
        "SELECT source, codec, COUNT(*) n FROM tracks WHERE in_playlist=1 AND file_path IS NOT NULL GROUP BY 1,2")})

    def show(title, sql, fmt):
        rows = q(sql)
        print(f"\n{title}: {len(rows)}")
        for r in rows[:40]:
            print("  " + fmt(r))
    base = "SELECT * FROM tracks WHERE in_playlist=1 AND file_path IS NOT NULL AND "
    show("lossy copies (YouTube/other sources, usually <=160 kbps)", base + "status='COMPLETE_LOSSY' ORDER BY position",
         lambda r: f"{r['artist']} - {r['title']}  [{r['source']} {r['codec']} {r['bitrate_kbps']}k]")
    show("length differs from Spotify by >1.5 s (other edit/master?)", base + "flags LIKE '%length_off%' ORDER BY ABS(duration_delta) DESC",
         lambda r: f"{r['artist']} - {r['title']}  [{r['duration_delta']:+.1f}s, {r['source']}]")
    show("FLAC that looks transcoded from a lossy file", base + "flags LIKE '%suspect_transcode%' ORDER BY position",
         lambda r: f"{r['artist']} - {r['title']}  [{r['source']}]")
    show("accepted manually with checks skipped", base + "flags LIKE '%forced%' ORDER BY position",
         lambda r: f"{r['artist']} - {r['title']}")
    show("no album art anywhere", "SELECT * FROM tracks WHERE in_playlist=1 AND art_state IN ('none','failed') ORDER BY position",
         lambda r: f"{r['artist']} - {r['album']} ({r['art_state']})")
    return 0


def cmd_rebase_paths(cfg, args) -> int:
    """After moving the library (e.g. into a container with a different mount path) rewrite stored file paths."""
    db = open_db(cfg)
    old, new = args.old.rstrip("/"), args.new.rstrip("/")
    with db:
        n = db.execute("UPDATE tracks SET file_path = ? || substr(file_path, ?) WHERE file_path LIKE ? || '/%'",
                       (new, len(old) + 1, old)).rowcount
    missing = sum(1 for r in db.execute("SELECT file_path FROM tracks WHERE file_path IS NOT NULL") if not Path(r["file_path"]).exists())
    print(f"rewrote {n} path(s); {missing} stored path(s) still don't exist on disk")
    return 0 if missing == 0 else 1


def cmd_hires_reset(cfg, args) -> int:
    db = open_db(cfg)
    with db:
        n = db.execute(
            "UPDATE tracks SET hires_attempts=0, hires_done=0, next_attempt_at=0 WHERE in_playlist=1 AND status='COMPLETE_FLAC' AND COALESCE(bit_depth,0) < ?",
            (cfg.hires_upgrade.target_bit_depth,),
        ).rowcount
    print(f"re-opened {n} 16-bit FLAC track(s) for {cfg.hires_upgrade.target_bit_depth}-bit upgrade checks")
    return 0


def cmd_retry(cfg, args) -> int:
    db = open_db(cfg)
    with db:
        if args.id:
            n = db.execute("UPDATE tracks SET status='PENDING', slsk_attempts=0, fallback_attempts=0, upgrade_attempts=0, yt_attempted=0, next_attempt_at=0 WHERE id=?", (args.id,)).rowcount
        else:
            n = db.execute("UPDATE tracks SET status='PENDING', slsk_attempts=0, fallback_attempts=0, yt_attempted=0, next_attempt_at=0 WHERE status='GAVE_UP'").rowcount
    print(f"reopened {n} track(s)")
    return 0


def cmd_spotify_auth(cfg, args) -> int:
    if not (cfg.source.client_id and cfg.source.client_secret):
        sys.exit("set [source].client_id and client_secret first")
    state = secrets.token_urlsafe(8)
    url = "https://accounts.spotify.com/authorize?" + urllib.parse.urlencode({
        "client_id": cfg.source.client_id, "response_type": "code", "redirect_uri": SPOTIFY_REDIRECT,
        "scope": "playlist-read-private playlist-read-collaborative", "state": state})
    print(f"1. In your Spotify dashboard app, add this exact Redirect URI:  {SPOTIFY_REDIRECT}")
    print(f"2. Open this URL in a browser on any machine and approve:\n\n   {url}\n")
    print("3. The browser will then fail to load http://127.0.0.1:8888/callback?... - that's expected.")
    print("   Copy the FULL address from the address bar and paste it here.\n")
    redirected = input("Pasted URL: ").strip()
    q = urllib.parse.parse_qs(urllib.parse.urlparse(redirected).query)
    if q.get("state", [""])[0] != state or "code" not in q:
        sys.exit(f"bad redirect URL (state mismatch or no code): {q.get('error')}")
    body = urllib.parse.urlencode({"grant_type": "authorization_code", "code": q["code"][0], "redirect_uri": SPOTIFY_REDIRECT}).encode()
    resp = _http_json("https://accounts.spotify.com/api/token",
                      {"Authorization": f"Basic {_basic(cfg)}", "Content-Type": "application/x-www-form-urlencoded"}, body)
    tok_path = _token_path(cfg)
    _write_secret(tok_path, json.dumps({"access_token": resp["access_token"], "refresh_token": resp["refresh_token"],
                                        "expires_at": time.time() + resp.get("expires_in", 3600)}))
    # Fix ownership when `docker exec -it musicsync ... spotify-auth` runs as root.
    if hasattr(os, "geteuid") and os.geteuid() == 0:
        try:
            uid = int(os.environ.get("PUID", "0"))
            gid = int(os.environ.get("PGID", "0"))
            if uid > 0:
                os.chown(tok_path, uid, gid)
        except (OSError, ValueError):
            pass
    print(f"saved {tok_path} (mode 600). Run `doctor` to confirm.")
    return 0


def cmd_doctor(cfg, args) -> int:
    ok = True

    def check(name, cond, detail=""):
        nonlocal ok
        print(f"[{'ok' if cond else 'FAIL'}] {name} {detail}")
        ok &= bool(cond)

    check("library dir exists", cfg.paths.library.exists(), str(cfg.paths.library))
    check("staging on same filesystem as library (atomic moves)",
          cfg.paths.library.exists() and (cfg.paths.staging.parent.exists() and os.stat(cfg.paths.library).st_dev == os.stat(cfg.paths.staging.parent).st_dev))
    sk = shutil.which(cfg.paths.sockseek) or (cfg.paths.sockseek if Path(cfg.paths.sockseek).exists() else None)
    check("sockseek binary", sk, str(sk))
    if sk:
        r = subprocess.run([sk, "--version"], capture_output=True, text=True, timeout=30)
        print(f"       version: {r.stdout.strip() or r.stderr.strip()}")
    check("spotdl binary", shutil.which(cfg.paths.spotdl) or not cfg.fallback.enabled, str(shutil.which(cfg.paths.spotdl)))
    check("ffmpeg (verification, loudness, transcode check)", shutil.which("ffmpeg") or not (cfg.verify.deep or cfg.loudness.enabled))
    check("inbox folder", cfg.paths.inbox.exists() or True, f"{cfg.paths.inbox}  (created on first upload/drop)")
    if cfg.source.type == "spotify":
        try:
            tr = fetch_spotify(cfg)
            check("Spotify playlist readable", tr, f"{len(tr)} tracks")
        except Exception as e:  # noqa: BLE001
            check("Spotify playlist readable", False, str(e))
    else:
        try:
            check("CSV readable", True, f"{len(fetch_csv(cfg))} tracks")
        except Exception as e:  # noqa: BLE001
            check("CSV readable", False, str(e))
    return 0 if ok else 1


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--config", default=os.environ.get("MUSICSYNC_CONFIG", "/etc/musicsync/config.toml"))
    ap.add_argument("-v", "--verbose", action="store_true")
    ap.add_argument("--now", type=float, help=argparse.SUPPRESS)       # testing: pretend it is this epoch time
    sub = ap.add_subparsers(dest="cmd")
    r = sub.add_parser("run", help="do a sync run (default)")
    r.add_argument("--dry-run", action="store_true", help="show what is due and exit (may still register files you already have)")
    r.add_argument("--skip-soulseek", action="store_true")
    r.add_argument("--skip-fallback", action="store_true")
    r.add_argument("--ignore-gap", action="store_true", help="ignore the spacing between attempts (burns retries!)")
    sub.add_parser("status")
    sub.add_parser("audit", help="list tracks that may not match the Spotify version, or lack art")
    rt = sub.add_parser("retry", help="reopen tracks that GAVE_UP (or one --id)")
    rt.add_argument("--id")
    rb = sub.add_parser("rebase-paths", help="rewrite stored file paths after the library moved")
    rb.add_argument("old")
    rb.add_argument("new")
    sub.add_parser("spotify-auth")
    sub.add_parser("hires-reset", help="re-open 16-bit FLAC tracks for 24-bit upgrade checks")
    sub.add_parser("doctor")
    args = ap.parse_args()
    if args.cmd is None:                       # bare `musicsync.py` == `musicsync.py run`
        args = ap.parse_args(sys.argv[1:] + ["run"])
    cfg = load_config(args.config)
    setup_logging(cfg, args.verbose)
    return {"run": cmd_run, "status": cmd_status, "retry": cmd_retry, "spotify-auth": cmd_spotify_auth,
            "doctor": cmd_doctor, "audit": cmd_audit, "hires-reset": cmd_hires_reset,
            "rebase-paths": cmd_rebase_paths}[args.cmd](cfg, args)


if __name__ == "__main__":
    sys.exit(main())
