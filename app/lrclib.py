"""
LRCLIB synced-lyrics fetcher and validator, ported from the original sockseek setup.

Features:
  * Strict artist / title / album / duration matching
  * Chronological LRC timestamp validation (rejects plain/unsynced lyrics)
  * Polite throttling + 429/503 exponential backoff with jitter
  * Persistent `track_lyrics` state so audio status is never affected:
      VERIFIED  -> saved `.lrc` sidecar next to the audio file
      NOT_FOUND -> track not on LRCLIB (no automatic retry)
      NO_SYNCED -> only plain lyrics exist (no automatic retry)
      RETRY     -> temporary error / rate limit (retry after 24h)
"""
from __future__ import annotations

import os
import random
import re
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

import requests

LRCLIB_URL = "https://lrclib.net/api/get"
REQUEST_TIMEOUT = 20
MAX_REQUEST_ATTEMPTS = 3
RETRY_DELAY_SECONDS = 2
MAX_DURATION_DIFFERENCE = 15.0
MAX_DURATION_RATIO = 0.10
USER_AGENT = "musicsync-lrclib/1.0"

TIMESTAMP_RE = re.compile(r"\[(\d{1,3}):(\d{2}(?:\.\d{1,3})?)\]")


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def normalize(text: str | None) -> str:
    return re.sub(r"[^a-z0-9]+", "", (text or "").lower())


def validate_lrc(lrc: str | None, duration_s: float) -> tuple[bool, str]:
    if not lrc or not lrc.strip():
        return False, "No synced lyrics returned"
    timestamps: list[float] = []
    lyric_lines = 0
    for line in lrc.splitlines():
        matches = TIMESTAMP_RE.findall(line)
        if not matches:
            continue
        lyric_text = TIMESTAMP_RE.sub("", line).strip()
        for minutes, seconds in matches:
            total = int(minutes) * 60 + float(seconds)
            if total < 0:
                return False, "Negative timestamp"
            if total > duration_s + MAX_DURATION_DIFFERENCE:
                return False, f"Timestamp {total:.2f}s exceeds audio duration"
            timestamps.append(total)
        if lyric_text:
            lyric_lines += 1
    if not timestamps:
        return False, "No valid timestamps found"
    if lyric_lines < 3:
        return False, "Too little lyric text"
    if timestamps != sorted(timestamps):
        return False, "Timestamps are not chronological"
    return True, f"{len(timestamps)} timestamps, {lyric_lines} lyric lines"


def strict_match(track: dict, result: dict) -> tuple[bool, str]:
    if normalize(track["artist"]) != normalize(result.get("artistName")):
        return False, f"artist mismatch: {result.get('artistName')!r} != {track['artist']!r}"
    if normalize(track["title"]) != normalize(result.get("trackName")):
        return False, f"title mismatch: {result.get('trackName')!r} != {track['title']!r}"
    if normalize(track["album"]) != normalize(result.get("albumName")):
        return False, f"album mismatch: {result.get('albumName')!r} != {track['album']!r}"
    spotify_duration = float(track["duration_s"])
    lrclib_duration = float(result.get("duration") or 0)
    difference = abs(spotify_duration - lrclib_duration)
    allowed = max(MAX_DURATION_DIFFERENCE, spotify_duration * MAX_DURATION_RATIO)
    if difference > allowed:
        return False, (
            f"duration mismatch: Spotify={spotify_duration:.2f}s, "
            f"LRCLIB={lrclib_duration:.2f}s, diff={difference:.2f}s"
        )
    return True, f"metadata match; duration diff {difference:.2f}s"


def fetch_lyrics(track: dict, throttle_s: float = 0.5) -> dict:
    duration_s = float(track["duration_s"])
    params = {
        "artist_name": track["artist"],
        "track_name": track["title"],
        "album_name": track["album"],
        "duration": duration_s,
    }
    response = None
    last_error = None
    for attempt in range(1, MAX_REQUEST_ATTEMPTS + 1):
        try:
            response = requests.get(
                LRCLIB_URL,
                params=params,
                timeout=REQUEST_TIMEOUT,
                headers={"User-Agent": USER_AGENT},
            )
            if response.status_code == 200:
                if throttle_s > 0:
                    time.sleep(throttle_s)
                break
            if response.status_code in (429, 503):
                if attempt < MAX_REQUEST_ATTEMPTS:
                    retry_after = response.headers.get("Retry-After")
                    delay = RETRY_DELAY_SECONDS * (2 ** (attempt - 1))
                    if retry_after:
                        try:
                            delay = min(float(retry_after), 30.0)
                        except (ValueError, TypeError):
                            pass
                    time.sleep(delay + random.uniform(0, 0.5))
                continue
            break
        except requests.RequestException as exc:
            last_error = exc
            if attempt < MAX_REQUEST_ATTEMPTS:
                time.sleep(RETRY_DELAY_SECONDS * (2 ** (attempt - 1)) + random.uniform(0, 0.5))

    if response is None:
        return {"ok": False, "lyrics": None, "provider_id": None,
                "reason": f"request error after {MAX_REQUEST_ATTEMPTS} attempts: {last_error}"}
    if response.status_code == 429:
        retry_after = response.headers.get("Retry-After")
        msg = "LRCLIB rate limited after retries"
        if retry_after:
            msg += f" (Retry-After: {retry_after}s)"
        return {"ok": False, "lyrics": None, "provider_id": None, "reason": msg}
    if response.status_code == 404:
        return {"ok": False, "lyrics": None, "provider_id": None,
                "reason": "NOT_FOUND: LRCLIB track not found"}
    if response.status_code != 200:
        return {"ok": False, "lyrics": None, "provider_id": None,
                "reason": f"LRCLIB HTTP {response.status_code}: {response.text[:300]}"}
    try:
        result = response.json()
    except ValueError:
        return {"ok": False, "lyrics": None, "provider_id": None,
                "reason": "LRCLIB returned invalid JSON"}

    matched, reason = strict_match(track, result)
    provider_id = str(result.get("id") or "")
    if not matched:
        return {"ok": False, "lyrics": None, "provider_id": provider_id, "reason": reason}
    lyrics = result.get("syncedLyrics")
    if not lyrics:
        return {"ok": False, "lyrics": None, "provider_id": provider_id,
                "reason": "NO_SYNCED: No synced lyrics available"}
    valid, validation_reason = validate_lrc(lyrics, duration_s)
    if not valid:
        return {"ok": False, "lyrics": None, "provider_id": provider_id,
                "reason": f"LRC validation failed: {validation_reason}"}
    return {"ok": True, "lyrics": lyrics.strip() + "\n", "provider_id": provider_id,
            "reason": validation_reason}


def _atomic_write_text(path: Path, text: str) -> None:
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(text, encoding="utf-8")
    os.replace(tmp, path)


def save_lyrics(db, track: dict, result: dict) -> Path:
    audio_path = Path(track["file_path"])
    if not audio_path.is_absolute():
        raise ValueError(f"Track file_path is not absolute: {audio_path}")
    if not audio_path.exists():
        raise FileNotFoundError(f"Audio file does not exist: {audio_path}")
    lrc_path = audio_path.with_suffix(".lrc")
    _atomic_write_text(lrc_path, result["lyrics"])
    now = utc_now()
    with db:
        db.execute(
            """INSERT INTO track_lyrics (
                 track_id, status, source, sync_type, lyrics_path, verified,
                 attempt_count, last_attempt_at, next_attempt_at, provider_id, last_error, updated_at
               ) VALUES (?, 'VERIFIED', 'lrclib', 'synced', ?, 1, 1, ?, NULL, ?, NULL, ?)
               ON CONFLICT(track_id) DO UPDATE SET
                 status='VERIFIED', source='lrclib', sync_type='synced',
                 lyrics_path=excluded.lyrics_path, verified=1,
                 attempt_count=track_lyrics.attempt_count + 1,
                 last_attempt_at=excluded.last_attempt_at, next_attempt_at=NULL,
                 provider_id=excluded.provider_id, last_error=NULL, updated_at=excluded.updated_at""",
            (track["id"], str(lrc_path), now, result["provider_id"], now),
        )
    return lrc_path


def record_failure(db, track_id: str, reason: str) -> None:
    now = utc_now()
    if reason.startswith("NOT_FOUND:"):
        status, next_attempt = "NOT_FOUND", None
    elif reason.startswith("NO_SYNCED:"):
        status, next_attempt = "NO_SYNCED", None
    else:
        status = "RETRY"
        next_attempt = (datetime.now(timezone.utc) + timedelta(hours=24)).isoformat()
    with db:
        db.execute(
            """INSERT INTO track_lyrics (
                 track_id, status, attempt_count, last_attempt_at, next_attempt_at, last_error, updated_at
               ) VALUES (?, ?, 1, ?, ?, ?, ?)
               ON CONFLICT(track_id) DO UPDATE SET
                 status=excluded.status,
                 attempt_count=track_lyrics.attempt_count + 1,
                 last_attempt_at=excluded.last_attempt_at,
                 next_attempt_at=excluded.next_attempt_at,
                 last_error=excluded.last_error,
                 updated_at=excluded.updated_at""",
            (track_id, status, now, next_attempt, reason, now),
        )


def process_track(db, track: dict, throttle_s: float = 0.5) -> tuple[bool, str]:
    result = fetch_lyrics(track, throttle_s=throttle_s)
    if not result["ok"]:
        record_failure(db, track["id"], result["reason"])
        return False, result["reason"]
    try:
        lrc_path = save_lyrics(db, track, result)
    except Exception as exc:  # noqa: BLE001
        reason = f"Failed to save lyrics: {exc}"
        record_failure(db, track["id"], reason)
        return False, reason
    return True, f"VERIFIED ({result['reason']}) -> {lrc_path}"
