#!/usr/bin/env python3
"""aw-today — daily activity report builder.

Reads all AW buckets for a single day, computes proportional time from raw
events (no lossy slot grid), builds a chronological activity timeline, and
renders in one of four modes:

    ./daily.py                    # default: chronological day narrative
    ./daily.py --short            # one-liner summary
    ./daily.py --full             # chronological + breakdowns + web
    ./daily.py --json             # JSON for widgets and dashboards

Time accounting:
    Window samples are bridged only across gaps of at most three seconds.
    We intersect them with AFK intervals: only not-afk portions count as
    attributed time. Longer not-afk gaps are reported separately as unknown.
    Project priority: CC > VSCode title > Chrome host > "Other".

Day boundary: calendar day in local timezone. AW stores UTC; we convert.
"""
from __future__ import annotations

import argparse
from bisect import bisect_left, bisect_right
from contextlib import contextmanager
import json
import os
import socket
import sqlite3
import subprocess
import sys
import tomllib
import urllib.error
import urllib.request
from collections import Counter, defaultdict
from datetime import date, datetime, time as dtime, timedelta, timezone
from pathlib import Path
from urllib.parse import unquote, urlparse

try:
    from compression import zstd as _stdlib_zstd
except ImportError:
    _stdlib_zstd = None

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
CODEX = f"aw-watcher-codex_{HOST}"
ANTIGRAVITY = f"aw-watcher-antigravity_{HOST}"

ANTIGRAVITY_HOMES = [
    Path(p).expanduser()
    for p in os.environ.get("AW_ANTIGRAVITY_HOMES", "").split(os.pathsep)
    if p
] or [Path.home() / ".gemini" / "antigravity-cli"]


def _codex_homes() -> list[Path]:
    configured = os.environ.get("AW_CODEX_HOMES")
    if configured is not None:
        return [Path(v).expanduser() for v in configured.split(os.pathsep) if v]
    homes = [Path.home() / ".codex", Path.home() / ".codex-alt"]
    if os.environ.get("CODEX_HOME"):
        homes.append(Path(os.environ["CODEX_HOME"]).expanduser())
    return list(dict.fromkeys(homes))


CODEX_HOMES = _codex_homes()

# host -> project mapping and Chrome URL/localhost rules.
# Loaded from categories.json in main().
CHROME_HOST_PROJECT: dict[str, str] = {}
CHROME_LOCALHOST_TITLE_PROJECT: list[tuple[str, str]] = []
CHROME_URL_PREFIX_PROJECT: list[tuple[str, str]] = []
GIT_ROOTS_CONFIG: list[str] = []

TERMINAL_APPS = {"kitty", "alacritty", "foot", "wezterm", "gnome-terminal", "com.mitchellh.ghostty"}
VSCODE_APPS = {"code", "com.microsoft.vscode"}
OBSIDIAN_APPS = {"obsidian", "md.obsidian.obsidian"}
AGENT_WINDOW_APPS = TERMINAL_APPS | VSCODE_APPS | {"codex", "chatgpt", "antigravity", "antigravity-app"}
ANTIGRAVITY_TURN_LEAD = timedelta(seconds=30)
ANTIGRAVITY_TURN_TAIL = timedelta(seconds=120)
DEEP_WORK_MIN_SECONDS = 25 * 60
CODEX_MAX_TURN_IDLE_GAP = 1800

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
    except urllib.error.HTTPError as exc:
        if exc.code == 404 and bucket in (CODEX, ANTIGRAVITY):
            return []  # Optional agent watchers may not exist on all installations.
        raise RuntimeError(f"ActivityWatch bucket {bucket}: HTTP {exc.code}") from exc
    except (urllib.error.URLError, TimeoutError, json.JSONDecodeError) as exc:
        raise RuntimeError(f"Cannot read ActivityWatch bucket {bucket}: {exc}") from exc


def parse_ts(raw: str) -> datetime:
    return datetime.fromisoformat(raw.replace("Z", "+00:00"))


def event_bounds(e: dict) -> tuple[datetime, datetime]:
    start = parse_ts(e["timestamp"])
    end = start + timedelta(seconds=e.get("duration", 0))
    return start, end


def bridge_window_samples(events: list[dict], max_gap: float = 3.0) -> list[dict]:
    """Fill only short gaps between consecutive window samples.

    awatcher polls once a second. A changing window title can produce a zero
    duration event at every poll, while normal title changes also leave a
    short gap after the previous heartbeat. The next sample bounds how long
    the previous window may be carried forward. Longer gaps stay unknown.
    """
    ordered = sorted(events, key=lambda e: (e["timestamp"], e.get("id", 0)))
    out = []
    for i, event in enumerate(ordered):
        out.append(event)
        if i + 1 == len(ordered):
            continue
        _, end = event_bounds(event)
        next_start, _ = event_bounds(ordered[i + 1])
        gap = (next_start - end).total_seconds()
        if 0 < gap <= max_gap:
            out.append(dict(event, timestamp=end.isoformat(), duration=gap))
    return out


def merge_intervals(intervals: list[tuple[datetime, datetime]]) -> list[tuple[datetime, datetime]]:
    merged = []
    for start, end in sorted(intervals):
        if start >= end:
            continue
        if merged and start <= merged[-1][1]:
            merged[-1] = (merged[-1][0], max(end, merged[-1][1]))
        else:
            merged.append((start, end))
    return merged


def uncovered_intervals(active: list[tuple[datetime, datetime]],
                        covered: list[tuple[datetime, datetime]]) -> list[tuple[datetime, datetime]]:
    """Return active intervals with no window event, without guessing an app."""
    missing = []
    j = 0
    for start, end in active:
        cursor = start
        while j < len(covered) and covered[j][1] <= start:
            j += 1
        k = j
        while k < len(covered) and covered[k][0] < end:
            if covered[k][0] > cursor:
                missing.append((cursor, min(end, covered[k][0])))
            cursor = max(cursor, covered[k][1])
            k += 1
        if cursor < end:
            missing.append((cursor, end))
    return missing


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
    """Fetch Claude Code, Codex, and Antigravity CLI task events."""
    return (
        fetch_events(CC, start, end)
        + fetch_events(CODEX, start, end)
        + fetch_events(ANTIGRAVITY, start, end)
    )


# ---- Proportional time engine ----


def recorded_not_afk_intervals(afk_events: list[dict], day_start: datetime, day_end: datetime) -> list[tuple[datetime, datetime]]:
    """Read raw active intervals from one AFK source.

    Recent zero-duration active markers are extended to now, since a live
    heartbeat may not have been merged yet. Old zero-duration markers are
    ignored; they do not prove a lasting active interval.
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
    return merge_intervals(intervals)


def explicit_afk_intervals(events: list[dict], day_start: datetime, day_end: datetime) -> list[tuple[datetime, datetime]]:
    """Use only recorded AFK durations; a zero-duration marker proves no interval."""
    intervals = []
    for event in events:
        if event.get("data", {}).get("status") != "afk" or event.get("duration", 0) <= 0:
            continue
        start, end = event_bounds(event)
        start, end = max(start, day_start), min(end, day_end)
        if start < end:
            intervals.append((start, end))
    return merge_intervals(intervals)


def build_not_afk_intervals(afk_events: list[dict], day_start: datetime, day_end: datetime) -> list[tuple[datetime, datetime]]:
    """Use input status first; use awatcher where input status is unrecorded.

    Untagged events are treated as awatcher data for legacy callers.
    Explicit input AFK wins even if a raw active event overlaps it.
    """
    input_events = [event for event in afk_events if event.get("_afk_source") == "input"]
    aw_events = [event for event in afk_events if event.get("_afk_source") != "input"]
    input_idle = explicit_afk_intervals(input_events, day_start, day_end)
    input_active = uncovered_intervals(
        recorded_not_afk_intervals(input_events, day_start, day_end), input_idle,
    )
    input_coverage = merge_intervals(input_active + input_idle)
    aw_active = recorded_not_afk_intervals(aw_events, day_start, day_end)
    aw_fallback = uncovered_intervals(aw_active, input_coverage)
    return merge_intervals(input_active + aw_fallback)


def overlapping_seconds(left: list[tuple[datetime, datetime]],
                        right: list[tuple[datetime, datetime]]) -> float:
    """Count overlap of two sorted, non-overlapping interval lists once."""
    total = 0.0
    i = j = 0
    while i < len(left) and j < len(right):
        start = max(left[i][0], right[j][0])
        end = min(left[i][1], right[j][1])
        if start < end:
            total += (end - start).total_seconds()
        if left[i][1] <= right[j][1]:
            i += 1
        else:
            j += 1
    return total


def afk_conflicts(afk_events: list[dict], day_start: datetime, day_end: datetime) -> tuple[float, float, bool]:
    """Measure explicit source disagreements without changing active time."""
    aw = [event for event in afk_events if event.get("_afk_source") == "awatcher"]
    input_events = [event for event in afk_events if event.get("_afk_source") == "input"]
    if not aw or not input_events:
        return 0.0, 0.0, False
    aw_idle = explicit_afk_intervals(aw, day_start, day_end)
    input_idle = explicit_afk_intervals(input_events, day_start, day_end)
    aw_active = uncovered_intervals(recorded_not_afk_intervals(aw, day_start, day_end), aw_idle)
    input_active = uncovered_intervals(recorded_not_afk_intervals(input_events, day_start, day_end), input_idle)
    return (overlapping_seconds(aw_active, input_idle),
            overlapping_seconds(input_active, aw_idle), True)


def build_afk_intervals(afk_events: list[dict], day_start: datetime, day_end: datetime) -> list[tuple[datetime, datetime]]:
    """Complement of chosen active intervals, clipped before the future tail."""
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
    "Projects",
    "Downloads",
    ".local/share",
    ".config",
    ".claude/projects",
}


def discover_worktree_projects() -> dict[str, str]:
    root = Path.home() / "worktrees"
    projects = {}
    if root.is_dir():
        for parent in root.iterdir():
            if parent.is_dir():
                for child in parent.iterdir():
                    if child.is_dir() and (child / ".git").exists():
                        projects[child.name] = parent.name
    return projects


WORKTREE_PROJECTS = discover_worktree_projects()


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
    if parts[0] == "worktrees" and len(parts) >= 2:
        return parts[1]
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
    name = core.split(" - ")[-1].strip()
    return WORKTREE_PROJECTS.get(name, name) or None


# ---- Distraction ----

DISTRACTION_DOMAINS: set[str] = set()
DISTRACTION_WHITELIST: list[str] = []
DISTRACTION_APPS: set[str] = set()
DISTRACTION_APP_WHITELIST: list[str] = []


def load_categories_config() -> tuple[set[str], list[str], set[str], list[str], dict[str, str]]:
    global CHROME_LOCALHOST_TITLE_PROJECT, CHROME_URL_PREFIX_PROJECT, GIT_ROOTS_CONFIG
    try:
        with CATEGORIES_FILE.open() as f:
            cfg = json.load(f)
        domains = set(cfg.get("distraction_domains", []))
        whitelist = list(cfg.get("distraction_whitelist", []))
        apps = set(cfg.get("distraction_apps", []))
        app_wl = list(cfg.get("distraction_app_whitelist", []))
        host_project = dict(cfg.get("chrome_host_project", {}))
        CHROME_LOCALHOST_TITLE_PROJECT = [
            (str(k).lower(), str(v))
            for k, v in cfg.get("chrome_localhost_title_project", [])
            if k and v
        ]
        CHROME_URL_PREFIX_PROJECT = [
            (str(k), str(v))
            for k, v in cfg.get("chrome_url_prefix_project", [])
            if k and v
        ]
        GIT_ROOTS_CONFIG = [str(p) for p in cfg.get("git_roots", []) if p]
        return domains, whitelist, apps, app_wl, host_project
    except (OSError, json.JSONDecodeError):
        return set(), [], set(), [], {}


def is_distraction_app(app: str, title: str = "") -> bool:
    if app not in DISTRACTION_APPS:
        return False
    title_l = title.lower() if title else ""
    for w in DISTRACTION_APP_WHITELIST:
        if title_l and w.lower() in title_l:
            return False
    return True


def is_distraction_url(url: str, title: str = "") -> bool:
    host = urlparse(url).netloc.lower()
    url_l = url.lower()
    title_l = title.lower() if title else ""
    # Check whitelist (case-insensitive) — if any substring matches, it's not distraction.
    for w in DISTRACTION_WHITELIST:
        wl = w.lower()
        if wl in url_l or (title_l and wl in title_l):
            return False
    # YouTube shorts are distraction by default unless whitelisted above.
    if "/shorts/" in url_l:
        return True
    if not (host in DISTRACTION_DOMAINS or any(host.endswith("." + d) for d in DISTRACTION_DOMAINS)):
        return False
    return True


def project_from_chrome(url: str, title: str = "") -> str:
    if not url or url.startswith("chrome://newtab") or url == "newtab":
        return "Other"
    if url.startswith("file://"):
        return project_from_cwd(unquote(urlparse(url).path))
    for prefix, proj in CHROME_URL_PREFIX_PROJECT:
        if url.startswith(prefix):
            return proj
    parsed = urlparse(url)
    host = parsed.netloc
    hostname = (parsed.hostname or "").lower()
    if hostname in ("localhost", "127.0.0.1") and title:
        title_l = title.lower()
        for substr, proj in CHROME_LOCALHOST_TITLE_PROJECT:
            if substr in title_l:
                return proj
    return CHROME_HOST_PROJECT.get(host, "Other")


# Browsers where we cannot get URL (no extension) — treat all time as
# distraction by default.
OPAQUE_BROWSERS = {"brave-browser", "tor browser", "chromium-browser", "chromium"}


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


def _is_antigravity_window(app: str, title: str) -> bool:
    app_l = app.lower()
    if app_l in ("antigravity", "antigravity-app"):
        return True
    if app_l in TERMINAL_APPS:
        tl = title.lower()
        return "agy" in tl or "antigravity" in tl
    return False


def _load_antigravity_title_projects() -> dict[str, str]:
    """Map conversation titles from conversation_summaries.db -> project name."""
    mapping: dict[str, str] = {}
    for root in ANTIGRAVITY_HOMES:
        db_path = root / "conversation_summaries.db"
        if not db_path.exists():
            continue
        try:
            con = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=2.0)
            try:
                cols = {row[1] for row in con.execute("PRAGMA table_info(conversation_summaries)").fetchall()}
                if "title" not in cols or "workspace_uris" not in cols:
                    continue
                order = "ORDER BY last_modified_time ASC" if "last_modified_time" in cols else ""
                for title, uris_raw in con.execute(
                    f"SELECT title, workspace_uris FROM conversation_summaries WHERE title != '' AND workspace_uris != '' {order}"
                ).fetchall():
                    cwd = ""
                    try:
                        uris = json.loads(uris_raw)
                        if isinstance(uris, list) and uris and isinstance(uris[0], str):
                            raw = uris[0]
                            cwd = unquote(urlparse(raw).path) if raw.startswith("file://") else raw
                    except json.JSONDecodeError:
                        continue
                    proj = project_from_cwd(cwd)
                    if proj != "Other":
                        mapping[title.strip().lower()] = proj
            finally:
                con.close()
        except sqlite3.Error:
            continue
    return mapping


def _project_from_antigravity_title(title: str, title_projects: dict[str, str]) -> str | None:
    if not title or not title_projects:
        return None
    marker = "antigravity cli"
    tl = title.lower()
    pos = tl.find(marker)
    if pos == -1:
        return None
    rest = title[pos + len(marker):].strip()
    for sep in ("·", "—", "-", "|", ":"):
        if rest.startswith(sep):
            rest = rest[len(sep):].strip()
            break
    if not rest:
        return None
    key = rest.lower()
    exact = title_projects.get(key)
    if exact:
        return exact
    stripped = key.rstrip(".… ").strip()
    if len(stripped) >= 12:
        matches = {proj for t, proj in title_projects.items() if t.startswith(stripped)}
        if len(matches) == 1:
            return matches.pop()
    return None


def split_windows_at_codex_boundaries(windows, events):
    """Do not attribute a long window to a task covering only its midpoint."""
    base_edges = sorted({edge for event in events for edge in event_bounds(event)})
    agy_edges = sorted({
        edge
        for event in events
        if event.get("data", {}).get("instance") == "antigravity"
        for s, e in (event_bounds(event),)
        for edge in (s - ANTIGRAVITY_TURN_LEAD, s, e, e + ANTIGRAVITY_TURN_TAIL)
    })
    for window in windows:
        wdata = window.get("data", {})
        app = wdata.get("app", "")
        title = wdata.get("title", "")
        if app.lower() not in AGENT_WINDOW_APPS:
            yield window
            continue
        edges = agy_edges if (agy_edges and _is_antigravity_window(app, title)) else base_edges
        if not edges:
            yield window
            continue
        start, end = event_bounds(window)
        cuts = [start] + edges[bisect_right(edges, start):bisect_left(edges, end)] + [end]
        for left, right in zip(cuts, cuts[1:]):
            if left < right:
                yield dict(window, timestamp=left.isoformat(), duration=(right-left).total_seconds(), _unsplit=window)


def split_windows_at_chrome_boundaries(windows, chrome_events):
    """Split Chrome windows where tab identity changes or expires."""
    edges = sorted({edge for event in chrome_events
                    for edge in (event_bounds(event)[0],
                                 event_bounds(event)[1] + timedelta(seconds=300))})
    for window in windows:
        if window.get("data", {}).get("app") != "google-chrome" or not edges:
            yield window
            continue
        start, end = event_bounds(window)
        cuts = [start] + edges[bisect_right(edges, start):bisect_left(edges, end)] + [end]
        for left, right in zip(cuts, cuts[1:]):
            if left < right:
                yield dict(window, timestamp=left.isoformat(),
                           duration=(right - left).total_seconds(), _unsplit=window)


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
    aw_active_input_afk, input_active_aw_afk, has_both_afk_sources = afk_conflicts(
        afk_events, day_start, day_end,
    )
    total_active_seconds = sum((end - start).total_seconds() for start, end in not_afk)
    window_events = bridge_window_samples(window_events)

    coverage = merge_intervals([
        (max(start, day_start), min(end, day_end))
        for start, end in (event_bounds(event) for event in window_events)
    ])
    unknown = uncovered_intervals(not_afk, coverage)
    unattributed_seconds = sum((end - start).total_seconds() for start, end in unknown)
    longest_gap_seconds = max(((end - start).total_seconds() for start, end in unknown), default=0)

    # Build lookup structures for chrome and CC
    chrome_sorted = sorted(chrome_events, key=lambda e: parse_ts(e["timestamp"]))
    chrome_starts = [parse_ts(e["timestamp"]) for e in chrome_sorted]
    chrome_expires = [event_bounds(e)[1] + timedelta(seconds=300) for e in chrome_sorted]
    agent_events = [e for e in cc_events if e.get("data", {}).get("instance") in ("codex", "antigravity")]
    antigravity_events = [e for e in agent_events if e.get("data", {}).get("instance") == "antigravity"]
    claude_events = [e for e in cc_events if e.get("data", {}).get("instance") not in ("codex", "antigravity")]
    cc_sorted = sorted(claude_events, key=lambda e: e["timestamp"])
    cc_spans = build_cc_session_spans(claude_events)

    def _build_interval_index(raw_intervals: list[tuple[datetime, datetime, object]]):
        ordered = sorted(raw_intervals, key=lambda item: item[0])
        starts = [item[0] for item in ordered]
        prefix_max_end: list[datetime] = []
        cur_max: datetime | None = None
        for _, end, _ in ordered:
            cur_max = end if cur_max is None or end > cur_max else cur_max
            prefix_max_end.append(cur_max)
        return starts, prefix_max_end, ordered

    cc_index = _build_interval_index([
        (s, end, e) for e in cc_sorted for s, end in (event_bounds(e),)
    ])
    agent_exact_index = _build_interval_index([
        (s, end, proj)
        for e in agent_events
        for proj in (project_from_cwd(e.get("data", {}).get("cwd", "")),)
        if proj != "Other"
        for s, end in (event_bounds(e),)
    ])
    agy_near_index = _build_interval_index([
        (s - ANTIGRAVITY_TURN_LEAD, end + ANTIGRAVITY_TURN_TAIL, proj)
        for e in antigravity_events
        for proj in (project_from_cwd(e.get("data", {}).get("cwd", "")),)
        if proj != "Other"
        for s, end in (event_bounds(e),)
    ])
    agy_title_projects = _load_antigravity_title_projects()

    def find_covering(index, t: datetime) -> dict | None:
        """Find the earliest event that covers time t (s <= t < end)."""
        starts, prefix_max_end, ordered = index
        idx = bisect_right(starts, t) - 1
        found = None
        while idx >= 0 and prefix_max_end[idx] > t:
            s, end, ev = ordered[idx]
            if s <= t < end:
                found = ev
            idx -= 1
        return found

    def find_overlapping_projects(index, t: datetime) -> set[str]:
        """Find all non-Other projects whose interval covers t (s <= t <= end)."""
        starts, prefix_max_end, ordered = index
        idx = bisect_right(starts, t) - 1
        out: set[str] = set()
        while idx >= 0 and prefix_max_end[idx] >= t:
            s, end, proj = ordered[idx]
            if s <= t <= end:
                out.add(proj)
            idx -= 1
        return out

    def find_chrome_at(t: datetime) -> dict | None:
        """Use the latest tab event until five minutes after its last heartbeat."""
        i = bisect_right(chrome_starts, t) - 1
        return chrome_sorted[i] if i >= 0 and t < chrome_expires[i] else None

    by_project: Counter = Counter()
    by_app: Counter = Counter()
    by_domain: Counter = Counter()
    by_url_title: Counter = Counter()
    by_domain_distraction: Counter = Counter()
    by_url_title_distraction: Counter = Counter()
    timeline_by_hour: dict[int, Counter] = defaultdict(Counter)
    distraction_seconds = 0.0
    active_seconds = 0.0
    chrome_without_tab_seconds = 0.0

    # Activity blocks for chronological timeline
    # Each block: {start, end, project, app, distraction, seconds}
    blocks: list[dict] = []

    windows = split_windows_at_chrome_boundaries(window_events, chrome_sorted)
    for we in split_windows_at_codex_boundaries(windows, agent_events):
        ev_start, ev_end = event_bounds(we)
        ev_start = max(ev_start, day_start)
        ev_end = min(ev_end, day_end)
        if ev_start >= ev_end:
            continue

        if has_afk_data:
            secs = intersect_duration(ev_start, ev_end, not_afk)
        else:
            secs = (ev_end - ev_start).total_seconds()

        if secs <= 0:
            continue
        if secs < 0.5:
            # Artificial fragments must not lose fractions of recorded time.
            original = we.get("_unsplit")
            if original is None:
                continue
            original_start, original_end = event_bounds(original)
            original_start, original_end = max(original_start, day_start), min(original_end, day_end)
            original_secs = (intersect_duration(original_start, original_end, not_afk)
                             if has_afk_data else (original_end-original_start).total_seconds())
            if original_secs < 0.5:
                continue

        wdata = we.get("data", {})
        app = wdata.get("app", "?")
        title = wdata.get("title", "")

        # Classify: CC > VSCode title > terminal+CC session > Chrome host > Other
        project = "Other"
        is_dist = False
        chrome_url = ""
        chrome_title = ""

        # Chrome windows are split at tab changes and expiry, so this lookup
        # applies to the whole fragment rather than guessing from a long window.
        mid = ev_start + (ev_end - ev_start) / 2
        chrome_ev = find_chrome_at(mid) if app == "google-chrome" else None
        if chrome_ev:
            chrome_url = chrome_ev.get("data", {}).get("url", "")
            chrome_title = chrome_ev.get("data", {}).get("title", "")

        # Check CC events covering this window event's midpoint
        cc_ev = find_covering(cc_index, mid)
        if cc_ev:
            project = project_from_cwd(cc_ev.get("data", {}).get("cwd", ""))
        elif app.lower() in VSCODE_APPS:
            project = project_from_vscode_title(title) or "Other"
        elif app in TERMINAL_APPS:
            # Terminal without direct CC event — check session spans
            sess = cc_session_at(cc_spans, mid)
            if sess:
                project = project_from_cwd(sess["cwd"])
        elif app.lower() in OBSIDIAN_APPS:
            project = "obsidian"
        elif chrome_url:
            project = project_from_chrome(chrome_url, chrome_title)

        # Background Codex/Antigravity tasks must not claim browser or unrelated editor time.
        # First resolve explicit Antigravity CLI window titles directly via conversation_summaries.db
        # (works even with parallel agents or >120s idle reading); otherwise use unambiguous active tasks.
        if project == "Other" and _is_antigravity_window(app, title):
            by_title = _project_from_antigravity_title(title, agy_title_projects)
            if by_title:
                project = by_title
        if project == "Other" and app.lower() in AGENT_WINDOW_APPS:
            projects = find_overlapping_projects(agent_exact_index, mid)
            matches = {name for name in projects if name.lower() in title.lower()}
            if len(matches) == 1:
                project = matches.pop()
            elif len(projects) == 1:
                project = projects.pop()
            elif not projects and _is_antigravity_window(app, title):
                # User reading output or typing the next prompt in an explicit agy window.
                near_projects = find_overlapping_projects(agy_near_index, mid)
                if len(near_projects) == 1:
                    project = near_projects.pop()

        # Distraction detection.
        if app == "google-chrome":
            if chrome_ev and is_distraction_url(chrome_url, chrome_title):
                is_dist = True
        elif app.lower() in OPAQUE_BROWSERS:
            is_dist = True
        elif is_distraction_app(app, title):
            is_dist = True

        # Keep Distraction separate from Other so Other reflects only truly unrecognized work.
        if is_dist and project == "Other":
            project = "Distraction"

        active_seconds += secs
        by_project[project] += secs
        by_app[app] += secs
        if app == "google-chrome" and not chrome_url:
            chrome_without_tab_seconds += secs
        if is_dist:
            distraction_seconds += secs

        hour_local = ev_start.astimezone(LOCAL_TZ).hour
        timeline_by_hour[hour_local][project] += secs

        chrome_host = ""
        if app == "google-chrome" and chrome_url and not chrome_url.startswith("chrome://newtab") and chrome_url != "newtab":
            chrome_host = urlparse(chrome_url).netloc or "(none)"
            by_domain[chrome_host] += secs
            by_url_title[(chrome_url, chrome_title)] += secs
            if is_dist:
                by_domain_distraction[chrome_host] += secs
                by_url_title_distraction[(chrome_url, chrome_title)] += secs

        blocks.append({
            "start": ev_start,
            "end": ev_end,
            "project": project,
            "app": app,
            "title": title,
            "host": chrome_host,
            "distraction": is_dist,
            "seconds": secs,
        })

    # AFK = day minus input-priority active intervals.
    afk_seconds = sum(
        (end - s).total_seconds()
        for s, end in build_afk_intervals(afk_events, day_start, day_end)
    )

    # Round to integers for display
    active = int(round(active_seconds))
    prod = int(round(active_seconds - distraction_seconds))
    dist = int(round(distraction_seconds))

    sorted_blocks = sorted(blocks, key=lambda b: b["start"])
    focus = compute_focus_metrics(sorted_blocks, active, prod)

    return {
        "active_seconds": active,
        "total_active_seconds": int(round(total_active_seconds)) if has_afk_data else None,
        "unattributed_seconds": int(round(unattributed_seconds)),
        "longest_gap_seconds": int(round(longest_gap_seconds)),
        "afk_seconds": int(round(afk_seconds)),
        "has_afk_data": has_afk_data,
        "has_both_afk_sources": has_both_afk_sources,
        "aw_active_input_afk_seconds": int(round(aw_active_input_afk)),
        "input_active_aw_afk_seconds": int(round(input_active_aw_afk)),
        "has_window_data": len(window_events) > 0,
        "productive_seconds": prod,
        "distraction_seconds": dist,
        "chrome_without_tab_seconds": int(round(chrome_without_tab_seconds)),
        "focus": focus,
        "by_project": Counter({k: int(round(v)) for k, v in by_project.items()}),
        "by_app": Counter({k: int(round(v)) for k, v in by_app.items()}),
        "by_domain": Counter({k: int(round(v)) for k, v in by_domain.items()}),
        "by_url_title": Counter({k: int(round(v)) for k, v in by_url_title.items()}),
        "by_domain_distraction": Counter({k: int(round(v)) for k, v in by_domain_distraction.items()}),
        "by_url_title_distraction": Counter({k: int(round(v)) for k, v in by_url_title_distraction.items()}),
        "timeline_by_hour": {h: Counter({k: int(round(v)) for k, v in c.items()}) for h, c in timeline_by_hour.items()},
        "blocks": sorted_blocks,
    }


def _norm_app_for_switch(app: str) -> str:
    low = app.lower()
    if low in VSCODE_APPS:
        return "vscode"
    if low in OBSIDIAN_APPS:
        return "obsidian"
    if low in ("org.telegram.desktop", "telegram"):
        return "telegram"
    return low


def compute_focus_metrics(
    blocks: list[dict],
    active_seconds: int,
    productive_seconds: int,
) -> dict:
    """Compute Deep Work blocks, context-switching rate, distraction triggers, and Focus Score."""
    # 1. Deep Work blocks: continuous productive work on one real project (not Other/Distraction).
    # Allow brief <= 30s non-distraction detours and <= 120s idle gaps without breaking flow;
    # break immediately on distraction > 15s, detour > 30s, or gap > 120s.
    focus_runs: list[dict] = []
    cur: dict | None = None
    detour_secs = 0.0
    detour_proj: str | None = None
    detour_start: datetime | None = None
    detour_proj_secs = 0.0
    dist_break_secs = 0.0

    def close_cur():
        nonlocal cur, detour_secs, detour_proj, detour_start, detour_proj_secs, dist_break_secs
        if cur is not None and cur["seconds"] > 0:
            focus_runs.append(cur)
        cur = None
        detour_secs = 0.0
        detour_proj = None
        detour_start = None
        detour_proj_secs = 0.0
        dist_break_secs = 0.0

    for b in blocks:
        secs = b["seconds"]
        proj = b["project"]
        is_dist = b["distraction"]
        is_work = (not is_dist) and (proj not in ("Other", "Distraction"))

        if cur is not None:
            gap = (b["start"] - cur["last_ts"]).total_seconds()
            if gap > 120:
                close_cur()

        if is_work:
            if cur is None:
                cur = {"project": proj, "start": b["start"], "end": b["end"], "last_ts": b["end"], "seconds": secs}
                detour_secs = 0.0
                detour_proj = None
                detour_start = None
                detour_proj_secs = 0.0
                dist_break_secs = 0.0
            elif proj == cur["project"]:
                cur["end"] = max(cur["end"], b["end"])
                cur["last_ts"] = max(cur["last_ts"], b["end"])
                cur["seconds"] += secs
                detour_secs = 0.0
                detour_proj = None
                detour_start = None
                detour_proj_secs = 0.0
                dist_break_secs = 0.0
            else:
                detour_secs += secs
                if detour_proj == proj:
                    detour_proj_secs += secs
                else:
                    detour_proj = proj
                    detour_start = b["start"]
                    detour_proj_secs = secs
                if detour_secs > 30:
                    carry_start = detour_start or b["start"]
                    carry_secs = detour_proj_secs
                    close_cur()
                    cur = {"project": proj, "start": carry_start, "end": b["end"], "last_ts": b["end"], "seconds": carry_secs}
                else:
                    cur["last_ts"] = max(cur["last_ts"], b["end"])
        else:
            if cur is not None:
                if is_dist:
                    dist_break_secs += secs
                    if dist_break_secs > 15:
                        close_cur()
                    else:
                        cur["last_ts"] = max(cur["last_ts"], b["end"])
                else:
                    detour_secs += secs
                    detour_proj = None
                    detour_start = None
                    detour_proj_secs = 0.0
                    if detour_secs > 30:
                        close_cur()
                    else:
                        cur["last_ts"] = max(cur["last_ts"], b["end"])
    close_cur()

    deep_blocks = [
        {
            "project": run["project"],
            "start": run["start"].astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "end": run["end"].astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "seconds": int(round(run["seconds"])),
        }
        for run in focus_runs
        if run["seconds"] >= DEEP_WORK_MIN_SECONDS
    ]
    deep_work_seconds = sum(b["seconds"] for b in deep_blocks)
    longest_focus_seconds = max((int(round(r["seconds"])) for r in focus_runs), default=0)

    # 2. Context switches on collapsed (project, distraction) runs >= 15s
    # (ignores 5s micro-glances and intra-project app flips like VSCode <-> kitty).
    proj_runs: list[dict] = []
    app_runs: list[dict] = []
    for b in blocks:
        app_n = _norm_app_for_switch(b["app"])
        target = b.get("host") or app_n
        if (proj_runs
                and proj_runs[-1]["project"] == b["project"]
                and proj_runs[-1]["distraction"] == b["distraction"]
                and (b["start"] - proj_runs[-1]["end"]).total_seconds() <= 30):
            proj_runs[-1]["end"] = max(proj_runs[-1]["end"], b["end"])
            proj_runs[-1]["seconds"] += b["seconds"]
            if b["distraction"] and not proj_runs[-1]["target"]:
                proj_runs[-1]["target"] = target
        else:
            proj_runs.append({
                "start": b["start"],
                "end": b["end"],
                "project": b["project"],
                "app": app_n,
                "distraction": b["distraction"],
                "target": target,
                "seconds": b["seconds"],
            })

        if (app_runs
                and app_runs[-1]["project"] == b["project"]
                and app_runs[-1]["app"] == app_n
                and app_runs[-1]["distraction"] == b["distraction"]
                and (b["start"] - app_runs[-1]["end"]).total_seconds() <= 30):
            app_runs[-1]["end"] = max(app_runs[-1]["end"], b["end"])
            app_runs[-1]["seconds"] += b["seconds"]
            if b["distraction"] and not app_runs[-1]["target"]:
                app_runs[-1]["target"] = target
        else:
            app_runs.append({
                "start": b["start"],
                "end": b["end"],
                "project": b["project"],
                "app": app_n,
                "distraction": b["distraction"],
                "target": target,
                "seconds": b["seconds"],
            })

    sig_proj_runs = [r for r in proj_runs if r["seconds"] >= 15.0]
    project_switches = 0
    for prev, nxt in zip(sig_proj_runs, sig_proj_runs[1:]):
        if (nxt["start"] - prev["end"]).total_seconds() > 300:
            continue
        if prev["project"] != nxt["project"] or prev["distraction"] != nxt["distraction"]:
            project_switches += 1

    sig_app_runs = [r for r in app_runs if r["seconds"] >= 15.0]
    app_switches = 0
    for prev, nxt in zip(sig_app_runs, sig_app_runs[1:]):
        if (nxt["start"] - prev["end"]).total_seconds() > 300:
            continue
        if prev["app"] != nxt["app"]:
            app_switches += 1

    switches_per_hour = round(project_switches / (active_seconds / 3600.0), 1) if active_seconds >= 300 else 0.0

    # 3. Distraction triggers: productive run (>= 10s) immediately followed by distraction run (>= 15s).
    trig_runs = [r for r in app_runs if r["seconds"] >= 5.0]
    trig_counts: Counter = Counter()
    trig_secs: Counter = Counter()
    i = 0
    while i < len(trig_runs):
        r = trig_runs[i]
        if not r["distraction"] and r["seconds"] >= 10.0 and i + 1 < len(trig_runs):
            nxt = trig_runs[i + 1]
            if nxt["distraction"] and (nxt["start"] - r["end"]).total_seconds() <= 60:
                ep_secs = 0.0
                ep_target = nxt["target"]
                j = i + 1
                while j < len(trig_runs) and trig_runs[j]["distraction"] and (trig_runs[j]["start"] - trig_runs[j - 1]["end"]).total_seconds() <= 60:
                    ep_secs += trig_runs[j]["seconds"]
                    j += 1
                if ep_secs >= 15.0:
                    src = r["project"] if r["project"] not in ("Other", "Distraction") else r["app"]
                    key = (src, ep_target)
                    trig_counts[key] += 1
                    trig_secs[key] += ep_secs
                i = j
                continue
        i += 1

    triggers = [
        {"from": src, "to": dst, "count": cnt, "seconds": int(round(trig_secs[(src, dst)]))}
        for (src, dst), cnt in sorted(trig_counts.items(), key=lambda kv: (-trig_secs[kv[0]], -kv[1]))[:5]
    ]

    # 4. Transparent Focus Score (0-100): 50% productive share + 35% deep work share + 15% low switching.
    if active_seconds >= 300:
        prod_ratio = min(1.0, productive_seconds / active_seconds)
        deep_ratio = min(1.0, deep_work_seconds / max(1, productive_seconds))
        calm_ratio = max(0.0, 1.0 - max(0.0, switches_per_hour - 4.0) / 30.0)
        focus_score = int(round(50.0 * prod_ratio + 35.0 * deep_ratio + 15.0 * calm_ratio))
    else:
        focus_score = None

    return {
        "focus_score": focus_score,
        "deep_work_seconds": deep_work_seconds,
        "deep_work_blocks_count": len(deep_blocks),
        "deep_work_blocks": deep_blocks,
        "longest_focus_seconds": longest_focus_seconds,
        "project_switches": project_switches,
        "app_switches": app_switches,
        "switches_per_hour": switches_per_hour,
        "distraction_triggers": triggers,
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
    if GIT_ROOTS_CONFIG:
        return [Path(os.path.expanduser(d)) for d in GIT_ROOTS_CONFIG]
    if WATCHER_GIT_CONFIG.exists():
        try:
            with WATCHER_GIT_CONFIG.open("rb") as f:
                cfg = tomllib.load(f)
            dirs = cfg.get("aw-watcher-git", {}).get("directories", [])
            if dirs:
                return [Path(os.path.expanduser(d)) for d in dirs]
        except (OSError, tomllib.TOMLDecodeError):
            pass
    if CATEGORIES_FILE.exists():
        try:
            with CATEGORIES_FILE.open() as f:
                cfg = json.load(f)
            roots = cfg.get("git_roots")
            if isinstance(roots, list) and roots:
                return [Path(os.path.expanduser(str(d))) for d in roots if d]
        except (OSError, json.JSONDecodeError):
            pass
    return []


def git_commits_for_day(d: date) -> dict[str, list[tuple[str, datetime, str]]]:
    since = datetime.combine(d, dtime.min).astimezone()
    until = since + timedelta(days=1)
    since_arg = since.strftime("%Y-%m-%d %H:%M:%S")
    until_arg = until.strftime("%Y-%m-%d %H:%M:%S")

    out: dict[str, list[tuple[str, datetime, str]]] = {}
    seen_repos: set[Path] = set()
    seen_commits: set[str] = set()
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
        project = project_from_cwd(str(repo))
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
            if sha in seen_commits:
                continue
            try:
                ts = datetime.fromisoformat(iso_ts).astimezone(LOCAL_TZ)
            except ValueError:
                continue
            seen_commits.add(sha)
            commits.append((sha, ts, subj))
        if commits:
            out.setdefault(project, []).extend(commits)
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


def _clean_antigravity_prompt(text: str) -> str:
    s = text.strip()
    if s.startswith("<USER_REQUEST>"):
        s = s[len("<USER_REQUEST>"):].strip()
        if "</USER_REQUEST>" in s:
            s = s.split("</USER_REQUEST>", 1)[0].strip()
    return s


def _read_antigravity_intent(path: Path, cid: str, cwd: str) -> dict | None:
    try:
        with path.open(encoding="utf-8", errors="replace") as fh:
            for line in fh:
                try:
                    rec = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if rec.get("type") != "USER_INPUT":
                    continue
                raw_text = rec.get("content") or ""
                if not isinstance(raw_text, str):
                    continue
                text = _clean_antigravity_prompt(raw_text)
                if not _is_real_human_intent(text):
                    continue
                ts_raw = rec.get("created_at")
                if not ts_raw:
                    continue
                try:
                    start_ts = parse_ts(ts_raw).astimezone(LOCAL_TZ)
                except ValueError:
                    continue
                return {
                    "kind": "agy",
                    "session_id": cid,
                    "start_ts": start_ts,
                    "cwd": cwd,
                    "project": project_from_cwd(cwd),
                    "intent": _first_intent_line(text),
                }
    except OSError:
        return None
    return None


def antigravity_sessions_for_day(d: date) -> list[dict]:
    day_start_local = datetime.combine(d, dtime.min).astimezone(LOCAL_TZ)
    day_end_local = day_start_local + timedelta(days=1)

    out: list[dict] = []
    for root in ANTIGRAVITY_HOMES:
        db_path = root / "conversation_summaries.db"
        brain = root / "brain"
        if not db_path.exists() or not brain.is_dir():
            continue
        roots_cwd: dict[str, str] = {}
        try:
            con = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=2.0)
            try:
                cols = {row[1] for row in con.execute("PRAGMA table_info(conversation_summaries)").fetchall()}
                where = ["parent_conversation_id = ''", "nesting_depth = 0"]
                if "non_top_level" in cols:
                    where.append("non_top_level = 0")
                if "spawner_conversation_id" in cols:
                    where.append("spawner_conversation_id = ''")
                cur = con.execute(
                    f"SELECT conversation_id, workspace_uris FROM conversation_summaries WHERE {' AND '.join(where)}"
                )
                for cid, uris_raw in cur.fetchall():
                    cwd = ""
                    if uris_raw:
                        try:
                            uris = json.loads(uris_raw)
                            if isinstance(uris, list) and uris and isinstance(uris[0], str):
                                raw = uris[0]
                                cwd = unquote(urlparse(raw).path) if raw.startswith("file://") else raw
                        except json.JSONDecodeError:
                            pass
                    roots_cwd[cid] = cwd
            finally:
                con.close()
        except sqlite3.Error:
            continue

        for cid, cwd in roots_cwd.items():
            tp = brain / cid / ".system_generated" / "logs" / "transcript.jsonl"
            try:
                mtime = datetime.fromtimestamp(tp.stat().st_mtime, tz=LOCAL_TZ)
            except OSError:
                continue
            if mtime < day_start_local:
                continue
            session = _read_antigravity_intent(tp, cid, cwd)
            if session is None:
                continue
            if day_start_local <= session["start_ts"] < day_end_local:
                out.append(session)

    seen: set[tuple] = set()
    deduped = []
    for s in sorted(out, key=lambda s: s["start_ts"]):
        k = (s["project"], s["intent"], s["start_ts"].replace(microsecond=0))
        if k in seen:
            continue
        seen.add(k)
        deduped.append(s)
    return deduped


def _extract_codex_user_text(payload: dict) -> str:
    if payload.get("type") == "user_message":
        msg = payload.get("message")
        return msg if isinstance(msg, str) else ""
    if payload.get("type") == "message" and payload.get("role") == "user":
        content = payload.get("content")
        if isinstance(content, str):
            return content
        if isinstance(content, list):
            for item in content:
                if isinstance(item, dict) and item.get("type") in ("input_text", "text"):
                    txt = item.get("text") or ""
                    if isinstance(txt, str) and txt.strip() and not txt.lstrip().startswith("<"):
                        return txt
    return ""


@contextmanager
def _open_text_stream(path: Path):
    if not path.name.endswith(".jsonl.zst"):
        with path.open(encoding="utf-8", errors="replace") as fh:
            yield fh
        return
    if _stdlib_zstd is not None:
        with _stdlib_zstd.open(path, "rt", encoding="utf-8", errors="replace") as fh:
            yield fh
        return
    proc = subprocess.Popen(
        ["zstd", "-dc", "--", str(path)],
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    try:
        assert proc.stdout is not None
        yield proc.stdout
    finally:
        if proc.stdout is not None:
            proc.stdout.close()
        proc.wait()


def _codex_rollout_files(base_dir: Path, recursive: bool = True) -> list[Path]:
    by_key: dict[tuple[Path, str], Path] = {}
    it_jsonl = base_dir.rglob("*.jsonl") if recursive else base_dir.glob("*.jsonl")
    it_zst = base_dir.rglob("*.jsonl.zst") if recursive else base_dir.glob("*.jsonl.zst")
    for path in list(it_jsonl) + list(it_zst):
        name = path.name
        stem = name[:-len(".jsonl.zst")] if name.endswith(".jsonl.zst") else name[:-len(".jsonl")]
        key = (path.parent, stem)
        prev = by_key.get(key)
        if prev is None or (prev.name.endswith(".jsonl.zst") and not name.endswith(".jsonl.zst")):
            by_key[key] = path
    return sorted(by_key.values())


def _read_codex_intent(path: Path) -> dict | None:
    session_id = path.stem
    cwd = ""
    try:
        with _open_text_stream(path) as fh:
            for line in fh:
                if not line.strip():
                    continue
                try:
                    rec = json.loads(line)
                except json.JSONDecodeError:
                    continue
                kind = rec.get("type")
                payload = rec.get("payload")
                if not isinstance(payload, dict):
                    continue
                if kind == "session_meta":
                    if payload.get("thread_source") == "subagent" or isinstance(payload.get("source"), dict):
                        return None
                    session_id = payload.get("session_id") or payload.get("id") or session_id
                    cwd = payload.get("cwd") or cwd
                    continue
                if kind == "turn_context":
                    cwd = payload.get("cwd") or cwd
                    continue
                if kind in ("event_msg", "response_item"):
                    text = _extract_codex_user_text(payload)
                    if not text or not _is_real_human_intent(text):
                        continue
                    ts_raw = rec.get("timestamp")
                    if not ts_raw:
                        continue
                    try:
                        start_ts = parse_ts(ts_raw).astimezone(LOCAL_TZ)
                    except ValueError:
                        continue
                    return {
                        "kind": "cx",
                        "session_id": session_id,
                        "start_ts": start_ts,
                        "cwd": cwd,
                        "project": project_from_cwd(cwd),
                        "intent": _first_intent_line(text),
                    }
    except OSError:
        return None
    return None


def codex_sessions_for_day(d: date) -> list[dict]:
    day_start_local = datetime.combine(d, dtime.min).astimezone(LOCAL_TZ)
    day_end_local = day_start_local + timedelta(days=1)

    out: list[dict] = []
    for home in CODEX_HOMES:
        roots = [home / "sessions" / f"{d.year:04d}" / f"{d.month:02d}" / f"{d.day:02d}",
                 home / "archived_sessions"]
        for root in roots:
            if not root.is_dir():
                continue
            for jsonl in _codex_rollout_files(root, recursive=False):
                try:
                    mtime = datetime.fromtimestamp(jsonl.stat().st_mtime, tz=LOCAL_TZ)
                except OSError:
                    continue
                if mtime < day_start_local:
                    continue
                session = _read_codex_intent(jsonl)
                if session is None:
                    continue
                if day_start_local <= session["start_ts"] < day_end_local:
                    out.append(session)

    seen: set[tuple] = set()
    deduped = []
    for s in sorted(out, key=lambda s: s["start_ts"]):
        k = (s["project"], s["intent"], s["start_ts"].replace(microsecond=0))
        if k in seen:
            continue
        seen.add(k)
        deduped.append(s)
    return deduped


# ---- AI Agent Leverage (compute time + token usage across all agents & subagents) ----


def _parse_any_ts(raw) -> datetime | None:
    if raw is None:
        return None
    try:
        if isinstance(raw, (int, float)):
            return datetime.fromtimestamp(raw, timezone.utc)
        if isinstance(raw, str):
            return parse_ts(raw).astimezone(timezone.utc)
    except (ValueError, OSError):
        return None
    return None


def _clip_seconds(start: datetime, end: datetime, win_start: datetime, win_end: datetime) -> float:
    s = max(start, win_start)
    e = min(end, win_end)
    return max(0.0, (e - s).total_seconds())


def _ai_usage_antigravity(day_start_utc: datetime, day_end_utc: datetime, day_start_local: datetime) -> list[dict]:
    records: list[dict] = []
    for root in ANTIGRAVITY_HOMES:
        brain = root / "brain"
        if not brain.is_dir():
            continue
        db_path = root / "conversation_summaries.db"
        conv_ws: dict[str, str] = {}
        conv_parent: dict[str, str] = {}
        conv_subagent: set[str] = set()
        conv_mtime: dict[str, datetime] = {}
        if db_path.exists():
            try:
                con = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=2.0)
                try:
                    cols = {row[1] for row in con.execute("PRAGMA table_info(conversation_summaries)").fetchall()}
                    has_lmt = "last_modified_time" in cols
                    select_cols = [
                        "conversation_id",
                        "workspace_uris",
                        "parent_conversation_id",
                        "nesting_depth" if "nesting_depth" in cols else "0",
                        "non_top_level" if "non_top_level" in cols else "0",
                        "spawner_conversation_id" if "spawner_conversation_id" in cols else "''",
                        "last_modified_time" if has_lmt else "''",
                    ]
                    for cid, uris_raw, parent_id, depth, non_top_level, spawner_id, lmt_raw in con.execute(
                        f"SELECT {', '.join(select_cols)} FROM conversation_summaries"
                    ).fetchall():
                        cwd = ""
                        if uris_raw:
                            try:
                                uris = json.loads(uris_raw)
                                if isinstance(uris, list) and uris and isinstance(uris[0], str):
                                    raw = uris[0]
                                    cwd = unquote(urlparse(raw).path) if raw.startswith("file://") else raw
                            except json.JSONDecodeError:
                                pass
                        conv_ws[cid] = cwd
                        up = parent_id or spawner_id
                        if up:
                            conv_parent[cid] = up
                        if bool(parent_id) or int(depth or 0) > 0 or bool(non_top_level) or bool(spawner_id):
                            conv_subagent.add(cid)
                        if has_lmt and lmt_raw:
                            lmt_dt = _parse_any_ts(lmt_raw)
                            if lmt_dt is not None:
                                conv_mtime[cid] = lmt_dt
                finally:
                    con.close()
            except sqlite3.Error:
                pass

        lmt_cutoff = day_start_utc - timedelta(days=1)
        try:
            entries = list(os.scandir(brain))
        except OSError:
            continue
        for entry in entries:
            if not entry.is_dir():
                continue
            cid = entry.name
            known_lmt = conv_mtime.get(cid)
            if known_lmt is not None and known_lmt < lmt_cutoff:
                continue
            tp = Path(entry.path) / ".system_generated" / "logs" / "transcript.jsonl"
            try:
                mtime = datetime.fromtimestamp(tp.stat().st_mtime, tz=LOCAL_TZ)
            except OSError:
                continue
            if mtime < day_start_local:
                continue
            cwd = conv_ws.get(cid, "")
            if not cwd:
                parent = conv_parent.get(cid)
                seen_p = set()
                while parent and parent not in seen_p and not cwd:
                    seen_p.add(parent)
                    cwd = conv_ws.get(parent, "")
                    parent = conv_parent.get(parent)
            proj = project_from_cwd(cwd)

            compute = 0.0
            turns = 0
            tool_calls = 0
            in_tok = cache_tok = out_tok = 0
            by_model: dict[str, dict] = {}
            turn_start = turn_end = None
            first_ts_checked = False
            try:
                with tp.open(encoding="utf-8", errors="replace") as fh:
                    for line in fh:
                        if not line.strip():
                            continue
                        try:
                            rec = json.loads(line)
                        except json.JSONDecodeError:
                            continue
                        ts = _parse_any_ts(rec.get("created_at"))
                        if ts is None:
                            continue
                        if not first_ts_checked:
                            first_ts_checked = True
                            if ts >= day_end_utc:
                                break
                        kind = rec.get("type")
                        tcalls = rec.get("tool_calls") or []
                        has_tools = bool(tcalls)
                        if day_start_utc <= ts < day_end_utc and kind == "PLANNER_RESPONSE":
                            r_in = int(rec.get("input_tokens") or 0)
                            r_cache = int(rec.get("cache_read_tokens") or 0)
                            r_out = int(rec.get("output_tokens") or 0)
                            r_tc = len(tcalls) if isinstance(tcalls, list) else 0
                            in_tok += r_in
                            cache_tok += r_cache
                            out_tok += r_out
                            tool_calls += r_tc
                            model_name = rec.get("model") or "unknown"
                            m_st = by_model.setdefault(model_name, {
                                "turns": 0, "tool_calls": 0,
                                "input_tokens": 0, "cache_read_tokens": 0, "output_tokens": 0,
                            })
                            m_st["tool_calls"] += r_tc
                            m_st["input_tokens"] += r_in
                            m_st["cache_read_tokens"] += r_cache
                            m_st["output_tokens"] += r_out
                            if not has_tools:
                                m_st["turns"] += 1
                        if kind == "USER_INPUT" or (kind == "SYSTEM_MESSAGE" and turn_start is None):
                            if turn_start is not None and turn_end is not None:
                                c = _clip_seconds(turn_start, turn_end, day_start_utc, day_end_utc)
                                if c > 0:
                                    compute += c
                                    turns += 1
                            turn_start = turn_end = ts
                        elif turn_start is not None:
                            if ts < turn_start:
                                continue
                            if ts > turn_end:
                                turn_end = ts
                            if kind == "PLANNER_RESPONSE" and not has_tools:
                                c = _clip_seconds(turn_start, turn_end, day_start_utc, day_end_utc)
                                if c > 0:
                                    compute += c
                                    turns += 1
                                elif day_start_utc <= ts < day_end_utc:
                                    compute += 1.0
                                    turns += 1
                                turn_start = turn_end = None
                if turn_start is not None and turn_end is not None:
                    c = _clip_seconds(turn_start, turn_end, day_start_utc, day_end_utc)
                    if c > 0:
                        compute += c
                        turns += 1
            except OSError:
                continue
            if compute > 0 or in_tok or cache_tok or out_tok or tool_calls:
                records.append({
                    "agent": "antigravity",
                    "project": proj,
                    "compute_seconds": compute,
                    "turns": turns,
                    "tool_calls": tool_calls,
                    "input_tokens": in_tok,
                    "cache_read_tokens": cache_tok,
                    "output_tokens": out_tok,
                    "by_model": by_model,
                    "subagent": cid in conv_subagent,
                })
    return records


def _ai_usage_codex(day_start_utc: datetime, day_end_utc: datetime, day_start_local: datetime) -> list[dict]:
    records: list[dict] = []
    seen_files: set[Path] = set()
    target_day = day_start_local.date()
    for home in CODEX_HOMES:
        for base_dir in (home / "sessions", home / "archived_sessions"):
            if not base_dir.is_dir():
                continue
            for path in _codex_rollout_files(base_dir, recursive=True):
                name = path.name
                if name.startswith("rollout-") and len(name) >= 18:
                    try:
                        if date.fromisoformat(name[8:18]) > target_day + timedelta(days=1):
                            continue
                    except ValueError:
                        pass
                rp = path.resolve()
                if rp in seen_files:
                    continue
                try:
                    mtime = datetime.fromtimestamp(path.stat().st_mtime, tz=LOCAL_TZ)
                except OSError:
                    continue
                if mtime < day_start_local:
                    continue
                seen_files.add(rp)
                cwd = ""
                cur_model = ""
                is_sub = False
                compute = 0.0
                turns = 0
                tool_calls = 0
                in_tok = cache_tok = out_tok = 0
                by_model: dict[str, dict] = {}
                turn_start = turn_end = None
                prev_tot = None
                try:
                    with _open_text_stream(path) as fh:
                        for line in fh:
                            if not line.strip():
                                continue
                            try:
                                rec = json.loads(line)
                            except json.JSONDecodeError:
                                continue
                            kind = rec.get("type")
                            payload = rec.get("payload")
                            if not isinstance(payload, dict):
                                continue
                            if kind == "session_meta":
                                is_sub = payload.get("thread_source") == "subagent" or isinstance(payload.get("source"), dict)
                                cwd = payload.get("cwd") or cwd
                                cur_model = payload.get("model") or cur_model
                                continue
                            if kind == "turn_context":
                                cwd = payload.get("cwd") or cwd
                                cur_model = payload.get("model") or cur_model
                            ts = _parse_any_ts(rec.get("timestamp"))
                            if ts is None:
                                continue
                            ev_type = payload.get("type") if kind == "event_msg" else None
                            if kind == "response_item" and day_start_utc <= ts < day_end_utc:
                                ptype = payload.get("type")
                                if ptype in ("function_call", "custom_tool_call", "local_shell_call"):
                                    tool_calls += 1
                                    m_st = by_model.setdefault(cur_model or "codex", {
                                        "turns": 0, "tool_calls": 0,
                                        "input_tokens": 0, "cache_read_tokens": 0, "output_tokens": 0,
                                    })
                                    m_st["tool_calls"] += 1
                            if ev_type == "token_count":
                                info = payload.get("info")
                                if isinstance(info, dict) and isinstance(info.get("total_token_usage"), dict):
                                    tot = info["total_token_usage"]
                                    t_in = int(tot.get("input_tokens") or 0)
                                    t_cache = int(tot.get("cached_input_tokens") or 0)
                                    t_out = int(tot.get("output_tokens") or 0)
                                    if prev_tot is None:
                                        d_in, d_cache, d_out = t_in, t_cache, t_out
                                    else:
                                        d_in = max(0, t_in - prev_tot[0])
                                        d_cache = max(0, t_cache - prev_tot[1])
                                        d_out = max(0, t_out - prev_tot[2])
                                    prev_tot = (t_in, t_cache, t_out)
                                    if day_start_utc <= ts < day_end_utc and (d_in or d_out):
                                        uncached = max(0, d_in - d_cache)
                                        in_tok += uncached
                                        cache_tok += d_cache
                                        out_tok += d_out
                                        m_st = by_model.setdefault(cur_model or "codex", {
                                            "turns": 0, "tool_calls": 0,
                                            "input_tokens": 0, "cache_read_tokens": 0, "output_tokens": 0,
                                        })
                                        m_st["input_tokens"] += uncached
                                        m_st["cache_read_tokens"] += d_cache
                                        m_st["output_tokens"] += d_out
                            if ev_type == "task_started":
                                turn_id = str(payload.get("turn_id") or "")
                                if turn_id.startswith("external-import-turn-"):
                                    turn_start = turn_end = None
                                    continue
                                if turn_start is not None and turn_end is not None:
                                    c = _clip_seconds(turn_start, turn_end, day_start_utc, day_end_utc)
                                    if c > 0:
                                        compute += c
                                        turns += 1
                                s_ts = _parse_any_ts(payload.get("started_at")) or ts
                                turn_start = turn_end = s_ts
                            elif turn_start is not None and kind in ("response_item", "event_msg", "turn_context"):
                                e_ts = (_parse_any_ts(payload.get("completed_at")) or ts) if ev_type == "task_complete" else ts
                                if turn_end is not None and (e_ts - turn_end).total_seconds() > CODEX_MAX_TURN_IDLE_GAP:
                                    c = _clip_seconds(turn_start, turn_end, day_start_utc, day_end_utc)
                                    if c > 0:
                                        compute += c
                                        turns += 1
                                    turn_start = turn_end = None
                                    continue
                                if e_ts >= turn_start and e_ts > turn_end:
                                    turn_end = e_ts
                                if ev_type in ("task_complete", "turn_aborted"):
                                    c = _clip_seconds(turn_start, turn_end, day_start_utc, day_end_utc)
                                    if c > 0:
                                        compute += c
                                        turns += 1
                                        if day_start_utc <= e_ts < day_end_utc:
                                            m_st = by_model.setdefault(cur_model or "codex", {
                                                "turns": 0, "tool_calls": 0,
                                                "input_tokens": 0, "cache_read_tokens": 0, "output_tokens": 0,
                                            })
                                            m_st["turns"] += 1
                                    turn_start = turn_end = None
                    if turn_start is not None and turn_end is not None:
                        c = _clip_seconds(turn_start, turn_end, day_start_utc, day_end_utc)
                        if c > 0:
                            compute += c
                            turns += 1
                except OSError:
                    continue
                if compute > 0 or in_tok or cache_tok or out_tok or tool_calls:
                    records.append({
                        "agent": "codex",
                        "project": project_from_cwd(cwd),
                        "compute_seconds": compute,
                        "turns": turns,
                        "tool_calls": tool_calls,
                        "input_tokens": in_tok,
                        "cache_read_tokens": cache_tok,
                        "output_tokens": out_tok,
                        "by_model": by_model,
                        "subagent": is_sub,
                    })
    return records


def _ai_usage_claude(day_start_utc: datetime, day_end_utc: datetime, day_start_local: datetime) -> list[dict]:
    records: list[dict] = []
    for root in CC_PROJECTS_DIRS:
        if not root.is_dir():
            continue
        for jsonl in root.rglob("*.jsonl"):
            try:
                mtime = datetime.fromtimestamp(jsonl.stat().st_mtime, tz=LOCAL_TZ)
            except OSError:
                continue
            if mtime < day_start_local:
                continue
            is_sub = "/subagents/" in str(jsonl)
            cwd = ""
            msg_usage: dict[str, tuple[int, int, int]] = {}
            timestamps: list[datetime] = []
            try:
                with jsonl.open(encoding="utf-8", errors="replace") as fh:
                    for line in fh:
                        if not line.strip():
                            continue
                        try:
                            rec = json.loads(line)
                        except json.JSONDecodeError:
                            continue
                        if not cwd and rec.get("cwd"):
                            cwd = rec["cwd"]
                        ts = _parse_any_ts(rec.get("timestamp"))
                        if ts is None or not (day_start_utc <= ts < day_end_utc):
                            continue
                        rtype = rec.get("type")
                        if rtype in ("user", "assistant", "progress"):
                            timestamps.append(ts)
                        if rtype == "assistant" and isinstance(rec.get("message"), dict):
                            msg = rec["message"]
                            usage = msg.get("usage")
                            if isinstance(usage, dict):
                                mid = msg.get("id") or f"anon:{len(msg_usage)}"
                                u_in = int(usage.get("input_tokens") or 0) + int(usage.get("cache_creation_input_tokens") or 0)
                                u_cache = int(usage.get("cache_read_input_tokens") or 0)
                                u_out = int(usage.get("output_tokens") or 0)
                                msg_usage[mid] = (u_in, u_cache, u_out)
            except OSError:
                continue
            if not timestamps and not msg_usage:
                continue
            timestamps.sort()
            compute = 0.0
            turns = 0
            if timestamps:
                span_s = span_e = timestamps[0]
                turns = 1
                for ts in timestamps[1:]:
                    if (ts - span_e).total_seconds() <= 300:
                        span_e = ts
                    else:
                        compute += (span_e - span_s).total_seconds()
                        span_s = span_e = ts
                        turns += 1
                compute += (span_e - span_s).total_seconds()
            in_tok = sum(v[0] for v in msg_usage.values())
            cache_tok = sum(v[1] for v in msg_usage.values())
            out_tok = sum(v[2] for v in msg_usage.values())
            if compute > 0 or in_tok or cache_tok or out_tok:
                records.append({
                    "agent": "claude",
                    "project": project_from_cwd(cwd),
                    "compute_seconds": compute,
                    "turns": turns,
                    "input_tokens": in_tok,
                    "cache_read_tokens": cache_tok,
                    "output_tokens": out_tok,
                    "subagent": is_sub,
                })
    return records


def ai_usage_for_day(d: date, active_seconds: int) -> dict:
    day_start_local = datetime.combine(d, dtime.min).astimezone(LOCAL_TZ)
    day_end_local = day_start_local + timedelta(days=1)
    day_start_utc = day_start_local.astimezone(timezone.utc)
    day_end_utc = day_end_local.astimezone(timezone.utc)

    rows = (
        _ai_usage_antigravity(day_start_utc, day_end_utc, day_start_local)
        + _ai_usage_codex(day_start_utc, day_end_utc, day_start_local)
        + _ai_usage_claude(day_start_utc, day_end_utc, day_start_local)
    )
    by_agent: dict[str, dict] = {}
    by_project: dict[str, dict] = {}
    by_model: dict[str, dict] = {}
    tot_comp = 0.0
    tot_in = tot_cache = tot_out = tot_turns = tot_tools = tot_sub_sessions = 0

    for row in rows:
        ag = row["agent"]
        pr = row["project"]
        comp = row["compute_seconds"]
        in_t, cache_t, out_t = row["input_tokens"], row["cache_read_tokens"], row["output_tokens"]
        tot_t = in_t + cache_t + out_t
        tc = int(row.get("tool_calls") or 0)
        tot_comp += comp
        tot_in += in_t
        tot_cache += cache_t
        tot_out += out_t
        tot_turns += row["turns"]
        tot_tools += tc
        if row["subagent"]:
            tot_sub_sessions += 1

        a_entry = by_agent.setdefault(ag, {
            "compute_seconds": 0.0, "turns": 0, "tool_calls": 0, "sessions": 0, "subagent_sessions": 0,
            "input_tokens": 0, "cache_read_tokens": 0, "output_tokens": 0, "total_tokens": 0,
        })
        a_entry["compute_seconds"] += comp
        a_entry["turns"] += row["turns"]
        a_entry["tool_calls"] += tc
        a_entry["sessions"] += 1
        if row["subagent"]:
            a_entry["subagent_sessions"] += 1
        a_entry["input_tokens"] += in_t
        a_entry["cache_read_tokens"] += cache_t
        a_entry["output_tokens"] += out_t
        a_entry["total_tokens"] += tot_t

        p_entry = by_project.setdefault(pr, {"compute_seconds": 0.0, "turns": 0, "tool_calls": 0, "total_tokens": 0})
        p_entry["compute_seconds"] += comp
        p_entry["turns"] += row["turns"]
        p_entry["tool_calls"] += tc
        p_entry["total_tokens"] += tot_t

        for mname, mvals in (row.get("by_model") or {}).items():
            m_entry = by_model.setdefault(mname, {
                "turns": 0, "tool_calls": 0,
                "input_tokens": 0, "cache_read_tokens": 0, "output_tokens": 0, "total_tokens": 0,
            })
            m_in = int(mvals.get("input_tokens") or 0)
            m_cache = int(mvals.get("cache_read_tokens") or 0)
            m_out = int(mvals.get("output_tokens") or 0)
            m_entry["turns"] += int(mvals.get("turns") or 0)
            m_entry["tool_calls"] += int(mvals.get("tool_calls") or 0)
            m_entry["input_tokens"] += m_in
            m_entry["cache_read_tokens"] += m_cache
            m_entry["output_tokens"] += m_out
            m_entry["total_tokens"] += m_in + m_cache + m_out

    for entry in by_agent.values():
        entry["compute_seconds"] = int(round(entry["compute_seconds"]))
    for entry in by_project.values():
        entry["compute_seconds"] = int(round(entry["compute_seconds"]))

    tot_comp_int = int(round(tot_comp))
    leverage = round(tot_comp / active_seconds, 2) if active_seconds >= 60 else 0.0
    return {
        "total_compute_seconds": tot_comp_int,
        "leverage_ratio": leverage,
        "turns": tot_turns,
        "tool_calls": tot_tools,
        "subagent_sessions": tot_sub_sessions,
        "input_tokens": tot_in,
        "cache_read_tokens": tot_cache,
        "output_tokens": tot_out,
        "total_tokens": tot_in + tot_cache + tot_out,
        "by_agent": by_agent,
        "by_project": by_project,
        "by_model": by_model,
    }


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
            "kind": s.get("kind", "cc"),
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
        all_ev.append({"kind": s.get("kind", "cc"), "ts": s["start_ts"], "text": s["intent"], "sha": s["session_id"][:8], "project": s["project"]})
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


def fmt_tokens(n: int) -> str:
    if n >= 1_000_000_000:
        return f"{n / 1_000_000_000:.2f}B"
    if n >= 1_000_000:
        return f"{n / 1_000_000:.1f}M"
    if n >= 1_000:
        return f"{n / 1_000:.0f}k"
    return str(n)


def _render_focus_line(agg: dict) -> str:
    f = agg.get("focus") or {}
    score = f.get("focus_score")
    score_s = f"{score}/100" if score is not None else "N/A"
    deep_s = fmt_dur(f.get("deep_work_seconds", 0))
    blocks_n = f.get("deep_work_blocks_count", 0)
    longest_s = fmt_dur(f.get("longest_focus_seconds", 0))
    sw_h = f.get("switches_per_hour", 0.0)
    ai = agg.get("ai_usage") or {}
    ai_part = ""
    if ai.get("total_compute_seconds", 0) > 0:
        ai_part = (
            f"  ai {C.magenta}{fmt_dur(ai['total_compute_seconds'])}{C.reset} "
            f"({ai.get('leverage_ratio', 0.0):.1f}x, {fmt_tokens(ai.get('total_tokens', 0))} tok)"
        )
    return (
        f"focus {C.cyan}{score_s}{C.reset}  "
        f"deep {C.green}{deep_s}{C.reset} ({blocks_n}x)  "
        f"longest {longest_s}  "
        f"switches {sw_h:.1f}/h{ai_part}"
    )


def _render_ai_and_triggers(agg: dict) -> list[str]:
    lines: list[str] = []
    ai = agg.get("ai_usage") or {}
    if ai.get("total_compute_seconds", 0) > 0 or ai.get("total_tokens", 0) > 0:
        lines.append(f"{C.bold}=== ai leverage ==={C.reset}")
        tools_part = f"  tools {ai.get('tool_calls', 0)}" if ai.get("tool_calls") else ""
        lines.append(
            f"  compute {C.magenta}{fmt_dur(ai['total_compute_seconds'])}{C.reset} "
            f"({ai.get('leverage_ratio', 0.0):.2f}x human)  "
            f"turns {ai.get('turns', 0)}{tools_part}  subagents {ai.get('subagent_sessions', 0)}  "
            f"tokens {fmt_tokens(ai.get('total_tokens', 0))} "
            f"(in {fmt_tokens(ai.get('input_tokens', 0))}, cache {fmt_tokens(ai.get('cache_read_tokens', 0))}, out {fmt_tokens(ai.get('output_tokens', 0))})"
        )
        for ag, st in sorted(ai.get("by_agent", {}).items(), key=lambda kv: -kv[1]["compute_seconds"]):
            ag_tools = f"  tools {st.get('tool_calls', 0):<5}" if st.get("tool_calls") else ""
            lines.append(
                f"    {ag:<14} {fmt_dur(st['compute_seconds']):>7}  "
                f"turns {st['turns']:<4}{ag_tools}  sess {st['sessions']} (sub {st['subagent_sessions']})  "
                f"tok {fmt_tokens(st['total_tokens'])}"
            )
        if ai.get("by_model"):
            for mname, mst in sorted(ai["by_model"].items(), key=lambda kv: -kv[1]["total_tokens"])[:6]:
                lines.append(
                    f"      model {mname:<28}  turns {mst['turns']:<4}  tools {mst['tool_calls']:<5}  "
                    f"tok {fmt_tokens(mst['total_tokens'])}"
                )
        lines.append("")

    triggers = (agg.get("focus") or {}).get("distraction_triggers") or []
    if triggers:
        lines.append(f"{C.bold}=== distraction triggers ==={C.reset}")
        for tr in triggers[:5]:
            lines.append(
                f"  {tr['from']} -> {C.red}{tr['to']}{C.reset}  "
                f"{tr['count']}x ({fmt_dur(tr['seconds'])})"
            )
        lines.append("")
    return lines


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
    unknown = fmt_dur(agg["unattributed_seconds"]) if agg["has_afk_data"] else "N/A"

    lines.append(f"{C.bold}=== {day.isoformat()} ({weekday}) ==={C.reset}")
    lines.append(
        f"active {C.cyan}{fmt_dur(active)}{C.reset}  "
        f"productive {C.green}{fmt_dur(prod)}{C.reset}  "
        f"distraction {C.red if dist else C.gray}{fmt_dur(dist)}{C.reset}  "
        f"afk {C.gray}{afk_str}{C.reset}  "
        f"unattributed {C.yellow}{unknown}{C.reset}"
    )
    lines.append(_render_focus_line(agg))
    if agg["has_both_afk_sources"] and (agg["aw_active_input_afk_seconds"] or agg["input_active_aw_afk_seconds"]):
        lines.append(afk_conflict_summary(agg))
    if agg["chrome_without_tab_seconds"]:
        lines.append(f"Chrome without tab data {fmt_dur(agg['chrome_without_tab_seconds'])}")
    lines.append("")

    # Projects with intent events
    if agg["by_project"]:
        total = sum(agg["by_project"].values())
        for proj, secs in agg["by_project"].most_common():
            frac = secs / total if total else 0
            color = C.red if proj == "Distraction" else (C.gray if proj == "Other" else C.green)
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

    extra = _render_ai_and_triggers(agg)
    if extra:
        lines.append("")
        lines.extend(extra)

    return "\n".join(lines)


def afk_conflict_summary(agg: dict) -> str:
    return ("AFK disagreement: excluded (awatcher active/input idle) "
            f"{fmt_dur(agg['aw_active_input_afk_seconds'])}, "
            f"included (input active/awatcher idle) {fmt_dur(agg['input_active_aw_afk_seconds'])}")


def render_short(day: date, agg: dict) -> str:
    weekday = day.strftime("%a")
    active = fmt_dur(agg["active_seconds"])
    prod = fmt_dur(agg["productive_seconds"])
    dist = fmt_dur(agg["distraction_seconds"])
    unknown = fmt_dur(agg["unattributed_seconds"]) if agg["has_afk_data"] else "N/A"

    projs = " | ".join(
        f"{p} {fmt_dur(s)}" for p, s in agg["by_project"].most_common()
    )

    f = agg.get("focus") or {}
    ai = agg.get("ai_usage") or {}
    score_s = f"{f['focus_score']}" if f.get("focus_score") is not None else "N/A"
    deep_s = fmt_dur(f.get("deep_work_seconds", 0))
    ai_s = f"  ai {fmt_dur(ai['total_compute_seconds'])} ({ai.get('leverage_ratio', 0.0):.1f}x)" if ai.get("total_compute_seconds", 0) > 0 else ""

    line1 = (
        f"{C.bold}{day.isoformat()} ({weekday}){C.reset}  active {C.cyan}{active}{C.reset}  "
        f"productive {C.green}{prod}{C.reset}  distraction {C.red}{dist}{C.reset}  "
        f"focus {C.cyan}{score_s}{C.reset}  deep {C.green}{deep_s}{C.reset}{ai_s}  "
        f"unattributed {C.yellow}{unknown}{C.reset}"
    )
    if agg["has_both_afk_sources"] and (agg["aw_active_input_afk_seconds"] or agg["input_active_aw_afk_seconds"]):
        line1 += "  " + afk_conflict_summary(agg)
    if agg["chrome_without_tab_seconds"]:
        line1 += f"  Chrome without tab data {fmt_dur(agg['chrome_without_tab_seconds'])}"
    line2 = f"  {projs}" if projs else ""
    return line1 + ("\n" + line2 if line2 else "")


def _render_intent(ev: dict) -> str:
    t = ev["ts"].strftime("%H:%M")
    if ev["kind"] == "git":
        return f"  {C.gray}{t}{C.reset}  {C.yellow}git{C.reset} {ev['text'][:80]}"
    elif ev["kind"] == "agy":
        return f"  {C.gray}{t}{C.reset}  {C.magenta}agy{C.reset} {ev['text']}"
    elif ev["kind"] == "cx":
        return f"  {C.gray}{t}{C.reset}  {C.blue}cx{C.reset}  {ev['text']}"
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
    unknown = fmt_dur(agg["unattributed_seconds"]) if agg["has_afk_data"] else "N/A"

    lines.append(f"{C.bold}=== {day.isoformat()} ({weekday}) ==={C.reset}")
    lines.append(
        f"active {C.cyan}{fmt_dur(active)}{C.reset}  "
        f"productive {C.green}{fmt_dur(prod)}{C.reset}  "
        f"distraction {C.red if dist else C.gray}{fmt_dur(dist)}{C.reset}  "
        f"afk {C.gray}{afk_str}{C.reset}  "
        f"unattributed {C.yellow}{unknown}{C.reset}"
    )
    lines.append(_render_focus_line(agg))
    if agg["has_both_afk_sources"] and (agg["aw_active_input_afk_seconds"] or agg["input_active_aw_afk_seconds"]):
        lines.append(afk_conflict_summary(agg))
    if agg["chrome_without_tab_seconds"]:
        lines.append(f"Chrome without tab data {fmt_dur(agg['chrome_without_tab_seconds'])}")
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

        color = C.red if proj == "Distraction" else (C.gray if proj == "Other" else C.green)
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
            color = C.red if proj == "Distraction" else (C.gray if proj == "Other" else C.green)
            lines.append(
                f"  {color}{proj:<24}{C.reset}  {fmt_dur(secs):>7}  {bar(frac)}"
            )
        lines.append("")

    if full:
        lines.extend(_render_ai_and_triggers(agg))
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
        "total_active_seconds": agg["total_active_seconds"],
        "unattributed_seconds": agg["unattributed_seconds"],
        "longest_gap_seconds": agg["longest_gap_seconds"],
        "afk_seconds": agg["afk_seconds"],
        "has_afk_data": agg["has_afk_data"],
        "has_both_afk_sources": agg["has_both_afk_sources"],
        "aw_active_input_afk_seconds": agg["aw_active_input_afk_seconds"],
        "input_active_aw_afk_seconds": agg["input_active_aw_afk_seconds"],
        "productive_seconds": agg["productive_seconds"],
        "distraction_seconds": agg["distraction_seconds"],
        "chrome_without_tab_seconds": agg["chrome_without_tab_seconds"],
        "focus": agg.get("focus"),
        "ai_usage": agg.get("ai_usage"),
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
    # Input status decides where recorded; awatcher fills missing input spans.
    afk_events = (
        [dict(event, _afk_source="awatcher")
         for event in fetch_events(AFK, day_start_local, day_end_local)]
        + [dict(event, _afk_source="input")
           for event in fetch_events(AFK_INPUT, day_start_local, day_end_local)]
    )
    chrome_events = dedup_events(
        fetch_events(CHROME, day_start_local, day_end_local),
        ("url",),
    )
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

    agg["ai_usage"] = ai_usage_for_day(day, agg["active_seconds"])

    commits = git_commits_for_day(day)
    cc_sessions = cc_sessions_for_day(day) + antigravity_sessions_for_day(day) + codex_sessions_for_day(day)
    intent_events = intent_events_by_project(commits, cc_sessions)
    intents = all_intents_chronological(commits, cc_sessions)

    return agg, intent_events, intents, segments


def main() -> int:
    global DISTRACTION_DOMAINS, DISTRACTION_WHITELIST, DISTRACTION_APPS, DISTRACTION_APP_WHITELIST, CHROME_HOST_PROJECT

    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--date", type=str, default=None, help="YYYY-MM-DD (default: today)")
    ap.add_argument("--json", action="store_true", help="machine-readable JSON for Waybar")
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
