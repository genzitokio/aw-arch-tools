#!/usr/bin/env python3
"""Bucket contract validator for the ActivityWatch stack.

Checks envelope fields, payload schema, enum values, and liveness for
each configured bucket. Exits 1 on any violation when --exit-nonzero is
passed (used by systemd health-check timers).

Liveness note: age is measured from the END of the latest event
(timestamp + duration), not from timestamp. AW watchers emit long-lived
heartbeat events whose duration keeps growing — the start can be hours
old while the event is still live.
"""
from __future__ import annotations

import argparse
import json
import os
import time
from pathlib import Path
import socket
import sys
import urllib.error
import urllib.request
from datetime import datetime, timedelta, timezone

AW_BASE = "http://localhost:5600/api/0"
HOST = socket.gethostname()

SCHEMAS = {
    f"aw-watcher-window_{HOST}": {
        "required": {"app": str, "title": str},
        "active": True,
        # Window watcher extends a single live heartbeat every second; anything
        # > 1min means the watcher is wedged (e.g. stale wayland toplevel
        # handles → "Current window is unknown" loop). Catch it fast.
        "max_idle": 60,
    },
    f"aw-watcher-afk_{HOST}": {
        "required": {"status": str},
        "enum": {"status": {"afk", "not-afk"}},
        "active": True,
        "max_idle": 15 * 60,
    },
    f"aw-watcher-afk-input_{HOST}": {
        "required": {"status": str},
        "enum": {"status": {"afk", "not-afk"}},
        "active": True,
        "max_idle": 15 * 60,
    },
    f"aw-watcher-git_{HOST}": {
        "required": {"repo": str, "branch": str},
        "active": False,
    },
    f"aw-watcher-web-chrome_{HOST}": {
        "required": {
            "url": str,
            "title": str,
            "tabCount": int,
            "incognito": bool,
            "audible": bool,
        },
        "active": False,
    },
    f"aw-watcher-claude-code_{HOST}": {
        "required": {
            "sessionId": str,
            "cwd": str,
            "projectName": str,
            "gitBranch": str,
            "version": str,
            "entrypoint": str,
            "instance": str,
        },
        "active": False,  # Claude Code sessions are irregular — idle is fine
    },
}

# A service heartbeat distinguishes an idle source from a stuck poll loop.
CODEX_STATE = Path(os.environ.get("XDG_DATA_HOME", Path.home() / ".local/share")) / "aw-watcher-codex"
if CODEX_STATE.exists():
    SCHEMAS[f"aw-watcher-codex_{HOST}"] = {
        "required": {"sessionId": str, "turnId": str, "cwd": str, "instance": str},
        "enum": {"instance": {"codex"}}, "active": False, "allow_empty": True,
    }

ANTIGRAVITY_STATE = Path(os.environ.get("XDG_DATA_HOME", Path.home() / ".local/share")) / "aw-watcher-antigravity"
if ANTIGRAVITY_STATE.exists():
    SCHEMAS[f"aw-watcher-antigravity_{HOST}"] = {
        "required": {"sessionId": str, "turnId": str, "cwd": str, "instance": str},
        "enum": {"instance": {"antigravity"}}, "active": False, "allow_empty": True,
    }


def runtime_health():
    errors = []
    checks = []
    if CODEX_STATE.exists():
        checks.append((CODEX_STATE / "health.json", 180))
    if ANTIGRAVITY_STATE.exists():
        checks.append((ANTIGRAVITY_STATE / "health.json", 180))
    git_health = Path(os.environ.get("XDG_RUNTIME_DIR", "/tmp")) / f"aw-watcher-git-{os.getuid()}.json"
    if (Path.home() / ".config/activitywatch/aw-watcher-git/aw-watcher-git.toml").exists():
        checks.append((git_health, 900))
    for path, max_age in checks:
        try:
            state = json.loads(path.read_text())
            if time.time() - state["checked_at"] > max_age:
                errors.append(f"poll loop stale: {path.parent.name}/{path.name}")
            if state.get("failures"):
                errors.append(f"unprocessed rollouts ({path.parent.name}): {len(state['failures'])}")
        except (OSError, ValueError, KeyError):
            errors.append(f"missing or invalid poll health: {path}")
    return errors


def _event_end(event: dict) -> datetime:
    start = datetime.fromisoformat(event["timestamp"].replace("Z", "+00:00"))
    return start + timedelta(seconds=float(event.get("duration", 0)))


def cross_bucket_checks(
    window_events: list[dict],
    chrome_events: list[dict],
    afk_input_events: list[dict],
    now: datetime | None = None,
) -> list[str]:
    """Detect silent failures invisible to single-bucket freshness checks."""
    now = now or datetime.now(timezone.utc)
    errors: list[str] = []

    recent_chrome_secs = 0.0
    latest_chrome_win_age: float | None = None
    for ev in window_events:
        if ev.get("data", {}).get("app") != "google-chrome":
            continue
        end = _event_end(ev)
        age = (now - end).total_seconds()
        if age <= 600:
            recent_chrome_secs += float(ev.get("duration", 0))
            if latest_chrome_win_age is None or age < latest_chrome_win_age:
                latest_chrome_win_age = age
    if recent_chrome_secs >= 30.0 and latest_chrome_win_age is not None and latest_chrome_win_age <= 300:
        if not chrome_events:
            errors.append("chrome extension stale: google-chrome active but web bucket empty")
        else:
            web_age = (now - _event_end(chrome_events[0])).total_seconds()
            if web_age > 600:
                errors.append(
                    f"chrome extension stale: {web_age:.0f}s since last tab event while google-chrome was active"
                )

    if afk_input_events:
        latest_afk = afk_input_events[0]
        afk_status = latest_afk.get("data", {}).get("status")
        afk_dur = float(latest_afk.get("duration", 0))
        afk_age = (now - _event_end(latest_afk)).total_seconds()
        if afk_status == "afk" and afk_age <= 120 and afk_dur >= 600:
            recent_apps: list[str] = []
            for ev in window_events:
                if (now - _event_end(ev)).total_seconds() <= 300:
                    app = ev.get("data", {}).get("app", "")
                    if app and (not recent_apps or recent_apps[-1] != app):
                        recent_apps.append(app)
            if len(set(recent_apps)) >= 2 and len(recent_apps) >= 3:
                errors.append(
                    f"afk-input split-brain: status=afk for {afk_dur:.0f}s while window switched across {len(set(recent_apps))} apps in last 5m"
                )

    return errors


ENVELOPE = {"id": int, "timestamp": str, "duration": (int, float)}


def fetch_events(bucket: str, limit: int = 50) -> list[dict]:
    url = f"{AW_BASE}/buckets/{bucket}/events?limit={limit}"
    with urllib.request.urlopen(url, timeout=5) as r:
        return json.load(r)


def validate(bucket: str, schema: dict, limit: int) -> tuple[list[str], float | None]:
    errors: list[str] = []
    try:
        events = fetch_events(bucket, limit)
    except urllib.error.HTTPError as e:
        return [f"bucket unreachable: HTTP {e.code}"], None
    except (urllib.error.URLError, TimeoutError) as e:
        return [f"bucket unreachable: {e}"], None

    if not events:
        return ([] if schema.get("allow_empty") else ["empty bucket"]), None

    for e in events:
        for f, t in ENVELOPE.items():
            if f not in e:
                errors.append(f"envelope missing: {f}")
            elif not isinstance(e[f], t):
                errors.append(f"envelope wrong type: {f}")
        data = e.get("data")
        if not isinstance(data, dict):
            errors.append("data not a dict")
            continue
        for f, t in schema["required"].items():
            if f not in data:
                errors.append(f"data missing: {f}")
            elif not isinstance(data[f], t):
                errors.append(f"data wrong type: {f}")
            elif (enum := schema.get("enum", {}).get(f)) and data[f] not in enum:
                errors.append(f"data bad enum: {f}={data[f]!r}")

    # Liveness — from END of latest event, not start
    latest = events[0]
    ts = datetime.fromisoformat(latest["timestamp"].replace("Z", "+00:00"))
    age_end = (datetime.now(timezone.utc) - ts).total_seconds() - latest.get("duration", 0)
    if schema.get("active") and age_end > schema["max_idle"]:
        errors.append(f"stale: {age_end:.0f}s since last event ended (max {schema['max_idle']}s)")

    # Dedup identical errors with count
    unique: dict[str, int] = {}
    for e in errors:
        unique[e] = unique.get(e, 0) + 1
    return [f"{msg} (x{n})" if n > 1 else msg for msg, n in unique.items()], age_end


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--last", type=lambda v: max(1, int(v)), default=50,
                    metavar="N", help="events to sample per bucket (min 1)")
    ap.add_argument("--exit-nonzero", action="store_true")
    args = ap.parse_args()

    total = 0
    fetched: dict[str, list[dict]] = {}
    for bucket, schema in SCHEMAS.items():
        errors, age = validate(bucket, schema, args.last)
        if bucket in (f"aw-watcher-window_{HOST}", f"aw-watcher-web-chrome_{HOST}", f"aw-watcher-afk-input_{HOST}"):
            try:
                fetched[bucket] = fetch_events(bucket, min(args.last, 30))
            except Exception:
                fetched[bucket] = []
        print(f"• {bucket}")
        if age is not None:
            print(f"    age_from_end: {age:.0f}s")
        if errors:
            total += len(errors)
            for e in errors:
                print(f"    [FAIL] {e}")
        else:
            print("    OK")

    for error in cross_bucket_checks(
        fetched.get(f"aw-watcher-window_{HOST}", []),
        fetched.get(f"aw-watcher-web-chrome_{HOST}", []),
        fetched.get(f"aw-watcher-afk-input_{HOST}", []),
    ):
        total += 1
        print(f"• cross-bucket checks\n    [FAIL] {error}")

    for error in runtime_health():
        total += 1
        print(f"• watcher poll loops\n    [FAIL] {error}")
    return 1 if args.exit_nonzero and total else 0


if __name__ == "__main__":
    sys.exit(main())
