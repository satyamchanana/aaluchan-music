#!/usr/bin/env python3
"""
Container entrypoint process: runs the web interface and the nightly sync on a schedule.

  * web UI      -> webui.py as a child process, restarted if it dies
  * nightly run -> `musicsync.py run` at [schedule].time (container TZ), with a little jitter
  * catch-up    -> if the last sync is older than [schedule].catch_up_hours when the container starts
                   (server was off, container was updated...), one run starts shortly after boot
  * SIGTERM     -> stops children cleanly (what `docker stop` sends)

Overlap with UI-triggered runs is impossible: musicsync.py holds a lock for the whole run.
"""
from __future__ import annotations

import datetime as dt
import json
import logging
import os
import random
import signal
import subprocess
import sys
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import musicsync as ms  # noqa: E402

log = logging.getLogger("supervisor")
STOP = False


def _on_signal(signum, _frame):
    global STOP
    STOP = True
    log.info("received signal %s - shutting down", signum)


def next_after(ts: float, hhmm: str, jitter_min: int) -> float:
    h, m = (int(x) for x in hhmm.split(":"))
    now = dt.datetime.fromtimestamp(ts)
    cand = now.replace(hour=h, minute=m, second=0, microsecond=0)
    if cand <= now:
        cand += dt.timedelta(days=1)
    return cand.timestamp() + random.uniform(0, max(0, jitter_min) * 60)


def stop_child(p: subprocess.Popen | None, grace: float = 25.0) -> None:
    if p is None or p.poll() is not None:
        return
    try:
        os.killpg(p.pid, signal.SIGTERM)
        p.wait(timeout=grace)
    except (subprocess.TimeoutExpired, ProcessLookupError):
        try:
            os.killpg(p.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        p.wait()


def main() -> int:
    cfg_path = os.environ.get("MUSICSYNC_CONFIG", "/config/config.toml")
    cfg = ms.load_config(cfg_path)
    ms.setup_logging(cfg, False)
    state_dir: Path = cfg.paths.state_dir
    sc = cfg.schedule
    signal.signal(signal.SIGTERM, _on_signal)
    signal.signal(signal.SIGINT, _on_signal)

    web_ok = True
    if cfg.web.host not in ("127.0.0.1", "localhost", "::1") and not cfg.web.password:
        log.error("web UI DISABLED: it is listening on %s but [web].password is empty. Set WEB_PASSWORD. "
                  "The nightly sync keeps running.", cfg.web.host)
        web_ok = False

    sup_file, sched_file, status_file = state_dir / "supervisor.json", state_dir / "schedule.json", state_dir / "status.json"

    def read_json(p: Path) -> dict:
        try:
            return json.loads(p.read_text())
        except (OSError, ValueError):
            return {}

    def write_schedule(ts: float) -> None:
        ms.atomic_write(sched_file, json.dumps({"next_run": ts, "time": sc.time}))

    now = time.time()
    last_done = status_file.stat().st_mtime if status_file.exists() else 0.0
    last_started = read_json(sup_file).get("last_started", 0.0)
    overdue = now - max(last_done, last_started) > sc.catch_up_hours * 3600
    next_at = now + sc.catch_up_delay_s if overdue else next_after(now, sc.time, sc.jitter_minutes)
    write_schedule(next_at)
    log.info("startup: web=%s:%s (password %s) | source=%s (%s) | library=%s | soulseek=%s",
             cfg.web.host, cfg.web.port, "set" if cfg.web.password else "EMPTY",
             cfg.source.type, cfg.source.playlist_id or cfg.source.csv_path or "-",
             cfg.paths.library, "configured" if (cfg.soulseek.username and cfg.soulseek.password) else "EMPTY")
    log.info("scheduler: nightly at %s (TZ=%s); %s; next run %s", sc.time, os.environ.get("TZ", "UTC"),
             "overdue -> catching up soon" if overdue else "up to date",
             dt.datetime.fromtimestamp(next_at).strftime("%Y-%m-%d %H:%M"))

    web: subprocess.Popen | None = None
    web_started = 0.0
    child: subprocess.Popen | None = None
    run_cmd = [sys.executable, str(HERE / "musicsync.py"), "--config", cfg_path, "run"]
    web_cmd = [sys.executable, str(HERE / "webui.py"), "--config", cfg_path]

    while not STOP:
        if web_ok and (web is None or web.poll() is not None) and time.time() - web_started > 5:
            if web is not None:
                log.warning("web UI exited with %s - restarting", web.returncode)
            web = subprocess.Popen(web_cmd, start_new_session=True)
            web_started = time.time()
        if child is not None and child.poll() is not None:
            log.info("sync finished with exit code %s", child.returncode)
            child = None
        if time.time() >= next_at:
            if child is None:
                log.info("starting scheduled sync")
                ms.atomic_write(sup_file, json.dumps({"last_started": time.time()}))
                child = subprocess.Popen(run_cmd, start_new_session=True)
            else:
                log.warning("previous sync is still running - skipping this slot")
            next_at = next_after(time.time(), sc.time, sc.jitter_minutes)
            write_schedule(next_at)
        time.sleep(2)

    stop_child(child, 40)
    stop_child(web, 10)
    log.info("bye")
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except Exception:  # noqa: BLE001
        log.exception("supervisor crashed")
        sys.exit(1)
