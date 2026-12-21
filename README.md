# musicsync (`aaluchan-music`)

Keeps a local music library in sync with a Spotify playlist, unattended — one container does the scheduler, web UI, and download/verification tools:

1. **Soulseek first** (via `sockseek` `v3.1.0` with a persistent daemon on `127.0.0.1:5030`, `20 s` search timeout, and `30 s` connect timeout): strict lossless FLAC only (`--format flac`), up to 3 tries per track spaced 20 h apart
2. **`spotdl` backup → verified YouTube recovery** (`yt-dlp`) for tracks Soulseek can't supply: YouTube candidates are filtered for `live`/`remix`/etc. conflicts, require >= 60% title-token similarity before matching duration, and prefer `- Topic` / official channels. Lossy copies are re-checked for a FLAC every 14 days
3. **Verifies every file before it enters the library**: real codec, duration tolerance, version-conflict check, `ffmpeg` decode check, and spectral transcode check
4. **Opt-in 24-bit hi-res upgrade queue** (`[hires_upgrade]`, disabled by default): checks existing 16-bit FLACs for 24-bit copies up to 3 runs then retires them, never deletes your 16-bit copy (originals are backed up to `<library>/_replaced/` for 30 days with `.ndignore`)
5. **Album art + ReplayGain + synced lyrics**: Spotify covers with MusicBrainz / Cover Art Archive fallback (+ `cover.jpg`), EBU R128 ReplayGain tags, built-in LRCLIB synced `.lrc` sidecars (with `/api/search` fallback, album-relaxed matching, and 30-day retry for `NOT_FOUND` / `NO_SYNCED`), and `.m3u8` playlist in Spotify order
6. **Index-ledger Web UI** on port `8686`: monochrome light/dark theme (`prefers-color-scheme`) with amber signal color, ruled table (collapses below 640 px for phones), keyboard-focusable track strip, custom playlists and `/music`-confined save paths, pipeline toggles, live Soulseek progress bar, 60 s run heartbeats, file upload for tracks you own, and `Sync log` / `Soulseek live log` / `Daemon` log viewers

---

## Quick start (pre-built GHCR image — recommended for OMV / NAS)

GitHub Actions tests and publishes `ghcr.io/satyamchanana/aaluchan-music:latest` on code pushes to `main`. Use [docker-compose.ghcr.yml](docker-compose.ghcr.yml) so you skip the ~20–25 minute local build on a NAS.

1. Paste [docker-compose.ghcr.yml](docker-compose.ghcr.yml) into OpenMediaVault (**Services → Compose → Files → Create**) or save it locally, and fill in the required environment variables (`MUSIC_DIR`, `SPOTIFY_PLAYLIST_ID`, `SPOTIFY_CLIENT_ID`, `SPOTIFY_CLIENT_SECRET`, `WEB_PASSWORD`, and optional `SLSK_USER` / `SLSK_PASS`).
2. **Recommended on home routers / NAS boxes:** add explicit fast DNS servers to the service so Soulseek doesn't stall on slow router/IPv6 DNS lookups:
   ```yaml
   dns:
     - 1.1.1.1
     - 8.8.8.8
   ```
3. Start the container and run the one-time Spotify login as `PUID:PGID` (not root):
   ```bash
   docker compose -f docker-compose.ghcr.yml up -d
   docker exec -it -u 1000:100 musicsync python /app/musicsync.py spotify-auth
   ```
   *(If you're pulling without `docker login`, make sure the GHCR package is set to **Public** under GitHub Profile → Packages → `aaluchan-music` → Package settings.)*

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
docker compose run --rm musicsync spotify-auth      # prints a URL, paste the redirect URL back
docker compose run --rm musicsync doctor            # preflight checks
docker compose logs -f                              # watch the first sync (~1 min after boot)
```

Open <http://127.0.0.1:8686> (username: anything, password: `WEB_PASSWORD`).

> **Note:** `docker-compose.yml` uses `DATA_DIR` (instead of `APPDATA`) so it doesn't collide with Windows's built-in `%APPDATA%` environment variable.

---

## Commands

Prefer `docker compose run --rm musicsync <command>` or `docker exec -u 1000:100 musicsync python /app/musicsync.py <command>` so SQLite and token files never end up owned by `root`.

| command | what it does |
|---|---|
| `doctor` | checks tools, folders, permissions, and Spotify access |
| `status` | library counts (FLAC/lossy/missing/synced lyrics) and latest problems |
| `audit` | tracks that may not match Spotify's version, lossy copies, or missing art |
| `run --dry-run` | shows what the next sync would do (may still register existing files) |
| `run --skip-soulseek` | runs everything except Soulseek (great for finishing `spotdl`, YouTube, art, ReplayGain, and lyrics while Soulseek cools down) |
| `run --skip-fallback` | runs Soulseek + post-processing without `spotdl` / YouTube fallback |
| `run --ignore-gap` | ignores the 20 h spacing between attempts (use sparingly — burns retries!) |
| `retry [--id ID]` | reopens tracks that `GAVE_UP` (resets Soulseek, `spotdl`, and YouTube attempts) |
| `hires-reset` | re-opens 16-bit FLAC tracks for 24-bit upgrade checks (when `[hires_upgrade].enabled = true`) |
| `rebase-paths OLD NEW` | rewrites stored file paths in `state.db` after moving your library |
| `spotify-auth` | one-time Spotify OAuth login (auto-`chown`s `/data/spotify_token.json` to `PUID:PGID`) |

---

## What goes where

| container path | host (via `.env`) | notes |
|---|---|---|
| `/music` | `MUSIC_DIR` | same music root Navidrome/Jellyfin reads; needs write access for `PUID:PGID` |
| `/data` | `DATA_DIR` | `state.db`, `spotify_token.json`, `ui_settings.json`, logs. **Back this up.** |
| `/config` | `./config` | `config.toml` (read-only) |

Ports:
- `8686/tcp` — Web UI (bound to `WEB_BIND`, default `127.0.0.1`)
- `49998/tcp` — Soulseek peer listen port (forward on your router if possible for higher FLAC hit rates)

Any setting in [config/config.example.toml](config/config.example.toml) can be overridden with `MUSICSYNC__SECTION__KEY` (e.g. `MUSICSYNC__SOULSEEK__MAX_ATTEMPTS=5`, `MUSICSYNC__SOULSEEK__CONNECT_TIMEOUT_MS=30000`, `MUSICSYNC__HIRES_UPGRADE__ENABLED=true`), or `..._FILE` to read a Docker secret. Settings changed in the Web UI (custom playlists, save paths confined to `/music`, pipeline toggles) persist in `/data/ui_settings.json`.

---

## Reaching the UI from your phone

`WEB_BIND` defaults to `127.0.0.1` so the Web UI isn't accidentally exposed on your whole LAN.

- **Tailscale:** keep `WEB_BIND=127.0.0.1` and serve/proxy `http://127.0.0.1:8686`.
- **Cloudflare Tunnel (`cloudflared`):**
  - If `cloudflared` runs on the **host** (`network_mode: host` or systemd service): keep `WEB_BIND=127.0.0.1` and point the tunnel origin to `http://127.0.0.1:8686`.
  - If `cloudflared` runs in a **separate Docker container** on the **same Docker network**: point it to `http://musicsync:8686` (no `0.0.0.0` needed).
  - If `cloudflared` points to your **server's LAN IP** (e.g. `http://192.168.1.x:8686`): you must set `WEB_BIND=0.0.0.0`.
  - Always use **`http://`** (not `https://`) for the local origin URL.
- **Plain LAN:** `WEB_BIND=0.0.0.0` exposes port `8686` to your whole LAN; `WEB_PASSWORD` is then your only protection.

Protect public tunnels with a Cloudflare Access policy.

---

## Updating, testing, and rolling back

- **Pre-built image:** `docker compose -f docker-compose.ghcr.yml pull && docker compose -f docker-compose.ghcr.yml up -d`
- **Local build:** `git pull && docker compose up -d --build`
- **`yt-dlp`:** refreshes automatically at container start (`UPDATE_YTDLP=0` to disable).
- **`sockseek` pin:** update both `SOCKSEEK_VERSION` and `SOCKSEEK_SHA256_X64` in `.env` (the Docker build verifies the SHA-256 and refuses a mismatch).
- **Tests:** CI runs `py_compile`, `unittest` (`tests/`), and a container CLI smoke test before publishing `:latest`. Run locally with:
  ```bash
  python -m unittest discover -s tests -v
  ```
- **UI rollback:** if you prefer the earlier dark glassmorphic One UI theme over the monochrome index-ledger redesign, check out commit `565df44`.

---

## Known issues & troubleshooting

### 1. Soulseek: `Failed to read 4 bytes from 208.76.170.59:2271: Remote connection closed` (followed by `TimeoutException: 5000 milliseconds`)
We hit this exact failure on `aaluboi` even after DNS and TCP were fast and even with a brand-new throwaway username — proving it was **not** the account password, DNS, `sockseek`, or `musicsync`.

**What external Soulseek / `slskd` / `Soulseek.NET` sources report:**
- **Temporary IP block / rate-limit (most common):** `vps.slsknet.org` (`208.76.170.59:2271`) drops connections right after login when the same account logs in from two machines at once or when a client spams rapid reconnect loops (like `sockseek`'s 1 s → 2 s → 4 s → 8 s retry backoff during a slow DNS stall). **Fix:** stop all Soulseek clients/containers (e.g. `docker restart musicsync` to abort a stuck batch, or stop the container entirely) and wait **30–60 minutes** with zero retry traffic before trying again.
- **Confirm it's your public IP:** test logging in from a different network (e.g. a phone hotspot). If it logs in there, your home IP is temporarily flagged or blocked by your ISP.
- **DNS / ISP blocking:** if `server.slsknet.org` / `vps.slsknet.org` fail or resolve slowly, add `dns: [1.1.1.1, 8.8.8.8]` to your Compose file, or map the server IPs in `/etc/hosts` (or `extra_hosts:` in Compose):
  ```text
  208.76.170.59 server.slsknet.org vps.slsknet.org
  208.76.170.51 www.slsknet.org vps2.slsknet.org
  ```
- **Firewall / ISP DPI / VPN interference:** aggressive firewalls, ISP DPI, or VPN features (e.g. ProtonVPN Accelerator, unforwarded VPNs) can drop login handshake bytes. Note that `208.76.170.59:2271` is the central Soulseek login server; port `49998` is your peer listen port.
- **Rare server maintenance / outage:** check `r/Soulseek` or try another client (Nicotine+ / SoulseekQt) to confirm whether the central server itself is down.
- **Meanwhile:** you can still finish `spotdl`, YouTube recovery, album art, ReplayGain, and synced lyrics without touching Soulseek:
  ```bash
  docker exec -u 1000:100 musicsync python /app/musicsync.py --config /config/config.toml run --skip-soulseek
  ```

### 2. Slow DNS causing Soulseek login timeouts (`> 4 s` lookups)
`sockseek`'s underlying `Soulseek.NET` handshake timed out at `5000 ms` when Docker/router DNS took `4.08 s` to resolve `server.slsknet.org` (dropping `aaluboi` DNS to `0.27–0.47 s` after adding `dns: [1.1.1.1, 8.8.8.8]` fixed TCP connectivity immediately). Current builds also pass `--connect-timeout 30000` to `sockseek daemon` and CLI.

### 3. Only one Soulseek login per account
Never run two machines or containers (e.g. laptop + NAS, or Nicotine+ + `musicsync`) with the same `SLSK_USER`. They will kick each other offline continuously, tank hit rates, and can trigger the temporary IP rate-limit above. Use a dedicated account for `musicsync`.

### 4. Cloudflare Tunnel returns `502 Bad Gateway`
Usually caused by `WEB_BIND=127.0.0.1` while `cloudflared` targets the host's LAN IP, or using `https://` instead of `http://` on the origin. Verify the container is healthy first:
```bash
docker ps --filter name=musicsync
curl -i http://127.0.0.1:8686/healthz
```
Then match your tunnel origin to your `WEB_BIND` setting (see [Reaching the UI from your phone](#reaching-the-ui-from-your-phone)).

### 5. Low or zero Soulseek results / hanging searches
- **VPNs without port forwarding (e.g. Cloudflare WARP)** cause strict CGNAT/shared-IP throttling and terrible peer search replies. Turn WARP off for `musicsync` or use a VPN with port forwarding.
- **Router port forwarding:** forward TCP `49998` to your server so peers behind firewalls can connect back to you.
- **Search timeout:** `sockseek` defaults to `5 s`, which cuts off replies before peers respond; `musicsync` sets `search_timeout_ms = 20000` and uses a persistent daemon.

### 6. `Permission denied` on `spotify_token.json`, `state.db`, or `/music`
Running `docker exec musicsync ...` without `-u` runs as `root` and creates `root:root` files that the app user (`PUID:PGID`, typically `1000:100`) can't read or overwrite.
- Always use `docker exec -u 1000:100 ...` or `docker compose run --rm ...`.
- Fix existing files on the host:
  ```bash
  chown -R 1000:100 /path/to/appdata/musicsync /path/to/music
  ```
- Also check your user's UID/GID with `id <your-user>`.

### 7. Windows `%APPDATA%` collision
On Windows, `${APPDATA}` expands to `C:\Users\<name>\AppData\Roaming` instead of `./data`. This repo uses `DATA_DIR` in `.env` and `docker-compose.yml` to avoid that.

### 8. First local build takes 20–25 minutes on a NAS
Building from source downloads Debian/Python/ffmpeg layers and compiles/fetches tooling over slower NAS disk/CPU. Use `docker-compose.ghcr.yml` to pull the pre-built image instead.

### 9. `spotdl` produced no file (`exit 0`) *(fixed)*
`spotdl 4.6.0` silently strips leading dots from `--output` directory paths (e.g. `/music/.musicsync-staging/...` wrote to `/music/musicsync-staging/...`). Fixed by passing a relative `--output` with `cwd` set to the staging directory.

### 10. Hi-res 24-bit upgrade caveats
- Fake upsampled 24-bit files (16-bit audio padded to 24-bit) circulate on Soulseek and can't be reliably distinguished by cheap automated checks.
- For safety, `[hires_upgrade].enabled` defaults to `false` and `--pref-min-bitdepth 24` is intentionally **not** in default `soulseek.extra_args`.
- If you opt in, replaced 16-bit originals are preserved in `<library>/_replaced/` (with `.ndignore` so Navidrome ignores them) for `backup_days = 30`.

### 11. Sync looks idle or skips tracks
- Tracks aren't retried within `min_gap_hours = 20` of their last attempt, and give up after `max_attempts = 3` (Soulseek) / `5` (`spotdl`).
- Run `docker exec -u 1000:100 musicsync python /app/musicsync.py run --dry-run` to see what is due, or `retry` to reopen tracks that gave up.
- Check the Activity tab's **Sync log**, **Soulseek live log**, and **Daemon** buttons (or tail `/data/logs/sockseek-daemon-*.log` inside the container).

### 12. Web UI says it's disabled / container unhealthy
`WEB_PASSWORD` is empty in `.env` or your Compose environment block. The nightly sync still runs, and the Web UI refuses to start without a password.

### 13. `spotdl` metadata errors
Set `[fallback].client_id` and `client_secret` (or `MUSICSYNC__FALLBACK__CLIENT_ID` / `_SECRET`) to your own Spotify developer app credentials.
