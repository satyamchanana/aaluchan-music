"""
LRCLIB synced-lyrics fetcher and validator.

Features:
  * Strict `/api/get` lookup first, with automatic `/api/search` fallback that relaxes
    exact album-name matching (fixes deluxe / remastered / soundtrack edition misses)
  * Chronological LRC timestamp validation (rejects plain/unsynced lyrics)
  * Polite throttling + 429/503 exponential backoff with jitter
  * Persistent `track_lyrics` state so audio status is never affected:
      VERIFIED  -> saved `.lrc` sidecar next to the audio file
      NOT_FOUND -> track not on LRCLIB (rechecked after 30 days)
      NO_SYNCED -> only plain lyrics exist (rechecked after 30 days)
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
LRCLIB_SEARCH_URL = "https://lrclib.net/api/search"
REQUEST_TIMEOUT = 20
MAX_REQUEST_ATTEMPTS = 3
RETRY_DELAY_SECONDS = 2
MAX_DURATION_DIFFERENCE = 15.0
MAX_DURATION_RATIO = 0.10
RECHECK_MISS_DAYS = 30
USER_AGENT = "musicsync/1.0 (https://github.com/satyamchanana/aaluchan-music)"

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


def strict_match(track: dict, result: dict, require_album: bool = True) -> tuple[bool, str]:
    if normalize(track["artist"]) != normalize(result.get("artistName")):
        return False, f"artist mismatch: {result.get('artistName')!r} != {track['artist']!r}"
    if normalize(track["title"]) != normalize(result.get("trackName")):
        return False, f"title mismatch: {result.get('trackName')!r} != {track['title']!r}"
    if require_album and normalize(track["album"]) != normalize(result.get("albumName")):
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


def _get_with_retry(url: str, params: dict, throttle_s: float = 0.5):
    response = None
    last_error = None
    for attempt in range(1, MAX_REQUEST_ATTEMPTS + 1):
        try:
            response = requests.get(
                url,
                params=params,
                timeout=REQUEST_TIMEOUT,
                headers={"User-Agent": USER_AGENT},
            )
            if response.status_code == 200:
                if throttle_s > 0:
                    time.sleep(throttle_s)
                return response, None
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
            return response, None
        except requests.RequestException as exc:
            last_error = exc
            if attempt < MAX_REQUEST_ATTEMPTS:
                time.sleep(RETRY_DELAY_SECONDS * (2 ** (attempt - 1)) + random.uniform(0, 0.5))
    return response, last_error


def _accept_candidate(track: dict, result: dict, require_album: bool) -> dict | None:
    duration_s = float(track["duration_s"])
    matched, _reason = strict_match(track, result, require_album=require_album)
    if not matched:
        return None
    lyrics = result.get("syncedLyrics")
    if not lyrics:
        return None
    valid, validation_reason = validate_lrc(lyrics, duration_s)
    if not valid:
        return None
    return {
        "ok": True,
        "lyrics": lyrics.strip() + "\n",
        "provider_id": str(result.get("id") or ""),
        "reason": validation_reason,
    }


def _search_fallback(track: dict, throttle_s: float = 0.5) -> dict | None:
    """Fallback to `/api/search` matching artist + title + duration without requiring exact album name."""
    params = {"artist_name": track["artist"], "track_name": track["title"]}
    resp, _err = _get_with_retry(LRCLIB_SEARCH_URL, params, throttle_s=throttle_s)
    if resp is None or resp.status_code != 200:
        return None
    try:
        items = resp.json()
    except ValueError:
        return None
    if not isinstance(items, list):
        return None
    duration_s = float(track["duration_s"])
    candidates = []
    for item in items:
        if not isinstance(item, dict):
            continue
        ok = _accept_candidate(track, item, require_album=False)
        if ok:
            diff = abs(duration_s - float(item.get("duration") or 0))
            album_bonus = 0 if normalize(track["album"]) == normalize(item.get("albumName")) else 1
            candidates.append((album_bonus, diff, ok))
    if not candidates:
        return None
    candidates.sort(key=lambda x: (x[0], x[1]))
    return candidates[0][2]


def fetch_lyrics(track: dict, throttle_s: float = 0.5) -> dict:
    duration_s = float(track["duration_s"])
    params = {
        "artist_name": track["artist"],
        "track_name": track["title"],
        "album_name": track["album"],
        "duration": duration_s,
    }
    response, last_error = _get_with_retry(LRCLIB_URL, params, throttle_s=throttle_s)
    if response is None:
        return {"ok": False, "lyrics": None, "provider_id": None,
                "reason": f"request error after {MAX_REQUEST_ATTEMPTS} attempts: {last_error}"}
    if response.status_code == 429:
        retry_after = response.headers.get("Retry-After")
        msg = "LRCLIB rate limited after retries"
        if retry_after:
            msg += f" (Retry-After: {retry_after}s)"
        return {"ok": False, "lyrics": None, "provider_id": None, "reason": msg}

    saw_plain_only = False
    if response.status_code == 200:
        try:
            result = response.json()
        except ValueError:
            result = None
        if isinstance(result, dict):
            accepted = _accept_candidate(track, result, require_album=True)
            if accepted:
                return accepted
            # Accept matching artist/title/duration even if album edition differs.
            accepted_relaxed = _accept_candidate(track, result, require_album=False)
            if accepted_relaxed:
                return accepted_relaxed
            matched, _ = strict_match(track, result, require_album=False)
            if matched and not result.get("syncedLyrics"):
                saw_plain_only = True
    elif response.status_code not in (404,):
        return {"ok": False, "lyrics": None, "provider_id": None,
                "reason": f"LRCLIB HTTP {response.status_code}: {response.text[:300]}"}

    # Try `/api/search` (handles deluxe/remastered/single/soundtrack mismatches).
    found = _search_fallback(track, throttle_s=throttle_s)
    if found:
        return found

    if saw_plain_only:
        return {"ok": False, "lyrics": None, "provider_id": None,
                "reason": "NO_SYNCED: No synced lyrics available"}
    return {"ok": False, "lyrics": None, "provider_id": None,
            "reason": "NOT_FOUND: LRCLIB track not found"}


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
        status = "NOT_FOUND"
        next_attempt = (datetime.now(timezone.utc) + timedelta(days=RECHECK_MISS_DAYS)).isoformat()
    elif reason.startswith("NO_SYNCED:"):
        status = "NO_SYNCED"
        next_attempt = (datetime.now(timezone.utc) + timedelta(days=RECHECK_MISS_DAYS)).isoformat()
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
