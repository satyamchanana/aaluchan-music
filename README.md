# musicsync

Keeps a local music library in sync with a Spotify playlist, unattended:

1. **Soulseek first** (via `sockseek` `v3.1.0` with a persistent daemon & 20 s search timeout): lossless FLAC only, up to 3 tries per track spaced 20 h apart
2. **`spotdl` backup** for tracks Soulseek can't supply, followed by **duration-verified YouTube recovery** (`yt-dlp`), with lossy copies re-checked for a FLAC every 14 days
3. **Verifies every file** before it enters the library (real codec, length, right version, `ffmpeg` decode check, spectral transcode check)
4. **Album art + ReplayGain + synced lyrics**: Spotify covers with MusicBrainz/Cover Art Archive fallback (+ `cover.jpg`), EBU R128 ReplayGain tags, built-in LRCLIB `.lrc` sidecars, and `.m3u8` playlist in Spotify order
5. **Web UI** on port `8686`: track strip, filters, synced-lyrics chip, retry, setup warning banners, or upload a file you own

One container does all of it: scheduler, web UI, and tools.

## Quick start (pre-built image — fast, recommended for OMV / NAS)

GitHub Actions automatically builds and publishes `ghcr.io/satyamchanana/aaluchan-music:latest` on every push to `main`. Use [docker-compose.ghcr.yml](docker-compose.ghcr.yml) (no 25-minute local build!):

```bash
docker compose -f docker-compose.ghcr.yml up -d
docker exec -it musicsync python /app/musicsync.py spotify-auth   # one-time Spotify login (auto-chowns to PUID:PGID)
```

*(Note: on the very first publish, make the GHCR package Public on GitHub under your profile → Packages → `aaluchan-music` → Package settings if pulling without `docker login`.)*

To update later:

```bash
docker compose -f docker-compose.ghcr.yml pull && docker compose -f docker-compose.ghcr.yml up -d
```

## Quick start (build locally from source)

```bash
cp .env.example .env && chmod 600 .env              # paths, PUID/PGID, passwords
cp config/config.example.toml config/config.toml    # playlist id, Spotify client id
mkdir -p "$DATA_DIR" "$MUSIC_DIR" && chown "$PUID:$PGID" "$DATA_DIR"
docker compose up -d --build
docker compose run --rm musicsync spotify-auth      # one-time Spotify login (prints a URL, you paste the redirect back)
docker compose run --rm musicsync doctor            # preflight checks
docker compose logs -f                              # watch the first sync (it starts ~1 minute after first boot)
```

Open <http://127.0.0.1:8686> (user: anything, password: `WEB_PASSWORD`).

> **Note:** `docker-compose.yml` uses `DATA_DIR` (instead of `APPDATA`) so it doesn't collide with Windows's built-in `%APPDATA%` variable.

## Commands

`docker compose run --rm musicsync <command>`

| command | what it does |
|---|---|
| `doctor` | checks tools, folders, Spotify access |
| `status` | counts (including synced lyrics) and latest problems |
| `audit` | tracks that may not match Spotify's version, lossy copies, missing art |
| `run --dry-run` | shows what the next sync would do |
| `retry [--id ID]` | reopens tracks that gave up (resets Soulseek, `spotdl`, and YouTube attempts) |
| `rebase-paths OLD NEW` | rewrites stored file paths after the library moved |
| `spotify-auth` | one-time Spotify login |

## What goes where

| container path | host (via `.env`) | notes |
|---|---|---|
| `/music` | `MUSIC_DIR` | same music root Navidrome reads; needs write access for `PUID:PGID` |
| `/data` | `DATA_DIR` | database, Spotify token, logs. **Back this up.** |
| `/config` | `./config` | `config.toml` (read-only) |

Ports:
- `8686/tcp` — Web UI (bound to `WEB_BIND`, default `127.0.0.1`)
- `49998/tcp` — Soulseek peer listen port (forward on your router if possible for higher FLAC hit rates)

Settings can also be set as `MUSICSYNC__SECTION__KEY` environment variables (e.g. `MUSICSYNC__SOULSEEK__MAX_ATTEMPTS=5`), or `..._FILE` to read a Docker secret.

## Updating

```bash
git pull
docker compose up -d --build
```

`yt-dlp` is refreshed automatically each time the container starts (`UPDATE_YTDLP=0` to disable). To change the `sockseek` version, update both `SOCKSEEK_VERSION` and `SOCKSEEK_SHA256_X64` in `.env` (the build refuses a binary whose checksum differs).

## Reaching the UI from your phone

Keep `WEB_BIND=127.0.0.1` and put a private route in front of it: Tailscale, or a Cloudflare Tunnel with an Access policy (point the hostname at `http://musicsync:8686` if cloudflared shares a Docker network with this container, otherwise at `http://<host-ip>:8686`). `WEB_BIND=0.0.0.0` exposes it to your whole LAN; the password is then your only protection.

## Troubleshooting

- **UI says it's disabled / container unhealthy**: `WEB_PASSWORD` is empty. The nightly sync still runs.
- **Permission denied in `/music`**: `PUID:PGID` can't write there. Check with `id <user>`.
- **Low/zero results on Soulseek**: use a dedicated account (one login per account — Nicotine+ or another server sharing the same login will fight it), forward TCP `49998` on your router, or avoid VPNs without port forwarding (e.g. Cloudflare WARP).
- **`spotdl` metadata errors**: set `[fallback].client_id` / `client_secret` to your own Spotify dev app.
- **Sync seems idle**: spacing rule. A track isn't retried within 20 h of its last attempt. `run --dry-run` shows what is due.
