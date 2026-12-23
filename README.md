<div align="center">

# aaluchan-music

**Self-hosted Spotify playlist sync that hunts for lossless FLAC first, stays playable after the first miss, and verifies every file before it touches your library.**

[![CI](https://github.com/satyamchanana/aaluchan-music/actions/workflows/docker.yml/badge.svg)](https://github.com/satyamchanana/aaluchan-music/actions/workflows/docker.yml)
![Platform](https://img.shields.io/badge/platform-linux%2Famd64-2f363d)
![Python](https://img.shields.io/badge/python-3.12-2f363d)
![Docker](https://img.shields.io/badge/image-GHCR-2f363d)

[Quick start](#quick-start) · [How it works](#how-it-works) · [Discovery](#listenbrainz-discovery) · [Dashboard](#the-dashboard) · [Configuration](docs/configuration.md) · [Troubleshooting](docs/troubleshooting.md)

</div>

<!-- Add screenshots to docs/screenshots/ and uncomment:
![Tracks ledger](docs/screenshots/tracks.png)
-->

---

One container runs the nightly scheduler, download and verification pipeline, and web dashboard. Drop in your `.env`, log in to Spotify once, and point Navidrome or Jellyfin at the same folder.

## Highlights

| | |
|---|---|
| **Lossless first, playable fast** | Searches Soulseek for strict FLAC (`sockseek` `v3.1.0` persistent daemon). If the first try misses, `spotdl` (then verified YouTube) grabs a playable backup in the same run — while Soulseek still completes all 3 tries and replaces the lossy copy whenever a verified FLAC turns up. |
| **Strict verification** | Every file stays in staging until it passes real-codec, Unicode-safe title-match, duration, version-conflict (`live`/`remix`/`cover`/`karaoke`), and full `ffmpeg` decode checks, plus a spectral flag for low-bitrate lossy transcodes. |
| **Music discovery built in** | Optional **ListenBrainz** integration pulls Weekly Exploration, Daily Jams, or Weekly Jams into `/music/Discover/` with zero extra containers — sharing the single Soulseek login and skipping tracks you already own. |
| **Library-ready output** | Embeds album art (Spotify + MusicBrainz/Cover Art Archive fallback + `cover.jpg`), writes EBU R128 ReplayGain tags, fetches validated LRCLIB synced `.lrc` lyrics, and writes `.m3u8` playlists in order. |
| **Calm, fast dashboard** | Monochrome index-ledger UI (light/dark, phone-ready) with live progress, keyboard navigation, track strip, **Discover** settings, playlist switching, uploads, and live/daemon log viewers. |
| **Safe by default** | Runs as `PUID:PGID`, binds to `127.0.0.1` by default, requires a password on non-loopback hosts, confines UI paths to `/music`, and backs up replaced 16-bit originals for 30 days when hi-res upgrades are enabled. |

---

## How it works

```mermaid
flowchart TD
    A["Nightly schedule or Sync now"] --> B["Read Spotify playlist or Exportify CSV"]
    B --> C["Optional: fetch ListenBrainz discovery"]
    C --> D["Reconcile disk state and process inbox"]
    D --> E{"Track missing?"}
    E -->|yes| F["Soulseek: FLAC only, up to 3 tries"]
    F -->|1st miss| G["spotdl backup in same run"]
    G -->|exhausted| H["YouTube recovery: title and length checked"]
    F -->|found| V
    G -->|found| V
    H -->|found| V
    H -->|nothing usable| X["Needs help in dashboard"]
    V["Verify: codec, title, length, version, decode, transcode check"] -->|pass| L["Move into library"]
    V -->|fail| M["Count as miss and retry later"]
    L --> N["Album art, ReplayGain, synced .lrc lyrics"]
    N --> O["Write Playlist.m3u8 and Discover.m3u8"]
```

**Lifecycle of a track (default settings)**

| Stage | Behaviour |
|---|---|
| **Run 1** | Soulseek searches for a lossless FLAC. On a miss, `spotdl` grabs a verified backup copy in the same run so you can listen immediately. |
| **Runs 2 & 3** | Soulseek retries (at least 20 hours apart) even if a lossy copy is already in your library. A verified FLAC replaces and removes the lossy copy. |
| **After `spotdl` (5 tries)** | One `yt-dlp` recovery pass. Rejects live/remix/karaoke titles, requires title similarity, and prefers official / `- Topic` channels. |
| **Lossy after 3 Soulseek tries** | Checks Soulseek every 14 days (up to 6 times) for a lossless upgrade. |
| **Still missing** | Appears under **Needs help** — click **Search again** or upload a file you own. |

Large initial syncs are capped at `soulseek.max_tracks_per_run` (`1000`).

---

## Requirements

- Linux host (NAS, mini PC, server) with **Docker + Compose plugin** (`linux/amd64` only).
- **Spotify developer app** (app owner needs Premium), or an [Exportify](https://exportify.net) CSV with no Premium required.
- Dedicated free **Soulseek account** (one login per account — never share it with Nicotine+ or `slskd`).
- Writable music directory (`MUSIC_DIR`, ~25–40 MB per FLAC track).

---

## Quick start

Pre-built images are tested and published to GHCR on every push to `main` (skipping the ~20-minute NAS build).

### 1. Create the folder and config

```bash
mkdir musicsync && cd musicsync
curl -fsSLO https://raw.githubusercontent.com/satyamchanana/aaluchan-music/main/docker-compose.ghcr.yml
curl -fsSL  https://raw.githubusercontent.com/satyamchanana/aaluchan-music/main/.env.example -o .env
chmod 600 .env && nano .env
```

Check your user IDs with `id <your-user>` and set `PUID`, `PGID`, `TZ`, `MUSIC_DIR`, `DATA_DIR`, `WEB_PASSWORD`, and your Spotify/Soulseek variables. *(Tip: add `dns: [1.1.1.1, 8.8.8.8]` to the service if your router has slow DNS.)*

### 2. Start the container

```bash
docker compose -f docker-compose.ghcr.yml up -d
```

### 3. Authorise Spotify once and run preflight checks

```bash
docker compose -f docker-compose.ghcr.yml run --rm musicsync spotify-auth
docker compose -f docker-compose.ghcr.yml run --rm musicsync doctor
```

### 4. Open the dashboard

Go to **<http://127.0.0.1:8686>** (username: anything, password: `WEB_PASSWORD`). The first sync starts ~1 minute after boot.

<details>
<summary><strong>Build from source instead</strong></summary>

```bash
cp .env.example .env && chmod 600 .env
cp config/config.example.toml config/config.toml
docker compose up -d --build
docker compose run --rm musicsync spotify-auth
docker compose run --rm musicsync doctor
```

Note: `docker-compose.yml` uses `DATA_DIR` (not `APPDATA`) to avoid colliding with Windows's `%APPDATA%`.
</details>

<details>
<summary><strong>Spotify setup &amp; CSV mode (no Premium)</strong></summary>

1. Create an app at the [Spotify developer dashboard](https://developer.spotify.com/dashboard) (Personal tier requires an app owner with active Premium; up to 5 additional users).
2. Add the exact redirect URI: `http://127.0.0.1:8888/callback`.
3. Copy the client ID, client secret, and playlist ID (the segment after `/playlist/` and before `?`) into `.env`.

Spotify updated its Web API rules multiple times in 2026 — check its [December 2026 changelog](https://developer.spotify.com/personal/documentation/web-api/references/changes/december-2026) if `doctor` reports HTTP `403`.

**No Premium?** Export your playlist with [Exportify](https://exportify.net) to `config/playlist.csv`, set `SOURCE_TYPE=csv` in `.env` (leave Spotify variables blank), and add to `config/config.toml`:

```toml
[source]
csv_path = "/config/playlist.csv"
```
</details>

---

## ListenBrainz discovery

Mirror your listening history (e.g. from Navidrome or Last.fm) to [ListenBrainz](https://listenbrainz.org), then enable discovery directly in the dashboard's **Discover** tab:

1. Toggle **Enable ListenBrainz discovery**.
2. Enter your ListenBrainz username (public JSPF API — no token required).
3. Choose **Weekly Exploration**, **Daily Jams**, and/or **Weekly Jams**.
4. Click **Save discovery settings**, then **Sync now**.

Discovered tracks are saved under **`/music/Discover/`** with their own **`Discover.m3u8`**, deduplicated against your main Spotify playlist, and processed through the same single Soulseek session.

---

## The dashboard

| Tab | What it does |
|---|---|
| **Tracks** | Data strip (one cell per track), status/lyrics/discover filters, dense ruled ledger, and expandable detail with plain-language history, **Search again**, and **Use my own file**. |
| **Discover** | Configure ListenBrainz discovery playlists, username, per-run cap, and save paths under `/music`, plus a live table of discovered tracks. |
| **Playlists** | Add, switch, and remove Spotify playlists, set `/music`-confined save paths, and toggle pipeline stages (including opt-in 24-bit hi-res upgrades). |
| **Upload** | Instructions and live queues for files waiting to be filed or rejected from the inbox. |
| **Activity** | Live viewers for **Sync log**, **Soulseek live**, and **Daemon** logs. |

To reach the dashboard from your phone, keep `WEB_BIND=127.0.0.1` and place **Tailscale** or a **Cloudflare Tunnel** (with Access policy) in front of `http://127.0.0.1:8686` (or `http://musicsync:8686` on a shared Docker network).

---

## Using with Navidrome &amp; Jellyfin

- Point your server at the same root mounted to `MUSIC_DIR`. Files are written as `Artist/Album/Artist - Title.ext` with `cover.jpg` and `.lrc` sidecars.
- Playlists are written as `.m3u8` in order (`Playlist.m3u8` and optional `Discover/Discover.m3u8`).
- Enable **ReplayGain** in your player (e.g. **Symfonium**, **Feishin**, **Amperfy**) to normalise loudness across tracks.
- Working folders (`.musicsync-staging`, `_inbox`, `_replaced`) include `.ndignore` so Navidrome skips them.

---

## Configuration &amp; commands

Settings apply in order of lowest → highest priority: built-in defaults → `config/config.toml` → `MUSICSYNC__SECTION__KEY` env vars (`_FILE` suffix for secrets) → **settings saved in the dashboard** (`/data/ui_settings.json`).

All **79 settings** are generated and documented in **[docs/configuration.md](docs/configuration.md)**.

Run CLI commands via `docker compose -f docker-compose.ghcr.yml run --rm musicsync <command>` (or `docker exec -u PUID:PGID musicsync python /app/musicsync.py <command>` — never omit `-u`, or SQLite/token files become root-owned):

| Command | Purpose |
|---|---|
| `doctor` | Preflight check of tools, folders, permissions, and source access |
| `status` | Track, format, lyrics, and error counts |
| `audit` | Flagged tracks (lossy copies, length diffs, suspect transcodes, missing art) |
| `run --dry-run` | Show what the next sync would process |
| `run --skip-soulseek` | Run everything except Soulseek (fallback, art, ReplayGain, lyrics) |
| `retry [--id ID]` | Reopen tracks that gave up (or reset one track) |
| `hires-reset` | Re-open 16-bit FLAC tracks for 24-bit upgrade checks |
| `rebase-paths OLD NEW` | Rewrite stored paths after moving the library |
| `spotify-auth` | One-time Spotify OAuth login |

---

## Security

- Binds to `127.0.0.1` by default and **refuses to start on any non-loopback address without `WEB_PASSWORD`**.
- HTTP Basic Auth with constant-time comparison, custom `X-Requested-With` header required on all `POST` requests, and a strict CSP (`default-src 'none'`).
- UI-saved paths are resolved and confined to `/music`; uploads land only in the inbox with extension allow-listing and full verification.
- Drops to `PUID:PGID`, sets `no-new-privileges`, and writes the Spotify token with mode `600`.
- Does **not** provide HTTPS, multi-user accounts, or login rate-limiting — put Tailscale or Cloudflare Access in front for remote access.

---

## Back up, update &amp; roll back

**Consistent SQLite backup while running:**

```bash
docker exec -u "$PUID:$PGID" musicsync python -c "import sqlite3,os,time; os.makedirs('/data/backups',exist_ok=True); sqlite3.connect('/data/state.db').backup(sqlite3.connect('/data/backups/state-%s.db' % time.strftime('%F')))"
```

**Update:** `docker compose -f docker-compose.ghcr.yml pull && docker compose -f docker-compose.ghcr.yml up -d`

**Roll back:** Every CI build is tagged `sha-<commit>` — pin the image line (for example, `ghcr.io/satyamchanana/aaluchan-music:sha-a03b5d4`). `yt-dlp` updates automatically on start (`UPDATE_YTDLP=0` disables it).

---

## Troubleshooting

| Symptom | Likely cause |
|---|---|
| `Failed to read 4 bytes ... Remote connection closed` | Shared account (`KickedFromServerException`), slow DNS, or temporary IP block |
| Few results / hanging searches | CGNAT or missing TCP `49998` forward; VPN without port forwarding |
| `Permission denied` on `/data` or `/music` | `PUID:PGID` mismatch or `docker exec` run as root |
| Dashboard disabled / unhealthy | `WEB_PASSWORD` is empty |
| Sync seems idle | 20-hour retry spacing — check with `run --dry-run` |
| `502` on Cloudflare Tunnel | Origin doesn't match `WEB_BIND`, or `https://` instead of `http://` |

Full fixes and community-reported notes are in **[docs/troubleshooting.md](docs/troubleshooting.md)**.

---

## Development

```text
app/            musicsync.py, supervisor.py, webui.py + web/index.html, lrclib.py
tests/          unit tests and config-docs drift check
tools/          gen_config_docs.py (generates docs/configuration.md)
docs/           configuration.md, troubleshooting.md
config/         config.example.toml
```

```bash
pip install mutagen requests
python -m unittest discover -s tests -v
python tools/gen_config_docs.py
```

See [CHANGELOG.md](CHANGELOG.md) for release history.

## Responsible use &amp; credits

This project automates tools that can download copyrighted music. You are solely responsible for what you download and for complying with local laws and service terms. Not affiliated with Spotify, Soulseek, ListenBrainz, YouTube, or any upstream tool.

Built on [sockseek](https://github.com/fiso64/sockseek), [spotDL](https://github.com/spotDL/spotify-downloader), [yt-dlp](https://github.com/yt-dlp/yt-dlp), [LRCLIB](https://lrclib.net), [MusicBrainz](https://musicbrainz.org) &amp; Cover Art Archive, [ListenBrainz](https://listenbrainz.org), [mutagen](https://github.com/quodlibet/mutagen), and [FFmpeg](https://ffmpeg.org).

## License

<!-- Choose a license (e.g. MIT, GPL-3.0), add a LICENSE file, and update this line. -->
No license has been selected yet.
