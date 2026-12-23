# Changelog

All notable changes. Dates are `YYYY-MM-DD`. Consider tagging releases (`v0.1.0`, ...) so the image can be pinned by version as well as by `sha-<commit>`.

## [Unreleased]

### Added
- **Discover** tab in the web dashboard to configure ListenBrainz discovery (username, playlists, track cap, `/music`-confined paths) and inspect discovered tracks live.
- Opt-in ListenBrainz discovery (`[discovery]`): fetches created-for playlists (e.g. `weekly-exploration`) via ListenBrainz's public JSPF API into `/music/Discover/` and `Discover.m3u8`, deduplicating against the main playlist and sharing the single Soulseek login.
- Unicode-safe `title_mismatch()` check in `verify_file()` to reject mislabeled wrong tracks (checks embedded `title` tag when present, falls back to file stem).
- `docs/configuration.md`, generated from `app/musicsync.py` defaults by `tools/gen_config_docs.py`, and `tests/test_docs.py` to fail if a setting is undocumented or stale.
- This changelog.

### Changed
- First-fail fallback (`fallback.after_slsk_attempts = 1`): after the 1st Soulseek miss, `spotdl` (then YouTube) supplies a playable copy right away while Soulseek still completes all 3 FLAC tries and replaces the lossy copy if a verified FLAC turns up.
- README rewritten as an end-user guide; troubleshooting moved to `docs/troubleshooting.md`.
- `.env.example` and `config/config.example.toml` are now generic and complete (the example `.env` was missing `SPOTIFY_CLIENT_ID` and `SPOTIFY_PLAYLIST_ID`, which the compose file requires).
- `docker-compose.ghcr.yml`: Spotify variables are optional and the source type is selectable with `SOURCE_TYPE`, so CSV mode works; default timezone is `UTC`.

### Fixed
- Updated outdated Spotify 403 error message to match Spotify's December 2026 Web API rules.
- `fallback_stage` / `youtube_stage` no longer mark tracks `GAVE_UP` while Soulseek retries remain; `spotdl` searches `"artist - title"` for non-Spotify ListenBrainz `lb_` IDs.

## 2026-12-21

### Added
- Opt-in hi-res (24-bit) upgrade queue, bounded to 3 tries, with a 30-day backup of replaced originals.
- Unit tests, run before every image publish.
- Soulseek progress heartbeats every 60 s, a full run report, traceback logging and a daemon log tab.
- `--connect-timeout 30000` for sockseek on slow links.

### Changed
- Dashboard redesigned as a monochrome index-ledger catalogue (light and dark themes, amber signal colour); amber darkened for WCAG AA contrast.
- Per-run limits for Soulseek, ReplayGain and lyrics raised.

### Fixed
- YouTube recovery no longer picks live uploads or the wrong channel.
- Hi-res replacement keeps a backup of the original.
- `GET /api/hires-reset` no longer changes state.
- LRCLIB lookups fall back to search when an exact match fails.

## 2026-12-19

### Added
- Initial Docker setup: sockseek 3.1.0, LRCLIB synced lyrics, MusicBrainz artwork, YouTube recovery.
- Live Soulseek progress bar and log viewer in the dashboard.
- Pre-built image published to GHCR by GitHub Actions; `docker-compose.ghcr.yml`.
- Custom playlists and save paths in the dashboard.

### Fixed
- sockseek daemon completion detection; per-track `PermissionError` is caught; the Spotify token is chowned automatically.
