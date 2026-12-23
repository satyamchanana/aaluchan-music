#!/usr/bin/env python3
"""Generate docs/configuration.md from the defaults in app/musicsync.py.

    python tools/gen_config_docs.py           # rewrite docs/configuration.md
    python tools/gen_config_docs.py --check   # exit 1 if the file is out of date (used by CI / tests)

Every setting must have a description below, so adding a setting without documenting it fails the build.
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "app"))
import musicsync as ms  # noqa: E402

OUT = ROOT / "docs" / "configuration.md"
SECRET = "*Secret: set it through `.env` / an environment variable, not in `config.toml`.* "

SECTIONS = {
    "paths": ("Paths", "Where things live. In the container the music root is mounted at `/music` and state at `/data`."),
    "source": ("Source", "Where the main playlist comes from."),
    "discovery": ("ListenBrainz discovery (opt-in)", "Pulls created-for recommendation playlists (e.g. Weekly Exploration) into a separate folder using the same single Soulseek login."),
    "soulseek": ("Soulseek", "The first, lossless-only attempt, run through `sockseek`."),
    "fallback": ("spotdl backup", "Runs right after `after_slsk_attempts` Soulseek misses so tracks are playable while Soulseek keeps trying."),
    "youtube": ("YouTube recovery", "One last, title- and duration-checked attempt after spotdl."),
    "upgrade": ("Lossy to FLAC upgrades", "Tracks that only have a lossy backup copy keep looking for a FLAC."),
    "hires_upgrade": ("Hi-res upgrade (opt-in)", "Off by default: fake upsampled \"24-bit\" files circulate and cannot be reliably detected."),
    "verify": ("Verification", "Every file is checked in staging before it enters the library."),
    "art": ("Album art", "Embedded covers plus a `cover.jpg` per album folder."),
    "loudness": ("ReplayGain", "EBU R128 loudness measured with ffmpeg and written as ReplayGain tags."),
    "lyrics": ("Synced lyrics", "LRCLIB `.lrc` sidecar files next to each track."),
    "web": ("Web interface", "The dashboard on port 8686."),
    "schedule": ("Schedule", "When the nightly sync runs (container timezone, `TZ`)."),
}

D = {
    "paths.library": "Folder for this playlist's music, laid out as `Artist/Album/Artist - Title.ext`. **Required.** Must be inside the music root.",
    "paths.staging": "Scratch folder for downloads before they are verified. Default: `<library parent>/.musicsync-staging`. Keep it on the same filesystem as the library so moves are atomic.",
    "paths.inbox": "Drop files you own here (or upload them in the web UI); they are matched, verified and filed. Default: `<library parent>/_inbox`.",
    "paths.state_dir": "Database (`state.db`), Spotify token, UI settings and logs. `/data` in the container.",
    "paths.playlist_file": "The generated `.m3u8`, in Spotify order. Default: `<library>/Playlist.m3u8`.",
    "paths.sockseek": "Path or command name of the sockseek binary (`/usr/local/bin/sockseek` in the container).",
    "paths.spotdl": "Path or command name of spotdl (`/usr/local/bin/spotdl` in the container).",
    "paths.lyrics_script": "Optional external lyrics script, run as `python <script> <library>`. Not needed: LRCLIB lyrics are built in.",
    "source.type": "`spotify` (Spotify Web API with your own app) or `csv` (an Exportify export; re-export by hand when the playlist changes).",
    "source.playlist_id": "Spotify playlist ID or URL's ID part. Playlists can also be added and switched in the web UI.",
    "source.client_id": "Client ID of your Spotify developer app.",
    "source.client_secret": SECRET + "Client secret of your Spotify developer app.",
    "source.csv_path": "Path to the Exportify CSV when `type = \"csv\"`.",
    "discovery.enabled": "Fetch ListenBrainz created-for playlists (requires `discovery.username`). Runs inside the same container and shares the single Soulseek login.",
    "discovery.username": "Your ListenBrainz username (public JSPF API, no auth token required).",
    "discovery.playlists": "List of created-for playlist tags to pull (for example `[\"weekly-exploration\"]`, `\"daily-jams\"`, `\"weekly-jams\"`).",
    "discovery.max_tracks": "Maximum number of discovery tracks kept active per run.",
    "discovery.library": "Separate folder for discovered tracks. Default: `<library parent>/Discover`.",
    "discovery.playlist_file": "Separate `.m3u8` written for discovery tracks. Default: `<discovery.library>/Discover.m3u8`.",
    "soulseek.username": SECRET + "Soulseek login. Use a dedicated account: one login per account, a second login kicks the first.",
    "soulseek.password": SECRET + "Password for the Soulseek account.",
    "soulseek.max_attempts": "Soulseek tries per track before switching to periodic upgrade checks (0-10; also adjustable in the web UI).",
    "soulseek.min_gap_hours": "Minimum hours between two attempts on the same track, so retries really are spread over days.",
    "soulseek.max_tracks_per_run": "Cap on tracks searched in one run.",
    "soulseek.length_tol": "Seconds of length difference sockseek tolerates when matching (`--length-tol`).",
    "soulseek.run_timeout_minutes": "Hard limit for one sockseek batch. Tracks not reached do not lose an attempt.",
    "soulseek.concurrent_jobs": "Downloads sockseek runs in parallel (`--concurrent-jobs`).",
    "soulseek.concurrent_searches": "Searches sockseek runs in parallel (`--concurrent-searches`).",
    "soulseek.search_timeout_ms": "How long to wait for peers to answer a search. sockseek's own default is 5 s, which cuts replies off.",
    "soulseek.connect_timeout_ms": "Timeout for connecting and logging in to the Soulseek server; raise it on slow links.",
    "soulseek.use_daemon": "Run a persistent sockseek daemon for each batch instead of one process per run.",
    "soulseek.daemon_port": "Local port of that daemon's HTTP API (127.0.0.1 only).",
    "soulseek.extra_args": "Extra flags appended to every sockseek call (list of strings).",
    "fallback.enabled": "Use spotdl for tracks Soulseek couldn't supply.",
    "fallback.format": "spotdl output format (`m4a`, `mp3`, `opus`, ...).",
    "fallback.audio": "spotdl audio providers, tried in order.",
    "fallback.after_slsk_attempts": "Soulseek misses required before spotdl/YouTube step in (default `1` so you get audio right away; Soulseek still retries up to `soulseek.max_attempts` and replaces the lossy copy if a FLAC turns up).",
    "fallback.max_attempts": "spotdl tries per track before YouTube recovery.",
    "fallback.min_gap_hours": "Minimum hours between spotdl attempts on a track.",
    "fallback.per_track_timeout_s": "Seconds before a single spotdl download is abandoned.",
    "fallback.client_id": "Only if spotdl's own Spotify lookups fail: client ID of your Spotify app.",
    "fallback.client_secret": SECRET + "Matching client secret for spotdl.",
    "fallback.extra_args": "Extra flags appended to every spotdl call (list of strings).",
    "youtube.enabled": "Try yt-dlp once after spotdl is exhausted. Candidates with live/remix/karaoke-type titles are rejected.",
    "youtube.format": "Audio format of the recovered file.",
    "youtube.max_diff_s": "Largest duration difference (seconds) at which a YouTube result is considered at all. The file must still pass `verify.length_tol`.",
    "youtube.per_track_timeout_s": "Seconds before a single yt-dlp download is abandoned.",
    "upgrade.enabled": "Keep looking for a FLAC for tracks that only have a lossy copy.",
    "upgrade.every_days": "Days between those searches.",
    "upgrade.max_attempts": "Searches before giving up on the upgrade.",
    "hires_upgrade.enabled": "Check existing 16-bit FLACs for a verified 24-bit copy. Replaced files are backed up first.",
    "hires_upgrade.target_bit_depth": "Bit depth that counts as hi-res.",
    "hires_upgrade.max_attempts": "Checks per track before it is taken off the hi-res list.",
    "hires_upgrade.every_days": "Days between checks on the same track.",
    "hires_upgrade.max_per_run": "Tracks checked in one run.",
    "hires_upgrade.backup_days": "Days a replaced 16-bit original is kept in `<library>/_replaced/`.",
    "verify.length_tol": "Largest allowed difference (seconds) between a file's length and Spotify's. Bigger means rejected.",
    "verify.suspect_delta": "Differences above this (but within `length_tol`) are accepted and flagged `length_off`: possibly another edit or master.",
    "verify.deep": "Decode every file with ffmpeg before accepting it, to catch truncated or corrupt audio.",
    "verify.transcode_check": "`off`, `warn` (flag) or `reject`: spots a lossless file that was made from a low-bitrate lossy one (`<= 160 kbps` low-pass cliff; does not catch clean 320 kbps transcodes).",
    "verify.transcode_drop_db": "How far (dB) the level must fall from 12-15 kHz to above 18.5 kHz to flag a likely transcode. Tune it with `audit`.",
    "art.enabled": "Embed a cover in files that lack one.",
    "art.folder_cover": "Also write `cover.jpg` into each album folder (media servers read it first).",
    "art.musicbrainz_fallback": "Fall back to MusicBrainz and the Cover Art Archive when Spotify has no cover.",
    "art.timeout_s": "Seconds before a cover download is abandoned.",
    "art.max_tries": "Failed cover downloads are retried on later runs up to this many times.",
    "loudness.enabled": "Write ReplayGain tags (your player must have ReplayGain switched on to use them).",
    "loudness.target_lufs": "Target loudness. -18 LUFS is the ReplayGain 2.0 reference; Spotify itself normalises to about -14.",
    "loudness.max_per_run": "Files measured in one run.",
    "lyrics.enabled": "Fetch synced lyrics from LRCLIB.",
    "lyrics.max_per_run": "Tracks looked up in one run.",
    "lyrics.throttle_s": "Pause between LRCLIB requests, in seconds.",
    "web.host": "Address the web UI listens on. Keep `127.0.0.1` unless something trusted sits in front; `0.0.0.0` exposes it to your network.",
    "web.port": "Port of the web UI.",
    "web.password": SECRET + "Required unless the host is loopback; the UI refuses to start without it.",
    "schedule.time": "Time of day (`HH:MM`) for the nightly sync.",
    "schedule.jitter_minutes": "Random delay added to the start time.",
    "schedule.catch_up_hours": "If the last sync is older than this when the container starts, run one soon after boot.",
    "schedule.catch_up_delay_s": "Seconds to wait after boot before that catch-up run.",
}


def fmt_default(v) -> str:
    if isinstance(v, str):
        return f'`"{v}"`' if v else '`""`'
    return f"`{json.dumps(v)}`"


def render() -> str:
    missing = [f"{s}.{k}" for s, d in ms.DEFAULTS.items() for k in d if f"{s}.{k}" not in D]
    extra = [k for k in D if k.split(".")[0] not in ms.DEFAULTS or k.split(".")[1] not in ms.DEFAULTS[k.split(".")[0]]]
    if missing or extra:
        raise SystemExit(f"undocumented settings: {missing}; descriptions for unknown settings: {extra}")
    out = [
        "# Configuration reference",
        "",
        "<!-- Generated by tools/gen_config_docs.py from app/musicsync.py. Do not edit by hand. -->",
        "",
        "Settings are read from, lowest to highest priority:",
        "",
        "1. built-in defaults,",
        "2. `config/config.toml`,",
        "3. environment variables named `MUSICSYNC__SECTION__KEY` (for example `MUSICSYNC__SOULSEEK__MAX_ATTEMPTS=5`). "
        "Append `_FILE` to read the value from a file (Docker secrets). Lists accept JSON or comma-separated text,",
        "4. settings saved from the web UI (`/data/ui_settings.json`: active playlist, saved paths, pipeline toggles).",
        "",
        "Unknown keys in `config.toml` are not rejected, so check spelling against this page.",
        "",
    ]
    for sec, (title, intro) in SECTIONS.items():
        out += [f"## {title}", "", f"`[{sec}]` {intro}", "", "| Setting | Default | What it does |", "|---|---|---|"]
        for key, default in ms.DEFAULTS[sec].items():
            out.append(f"| `{key}` | {fmt_default(default)} | {D[f'{sec}.{key}']} |")
        out.append("")
    return "\n".join(out)


def main() -> int:
    text = render()
    if "--check" in sys.argv:
        ok = OUT.exists() and OUT.read_text() == text
        print("docs/configuration.md is up to date" if ok else "docs/configuration.md is OUT OF DATE: run python tools/gen_config_docs.py")
        return 0 if ok else 1
    OUT.parent.mkdir(exist_ok=True)
    OUT.write_text(text)
    print(f"wrote {OUT} ({sum(len(d) for d in ms.DEFAULTS.values())} settings)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
