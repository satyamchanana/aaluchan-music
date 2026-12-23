# Troubleshooting

Start with `docker compose -f docker-compose.ghcr.yml run --rm musicsync doctor`, then the **Activity** tab in the dashboard.
Entries marked *reported* come from the Soulseek community or other projects' issue trackers and have not been confirmed by this project.

- [Soulseek: login fails or the connection closes](#soulseek-login-fails-or-the-connection-closes)
- [Soulseek: few results or hanging searches](#soulseek-few-results-or-hanging-searches)
- [Soulseek: two clients, one account](#soulseek-two-clients-one-account)
- [Permission denied](#permission-denied)
- [Dashboard disabled, unhealthy, or 502 through a tunnel](#dashboard-disabled-unhealthy-or-502-through-a-tunnel)
- [A sync seems idle or skips tracks](#a-sync-seems-idle-or-skips-tracks)
- [spotdl problems](#spotdl-problems)
- [Hi-res (24-bit) upgrades](#hi-res-24-bit-upgrades)
- [Windows and slow builds](#windows-and-slow-builds)

## Soulseek: login fails or the connection closes

**Symptom.** The log shows `Failed to read 4 bytes from 208.76.170.59:2271: Remote connection closed`, followed by `TimeoutException: 5000 milliseconds`.

**What we observed.** On the author's server this happened even though DNS and TCP were fast and even with a brand-new throwaway username, which rules out the account password, DNS, sockseek and musicsync themselves. Checking the laptop daemon log confirmed the exact trigger: two clients sharing the same account triggered `Soulseek.KickedFromServerException` and a **73-event kick/reconnect loop** every 1–3 seconds until `208.76.170.59:2271` closed the socket for the whole public IP.

**Likely causes (reported).**
- A temporary IP-level block or rate limit after two machines log in with one account, or a client enters a rapid reconnect loop (sockseek retries after 1, 2, 4, 8 seconds).
- DNS or ISP interference with `server.slsknet.org` / `vps.slsknet.org`.
- Firewalls, ISP deep packet inspection or VPN features that drop the login handshake.
- Server maintenance. Try Nicotine+ or SoulseekQt to see whether the central server itself is down.

**What to do, in order.**
1. Stop **every** Soulseek client on that connection (Nicotine+, laptop container, `docker stop musicsync`) so nothing resets the cooldown timer. Wait **30 to 60 minutes** (heavy login-flood bans can take several hours or up to 24 hours).
2. Test a login from a different network, such as a phone hotspot. If it works there, your home IP is the problem. On dynamic ISPs, rebooting the router may grab a fresh IP.
3. If lookups are slow (over 4 seconds), give the container fast DNS in the compose file:
   ```yaml
   dns: [1.1.1.1, 8.8.8.8]
   ```
   On the author's server this took lookups from 4.08 s to about 0.3 s and fixed connectivity immediately. Current builds also pass `--connect-timeout 30000` to sockseek.
4. As a last resort, map the server names in the compose file with `extra_hosts:`. Look up the current addresses first; they can change.
5. Meanwhile, finish everything that does not need Soulseek:
   ```bash
   docker exec -u 1000:100 musicsync python /app/musicsync.py --config /config/config.toml run --skip-soulseek
   ```

## Soulseek: few results or hanging searches

- **No inbound connections.** Peers that cannot reach you and that you cannot reach cannot trade files. If your internet provider puts you behind carrier-grade NAT you cannot forward a port, so expect fewer results than other users see. Options: ask your provider for a public IPv4 address, or use a VPN that offers inbound port forwarding and forward port `49998` through it. If you can forward, forward TCP `49998` to the server.
- **VPNs without port forwarding** (for example Cloudflare WARP) are reported to cause shared-IP throttling and poor search replies. Turn them off for this container.
- **Search timeout.** sockseek waits 5 seconds by default, which cuts replies off before peers answer. musicsync sets `soulseek.search_timeout_ms = 20000` and uses a persistent daemon.

## Soulseek: two clients, one account

Never run two machines or containers with the same Soulseek login (for example Nicotine+ and musicsync, or a laptop and a NAS). They kick each other offline (`Soulseek.KickedFromServerException`), hit rates fall, and rapid reconnects can trigger the IP block described above. Give musicsync its own account.

## Permission denied

**Symptom.** `Permission denied` on `spotify_token.json`, `state.db` or `/music`.

**Cause.** `docker exec musicsync ...` without `-u` runs as root and creates root-owned files that the app user (`PUID:PGID`) cannot read or overwrite. Or `PUID:PGID` cannot write to the music folder at all.

**Fix.**
- Always use `docker exec -u PUID:PGID ...` or `docker compose run --rm ...`.
- Repair existing files: `chown -R 1000:100 /path/to/data /path/to/music` (use your numbers; `id <your-user>` shows them).

## Dashboard disabled, unhealthy, or 502 through a tunnel

- **Disabled or unhealthy.** `WEB_PASSWORD` is empty. The nightly sync still runs; the dashboard refuses to start without a password.
- **502 Bad Gateway from Cloudflare Tunnel.** Usually `WEB_BIND=127.0.0.1` while `cloudflared` targets the host's LAN address, or `https://` used for the origin instead of `http://`. First check the container:
  ```bash
  docker ps --filter name=musicsync
  curl -i http://127.0.0.1:8686/healthz
  ```
  Then make the tunnel origin match `WEB_BIND`. If `cloudflared` runs in Docker, put both containers on one network and use `http://musicsync:8686`.

## A sync seems idle or skips tracks

- A track is not retried within `soulseek.min_gap_hours` (20) of its last attempt, and switches from initial Soulseek checks to periodic upgrades after `soulseek.max_attempts` (3) tries.
- `docker exec -u PUID:PGID musicsync python /app/musicsync.py run --dry-run` lists what is due. `retry` reopens tracks that gave up.
- The Activity tab has three views: the sync log, the live Soulseek log and the daemon log (also `/data/logs/sockseek-daemon-*.log` in the container).

## spotdl problems

- **Metadata errors.** Set `[fallback].client_id` and `client_secret` (or `MUSICSYNC__FALLBACK__CLIENT_ID` / `_SECRET`) to your own Spotify app's credentials.
- **"spotdl produced no file (exit 0)".** Old spotdl 4.6.0 behaviour: it strips leading dots from `--output` directories, so a staging folder like `.musicsync-staging` was written to a different path. Fixed in current builds by using a relative output with the working directory set to staging. Update the image.

## Hi-res (24-bit) upgrades

- Fake upsampled files (16-bit audio padded to 24-bit or resampled higher) circulate on Soulseek and cannot be reliably told apart by cheap automated checks. Tests of two simple detectors did not separate them from real hi-res.
- So `[hires_upgrade].enabled` defaults to `false`, and `--pref-min-bitdepth 24` is deliberately not in the default `soulseek.extra_args`.
- If you opt in, each replaced 16-bit original is kept in `<library>/_replaced/` for `backup_days` (30), with a `.ndignore` so Navidrome skips it.

## Windows and slow builds

- On Windows, `${APPDATA}` expands to `C:\Users\<name>\AppData\Roaming`, which collides with an `APPDATA` variable. This project uses `DATA_DIR` instead.
- Building from source can take 20 to 25 minutes on a NAS. Use `docker-compose.ghcr.yml` to pull the pre-built image.
