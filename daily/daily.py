#!/usr/bin/env python3
"""aw-today — daily activity report builder.

Reads all AW buckets for a single day, computes proportional time from raw
events (no lossy slot grid), builds a chronological activity timeline, and
renders in one of four modes:

    ./daily.py                    # default: chronological day narrative
    ./daily.py --short            # one-liner summary
    ./daily.py --full             # chronological + breakdowns + web
    ./daily.py --json             # compact JSON for DMS widget cache

Time accounting:
    Events from window/chrome/cc watchers have exact timestamps and durations.
    We intersect them with AFK intervals: only not-afk portions count as
    active time. Each second of active time is attributed to exactly one
    project via priority: CC > VSCode title > Chrome host > "Other".
    No 60-second slot grid, no winner-takes-all — accurate to the second.

Day boundary: calendar day in local timezone. AW stores UTC; we convert.
"""
from __future__ import annotations

import argparse
import json
import os
import socket
import subprocess
import sys
import tomllib
import urllib.error
import urllib.request
from collections import Counter, defaultdict
from datetime import date, datetime, time as dtime, timedelta, timezone
from pathlib import Path
from urllib.parse import urlparse

# ---- Config ----

AW_BASE = "http://localhost:5600/api/0"
HOST = socket.gethostname()
# categories.json lives next to this script; copy categories.example.json
# to categories.json and edit to taste.
CATEGORIES_FILE = Path(__file__).resolve().parent / "categories.json"
WATCHER_GIT_CONFIG = Path.home() / ".config" / "activitywatch" / "aw-watcher-git" / "aw-watcher-git.toml"


def _cc_projects_dirs() -> list[Path]:
    """Claude Code installations whose sessions feed the intent timeline.

    Must mirror the roots aw-watcher-claude-code follows: ~/.claude by
    default, or the AW_CLAUDE_ROOTS colon-separated list of config dirs.
    """
    env = os.environ.get("AW_CLAUDE_ROOTS", "").strip()
    if env:
        return [Path(os.path.expanduser(x)) / "projects" for x in env.split(":") if x.strip()]
    return [Path.home() / ".claude" / "projects"]


CC_PROJECTS_DIRS = _cc_projects_dirs()

LOCAL_TZ = datetime.now().astimezone().tzinfo
HOME = str(Path.home())

WINDOW = f"aw-watcher-window_{HOST}"
AFK = f"aw-watcher-afk_{HOST}"
AFK_INPUT = f"aw-watcher-afk-input_{HOST}"
CHROME = f"aw-watcher-web-chrome_{HOST}"
CC = f"aw-watcher-claude-code_{HOST}"

# host → project mapping for chrome-based classification.
# Loaded from categories.json ("chrome_host_project") in main().
CHROME_HOST_PROJECT: dict[str, str] = {}

TERMINAL_APPS = {"kitty", "alacritty", "foot", "wezterm", "gnome-terminal"}

# ---- ANSI colors ----


class C:
    reset = "\033[0m"
    bold = "\033[1m"
    dim = "\033[2m"
    red = "\033[31m"
    green = "\033[32m"
    yellow = "\033[33m"
    blue = "\033[34m"
    magenta = "\033[35m"
    cyan = "\033[36m"
    gray = "\033[90m"


def disable_color():
    for k in list(vars(C)):
        if not k.startswith("_"):
            setattr(C, k, "")


# ---- AW fetch ----


def iso_utc(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def fetch_events(bucket: str, start: datetime, end: datetime) -> list[dict]:
    url = f"{AW_BASE}/buckets/{bucket}/events?start={iso_utc(start)}&end={iso_utc(end)}&limit=50000"
    try:
        with urllib.request.urlopen(url, timeout=5) as r:
            return json.load(r)
    except (urllib.error.URLError, urllib.error.HTTPError, TimeoutError, json.JSONDecodeError):
        return []


def parse_ts(raw: str) -> datetime:
    return datetime.fromisoformat(raw.replace("Z", "+00:00"))


def event_bounds(e: dict) -> tuple[datetime, datetime]:
    start = parse_ts(e["timestamp"])
    end = start + timedelta(seconds=e.get("duration", 0))
    return start, end


def dedup_events(events: list[dict], key_fields: tuple[str, ...]) -> list[dict]:
    seen: set[tuple] = set()
    out = []
    for e in events:
        data = e.get("data", {})
        k = (e["timestamp"], e.get("duration", 0)) + tuple(data.get(f, "") for f in key_fields)
        if k not in seen:
            seen.add(k)
            out.append(e)
    return out


def fetch_cc_events(start: datetime, end: datetime) -> list[dict]:
    """Fetch Claude Code events. Since the single-bucket redesign of
    aw-watcher-claude-code (2026-07-04) all sessions live in one bucket."""
    return fetch_events(CC, start, end)


# ---- Proportional time engine ----


def build_not_afk_intervals(afk_events: list[dict], day_start: datetime, day_end: datetime) -> list[tuple[datetime, datetime]]:
    """Extract not-afk intervals from AFK events (merged from multiple buckets).

    We read two independent AFK sources:
      - aw-watcher-afk (bundled in awatcher) — hyprctl-based focus signal
      - aw-watcher-afk-input — standalone input-device based detector

    Either one is enough to consider the user active. This is defensive because
    awatcher's AFK has a known boot-time race: its not-afk event can stick with
    duration=0 and never grow via heartbeats after a wedge, so its "active"
    interval becomes invisible to proportional aggregation. afk-input doesn't
    share that path. Using the union makes the report robust to either
    detector missing an activity burst.

    Per-event rules:
      - duration>0: the normal heartbeat-maintained active interval.
      - duration=0 AND timestamp within the last 10 minutes of now(): treat as
        currently-live and extend to now. This catches the post-wedge awatcher
        case where a fresh not-afk event exists but isn't being extended.
      - older duration=0 events are stale markers — drop.
    """
    now = datetime.now(timezone.utc)
    intervals = []
    for e in afk_events:
        if e.get("data", {}).get("status") != "not-afk":
            continue
        s, end = event_bounds(e)
        if e.get("duration", 0) == 0:
            # Extend to now only if this marker is very recent — otherwise stale
            if (now - s).total_seconds() < 600:
                end = now
            else:
                continue
        s = max(s, day_start)
        end = min(end, day_end)
        if s < end:
            intervals.append((s, end))
    intervals.sort()
    # Merge overlapping/adjacent intervals from the two sources
    merged: list[tuple[datetime, datetime]] = []
    for s, e in intervals:
        if merged and s <= merged[-1][1]:
            merged[-1] = (merged[-1][0], max(merged[-1][1], e))
        else:
            merged.append((s, e))
    return merged


def build_afk_intervals(afk_events: list[dict], day_start: datetime, day_end: datetime) -> list[tuple[datetime, datetime]]:
    """Derive AFK intervals as the complement of union(not-afk) within the day.

    With two independent AFK sources merged, iterating raw status="afk" events
    would double-count time. Instead: the user is AFK only when *neither*
    source reports not-afk. We also clip to now() so the open-ended tail of
    the day (future) isn't classified as AFK.
    """
    now = datetime.now(timezone.utc)
    effective_end = min(day_end, now)
    if effective_end <= day_start:
        return []
    not_afk = build_not_afk_intervals(afk_events, day_start, effective_end)
    afk: list[tuple[datetime, datetime]] = []
    cursor = day_start
    for s, e in not_afk:
        if s > cursor:
            afk.append((cursor, s))
        cursor = max(cursor, e)
    if cursor < effective_end:
        afk.append((cursor, effective_end))
    return afk


def intersect_duration(ev_start: datetime, ev_end: datetime,
                       intervals: list[tuple[datetime, datetime]]) -> float:
    """Compute total seconds of ev that overlap with any interval."""
    total = 0.0
    for s, e in intervals:
        overlap_start = max(ev_start, s)
        overlap_end = min(ev_end, e)
        if overlap_start < overlap_end:
            total += (overlap_end - overlap_start).total_seconds()
    return total


# ---- Classifier ----


CWD_CONTAINERS = {
    "dev",
    "Downloads",
    ".local/share",
    ".config",
    ".claude/projects",
}


def project_from_cwd(cwd: str) -> str:
    if not cwd:
        return "Other"
    if cwd == HOME:
        return "home"
    if not cwd.startswith(HOME + "/"):
        parts = [p for p in cwd.split("/") if p]
        return "/" + parts[0] if parts else "Other"

    rest = cwd[len(HOME) + 1:]
    parts = rest.split("/")
    for container in sorted(CWD_CONTAINERS, key=lambda c: -len(c)):
        prefix = container.split("/")
        if len(parts) > len(prefix) and parts[: len(prefix)] == prefix:
            return parts[len(prefix)]
    return parts[0]


def project_from_vscode_title(title: str) -> str | None:
    suffix = " - Visual Studio Code"
    if not title.endswith(suffix):
        return None
    core = title[: -len(suffix)]
    parts = core.split(" - ")
    if len(parts) < 2:
        return None
    return parts[-1].strip() or None


# ---- Distraction ----

DISTRACTION_DOMAINS: set[str] = set()
DISTRACTION_WHITELIST: list[str] = []
DISTRACTION_APPS: set[str] = set()
DISTRACTION_APP_WHITELIST: list[str] = []


def load_categories_config() -> tuple[set[str], list[str], set[str], list[str], dict[str, str]]:
    try:
        with CATEGORIES_FILE.open() as f:
            cfg = json.load(f)
        domains = set(cfg.get("distraction_domains", []))
        whitelist = list(cfg.get("distraction_whitelist", []))
        apps = set(cfg.get("distraction_apps", []))
        app_wl = list(cfg.get("distraction_app_whitelist", []))
        host_project = dict(cfg.get("chrome_host_project", {}))
        return domains, whitelist, apps, app_wl, host_project
    except (OSError, json.JSONDecodeError):
        return set(), [], set(), [], {}


def is_distraction_app(app: str, title: str = "") -> bool:
    if app not in DISTRACTION_APPS:
        return False
    for w in DISTRACTION_APP_WHITELIST:
        if title and w in title:
            return False
    return True


def is_distraction_url(url: str, title: str = "") -> bool:
    host = urlparse(url).netloc
    # Check whitelist — if any substring matches, it's not distraction.
    # Whitelist entries may reference URL fragments or title substrings
    # (useful for matching specific YouTube playlists/creators by title).
    for w in DISTRACTION_WHITELIST:
        if w in url or (title and w in title):
            return False
    # YouTube shorts are distraction by default unless whitelisted above.
    if "/shorts/" in url:
        return True
    if not (host in DISTRACTION_DOMAINS or any(host.endswith("." + d) for d in DISTRACTION_DOMAINS)):
        return False
    return True


# Browsers where we cannot get URL (no extension) — treat all time as
# distraction by default. User can override per-app via categories.json
# "browsers_no_url_productive": [...] if a brave session was real work.
OPAQUE_BROWSERS = {"brave-browser"}


# ---- CC session spans for terminal propagation ----


def build_cc_session_spans(cc_events: list[dict]) -> list[dict]:
    """Group CC events by sessionId, return [{start, end, cwd, ...}]."""
    sessions: dict[str, dict] = {}
    for e in cc_events:
        data = e.get("data", {})
        sid = data.get("sessionId")
        if not sid:
            continue
        s, end = event_bounds(e)
        sess = sessions.get(sid)
        if sess is None:
            sessions[sid] = {
                "start": s, "end": end,
                "cwd": data.get("cwd", ""),
                "projectName": data.get("projectName", ""),
                "gitBranch": data.get("gitBranch", ""),
            }
        else:
            if s < sess["start"]:
                sess["start"] = s
            if end > sess["end"]:
                sess["end"] = end
            if not sess["cwd"] and data.get("cwd"):
                sess["cwd"] = data["cwd"]
    return list(sessions.values())


def cc_session_at(sessions: list[dict], t: datetime) -> dict | None:
    """Return the CC session spanning time t, or None."""
    for s in sessions:
        if s["start"] <= t < s["end"]:
            return s
    return None


# ---- Proportional aggregation ----


def aggregate_proportional(
    window_events: list[dict],
    chrome_events: list[dict],
    cc_events: list[dict],
    afk_events: list[dict],
    day_start: datetime,
    day_end: datetime,
) -> dict:
    """Compute project/app/domain time using proportional allocation.

    For each window event, compute its not-afk overlap in seconds.
    Classify the event into a project. Attribute that exact duration.
    """
    has_afk_data = any(True for e in afk_events)
    not_afk = build_not_afk_intervals(afk_events, day_start, day_end)

    # Build lookup structures for chrome and CC
    chrome_sorted = sorted(chrome_events, key=lambda e: e["timestamp"])
    cc_sorted = sorted(cc_events, key=lambda e: e["timestamp"])
    cc_spans = build_cc_session_spans(cc_events)

    def find_covering(events: list[dict], t: datetime) -> dict | None:
        """Find the event that covers time t."""
        for e in events:
            s, end = event_bounds(e)
            if s <= t < end:
                return e
            if s > t:
                break
        return None

    def find_chrome_at(t: datetime) -> dict | None:
        """Last-known-state lookup for chrome events.

        Chrome extension sends short heartbeats on tab changes. The last
        event whose start <= t tells you what tab was active at time t,
        as long as t is within the event's duration OR within a reasonable
        window (next event or 5 minutes, whichever is first).
        """
        best = None
        for i, e in enumerate(chrome_sorted):
            s, end = event_bounds(e)
            if s > t:
                break
            best = (i, e, s, end)
        if best is None:
            return None
        i, e, s, end = best
        # If t is within the event duration, definitely this one
        if t < end:
            return e
        # If t is after the event ended, check: is there a next event?
        # The tab stays active until the next chrome event fires.
        if i + 1 < len(chrome_sorted):
            next_start = parse_ts(chrome_sorted[i + 1]["timestamp"])
            if t < next_start:
                return e
        else:
            # Last chrome event of the day — valid for up to 5 min
            if (t - end).total_seconds() < 300:
                return e
        return None

    by_project: Counter = Counter()
    by_app: Counter = Counter()
    by_domain: Counter = Counter()
    by_url_title: Counter = Counter()
    by_domain_distraction: Counter = Counter()
    by_url_title_distraction: Counter = Counter()
    timeline_by_hour: dict[int, Counter] = defaultdict(Counter)
    distraction_seconds = 0.0
    active_seconds = 0.0

    # Activity blocks for chronological timeline
    # Each block: {start, end, project, app, distraction, seconds}
    blocks: list[dict] = []

    for we in window_events:
        ev_start, ev_end = event_bounds(we)
        ev_start = max(ev_start, day_start)
        ev_end = min(ev_end, day_end)
        if ev_start >= ev_end:
            continue

        if has_afk_data:
            secs = intersect_duration(ev_start, ev_end, not_afk)
        else:
            secs = (ev_end - ev_start).total_seconds()

        if secs < 0.5:
            continue

        wdata = we.get("data", {})
        app = wdata.get("app", "?")
        title = wdata.get("title", "")

        # Classify: CC > VSCode title > terminal+CC session > Chrome host > Other
        project = "Other"
        is_dist = False
        chrome_url = ""
        chrome_title = ""

        # Chrome last-known-state lookup — done ONCE per window event and
        # only for actual chrome windows. The extension emits a heartbeat on
        # tab change with small `duration` — exact-overlap lookup would only
        # catch the first ~30s of a 10-min youtube watch; last-known-state
        # holds the tab identity until the next chrome event or 5min timeout,
        # which matches reality.
        mid = ev_start + (ev_end - ev_start) / 2
        chrome_ev = find_chrome_at(mid) if app == "google-chrome" else None
        if chrome_ev:
            chrome_url = chrome_ev.get("data", {}).get("url", "")
            chrome_title = chrome_ev.get("data", {}).get("title", "")

        # Check CC events covering this window event's midpoint
        cc_ev = find_covering(cc_sorted, mid)
        if cc_ev:
            project = project_from_cwd(cc_ev.get("data", {}).get("cwd", ""))
        elif app == "code":
            project = project_from_vscode_title(title) or "Other"
        elif app in TERMINAL_APPS:
            # Terminal without direct CC event — check session spans
            sess = cc_session_at(cc_spans, mid)
            if sess:
                project = project_from_cwd(sess["cwd"])
        elif app == "obsidian":
            project = "obsidian"
        elif chrome_url and not (chrome_url.startswith("chrome://newtab") or chrome_url == "newtab"):
            host = urlparse(chrome_url).netloc
            project = CHROME_HOST_PROJECT.get(host, "Other")

        # Distraction detection.
        #
        # For brave and other URL-opaque browsers: no extension → no URL →
        # cannot distinguish work from leisure. Treat the whole session as
        # distraction by default (OPAQUE_BROWSERS). Safer than assuming
        # productive when we literally don't know.
        if app == "google-chrome":
            if chrome_ev and is_distraction_url(chrome_url, chrome_title):
                is_dist = True
        elif app in OPAQUE_BROWSERS:
            is_dist = True
        elif is_distraction_app(app, title):
            is_dist = True

        active_seconds += secs
        by_project[project] += secs
        by_app[app] += secs
        if is_dist:
            distraction_seconds += secs

        hour_local = ev_start.astimezone(LOCAL_TZ).hour
        timeline_by_hour[hour_local][project] += secs

        if app == "google-chrome" and chrome_url and not chrome_url.startswith("chrome://newtab") and chrome_url != "newtab":
            host = urlparse(chrome_url).netloc or "(none)"
            by_domain[host] += secs
            by_url_title[(chrome_url, chrome_title)] += secs
            if is_dist:
                by_domain_distraction[host] += secs
                by_url_title_distraction[(chrome_url, chrome_title)] += secs

        blocks.append({
            "start": ev_start,
            "end": ev_end,
            "project": project,
            "app": app,
            "title": title,
            "distraction": is_dist,
            "seconds": secs,
        })

    # AFK = day minus union(not-afk). Avoids double-counting from two sources.
    afk_seconds = sum(
        (end - s).total_seconds()
        for s, end in build_afk_intervals(afk_events, day_start, day_end)
    )

    # Round to integers for display
    active = int(round(active_seconds))
    prod = int(round(active_seconds - distraction_seconds))
    dist = int(round(distraction_seconds))

    return {
        "active_seconds": active,
        "afk_seconds": int(round(afk_seconds)),
        "has_afk_data": has_afk_data,
        "has_window_data": len(window_events) > 0,
        "productive_seconds": prod,
        "distraction_seconds": dist,
        "by_project": Counter({k: int(round(v)) for k, v in by_project.items()}),
        "by_app": Counter({k: int(round(v)) for k, v in by_app.items()}),
        "by_domain": Counter({k: int(round(v)) for k, v in by_domain.items()}),
        "by_url_title": Counter({k: int(round(v)) for k, v in by_url_title.items()}),
        "by_domain_distraction": Counter({k: int(round(v)) for k, v in by_domain_distraction.items()}),
        "by_url_title_distraction": Counter({k: int(round(v)) for k, v in by_url_title_distraction.items()}),
        "timeline_by_hour": {h: Counter({k: int(round(v)) for k, v in c.items()}) for h, c in timeline_by_hour.items()},
        "blocks": sorted(blocks, key=lambda b: b["start"]),
    }


# ---- Activity blocks → chronological segments ----


def merge_blocks(blocks: list[dict], gap_threshold: float = 120) -> list[dict]:
    """Merge consecutive blocks with same project into segments.

    A segment: {start, end, project, seconds, apps: Counter, distraction_seconds,
                events: [{start, end, app, title, seconds}]}

    Segments break on:
    - project change
    - gap > gap_threshold between blocks
    - AFK gap (implicit — no blocks during AFK)
    """
    if not blocks:
        return []

    segments: list[dict] = []
    cur = None

    for b in blocks:
        if cur is None or b["project"] != cur["project"] or (b["start"] - cur["end"]).total_seconds() > gap_threshold:
            if cur is not None:
                segments.append(cur)
            cur = {
                "start": b["start"],
                "end": b["end"],
                "project": b["project"],
                "seconds": b["seconds"],
                "apps": Counter({b["app"]: b["seconds"]}),
                "distraction_seconds": b["seconds"] if b["distraction"] else 0,
                "events": [b],
            }
        else:
            cur["end"] = max(cur["end"], b["end"])
            cur["seconds"] += b["seconds"]
            cur["apps"][b["app"]] += b["seconds"]
            if b["distraction"]:
                cur["distraction_seconds"] += b["seconds"]
            cur["events"].append(b)

    if cur is not None:
        segments.append(cur)

    return segments


def merge_segments(segments: list[dict], gap_threshold: float = 120) -> list[dict]:
    """Merge adjacent segments with the same project.

    Merges `events` lists so that downstream split_segments_on_afk can still
    find the underlying block boundaries — without this, a merged segment
    keeps only the first child's events and any after-AFK before/after split
    has no events to attach to, dropping huge chunks of activity from the
    timeline.
    """
    if not segments:
        return []
    result = [segments[0]]
    for seg in segments[1:]:
        prev = result[-1]
        if (not prev.get("_type") and not seg.get("_type")
                and prev["project"] == seg["project"]
                and (seg["start"] - prev["end"]).total_seconds() <= gap_threshold):
            prev["end"] = max(prev["end"], seg["end"])
            prev["seconds"] += seg["seconds"]
            prev["apps"] += seg["apps"]
            prev["distraction_seconds"] += seg.get("distraction_seconds", 0)
            prev.setdefault("events", []).extend(seg.get("events", []))
        else:
            result.append(seg)
    return result


def absorb_micro_segments(segments: list[dict], threshold: float = 30,
                          max_gap: float = 120) -> list[dict]:
    """Absorb tiny segments (< threshold seconds) into their neighbors.

    A 5-second telegram glance in the middle of a 30-minute code session
    shouldn't create its own segment. We absorb it into the preceding
    segment (same project continues). If the micro-segment is at the
    boundary between two different projects, absorb into whichever
    neighbor is larger.

    A neighbor is only eligible if it's within `max_gap` seconds of the
    micro-segment. Without this guard, a stray event after a multi-hour
    AFK (e.g. a 7s kitty title-update at 09:54 after sleep ended) would
    chain-absorb into the last pre-AFK segment, ballooning its wall-clock
    span across the entire night and erasing the morning work session.
    """
    if len(segments) <= 1:
        return segments

    result = list(segments)
    changed = True
    while changed:
        changed = False
        new_result = []
        i = 0
        while i < len(result):
            seg = result[i]
            if seg["seconds"] < threshold and not seg.get("_type"):
                # Try to absorb into a neighbor (only if adjacent — gap <= max_gap)
                prev = new_result[-1] if new_result and not new_result[-1].get("_type") else None
                nxt = result[i + 1] if i + 1 < len(result) and not result[i + 1].get("_type") else None

                if prev and (seg["start"] - prev["end"]).total_seconds() > max_gap:
                    prev = None
                if nxt and (nxt["start"] - seg["end"]).total_seconds() > max_gap:
                    nxt = None

                target = None
                if prev and nxt:
                    # Absorb into whichever has the same project; if neither, pick larger
                    if prev["project"] == seg["project"]:
                        target = "prev"
                    elif nxt["project"] == seg["project"]:
                        target = "next"
                    elif prev["seconds"] >= nxt["seconds"]:
                        target = "prev"
                    else:
                        target = "next"
                elif prev:
                    target = "prev"
                elif nxt:
                    target = "next"

                # Absorb seconds/apps/events into the neighbor WITHOUT extending
                # its wall-clock boundary. Extending start/end would let
                # consecutive micro absorptions chain-grow a segment far beyond
                # its real span (e.g. a 7s event at 09:54 absorbed into a
                # segment ending 00:24 would push prev.end across 9 hours of
                # AFK; the next micro then qualifies for absorption by the
                # extended prev, cascading).
                if target == "prev":
                    prev["seconds"] += seg["seconds"]
                    prev["apps"] += seg["apps"]
                    prev["distraction_seconds"] += seg.get("distraction_seconds", 0)
                    prev.setdefault("events", []).extend(seg.get("events", []))
                    changed = True
                    i += 1
                    continue
                elif target == "next":
                    nxt["seconds"] += seg["seconds"]
                    nxt["apps"] += seg["apps"]
                    nxt["distraction_seconds"] += seg.get("distraction_seconds", 0)
                    nxt.setdefault("events", [])[:0] = seg.get("events", [])
                    changed = True
                    i += 1
                    continue

            new_result.append(seg)
            i += 1
        result = new_result

    return result


def drop_afk_orphans(segments: list[dict], afk_events: list[dict],
                     day_start: datetime, day_end: datetime,
                     max_active: float = 120) -> list[dict]:
    """Drop tiny segments that are mostly AFK.

    If a segment's wall-clock span is >10x its active time (meaning it's
    a tiny blip of activity in a vast AFK stretch — e.g. a chrome window
    left open for 5h with only 1m of not-afk overlap), drop it.
    """
    result = []
    for seg in segments:
        wall_clock = (seg["end"] - seg["start"]).total_seconds()
        if seg["seconds"] < max_active and wall_clock > seg["seconds"] * 10:
            continue  # drop: mostly AFK, not real activity
        result.append(seg)
    return result


def split_segments_on_afk(segments: list[dict], afk_events: list[dict],
                          day_start: datetime, day_end: datetime,
                          min_afk: float = 1800) -> list[dict]:
    """Split segments that span large AFK gaps.

    If a segment's wall-clock span contains an AFK interval >= min_afk
    (e.g. 30+ minutes), cut it into before/after pieces. This prevents
    "14:52—21:24 Other 50m" where the user was actually AFK for 5 hours
    in the middle.
    """
    afk_intervals = build_afk_intervals(afk_events, day_start, day_end)

    result = []
    for seg in segments:
        if seg.get("_type"):
            result.append(seg)
            continue

        # Find the biggest AFK interval inside this segment's span
        biggest_afk = None
        for a_s, a_e in afk_intervals:
            ov_s = max(seg["start"], a_s)
            ov_e = min(seg["end"], a_e)
            dur = (ov_e - ov_s).total_seconds()
            if dur >= min_afk:
                if biggest_afk is None or dur > biggest_afk[2]:
                    biggest_afk = (ov_s, ov_e, dur)

        if biggest_afk is None:
            result.append(seg)
            continue

        afk_s, afk_e, afk_dur = biggest_afk

        # Split events into before and after the AFK gap
        before_events = [b for b in seg.get("events", []) if b["end"] <= afk_s]
        after_events = [b for b in seg.get("events", []) if b["start"] >= afk_e]

        if before_events:
            before = {
                "start": seg["start"],
                "end": max(b["end"] for b in before_events),
                "project": seg["project"],
                "seconds": sum(b["seconds"] for b in before_events),
                "apps": Counter(),
                "distraction_seconds": sum(b["seconds"] for b in before_events if b["distraction"]),
                "events": before_events,
            }
            for b in before_events:
                before["apps"][b["app"]] += b["seconds"]
            result.append(before)

        # Insert AFK marker
        result.append({
            "_type": "afk",
            "start": afk_s,
            "end": afk_e,
            "seconds": int(round(afk_dur)),
        })

        if after_events:
            after = {
                "start": min(b["start"] for b in after_events),
                "end": seg["end"],
                "project": seg["project"],
                "seconds": sum(b["seconds"] for b in after_events),
                "apps": Counter(),
                "distraction_seconds": sum(b["seconds"] for b in after_events if b["distraction"]),
                "events": after_events,
            }
            for b in after_events:
                after["apps"][b["app"]] += b["seconds"]
            result.append(after)

    return result


def insert_afk_gaps(segments: list[dict], afk_events: list[dict],
                    day_start: datetime, day_end: datetime,
                    min_gap: float = 300) -> list[dict]:
    """Insert AFK gap markers between segments where AFK > min_gap seconds."""
    if not segments:
        return segments

    afk_intervals = build_afk_intervals(afk_events, day_start, day_end)

    result = []
    for i, seg in enumerate(segments):
        if i > 0:
            prev_end = segments[i - 1]["end"]
            gap_start = prev_end
            gap_end = seg["start"]
            afk_in_gap = 0.0
            for a_start, a_end in afk_intervals:
                ov_start = max(gap_start, a_start)
                ov_end = min(gap_end, a_end)
                if ov_start < ov_end:
                    afk_in_gap += (ov_end - ov_start).total_seconds()
            if afk_in_gap >= min_gap:
                result.append({
                    "_type": "afk",
                    "start": gap_start,
                    "end": gap_end,
                    "seconds": int(round(afk_in_gap)),
                })
        result.append(seg)

    return result


# ---- Git commits ----


def load_watched_git_dirs() -> list[Path]:
    if not WATCHER_GIT_CONFIG.exists():
        return []
    try:
        with WATCHER_GIT_CONFIG.open("rb") as f:
            cfg = tomllib.load(f)
    except (OSError, tomllib.TOMLDecodeError):
        return []
    dirs = cfg.get("aw-watcher-git", {}).get("directories", [])
    return [Path(os.path.expanduser(d)) for d in dirs]


def git_commits_for_day(d: date) -> dict[str, list[tuple[str, datetime, str]]]:
    since = datetime.combine(d, dtime.min).astimezone()
    until = since + timedelta(days=1)
    since_arg = since.strftime("%Y-%m-%d %H:%M:%S")
    until_arg = until.strftime("%Y-%m-%d %H:%M:%S")

    out: dict[str, list[tuple[str, datetime, str]]] = {}
    seen_repos: set[Path] = set()
    candidates: list[Path] = []

    for root in load_watched_git_dirs():
        if not root.exists():
            continue
        if (root / ".git").exists():
            candidates.append(root)
        try:
            for child in root.iterdir():
                if child.is_dir() and (child / ".git").exists():
                    candidates.append(child)
        except OSError:
            continue

    for repo in candidates:
        repo = repo.resolve()
        if repo in seen_repos:
            continue
        seen_repos.add(repo)
        try:
            r = subprocess.run(
                ["git", "log", f"--since={since_arg}", f"--until={until_arg}",
                 "--format=%h%x00%cI%x00%s"],
                cwd=repo, capture_output=True, text=True, timeout=5,
            )
        except (subprocess.TimeoutExpired, FileNotFoundError, OSError):
            continue
        lines = [l for l in r.stdout.splitlines() if l]
        if not lines:
            continue
        commits = []
        for line in lines:
            parts = line.split("\x00", 2)
            if len(parts) != 3:
                continue
            sha, iso_ts, subj = parts
            try:
                ts = datetime.fromisoformat(iso_ts).astimezone(LOCAL_TZ)
            except ValueError:
                continue
            commits.append((sha, ts, subj))
        if commits:
            out[repo.name] = commits
    return out


# ---- Claude Code sessions (intent source) ----


def _extract_user_text(msg_content) -> str:
    if isinstance(msg_content, str):
        return msg_content
    if isinstance(msg_content, list):
        for c in msg_content:
            if isinstance(c, dict) and c.get("type") == "text":
                return c.get("text", "") or ""
    return ""


def _is_real_human_intent(text: str) -> bool:
    t = text.strip()
    if not t:
        return False
    if t.startswith("<command-message>") or t.startswith("<command-name>"):
        return False
    if t.startswith("[Request interrupted"):
        return False
    if t.startswith("<local-command-stdout>"):
        return False
    return True


def _first_intent_line(text: str, max_len: int = 100) -> str:
    line = text.strip().split("\n", 1)[0].strip()
    if len(line) > max_len:
        line = line[:max_len - 1] + "…"
    return line


def cc_sessions_for_day(d: date) -> list[dict]:
    day_start_local = datetime.combine(d, dtime.min).astimezone(LOCAL_TZ)
    day_end_local = day_start_local + timedelta(days=1)

    out: list[dict] = []
    for root in CC_PROJECTS_DIRS:
        if not root.exists():
            continue
        for proj_dir in root.iterdir():
            if not proj_dir.is_dir():
                continue
            if proj_dir.name.startswith("subagents") or "/subagents/" in str(proj_dir):
                continue
            for jsonl in proj_dir.glob("*.jsonl"):
                try:
                    mtime = datetime.fromtimestamp(jsonl.stat().st_mtime, tz=LOCAL_TZ)
                except OSError:
                    continue
                if mtime < day_start_local:
                    continue
                session = _read_session_intent(jsonl)
                if session is None:
                    continue
                start_ts = session["start_ts"]
                if start_ts < day_start_local or start_ts >= day_end_local:
                    continue
                out.append(session)
    # A resumed/forked session copies the original's opening message into a
    # new file — same intent, same start second, different sessionId. Keep one.
    seen: set[tuple] = set()
    deduped = []
    for s in sorted(out, key=lambda s: s["start_ts"]):
        k = (s["project"], s["intent"], s["start_ts"].replace(microsecond=0))
        if k in seen:
            continue
        seen.add(k)
        deduped.append(s)
    return deduped


def _read_session_intent(path: Path) -> dict | None:
    try:
        with path.open() as fh:
            for line in fh:
                try:
                    o = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if o.get("type") != "user" or o.get("isMeta"):
                    continue
                msg = o.get("message")
                content = msg.get("content") if isinstance(msg, dict) else None
                text = _extract_user_text(content)
                if not _is_real_human_intent(text):
                    continue
                ts_raw = o.get("timestamp")
                if not ts_raw:
                    continue
                try:
                    start_ts = parse_ts(ts_raw).astimezone(LOCAL_TZ)
                except ValueError:
                    continue
                cwd = o.get("cwd", "")
                return {
                    "session_id": o.get("sessionId", path.stem),
                    "start_ts": start_ts,
                    "cwd": cwd,
                    "project": project_from_cwd(cwd),
                    "intent": _first_intent_line(text),
                }
    except OSError:
        return None
    return None


# ---- Intent events grouped by project ----


def intent_events_by_project(
    commits: dict[str, list[tuple[str, datetime, str]]],
    cc_sessions: list[dict],
) -> dict[str, list[dict]]:
    events: dict[str, list[dict]] = defaultdict(list)
    for repo_name, items in commits.items():
        for sha, ts, subj in items:
            events[repo_name].append({
                "kind": "git",
                "ts": ts,
                "text": subj,
                "sha": sha,
            })
    for s in cc_sessions:
        events[s["project"]].append({
            "kind": "cc",
            "ts": s["start_ts"],
            "text": s["intent"],
            "sha": s["session_id"][:8],
        })
    for proj in events:
        events[proj].sort(key=lambda e: e["ts"], reverse=True)
    return events


# All intents sorted chronologically (for timeline rendering)
def all_intents_chronological(
    commits: dict[str, list[tuple[str, datetime, str]]],
    cc_sessions: list[dict],
) -> list[dict]:
    all_ev = []
    for repo_name, items in commits.items():
        for sha, ts, subj in items:
            all_ev.append({"kind": "git", "ts": ts, "text": subj, "sha": sha, "project": repo_name})
    for s in cc_sessions:
        all_ev.append({"kind": "cc", "ts": s["start_ts"], "text": s["intent"], "sha": s["session_id"][:8], "project": s["project"]})
    all_ev.sort(key=lambda e: e["ts"])
    return all_ev


# ---- Rendering ----


def fmt_dur(seconds: int) -> str:
    if seconds < 60:
        return f"{seconds}s"
    m = seconds // 60
    if m < 60:
        return f"{m}m"
    h = m // 60
    rem = m % 60
    return f"{h}h{rem:02d}m"


def bar(frac: float, width: int = 20) -> str:
    filled = max(0, min(width, int(round(frac * width))))
    return "█" * filled + "·" * (width - filled)


def render_summary(day: date, agg: dict, intent_events: dict[str, list[dict]]) -> str:
    """Compact daily summary — projects with intents, no chronology."""
    lines = []
    weekday = day.strftime("%a")

    active = agg["active_seconds"]
    prod = agg["productive_seconds"]
    dist = agg["distraction_seconds"]
    afk = agg["afk_seconds"]
    afk_str = fmt_dur(afk) if agg["has_afk_data"] else "N/A"

    lines.append(f"{C.bold}=== {day.isoformat()} ({weekday}) ==={C.reset}")
    lines.append(
        f"active {C.cyan}{fmt_dur(active)}{C.reset}  "
        f"productive {C.green}{fmt_dur(prod)}{C.reset}  "
        f"distraction {C.red if dist else C.gray}{fmt_dur(dist)}{C.reset}  "
        f"afk {C.gray}{afk_str}{C.reset}"
    )
    lines.append("")

    # Projects with intent events
    if agg["by_project"]:
        total = sum(agg["by_project"].values())
        for proj, secs in agg["by_project"].most_common():
            frac = secs / total if total else 0
            color = C.gray if proj == "Other" else C.green
            lines.append(
                f"  {color}{proj:<24}{C.reset}  {fmt_dur(secs):>7}  {bar(frac)}"
            )
            for ev in sorted(intent_events.get(proj, []), key=lambda e: e["ts"]):
                lines.append(_render_intent(ev))

    # Intent-only projects (commits/CC but no screen time)
    orphan = {p: evs for p, evs in intent_events.items()
              if p not in agg["by_project"] and evs}
    if orphan:
        lines.append("")
        lines.append(f"{C.dim}intent without screen time:{C.reset}")
        for proj, evs in sorted(orphan.items()):
            lines.append(f"  {C.dim}{proj}{C.reset}")
            for ev in sorted(evs, key=lambda e: e["ts"]):
                lines.append(_render_intent(ev))

    return "\n".join(lines)


def render_short(day: date, agg: dict) -> str:
    weekday = day.strftime("%a")
    active = fmt_dur(agg["active_seconds"])
    prod = fmt_dur(agg["productive_seconds"])
    dist = fmt_dur(agg["distraction_seconds"])

    projs = " | ".join(
        f"{p} {fmt_dur(s)}" for p, s in agg["by_project"].most_common()
    )

    line1 = f"{C.bold}{day.isoformat()} ({weekday}){C.reset}  active {C.cyan}{active}{C.reset}  productive {C.green}{prod}{C.reset}  distraction {C.red}{dist}{C.reset}"
    line2 = f"  {projs}" if projs else ""
    return line1 + ("\n" + line2 if line2 else "")


def _render_intent(ev: dict) -> str:
    t = ev["ts"].strftime("%H:%M")
    if ev["kind"] == "git":
        return f"  {C.gray}{t}{C.reset}  {C.yellow}git{C.reset} {ev['text'][:80]}"
    else:
        return f"  {C.gray}{t}{C.reset}  {C.cyan}cc{C.reset}  {ev['text']}"


def assign_intents_to_segments(segments: list[dict], intents: list[dict]) -> dict[int, list[dict]]:
    """Assign each intent to the segment it belongs in, or the nearest one.

    Returns {segment_index: [intents]}.  AFK gaps (segments with _type=afk)
    can also receive intents (e.g. a background git commit during AFK).
    Intents that fall between segments attach to whichever neighbor is
    closer in time — no orphans dangling at the bottom.
    """
    if not segments or not intents:
        return {}

    assigned: dict[int, list[dict]] = defaultdict(list)

    for ev in intents:
        ev_ts = ev["ts"]
        best_idx = 0
        best_dist = float("inf")

        for i, seg in enumerate(segments):
            s = seg["start"].astimezone(LOCAL_TZ)
            e = seg["end"].astimezone(LOCAL_TZ)

            if s <= ev_ts < e:
                best_idx = i
                best_dist = 0
                break

            # Distance to nearest edge
            dist_start = abs((ev_ts - s).total_seconds())
            dist_end = abs((ev_ts - e).total_seconds())
            d = min(dist_start, dist_end)
            if d < best_dist:
                best_dist = d
                best_idx = i

        assigned[best_idx].append(ev)

    return assigned


def render_chronological(day: date, agg: dict, segments: list[dict],
                         intents: list[dict], full: bool = False) -> str:
    lines = []
    weekday = day.strftime("%a")

    # Header
    active = agg["active_seconds"]
    prod = agg["productive_seconds"]
    dist = agg["distraction_seconds"]
    afk = agg["afk_seconds"]
    afk_str = fmt_dur(afk) if agg["has_afk_data"] else "N/A"

    lines.append(f"{C.bold}=== {day.isoformat()} ({weekday}) ==={C.reset}")
    lines.append(
        f"active {C.cyan}{fmt_dur(active)}{C.reset}  "
        f"productive {C.green}{fmt_dur(prod)}{C.reset}  "
        f"distraction {C.red if dist else C.gray}{fmt_dur(dist)}{C.reset}  "
        f"afk {C.gray}{afk_str}{C.reset}"
    )
    lines.append("")

    intent_map = assign_intents_to_segments(segments, intents)

    for i, item in enumerate(segments):
        if item.get("_type") == "afk":
            s_local = item["start"].astimezone(LOCAL_TZ)
            e_local = item["end"].astimezone(LOCAL_TZ)
            lines.append(
                f"{C.gray}{s_local.strftime('%H:%M')}—{e_local.strftime('%H:%M')}  "
                f"AFK ({fmt_dur(item['seconds'])}){C.reset}"
            )
            for ev in intent_map.get(i, []):
                lines.append(_render_intent(ev))
            continue

        s_local = item["start"].astimezone(LOCAL_TZ)
        e_local = item["end"].astimezone(LOCAL_TZ)
        proj = item["project"]
        secs = int(round(item["seconds"]))
        dist_secs = int(round(item.get("distraction_seconds", 0)))

        color = C.gray if proj == "Other" else C.green
        # Only show distraction marker if >= 1m (filter noise)
        dist_marker = f"  {C.red}[distraction {fmt_dur(dist_secs)}]{C.reset}" if dist_secs >= 60 else ""

        # Main app for this segment
        top_app = item["apps"].most_common(1)[0][0] if item["apps"] else ""

        lines.append(
            f"{C.bold}{s_local.strftime('%H:%M')}{C.reset}—{e_local.strftime('%H:%M')}  "
            f"{color}{proj}{C.reset}  {fmt_dur(secs)}  "
            f"{C.gray}{top_app}{C.reset}{dist_marker}"
        )

        for ev in intent_map.get(i, []):
            lines.append(_render_intent(ev))

    lines.append("")

    # Projects summary
    if agg["by_project"]:
        lines.append(f"{C.bold}=== projects ==={C.reset}")
        total = sum(agg["by_project"].values())
        for proj, secs in agg["by_project"].most_common():
            frac = secs / total if total else 0
            color = C.gray if proj == "Other" else C.green
            lines.append(
                f"  {color}{proj:<24}{C.reset}  {fmt_dur(secs):>7}  {bar(frac)}"
            )
        lines.append("")

    if full:
        # Top apps
        if agg["by_app"]:
            lines.append(f"{C.bold}=== apps ==={C.reset}")
            for app, secs in agg["by_app"].most_common(10):
                lines.append(f"  {app:<24}  {fmt_dur(secs):>7}")
            lines.append("")

        # Web activity
        if agg["by_domain"]:
            lines.append(f"{C.bold}=== web ==={C.reset}")
            for host, secs in agg["by_domain"].most_common(10):
                dist_secs = agg.get("by_domain_distraction", Counter()).get(host, 0)
                marker = f" {C.red}[distraction {fmt_dur(dist_secs)}]{C.reset}" if dist_secs >= 60 else ""
                lines.append(f"  {host:<36}  {fmt_dur(secs):>7}{marker}")
                host_urls = [(u, t, s) for (u, t), s in agg["by_url_title"].items()
                             if urlparse(u).netloc == host]
                host_urls.sort(key=lambda x: -x[2])
                for url, title, s in host_urls[:3]:
                    short_title = (title or url)[:50]
                    url_dist_secs = agg.get("by_url_title_distraction", Counter()).get((url, title), 0)
                    url_marker = f" {C.red}[dist {fmt_dur(url_dist_secs)}]{C.reset}" if url_dist_secs >= 60 else ""
                    lines.append(f"    {C.gray}- {short_title:<50} {fmt_dur(s):>6}{C.reset}{url_marker}")
            lines.append("")

    return "\n".join(lines)


def render_json(day: date, agg: dict, intent_events: dict[str, list[dict]]) -> str:
    def _serialize_events(evs):
        return [
            {
                "kind": e["kind"],
                "ts": e["ts"].astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
                "text": e["text"],
                "ref": e["sha"],
            }
            for e in evs
        ]

    out = {
        "date": day.isoformat(),
        "active_seconds": agg["active_seconds"],
        "afk_seconds": agg["afk_seconds"],
        "has_afk_data": agg["has_afk_data"],
        "productive_seconds": agg["productive_seconds"],
        "distraction_seconds": agg["distraction_seconds"],
        "by_project": [
            {"name": p, "seconds": s} for p, s in agg["by_project"].most_common()
        ],
        "top_apps": [
            {"app": a, "seconds": s} for a, s in agg["by_app"].most_common(10)
        ],
        "top_domains": [
            {"host": h, "seconds": s} for h, s in agg["by_domain"].most_common(10)
        ],
        "top_distraction_domains": [
            {"host": h, "seconds": s} for h, s in agg.get("by_domain_distraction", Counter()).most_common(10)
        ],
        "timeline": [
            {
                "hour": h,
                "projects": [
                    {"name": p, "seconds": s}
                    for p, s in agg["timeline_by_hour"][h].most_common(3)
                ],
            }
            for h in sorted(agg["timeline_by_hour"].keys())
        ],
        "intent_by_project": {
            proj: _serialize_events(evs) for proj, evs in intent_events.items()
        },
        "generated_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
    }
    return json.dumps(out, ensure_ascii=False)


# ---- Main ----


def build_report_for(day: date) -> tuple[dict, dict[str, list[dict]], list[dict], list[dict]]:
    day_start_local = datetime.combine(day, dtime.min).astimezone(LOCAL_TZ)
    day_end_local = day_start_local + timedelta(days=1)
    day_start_utc = day_start_local.astimezone(timezone.utc)
    day_end_utc = day_end_local.astimezone(timezone.utc)

    window_events = fetch_events(WINDOW, day_start_local, day_end_local)
    # Merge AFK signals from both watchers — either one says not-afk = active.
    # afk-input is more reliable post-boot; awatcher-afk catches some Wayland
    # edge cases afk-input misses. Union is defensive.
    afk_events = (
        fetch_events(AFK, day_start_local, day_end_local)
        + fetch_events(AFK_INPUT, day_start_local, day_end_local)
    )
    chrome_events = dedup_events(
        fetch_events(CHROME, day_start_local, day_end_local),
        ("url",),
    )
    chrome_events = [e for e in chrome_events
                     if not (e.get("data", {}).get("url", "").startswith("chrome://newtab")
                             or e.get("data", {}).get("url", "") == "newtab")]
    cc_events = fetch_cc_events(day_start_local, day_end_local)

    agg = aggregate_proportional(
        window_events, chrome_events, cc_events, afk_events,
        day_start_utc, day_end_utc,
    )

    # Build chronological segments
    blocks = agg.pop("blocks", [])
    segments = merge_blocks(blocks)
    segments = absorb_micro_segments(segments, threshold=120)
    # Re-merge after absorption (adjacent same-project segments may now be neighbors)
    segments = merge_segments(segments)
    # Drop tiny orphan segments isolated in large AFK gaps (e.g. 1m chrome in
    # a 5h AFK stretch — the window was just left open, not real activity)
    segments = drop_afk_orphans(segments, afk_events, day_start_utc, day_end_utc)
    # Split segments that span large AFK gaps (e.g. "14:52—21:24 Other 50m"
    # where user was AFK for 5h in the middle)
    segments = split_segments_on_afk(segments, afk_events, day_start_utc, day_end_utc)
    segments = insert_afk_gaps(segments, afk_events, day_start_utc, day_end_utc)
    # Merge consecutive AFK gaps
    merged = []
    for seg in segments:
        if seg.get("_type") == "afk" and merged and merged[-1].get("_type") == "afk":
            merged[-1]["end"] = max(merged[-1]["end"], seg["end"])
            merged[-1]["seconds"] += seg["seconds"]
        else:
            merged.append(seg)
    segments = merged

    commits = git_commits_for_day(day)
    cc_sessions = cc_sessions_for_day(day)
    intent_events = intent_events_by_project(commits, cc_sessions)
    intents = all_intents_chronological(commits, cc_sessions)

    return agg, intent_events, intents, segments


def main() -> int:
    global DISTRACTION_DOMAINS, DISTRACTION_WHITELIST, DISTRACTION_APPS, DISTRACTION_APP_WHITELIST, CHROME_HOST_PROJECT

    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--date", type=str, default=None, help="YYYY-MM-DD (default: today)")
    ap.add_argument("--json", action="store_true", help="compact JSON for DMS widget")
    ap.add_argument("--short", action="store_true", help="one-liner summary")
    ap.add_argument("--timeline", action="store_true", help="chronological day narrative")
    ap.add_argument("--full", action="store_true", help="timeline + apps + web breakdowns")
    ap.add_argument("--no-color", action="store_true")
    args = ap.parse_args()

    if args.no_color or args.json or not sys.stdout.isatty():
        disable_color()

    (DISTRACTION_DOMAINS, DISTRACTION_WHITELIST, DISTRACTION_APPS,
     DISTRACTION_APP_WHITELIST, CHROME_HOST_PROJECT) = load_categories_config()

    if args.date:
        try:
            day = date.fromisoformat(args.date)
        except ValueError as e:
            ap.error(f"--date: {e} (expected YYYY-MM-DD)")
    else:
        day = datetime.now(LOCAL_TZ).date()

    agg, intent_events, intents, segments = build_report_for(day)

    if args.json:
        print(render_json(day, agg, intent_events))
    elif args.short:
        print(render_short(day, agg))
    elif args.timeline:
        print(render_chronological(day, agg, segments, intents, full=False))
    elif args.full:
        print(render_chronological(day, agg, segments, intents, full=True))
    else:
        print(render_summary(day, agg, intent_events))
    return 0


if __name__ == "__main__":
    sys.exit(main())
