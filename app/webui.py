#!/usr/bin/env python3
"""
musicsync web interface - a small dashboard for the music library. Standard library only.

  python3 webui.py --config /etc/musicsync/config.toml

Binds to 127.0.0.1:8686 by default. To reach it from other devices put it behind Tailscale or a Cloudflare
Tunnel/Access (recommended), or set [web].host = "0.0.0.0" AND a [web].password (it refuses to start otherwise).
"""
from __future__ import annotations

import argparse
import base64
import fcntl
import hmac
import json
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import musicsync as ms  # noqa: E402  (shared config loader, audio helpers, schema)

CFG = None
CONFIG_PATH = ""
INDEX = HERE / "web" / "index.html"
ID_RE = re.compile(r"^[A-Za-z0-9]{6,32}$")
PLAYLIST_ID_RE = re.compile(r"^[A-Za-z0-9]{10,40}$")
SPOTIFY_URL_RE = re.compile(r"(?:open\.spotify\.com/playlist/|spotify:playlist:)([A-Za-z0-9]{10,40})")
MAX_UPLOAD = 1_500_000_000


def _ui_settings_path() -> Path:
    return CFG.paths.state_dir / "ui_settings.json"


def _extract_playlist_id(raw: str) -> str:
    s = (raw or "").strip()
    m = SPOTIFY_URL_RE.search(s)
    if m:
        return m.group(1)
    return s if PLAYLIST_ID_RE.match(s) else ""


def _safe_music_path(raw: str, music_root: Path) -> str:
    s = (raw or "").strip()
    if not s:
        return ""
    p = Path(s)
    if not p.is_absolute():
        p = music_root / p
    resolved = p.resolve(strict=False)
    root_res = music_root.resolve(strict=False)
    if resolved != root_res and root_res not in resolved.parents:
        raise ValueError(f"Path must be inside {root_res}")
    return str(resolved)


def get_ui_settings() -> dict:
    sf = _ui_settings_path()
    saved = {}
    if sf.exists():
        try:
            saved = json.loads(sf.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            saved = {}
    active_id = saved.get("active_playlist_id") or CFG.source.playlist_id or ""
    playlists = saved.get("playlists") if isinstance(saved.get("playlists"), list) else []
    if not playlists and CFG.source.playlist_id:
        playlists = [{
            "id": CFG.source.playlist_id,
            "name": CFG.paths.playlist_file.stem.replace("_", " ") or CFG.paths.library.name.replace("_", " "),
            "library": str(CFG.paths.library),
            "playlist_file": str(CFG.paths.playlist_file),
        }]
    return {
        "active_playlist_id": active_id,
        "playlists": playlists,
        "paths": {
            "music_root": str(CFG.paths.library.parent if CFG.paths.library.parent != CFG.paths.library else CFG.paths.library),
            "library": str(CFG.paths.library),
            "playlist_file": str(CFG.paths.playlist_file),
            "inbox": str(CFG.paths.inbox),
        },
        "features": {
            "soulseek_max_attempts": int(CFG.soulseek.max_attempts),
            "fallback_enabled": bool(CFG.fallback.enabled),
            "youtube_enabled": bool(CFG.youtube.enabled),
            "lyrics_enabled": bool(CFG.lyrics.enabled),
            "art_mb_fallback": bool(CFG.art.musicbrainz_fallback),
            "loudness_enabled": bool(CFG.loudness.enabled),
            "hires_upgrade_enabled": bool(CFG.hires_upgrade.enabled),
        },
        "discovery": {
            "enabled": bool(CFG.discovery.enabled),
            "username": str(CFG.discovery.username or ""),
            "playlists": list(CFG.discovery.playlists or ["weekly-exploration"]),
            "max_tracks": int(CFG.discovery.max_tracks or 30),
            "library": str(CFG.discovery.library),
            "playlist_file": str(CFG.discovery.playlist_file),
        },
    }


def save_ui_settings(body: dict) -> dict:
    global CFG
    music_root = Path("/music") if Path("/music").exists() else CFG.paths.library.parent
    cur = get_ui_settings()
    playlists = []
    seen = set()
    raw_lists = body.get("playlists") if isinstance(body.get("playlists"), list) else cur["playlists"]
    for item in raw_lists:
        if not isinstance(item, dict):
            continue
        pid = _extract_playlist_id(str(item.get("id") or item.get("url") or ""))
        if not pid or pid in seen:
            continue
        seen.add(pid)
        name = (str(item.get("name") or "").strip() or f"Playlist {pid[:6]}")[:60]
        lib = _safe_music_path(str(item.get("library") or f"/music/{ms.safe(name, 40)}"), music_root)
        pf = _safe_music_path(str(item.get("playlist_file") or f"{lib}/{ms.safe(name, 40)}.m3u8"), music_root)
        playlists.append({"id": pid, "name": name, "library": lib, "playlist_file": pf})

    active_id = _extract_playlist_id(str(body.get("active_playlist_id") or cur["active_playlist_id"]))
    if body.get("add_playlist") and isinstance(body["add_playlist"], dict):
        ap = body["add_playlist"]
        pid = _extract_playlist_id(str(ap.get("url") or ap.get("id") or ""))
        if not pid:
            raise ValueError("Invalid Spotify playlist URL or ID")
        name = (str(ap.get("name") or "").strip() or f"Playlist {pid[:6]}")[:60]
        lib = _safe_music_path(str(ap.get("library") or f"/music/{ms.safe(name, 40)}"), music_root)
        pf = _safe_music_path(str(ap.get("playlist_file") or f"{lib}/{ms.safe(name, 40)}.m3u8"), music_root)
        playlists = [p for p in playlists if p["id"] != pid]
        playlists.append({"id": pid, "name": name, "library": lib, "playlist_file": pf})
        if ap.get("activate", True):
            active_id = pid
            body.setdefault("paths", {})
            body["paths"] = {**(body.get("paths") or {}), "library": lib, "playlist_file": pf}

    if body.get("remove_playlist_id"):
        rid = str(body["remove_playlist_id"])
        playlists = [p for p in playlists if p["id"] != rid]
        if active_id == rid:
            active_id = playlists[0]["id"] if playlists else ""

    raw_paths = body.get("paths") if isinstance(body.get("paths"), dict) else {}
    # If switching to a saved playlist and paths weren't explicitly overridden, apply that playlist's saved paths.
    active_entry = next((p for p in playlists if p["id"] == active_id), None)
    if body.get("switch_playlist_id"):
        sid = _extract_playlist_id(str(body["switch_playlist_id"]))
        entry = next((p for p in playlists if p["id"] == sid), None)
        if not entry:
            raise ValueError("Playlist not found")
        active_id = sid
        active_entry = entry
        raw_paths = {**raw_paths, "library": entry["library"], "playlist_file": entry["playlist_file"]}

    paths = {
        "library": _safe_music_path(str(raw_paths.get("library") or (active_entry["library"] if active_entry else cur["paths"]["library"])), music_root),
        "playlist_file": _safe_music_path(str(raw_paths.get("playlist_file") or (active_entry["playlist_file"] if active_entry else cur["paths"]["playlist_file"])), music_root),
        "inbox": _safe_music_path(str(raw_paths.get("inbox") or cur["paths"]["inbox"]), music_root),
    }

    rf = body.get("features") if isinstance(body.get("features"), dict) else {}
    features = {
        "soulseek_max_attempts": max(0, min(10, int(rf.get("soulseek_max_attempts", cur["features"]["soulseek_max_attempts"])))),
        "fallback_enabled": bool(rf.get("fallback_enabled", cur["features"]["fallback_enabled"])),
        "youtube_enabled": bool(rf.get("youtube_enabled", cur["features"]["youtube_enabled"])),
        "lyrics_enabled": bool(rf.get("lyrics_enabled", cur["features"]["lyrics_enabled"])),
        "art_mb_fallback": bool(rf.get("art_mb_fallback", cur["features"]["art_mb_fallback"])),
        "loudness_enabled": bool(rf.get("loudness_enabled", cur["features"]["loudness_enabled"])),
        "hires_upgrade_enabled": bool(rf.get("hires_upgrade_enabled", cur["features"]["hires_upgrade_enabled"])),
    }

    rd = body.get("discovery") if isinstance(body.get("discovery"), dict) else None
    cur_disc = cur["discovery"]
    if rd is not None:
        allowed_pls = {"weekly-exploration", "daily-jams", "weekly-jams"}
        raw_pls = rd.get("playlists")
        if isinstance(raw_pls, list):
            pls = [str(x).lower().strip() for x in raw_pls if str(x).lower().strip() in allowed_pls]
        else:
            pls = list(cur_disc["playlists"])
        if not pls:
            pls = ["weekly-exploration"]
        d_user = str(rd.get("username", cur_disc["username"]) or "").strip()[:80]
        if d_user and not re.match(r"^[A-Za-z0-9._-]+$", d_user):
            raise ValueError("Invalid ListenBrainz username")
        d_lib = _safe_music_path(str(rd.get("library") or cur_disc["library"]), music_root)
        d_pf = _safe_music_path(str(rd.get("playlist_file") or cur_disc["playlist_file"]), music_root)
        discovery = {
            "enabled": bool(rd.get("enabled", cur_disc["enabled"])),
            "username": d_user,
            "playlists": pls,
            "max_tracks": max(1, min(100, int(rd.get("max_tracks", cur_disc["max_tracks"])))),
            "library": d_lib,
            "playlist_file": d_pf,
        }
    else:
        discovery = cur_disc

    saved = {
        "active_playlist_id": active_id, "playlists": playlists, "paths": paths,
        "features": features, "discovery": discovery,
    }
    ms.atomic_write(_ui_settings_path(), json.dumps(saved, indent=2))
    CFG = ms.load_config(CONFIG_PATH)
    return get_ui_settings()
CSP = ("default-src 'none'; img-src 'self' data:; style-src 'unsafe-inline'; script-src 'unsafe-inline'; "
       "connect-src 'self'; base-uri 'none'; form-action 'none'; frame-ancestors 'none'")


def ro_db() -> sqlite3.Connection:
    db = sqlite3.connect(CFG.paths.state_dir / "state.db")
    db.row_factory = sqlite3.Row
    db.execute("PRAGMA query_only=ON")
    return db


def is_running() -> bool:
    lock = open(CFG.paths.state_dir / "musicsync.lock", "a")
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        fcntl.flock(lock, fcntl.LOCK_UN)
        return False
    except BlockingIOError:
        return True
    finally:
        lock.close()


def start_run(quick: bool) -> str:
    """Returns 'started', 'already-running' or an error string."""
    if is_running():
        return "already-running"
    if not quick and shutil.which("systemctl"):
        r = subprocess.run(["systemctl", "start", "--no-block", "musicsync.service"], capture_output=True)
        if r.returncode == 0:
            return "started"
    logs = CFG.paths.state_dir / "logs"
    logs.mkdir(parents=True, exist_ok=True)
    cmd = [sys.executable, str(HERE / "musicsync.py"), "--config", CONFIG_PATH, "run"]
    if quick:
        cmd += ["--skip-soulseek", "--skip-fallback"]
    with open(logs / "webrun.log", "ab") as out:
        subprocess.Popen(cmd, stdout=out, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL, start_new_session=True)
    return "started"


def _latest_sockseek_log(daemon: bool = False) -> Path | None:
    logs = CFG.paths.state_dir / "logs"
    if not logs.exists():
        return None
    if daemon:
        files = [p for p in logs.glob("sockseek-daemon-*.log") if p.is_file()]
    else:
        files = [p for p in logs.glob("sockseek-*.log") if "daemon" not in p.name and p.is_file()]
    return max(files, key=lambda p: p.stat().st_mtime) if files else None


def read_progress(running: bool) -> dict | None:
    if not running:
        return None
    out: dict = {"stage": "starting", "total": 0, "succeeded": 0, "failed": 0, "current": "", "state": "", "log_file": ""}
    mlog = CFG.paths.state_dir / "musicsync.log"
    run_start_mtime = 0.0
    if mlog.exists():
        try:
            with open(mlog, "rb") as f:
                f.seek(0, os.SEEK_END)
                f.seek(max(0, f.tell() - 64_000))
                tail = f.read().decode("utf-8", "replace")
            if "=== musicsync run start ===" in tail:
                tail = tail.rsplit("=== musicsync run start ===", 1)[1]
            for line in reversed(tail.splitlines()):
                if "[lyrics]" in line:
                    out["stage"] = "lyrics"
                    break
                if "[loudness]" in line:
                    out["stage"] = "loudness"
                    break
                if "[art]" in line:
                    out["stage"] = "art"
                    break
                if "[youtube]" in line:
                    out["stage"] = "youtube"
                    break
                if "[spotdl]" in line:
                    out["stage"] = "spotdl"
                    break
                if "[soulseek]" in line or "[hires]" in line:
                    out["stage"] = "hires" if "[hires]" in line else "soulseek"
                    m_tot = re.search(r"\[(?:soulseek|hires)\]\s+(\d+)\s+tracks\s+->", line)
                    if m_tot:
                        out["total"] = int(m_tot.group(1))
                    break
            m_log = re.search(r"log:\s*(/[^\s)]+sockseek-[^)\s]+\.log)", tail)
            if m_log:
                out["log_file"] = Path(m_log.group(1)).name
                run_start_mtime = 1.0
        except OSError:
            pass
    sk = (CFG.paths.state_dir / "logs" / out["log_file"]) if out["log_file"] else _latest_sockseek_log()
    if sk and sk.exists() and (out["stage"] in ("soulseek", "hires") or run_start_mtime):
        try:
            if out["stage"] in ("soulseek", "hires") and f"[{out['stage']}] got " not in tail and "got " not in tail.split(f"[{out['stage']}]")[-1]:
                # Incrementally scan only new bytes appended since last poll (avoids re-reading huge logs).
                cache = getattr(read_progress, "_cache", {})
                st = sk.stat()
                key = str(sk)
                prev = cache.get(key)
                if prev and prev["size"] <= st.st_size:
                    pos, tot, succ, fail = prev["size"], prev["total"], prev["succeeded"], prev["failed"]
                else:
                    pos, tot, succ, fail = 0, out["total"], 0, 0
                with open(sk, "rb") as f:
                    if st.st_size > pos:
                        f.seek(pos)
                        chunk = f.read().decode("utf-8", "replace")
                        m_tot = re.search(r"\[cli\]\s+Downloading\s+(\d+)\s+tracks:", chunk)
                        if m_tot:
                            tot = int(m_tot.group(1))
                        succ += len(re.findall(r"SongJob:\s+succeeded:", chunk))
                        fail += len(re.findall(r"SongJob:\s+failed\b", chunk))
                    # Read only the last 32 KB for the active track status line.
                    f.seek(max(0, st.st_size - 32_768))
                    tail_lines = f.read().decode("utf-8", "replace").splitlines()[-40:]
                cache[key] = {"size": st.st_size, "total": tot, "succeeded": succ, "failed": fail}
                read_progress._cache = cache
                out["total"] = tot
                out["succeeded"] = succ
                out["failed"] = fail
                out["log_file"] = sk.name
                out["updated_at"] = st.st_mtime
                for line in reversed(tail_lines):
                    m = re.search(r"SongJob:\s+(downloading|searching):\s+([^:]+)", line)
                    if m:
                        out["state"] = m.group(1)
                        out["current"] = m.group(2).strip()[:120]
                        break
        except OSError:
            pass
    return out


def build_state() -> dict:
    db = ro_db()
    running = is_running()
    cols = ("t.id, t.position, t.title, t.artist, t.album, t.duration_s, t.status, t.slsk_attempts, t.fallback_attempts, "
            "t.upgrade_attempts, t.next_attempt_at, t.last_attempt_at, t.last_reason, t.source, t.codec, t.bitrate_kbps, "
            "t.sample_rate, t.bit_depth, t.duration_delta, t.flags, t.art_state, t.lufs, "
            "t.hires_attempts, t.hires_done, COALESCE(t.origin, 'main') AS origin, tl.status AS lyrics_status")
    tracks = [dict(r) for r in db.execute(
        f"SELECT {cols} FROM tracks t LEFT JOIN track_lyrics tl ON tl.track_id=t.id "
        "WHERE t.in_playlist=1 ORDER BY t.position"
    )]
    status_file = CFG.paths.state_dir / "status.json"
    updated = json.loads(status_file.read_text()).get("updated") if status_file.exists() else None
    inbox = CFG.paths.inbox
    waiting = len([p for p in inbox.iterdir() if p.is_file() and p.suffix.lower() in ms.AUDIO_EXTS]) if inbox.exists() else 0
    rejected = inbox / "_rejected"
    sched = CFG.paths.state_dir / "schedule.json"
    try:
        next_run = json.loads(sched.read_text()).get("next_run") if sched.exists() else None
    except (OSError, ValueError):
        next_run = None
    return {
        "next_run": next_run,
        "title": CFG.paths.library.name.replace("_", " "),
        "tracks": tracks,
        "running": running,
        "progress": read_progress(running),
        "last_run": updated,
        "now": time.time(),
        "limits": {"soulseek": CFG.soulseek.max_attempts, "fallback": CFG.fallback.max_attempts,
                   "upgrade_days": CFG.upgrade.every_days, "hires_attempts": CFG.hires_upgrade.max_attempts,
                   "hires_bit_depth": CFG.hires_upgrade.target_bit_depth},
        "inbox": {"waiting": waiting, "rejected": len(list(rejected.iterdir())) if rejected.exists() else 0},
        "setup": {
            "source_type": CFG.source.type,
            "spotify_token": (CFG.paths.state_dir / "spotify_token.json").exists(),
            "soulseek_configured": bool(CFG.soulseek.username and CFG.soulseek.password),
            "lyrics_enabled": bool(CFG.lyrics.enabled),
            "youtube_enabled": bool(CFG.youtube.enabled),
            "discovery_enabled": bool(CFG.discovery.enabled),
            "discovery_username": str(CFG.discovery.username or ""),
        },
    }


def find_art(track_id: str):
    db = ro_db()
    row = db.execute("SELECT file_path FROM tracks WHERE id=?", (track_id,)).fetchone()
    if not row or not row["file_path"]:
        return None
    p = Path(row["file_path"])
    if not p.exists():
        return None
    data = ms.embedded_art(p)
    if not data:
        for n in ms.ART_NAMES:
            hit = next(p.parent.glob(f"{n}.*"), None) if p.parent != CFG.paths.library else None
            if hit and hit.suffix.lower() in (".jpg", ".jpeg", ".png"):
                data = hit.read_bytes()
                break
    if not data:
        return None
    return data, ("image/png" if ms._img_ext(data) == ".png" else "image/jpeg")


class Handler(BaseHTTPRequestHandler):
    server_version = "musicsync-web"
    protocol_version = "HTTP/1.1"

    # ---- plumbing
    def log_message(self, fmt, *args):  # quiet, one line
        sys.stderr.write("%s %s\n" % (self.address_string(), fmt % args))

    def _send(self, code: int, body: bytes, ctype: str, extra: dict | None = None) -> None:
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("Content-Security-Policy", CSP)
        for k, v in (extra or {}).items():
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(body)

    def _json(self, obj, code: int = 200) -> None:
        self._send(code, json.dumps(obj).encode(), "application/json", {"Cache-Control": "no-store"})

    def _authorized(self) -> bool:
        pw = CFG.web.password
        if not pw:
            return True
        h = self.headers.get("Authorization", "")
        if h.startswith("Basic "):
            try:
                given = base64.b64decode(h[6:]).decode().partition(":")[2]
                if hmac.compare_digest(given.encode(), pw.encode()):
                    return True
            except Exception:  # noqa: BLE001
                pass
        time.sleep(0.5)  # slow down guessing
        self._send(401, b"Sign in to see the library.", "text/plain", {"WWW-Authenticate": 'Basic realm="musicsync"'})
        return False

    # ---- GET
    def do_GET(self):  # noqa: N802
        u = urlparse(self.path)
        if u.path == "/healthz":                     # for Docker's healthcheck: no auth, reveals nothing
            self._send(200, b"ok", "text/plain", {"Cache-Control": "no-store"})
            return
        if not self._authorized():
            return
        try:
            if u.path == "/":
                self._send(200, INDEX.read_bytes(), "text/html; charset=utf-8", {"Cache-Control": "no-store"})
            elif u.path == "/api/state":
                self._json(build_state())
            elif u.path.startswith("/api/art/"):
                tid = u.path.rsplit("/", 1)[-1]
                art = find_art(tid) if ID_RE.match(tid) else None
                if art:
                    self._send(200, art[0], art[1], {"Cache-Control": "private, max-age=3600"})
                else:
                    self._send(404, b"no art", "text/plain")
            elif u.path == "/api/log":
                q = parse_qs(u.query)
                kind = (q.get("kind") or ["main"])[0]
                if kind == "sockseek":
                    lf = _latest_sockseek_log(daemon=False)
                elif kind == "daemon":
                    lf = _latest_sockseek_log(daemon=True)
                else:
                    lf = CFG.paths.state_dir / "musicsync.log"
                text = ""
                if lf and lf.exists():
                    with open(lf, "rb") as f:
                        f.seek(0, os.SEEK_END)
                        f.seek(max(0, f.tell() - 120_000))
                        text = f.read().decode("utf-8", "replace")
                self._send(200, "\n".join(text.splitlines()[-300:]).encode(), "text/plain; charset=utf-8", {"Cache-Control": "no-store"})
            elif u.path == "/api/inbox":
                out = {}
                for label, d in (("waiting", CFG.paths.inbox), ("rejected", CFG.paths.inbox / "_rejected")):
                    out[label] = [{"name": p.name, "mb": round(p.stat().st_size / 1e6, 1)} for p in sorted(d.iterdir())
                                  if p.is_file() and not p.name.startswith(".")] if d.exists() else []
                self._json(out)
            elif u.path == "/api/settings":
                self._json(get_ui_settings())
            else:
                self._send(404, b"not found", "text/plain")
        except Exception as e:  # noqa: BLE001
            self._json({"error": str(e)}, 500)

    # ---- POST (state-changing): needs the custom header so other websites can't trigger it from a browser
    def do_POST(self):  # noqa: N802
        if not self._authorized():
            self.close_connection = True
            return
        if self.headers.get("X-Requested-With") != "musicsync":
            self.close_connection = True
            self._json({"error": "missing X-Requested-With header"}, 403)
            return
        u = urlparse(self.path)
        try:
            if u.path == "/api/upload":
                self._upload(parse_qs(u.query))
                return
            n = int(self.headers.get("Content-Length") or 0)
            body = json.loads(self.rfile.read(n) or b"{}") if n else {}
            if u.path == "/api/run":
                self._json({"result": start_run(bool(body.get("quick")))})
            elif u.path == "/api/retry":
                db = ms.open_db(CFG)
                with db:
                    if body.get("all"):
                        k = db.execute("UPDATE tracks SET status='PENDING', slsk_attempts=0, fallback_attempts=0, yt_attempted=0, next_attempt_at=0 "
                                       "WHERE status='GAVE_UP'").rowcount
                    elif ID_RE.match(str(body.get("id", ""))):
                        k = db.execute("UPDATE tracks SET status='PENDING', slsk_attempts=0, fallback_attempts=0, upgrade_attempts=0, yt_attempted=0, "
                                       "next_attempt_at=0, last_reason=NULL WHERE id=?", (body["id"],)).rowcount
                    else:
                        self._json({"error": "bad id"}, 400)
                        return
                self._json({"reopened": k})
            elif u.path == "/api/hires-reset":
                db = ms.open_db(CFG)
                with db:
                    k = db.execute(
                        "UPDATE tracks SET hires_attempts=0, hires_done=0, next_attempt_at=0 "
                        "WHERE in_playlist=1 AND status='COMPLETE_FLAC' AND COALESCE(bit_depth,0) < ?",
                        (CFG.hires_upgrade.target_bit_depth,),
                    ).rowcount
                self._json({"reopened": k})
            elif u.path == "/api/settings":
                try:
                    self._json(save_ui_settings(body))
                except ValueError as ve:
                    self._json({"error": str(ve)}, 400)
            else:
                self._json({"error": "not found"}, 404)
        except Exception as e:  # noqa: BLE001
            self._json({"error": str(e)}, 500)

    def _upload(self, q) -> None:
        tid = (q.get("id") or [""])[0]
        name = ms.safe((q.get("name") or ["upload"])[0], 120)
        force = (q.get("force") or ["0"])[0] == "1"
        size = int(self.headers.get("Content-Length") or 0)
        if not ID_RE.match(tid):
            self.close_connection = True
            self._json({"error": "bad track id"}, 400)
            return
        if Path(name).suffix.lower() not in ms.AUDIO_EXTS:
            self.close_connection = True
            self._json({"error": "that isn't an audio file type I can use (flac, m4a, mp3, opus, ogg, wav)"}, 400)
            return
        if not 0 < size <= MAX_UPLOAD:
            self.close_connection = True
            self._json({"error": "file is empty or larger than 1.5 GB"}, 400)
            return
        if not ro_db().execute("SELECT 1 FROM tracks WHERE id=?", (tid,)).fetchone():
            self.close_connection = True
            self._json({"error": "unknown track"}, 404)
            return
        inbox = CFG.paths.inbox
        inbox.mkdir(parents=True, exist_ok=True)
        final = inbox / f"{tid}{'!' if force else ''}__{name}"
        tmp = inbox / f".{final.name}.part"
        left = size
        with open(tmp, "wb") as f:
            while left:
                chunk = self.rfile.read(min(1 << 20, left))
                if not chunk:
                    break
                f.write(chunk)
                left -= len(chunk)
        if left:
            self.close_connection = True
            tmp.unlink(missing_ok=True)
            self._json({"error": "upload was cut off"}, 400)
            return
        os.replace(tmp, final)
        self._json({"saved": final.name, "run": start_run(quick=True)})


def main() -> int:
    global CFG, CONFIG_PATH
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--config", default=os.environ.get("MUSICSYNC_CONFIG", "/etc/musicsync/config.toml"))
    ap.add_argument("--host")
    ap.add_argument("--port", type=int)
    args = ap.parse_args()
    CONFIG_PATH = args.config
    CFG = ms.load_config(args.config)
    host, port = args.host or CFG.web.host, args.port or CFG.web.port
    if host not in ("127.0.0.1", "localhost", "::1") and not CFG.web.password:
        sys.exit("refusing to listen on a network address without [web].password - set one, or keep host = 127.0.0.1")
    ms.open_db(CFG).close()  # make sure the database exists and is migrated
    srv = ThreadingHTTPServer((host, port), Handler)
    print(f"musicsync web on http://{host}:{port}  (password {'set' if CFG.web.password else 'not set - local only'})", flush=True)
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass
    return 0


if __name__ == "__main__":
    sys.exit(main())
