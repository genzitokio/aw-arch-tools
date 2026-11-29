#!/usr/bin/env python3
"""Bucket contract validator for the ActivityWatch stack.

Checks envelope fields, payload schema, enum values, and liveness for
each configured bucket. Exits 1 on any violation when --exit-nonzero is
passed (used by alerting/aw-health-check.sh).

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
from datetime import datetime, timezone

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
    for bucket, schema in SCHEMAS.items():
        errors, age = validate(bucket, schema, args.last)
        print(f"• {bucket}")
        if age is not None:
            print(f"    age_from_end: {age:.0f}s")
        if errors:
            total += len(errors)
            for e in errors:
                print(f"    [FAIL] {e}")
        else:
            print("    OK")

    for error in runtime_health():
        total += 1
        print(f"• watcher poll loops\n    [FAIL] {error}")
    return 1 if args.exit_nonzero and total else 0


if __name__ == "__main__":
    sys.exit(main())
