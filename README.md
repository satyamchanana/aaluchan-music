# aaluchan-music

**Keeps a music library in sync with a Spotify playlist, quietly, every night.** It looks for lossless FLAC first, falls back to a verified lossy copy after the first miss so you can listen right away, and keeps checking Soulseek to replace it with FLAC when one turns up.

[![CI](https://github.com/satyamchanana/aaluchan-music/actions/workflows/docker.yml/badge.svg)](https://github.com/satyamchanana/aaluchan-music/actions/workflows/docker.yml)
![platform](https://img.shields.io/badge/platform-linux%2Famd64-blue)
![python](https://img.shields.io/badge/python-3.12-blue)

<!-- Add two screenshots of the dashboard (Tracks + a track's detail panel) to docs/screenshots/ and show them here:
![Dashboard](docs/screenshots/tracks.png) -->

## What it does

- **Mirrors your playlist.** Reads a Spotify playlist (or an Exportify CSV) and keeps a local folder that matches it, in order, with an `.m3u8` playlist file.
- **Lossless first, playable quickly.** Searches Soulseek for FLAC with `sockseek`. If the first miss fails, `spotdl` (then verified YouTube) grabs a backup copy right away while Soulseek still completes all 3 FLAC tries and replaces the lossy copy if a verified FLAC turns up.
- **Optional ListenBrainz discovery.** Pulls created-for playlists (such as **Weekly Exploration**) into a separate `/music/Discover/` folder and `Discover.m3u8`, deduplicating against your main playlist and sharing the same single Soulseek login.
- **Trusts nothing.** Every file is verified before it enters the library: real codec, title match (Unicode-safe, checks embedded title tag to catch mislabeled files), right length, not a live/remix/karaoke version, clean `ffmpeg` decode, and a spectral flag if a "FLAC" looks transcoded from a low-bitrate lossy file.
- **Finishes the job.** Embeds album art, writes ReplayGain tags, fetches synced lyrics (`.lrc`), and files everything as `Artist/Album/Artist - Title`.
- **Has a dashboard.** See every track, why it is missing, retry it, switch playlists, or upload a file you own.
- **Is careful.** Files are only replaced by a verified better copy, and replaced hi-res originals are backed up first.

## How it works

```mermaid
flowchart TD
    A["Nightly schedule or Sync now"] --> B["Read the Spotify playlist or an Exportify CSV"]
    B --> C["Match what is already on disk and in the inbox"]
    C --> D{"Track still missing?"}
    D -->|yes| E["Soulseek: FLAC only, up to 3 tries"]
    E -->|1st miss| F["spotdl backup right away"]
    F -->|no match| G["YouTube recovery, title and length checked"]
    E -->|found| V
    F -->|found| V
    G -->|found| V
    G -->|nothing usable| H["Needs your help in the dashboard"]
    V["Verify: codec, title, length, version, decode, transcode check"] -->|pass| L["Move into the library"]
    V -->|fail| M["Counts as a miss, retried later"]
    L --> N["Album art, ReplayGain, synced lyrics"]
    N --> O["Write the .m3u8 in Spotify order"]
```

**A track's life with the default settings**

| When | What happens |
|---|---|
| Run 1 | Soulseek tries for a FLAC. If it misses, `spotdl` grabs a verified backup copy in the same run so you have audio immediately. |
| Runs 2 and 3 | Soulseek tries again (at least 20 hours apart), even if a lossy copy is already present. A verified FLAC replaces and deletes the lossy copy. |
| After `spotdl` exhausts 5 tries | One YouTube recovery attempt (rejects live/remix/karaoke titles, prefers official / `- Topic` channels). |
| Still nothing | The track shows as **Needs your help**. Retry it, or upload your own file. |
| Lossy copy after 3 Soulseek tries | Keeps checking for a FLAC every 14 days, up to 6 times. |

A large first sync is spread over several nights: at most `soulseek.max_tracks_per_run` (1000) tracks are searched per run.

## Requirements

- A Linux machine (NAS, mini PC, server) with **Docker and the Compose plugin**. The image is `linux/amd64` only.
- A **Spotify developer app**; its owner needs Spotify Premium. No Premium? Use the [CSV route](#spotify-setup).
- A free **Soulseek account**. Use a dedicated one for this project (one login per account).
- A folder for the music that your user can write to. Optional: Navidrome, Jellyfin or any player that reads folders.
- Disk space for FLAC (roughly 25 to 40 MB per track).

## Quick start

**1. Create a Spotify app** and note its client ID, client secret and your playlist's ID. See [Spotify setup](#spotify-setup).

**2. Make a folder with two files.**

```bash
mkdir musicsync && cd musicsync
curl -fsSLO https://raw.githubusercontent.com/satyamchanana/aaluchan-music/main/docker-compose.ghcr.yml
curl -fsSL  https://raw.githubusercontent.com/satyamchanana/aaluchan-music/main/.env.example -o .env
chmod 600 .env && nano .env      # fill in every line that is not commented out
```

Check your user's IDs with `id <your-user>` and put them in `PUID` and `PGID`, so downloaded files belong to you.

**3. Start it.**

```bash
docker compose -f docker-compose.ghcr.yml up -d
```

**4. Log in to Spotify once.** It prints a URL; approve it and paste the address you end up on back into the terminal.

```bash
docker compose -f docker-compose.ghcr.yml run --rm musicsync spotify-auth
docker compose -f docker-compose.ghcr.yml run --rm musicsync doctor     # every line should say [ok]
```

**5. Open the dashboard** at <http://127.0.0.1:8686> (user: anything, password: `WEB_PASSWORD`). The first sync starts about a minute after the container boots; watch it on the Activity tab or with `docker compose logs -f`.

To build from source instead, use `docker-compose.yml` and `docker compose up -d --build`. A first build can take 20 minutes or more on a NAS.

## Spotify setup

1. Open the [Spotify developer dashboard](https://developer.spotify.com/dashboard) and create an app. Spotify's **Personal** tier needs an app owner with an active **Premium** subscription and allows you plus up to five other users.
2. In the app settings add this exact redirect URI: `http://127.0.0.1:8888/callback`.
3. Copy the client ID and secret into `.env`.
4. The playlist ID is the part of the playlist link after `/playlist/` and before any `?`.

Spotify has changed these rules several times in 2026 (see the [December 2026 changelog](https://developer.spotify.com/personal/documentation/web-api/references/changes/december-2026)), so if `doctor` reports a 403, check there first.

**No Premium?** Export the playlist with [Exportify](https://exportify.net) and save it as `config/playlist.csv`. In `.env` set `SOURCE_TYPE=csv` (the Spotify variables can stay empty), and in `config/config.toml` add:

```toml
[source]
csv_path = "/config/playlist.csv"
```

Re-export the CSV whenever the playlist changes. The dashboard's Playlists tab applies to the Spotify route only.

## Optional: ListenBrainz discovery

If you scrobble to [ListenBrainz](https://listenbrainz.org) (directly from Navidrome/Jellyfin or mirrored from Last.fm), you can automatically download your **Weekly Exploration** / **Daily Jams** recommendations into `/music/Discover/` with zero extra containers:

```yaml
MUSICSYNC__DISCOVERY__ENABLED: "true"
MUSICSYNC__DISCOVERY__USERNAME: "your-listenbrainz-username"
```

Tracks already in your main Spotify playlist are skipped automatically, and everything shares the same single Soulseek login.

## The dashboard

| Tab | What it is for |
|---|---|
| **Tracks** | One square per track at the top (lossless, lossy copy, searching, needs help). Click a track for its plain-language history, why it may sound different from Spotify, and actions: search again, or use your own file. |
| **Playlists** | Add, switch and remove playlists, and choose where each one is saved. |
| **Upload** | Add a file you own (a Bandcamp purchase, a CD rip). It gets the same checks as downloads. |
| **Activity** | The sync log, the live Soulseek log and the daemon log. |

## Using it with Navidrome, Jellyfin and other players

- Point your player at the same music root you gave `MUSIC_DIR`. Files are stored as `Artist/Album/Artist - Title.ext` with a `cover.jpg` in each album folder.
- Playlists are written as `.m3u8` in Spotify order (plus `Discover/Discover.m3u8` when discovery is enabled). Navidrome imports them from its playlists path.
- Turn on **ReplayGain** in your player to even out volume between tracks. (Spotify normalises playback to about -14 LUFS; plain local files do not.)
- Servers and players that read `.lrc` files next to the audio will show synced lyrics. Check your player's documentation.
- Working folders (`.musicsync-staging`, `_inbox`, `_replaced`) contain a `.ndignore` so Navidrome skips them. Other servers may need an exclude rule.

## Configuration

Most people only need `.env`. Everything else has a default. Settings are read, lowest to highest priority, from the built-in defaults, `config/config.toml`, environment variables named `MUSICSYNC__SECTION__KEY`, and finally **whatever you save in the dashboard** (stored in `data/ui_settings.json`), so a dashboard setting overrides the other three.

The full list of 79 settings is in [docs/configuration.md](docs/configuration.md). A typo in `config.toml` is silently ignored, so check spelling against that page.

## Commands

Run them as `docker compose -f docker-compose.ghcr.yml run --rm musicsync <command>`.

| Command | What it does |
|---|---|
| `doctor` | Checks tools, folders and Spotify access |
| `status` | Counts and the latest problems |
| `audit` | Tracks that may not match Spotify's version, lossy copies, missing art |
| `run --dry-run` | Shows what the next sync would do |
| `run --skip-soulseek` | Runs everything except Soulseek (useful if Soulseek is down) |
| `retry [--id ID]` | Reopens tracks that gave up |
| `hires-reset` | Re-opens 16-bit FLAC tracks for 24-bit upgrade checks |
| `rebase-paths OLD NEW` | Rewrites stored paths after you move the library |
| `spotify-auth` | One-time Spotify login |

Using `docker exec` instead? Add `-u PUID:PGID`, otherwise files are created as root and the app cannot overwrite them.

## Security

- The dashboard listens on `127.0.0.1` by default and **refuses to start on any other address without a password**.
- Sign-in is HTTP Basic with a constant-time password check. Every change (POST) must carry a custom header, which blocks forged requests from other websites. A strict content-security policy is set.
- Paths you save in the dashboard are resolved and must stay inside `/music`. Uploads only ever land in the inbox, with a file-type allow-list and the normal verification.
- The container drops to `PUID:PGID`, sets `no-new-privileges`, and keeps the Spotify token readable only by that user.
- It does **not** provide HTTPS, user accounts or login rate-limiting. To use it away from home, put it behind Tailscale or a Cloudflare Tunnel with an Access policy rather than exposing the port. Publish `WEB_BIND=0.0.0.0` only on a network you trust.

## Back up, update, roll back

Back up `DATA_DIR` (database, Spotify token, saved settings). A consistent copy of the database while the app runs:

```bash
docker exec -u "$PUID:$PGID" musicsync python -c "import sqlite3,os,time; os.makedirs('/data/backups',exist_ok=True); sqlite3.connect('/data/state.db').backup(sqlite3.connect('/data/backups/state-%s.db' % time.strftime('%F')))"
```

Update with `docker compose -f docker-compose.ghcr.yml pull && docker compose -f docker-compose.ghcr.yml up -d`. Every build is also tagged `sha-<commit>`, so you can roll back by changing the image line to, for example, `ghcr.io/satyamchanana/aaluchan-music:sha-a03b5d4`. yt-dlp refreshes itself each time the container starts (`UPDATE_YTDLP=0` turns that off).

## Troubleshooting

| Symptom | Likely cause |
|---|---|
| Nothing found on Soulseek, or logins drop | Same account logged in elsewhere, slow DNS, or a temporary block |
| Few results, hanging searches | No inbound connections (CGNAT or no port forward), or a VPN without port forwarding |
| `Permission denied` on `/data` or `/music` | `PUID:PGID` cannot write there, or `docker exec` ran as root |
| Dashboard disabled, container unhealthy | `WEB_PASSWORD` is empty |
| Sync "does nothing" | The 20-hour spacing rule; see `run --dry-run` |
| `502` through Cloudflare Tunnel | Tunnel origin does not match `WEB_BIND`, or `https://` instead of `http://` |

Details and fixes are in [docs/troubleshooting.md](docs/troubleshooting.md).

## FAQ

**Why FLAC only on Soulseek?** Because the backup sources are lossy, Soulseek is where lossless can come from. A hard FLAC requirement means you never get an mp3 labelled as lossless.

**Does it delete my music?** Only when a verified better copy replaces a file (for example lossy to FLAC). With the optional hi-res upgrade, the replaced 16-bit original is kept in `_replaced/` for 30 days.

**Why is a song different from the Spotify version?** Soulseek gives you whatever a peer ripped, which may be another master or edit. Spotify also normalises loudness. Run `audit`, or open the track in the dashboard: it lists lossy sources, length differences and suspect files.

**Can it follow several playlists?** Yes; add them on the Playlists tab and switch between them.

**Do I need to open a port?** No, but without an inbound port (forwarded `49998`) fewer peers can connect to you and results are poorer. See the troubleshooting guide.

**Hi-res (24-bit) upgrades?** Off by default. Fake upsampled files are common and cannot be reliably told apart automatically.

## Development

```text
app/            musicsync.py (pipeline), supervisor.py (scheduler), webui.py + web/ (dashboard), lrclib.py
tests/          unit tests (run on every push)
tools/          gen_config_docs.py rebuilds docs/configuration.md
docs/           configuration reference, troubleshooting
config/         config.example.toml
```

```bash
pip install mutagen requests
python -m unittest discover -s tests -v      # also checks that every setting is documented
python tools/gen_config_docs.py              # rebuild docs/configuration.md after adding a setting
```

CI runs the tests, smoke-builds the image, and publishes `latest` and `sha-<commit>` to GHCR from `main`. See [CHANGELOG.md](CHANGELOG.md).

## Responsible use

This project automates tools that can download copyrighted music. You are responsible for what you download: use it only for music you have the right to have, and follow the law and the terms of Spotify, Soulseek, YouTube and the other services involved. It is not affiliated with or endorsed by any of them.

## Credits

[sockseek](https://github.com/fiso64/sockseek) (Soulseek client), [spotDL](https://github.com/spotDL/spotify-downloader), [yt-dlp](https://github.com/yt-dlp/yt-dlp), [LRCLIB](https://lrclib.net), [MusicBrainz](https://musicbrainz.org) and the Cover Art Archive, [mutagen](https://github.com/quodlibet/mutagen), [FFmpeg](https://ffmpeg.org). Built on a Spotify-to-library pipeline that grew out of a conversation with Claude.

## License

<!-- Choose a licence, add a LICENSE file, and replace this line. Without one, nobody else may legally reuse the code. -->
No licence has been chosen yet.
