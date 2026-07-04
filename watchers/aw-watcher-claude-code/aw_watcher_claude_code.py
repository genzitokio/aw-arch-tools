#!/usr/bin/env python3
"""aw-watcher-claude-code — external tail-based watcher for Claude Code sessions.

Claude Code writes a full transcript of every session to
<config-dir>/projects/<slugified-cwd>/<session-uuid>.jsonl. Each line is a JSON
object (types: user, assistant, attachment, system, queue-operation,
permission-mode, last-prompt, file-history-snapshot). Lines of type user,
assistant, attachment, system and queue-operation carry a `timestamp` field
in ISO-8601 UTC with milliseconds, plus session metadata (sessionId, cwd,
gitBranch, version, entrypoint).

This watcher polls the projects directories every 10 seconds, tails new lines
from each top-level JSONL, and maintains AW events so that one continuous
stretch of Claude Code work becomes one event. Continuity is decided by the
same pulsetime rule as AW heartbeats (gap > 300s starts a new event), but the
merging is done CLIENT-SIDE: the watcher remembers the id of the currently
open event per session file and extends it in place via the events endpoint
(aw-server's insert is INSERT OR REPLACE keyed on event id).

Why not server-side heartbeats: heartbeat merge only ever considers the LAST
event of a bucket, so two parallel sessions interleaving heartbeats break each
other's merge chains and produce cascades of 0-duration events. A previous
revision worked around that with one bucket per session, which ballooned into
1000+ buckets. Client-side merge keeps ONE bucket and any number of parallel
sessions.

Modes:
    (default)                  live tail-tracking
    --backfill [--dry-run]     scan all historical JSONL once, insert missed
                               chunks (skips intervals already in the bucket)
    --merge-session-buckets    one-off migration: merge legacy per-session
        [--backup DB ...]      buckets (and optional sqlite .bak snapshots)
                               into the main bucket, then delete them

Subagent files (<session-uuid>/subagents/agent-*.jsonl) are IGNORED — the
Task tool's child runs already consume time inside the parent session.

Bucket: aw-watcher-claude-code_<hostname>, type claude-code.session.
"""
from __future__ import annotations

import argparse
import json
import logging
import os
import signal
import socket
import sqlite3
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

from aw_client import ActivityWatchClient

# ----- Config -----

HOST = socket.gethostname()
CLIENT_NAME = "aw-watcher-claude-code"
BUCKET_ID = f"{CLIENT_NAME}_{HOST}"
BUCKET_TYPE = "claude-code.session"

# Naming of the legacy per-session buckets (aw-watcher-claude-code-<8hex>_<host>).
# Only used by --merge-session-buckets to find and absorb them.
SESSION_BUCKET_PREFIX = f"{CLIENT_NAME}-"
SESSION_BUCKET_SUFFIX = f"_{HOST}"

def _config_roots() -> list[Path]:
    """Claude Code config dirs to follow.

    Default: ~/.claude. If you run several installations (separate
    CLAUDE_CONFIG_DIR setups), list them all in AW_CLAUDE_ROOTS as a
    colon-separated list of config dirs:

        AW_CLAUDE_ROOTS="$HOME/.claude:$HOME/.claude-work"

    Each root's projects/ subdir is watched; the `instance` payload field is
    derived from the dir name (".claude-work" -> "claude-work"). State is
    keyed by full file path, so multiple roots never conflict.
    """
    env = os.environ.get("AW_CLAUDE_ROOTS", "").strip()
    if env:
        return [Path(os.path.expanduser(x)) for x in env.split(":") if x.strip()]
    return [Path.home() / ".claude"]


CONFIG_ROOTS = _config_roots()
LIVE_ROOTS = [root / "projects" for root in CONFIG_ROOTS]

STATE_DIR = Path.home() / ".local" / "share" / "aw-watcher-claude-code"
LIVE_STATE_FILE = STATE_DIR / "live-offsets.json"
BACKFILL_STATE_FILE = STATE_DIR / "backfill-state.json"

POLL_INTERVAL = 10.0       # seconds between directory scans in live mode
PULSETIME = 300.0          # seconds — matches other AW watchers, slicing gap

# Line types that carry timestamp + full session metadata
VALID_TYPES = {"user", "assistant", "attachment", "system", "queue-operation"}

PAYLOAD_KEYS = ("sessionId", "cwd", "projectName", "gitBranch", "version",
                "entrypoint", "instance")

log = logging.getLogger(CLIENT_NAME)


# ----- Helpers -----


def parse_ts(raw: str) -> datetime:
    """Parse AW/Claude Code timestamp to aware UTC datetime."""
    return datetime.fromisoformat(raw.replace("Z", "+00:00"))


def iso(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")


def project_name_of(cwd: str) -> str:
    """Last segment of cwd, with ~ mapped to 'home'."""
    if not cwd:
        return "unknown"
    home = str(Path.home())
    if cwd == home:
        return "home"
    p = Path(cwd)
    name = p.name or "unknown"
    return name


def iter_top_level_jsonls(root: Path):
    """Yield (Path, stat) for top-level *.jsonl under each immediate project dir.

    Skips `memory/` directories (project-local memory files — not transcripts)
    and subagents/ subtrees (handled implicitly by only listing top-level
    *.jsonl, since subagent files live one level deeper under <uuid>/subagents/).
    """
    if not root.exists():
        return
    for proj in os.scandir(root):
        if not proj.is_dir(follow_symlinks=False):
            continue
        if proj.name == "memory":
            continue
        for entry in os.scandir(proj.path):
            if entry.is_file(follow_symlinks=False) and entry.name.endswith(".jsonl"):
                yield Path(entry.path), entry.stat()


def iter_backfill_sources():
    """Yield (Path, stat, instance_label) for every root scanned by backfill.

    AW_BACKFILL_ONLY (env, comma-separated instance labels) limits the
    backfill to specific roots — e.g. AW_BACKFILL_ONLY=claude-work ingests
    only ~/.claude-work without touching an already-ingested ~/.claude
    (guards against duplicates when adding a new root later).
    """
    only = os.environ.get("AW_BACKFILL_ONLY", "").strip()
    allowed = {s.strip() for s in only.split(",") if s.strip()} if only else None

    for root in CONFIG_ROOTS:
        label = root.name.lstrip(".")
        if allowed is not None and label not in allowed:
            continue
        for path, st in iter_top_level_jsonls(root / "projects"):
            yield path, st, label


def extract_meta_and_timestamps(path: Path, start_offset: int = 0):
    """Read lines from start_offset, return (new_offset, meta_dict, [timestamps]).

    meta_dict is whatever metadata we could pull from any line: sessionId,
    cwd, projectName, gitBranch, version, entrypoint. Later lines overwrite
    earlier ones so meta ends up with the freshest known values.

    Lines without a timestamp are skipped for time tracking but their meta
    is still absorbed if present.
    """
    meta: dict = {}
    timestamps: list[datetime] = []
    try:
        with path.open("rb") as f:
            f.seek(start_offset)
            data = f.read()
            new_offset = f.tell()
    except OSError as e:
        log.warning("cannot read %s: %s", path, e)
        return start_offset, meta, timestamps

    # If we started mid-line (offset not at a newline boundary) we lose one
    # partial line. That's fine — the next poll will re-read from the last
    # complete-line offset we stored.
    if not data:
        return new_offset, meta, timestamps

    # Only consume complete lines. Trailing partial-line bytes are pushed
    # back by rewinding new_offset.
    last_nl = data.rfind(b"\n")
    if last_nl == -1:
        # no complete line yet — do not advance
        return start_offset, meta, timestamps
    consumed = data[: last_nl + 1]
    new_offset = start_offset + len(consumed)

    for raw in consumed.splitlines():
        if not raw:
            continue
        try:
            d = json.loads(raw.decode("utf-8"))
        except (json.JSONDecodeError, UnicodeDecodeError):
            continue
        t = d.get("type")
        # absorb meta from any line that has it
        for k in ("sessionId", "cwd", "gitBranch", "version", "entrypoint"):
            if k in d and d[k] is not None:
                meta[k] = d[k]
        if t in VALID_TYPES and "timestamp" in d:
            try:
                timestamps.append(parse_ts(d["timestamp"]))
            except ValueError:
                continue

    return new_offset, meta, timestamps


def build_payload(meta: dict, instance: str = "claude") -> dict:
    cwd = meta.get("cwd", "")
    return {
        "sessionId": meta.get("sessionId", "unknown"),
        "cwd": cwd or "unknown",
        "projectName": project_name_of(cwd),
        "gitBranch": meta.get("gitBranch") or "unknown",
        "version": meta.get("version") or "unknown",
        "entrypoint": meta.get("entrypoint") or "unknown",
        "instance": instance,
    }


def instance_of(path: Path) -> str:
    """Instance label from the config root the file lives under."""
    for root in CONFIG_ROOTS:
        if str(path).startswith(str(root) + os.sep):
            return root.name.lstrip(".")
    return "claude"


def slice_into_chunks(timestamps: list[datetime], gap: float) -> list[tuple[datetime, float]]:
    """Given a sorted list of timestamps, return [(start, duration_seconds), ...]
    where each chunk is a continuous stretch with no internal gap > gap seconds.
    duration_seconds is (last_ts_of_chunk - first_ts_of_chunk), which may be 0
    for singleton chunks.
    """
    if not timestamps:
        return []
    ts = sorted(timestamps)
    chunks = []
    chunk_start = ts[0]
    prev = ts[0]
    for t in ts[1:]:
        if (t - prev).total_seconds() > gap:
            chunks.append((chunk_start, (prev - chunk_start).total_seconds()))
            chunk_start = t
        prev = t
    chunks.append((chunk_start, (prev - chunk_start).total_seconds()))
    return chunks


# ----- Event posting (client-side merge) -----


def post_events(client: ActivityWatchClient, events: list[dict]) -> list[dict]:
    """POST raw event dicts to the main bucket, return server copies (with ids).

    Raises on connection/HTTP errors — callers treat that as "retry next poll".
    """
    resp = client._post(f"buckets/{BUCKET_ID}/events", events)
    return resp.json()


# ----- Live mode -----


def load_live_state() -> dict:
    if LIVE_STATE_FILE.exists():
        try:
            return json.loads(LIVE_STATE_FILE.read_text())
        except json.JSONDecodeError:
            log.warning("live state file corrupt, starting fresh")
    return {}


def prune_dead_entries(state: dict) -> int:
    """Drop state entries whose JSONL no longer exists on disk.

    Claude Code prunes old transcripts (cleanupPeriodDays), so without this
    the state file grows forever — at one point 73% of entries pointed to
    deleted files and the whole 865K blob was rewritten every poll.
    """
    dead = [k for k in state if not os.path.exists(k)]
    for k in dead:
        del state[k]
    return len(dead)


def save_live_state(state: dict) -> None:
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    tmp = LIVE_STATE_FILE.with_suffix(".tmp")
    tmp.write_text(json.dumps(state))
    tmp.replace(LIVE_STATE_FILE)


def process_new_timestamps(client: ActivityWatchClient, entry: dict,
                           timestamps: list[datetime]) -> None:
    """Fold new timestamps into AW events, extending the file's open event.

    entry fields used: payload, last_ts (iso), ev_id (int), ev_start (iso).
    Mutates entry after each successful POST so a mid-sequence failure
    resumes idempotently (re-extending an event to the same end is a no-op
    REPLACE server-side).

    Raises on POST failure — caller must then NOT advance the file offset,
    so the same bytes are re-read and retried on the next poll.
    """
    payload = entry["payload"]
    chunks = slice_into_chunks(timestamps, PULSETIME)

    last_ts = parse_ts(entry["last_ts"]) if entry.get("last_ts") else None
    ev_id = entry.get("ev_id")
    ev_start = parse_ts(entry["ev_start"]) if entry.get("ev_start") else None

    for start, dur in chunks:
        end = start + timedelta(seconds=dur)
        if (ev_id is not None and ev_start is not None and last_ts is not None
                and (start - last_ts).total_seconds() <= PULSETIME):
            # Continues the open event — extend in place (never shrink,
            # protects the idempotent-retry path after partial failures).
            new_end = max(end, last_ts)
            ev = {
                "id": ev_id,
                "timestamp": iso(ev_start),
                "duration": (new_end - ev_start).total_seconds(),
                "data": payload,
            }
            post_events(client, [ev])
            last_ts = new_end
        else:
            # Gap > pulsetime (or no open event) — start a new event.
            ev = {
                "timestamp": iso(start),
                "duration": dur,
                "data": payload,
            }
            created = post_events(client, [ev])
            ev_id = created[0].get("id") if created else None
            ev_start = start
            last_ts = end
        entry["ev_id"] = ev_id
        entry["ev_start"] = iso(ev_start) if ev_start else None
        entry["last_ts"] = iso(last_ts) if last_ts else None


def acquire_live_lock():
    """Exclusive lock so two live instances never run at once.

    Two writers would share the offsets state and both insert events for new
    sessions — duplicates. systemd already guarantees a single unit, but a
    manual foreground run next to the service must fail fast instead.
    Returns the held file object (kept open for the process lifetime).
    """
    import fcntl
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    lock_file = (STATE_DIR / "live.lock").open("w")
    try:
        fcntl.flock(lock_file, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        log.error("another live instance holds %s — exiting", lock_file.name)
        sys.exit(1)
    return lock_file


def run_live(client: ActivityWatchClient) -> None:
    """Poll LIVE_ROOTS forever, folding new JSONL lines into bucket events.

    State per-file:
        {
            "offset": int,
            "mtime": float,
            "meta": dict,        # merged session metadata
            "payload": dict,     # event payload derived from meta
            "last_ts": iso_str,  # newest timestamp folded into an event
            "ev_id": int,        # id of the open event (client-side merge)
            "ev_start": iso_str, # starttime of the open event
        }

    On first-ever start (empty state), every existing file is seeded at its
    current size so history isn't replayed — that's --backfill's job.
    """
    state = load_live_state()
    pruned = prune_dead_entries(state)
    if pruned:
        log.info("pruned %d dead state entries", pruned)
    log.info("live mode starting, poll interval %.0fs, pulsetime %.0fs",
             POLL_INTERVAL, PULSETIME)

    stop = {"flag": False}
    iteration = 0
    PRUNE_EVERY = 360  # iterations ≈ 1 hour at 10s poll
    SAVE_INTERVAL = 60.0  # min seconds between state writes; crash loses at
    # most this much offset progress — re-read bytes only re-extend the same
    # events to the same ends, which INSERT OR REPLACE absorbs
    last_save = 0.0
    pending_save = False

    def _sigterm(signum, frame):
        log.info("signal %d received, shutting down", signum)
        stop["flag"] = True

    signal.signal(signal.SIGTERM, _sigterm)
    signal.signal(signal.SIGINT, _sigterm)

    seeded = bool(state)
    if not seeded:
        log.info("no live state found — seeding offsets at current file sizes "
                 "(existing history is NOT replayed; use --backfill for that)")

    while not stop["flag"]:
        try:
            dirty = False
            iteration += 1
            if iteration % PRUNE_EVERY == 0 and prune_dead_entries(state):
                dirty = True
            live_files = [
                (path, st)
                for root in LIVE_ROOTS if root.exists()
                for path, st in iter_top_level_jsonls(root)
            ]
            for path, st in live_files:
                key = str(path)
                entry = state.get(key)
                if entry is None:
                    if not seeded:
                        # fresh install, do not replay
                        state[key] = {
                            "offset": st.st_size,
                            "mtime": st.st_mtime,
                        }
                        dirty = True
                        continue
                    # seeded install gained a new file — consume from 0
                    entry = {"offset": 0, "mtime": 0.0}
                    state[key] = entry

                # Skip if mtime unchanged and we already processed everything
                if st.st_mtime <= entry.get("mtime", 0.0) and entry.get("offset", 0) == st.st_size:
                    continue

                dirty = True
                new_offset, meta, timestamps = extract_meta_and_timestamps(
                    path, entry.get("offset", 0)
                )
                if meta:
                    old_meta = entry.get("meta") or {}
                    old_meta.update(meta)
                    entry["meta"] = old_meta
                    entry["payload"] = build_payload(old_meta,
                                                     instance=instance_of(path))

                if timestamps and entry.get("payload"):
                    try:
                        process_new_timestamps(client, entry, timestamps)
                    except Exception as e:  # noqa: BLE001
                        # Server unreachable or rejected — do NOT advance the
                        # offset; the same bytes are re-read next poll and the
                        # extend path makes the retry idempotent.
                        log.warning("post failed for %s: %s", path.name, e)
                        continue

                entry["offset"] = new_offset
                entry["mtime"] = st.st_mtime

            if not seeded:
                dirty = True
            seeded = True  # after first full scan, future new files are real events
            if dirty:
                pending_save = True
            if pending_save and time.monotonic() - last_save >= SAVE_INTERVAL:
                save_live_state(state)
                last_save = time.monotonic()
                pending_save = False

        except Exception:  # noqa: BLE001
            log.exception("poll iteration crashed")

        # Sleep in small chunks so SIGTERM is responsive
        slept = 0.0
        while slept < POLL_INTERVAL and not stop["flag"]:
            time.sleep(0.5)
            slept += 0.5

    save_live_state(state)
    log.info("live mode exit")


# ----- Interval coverage (dedup for backfill / migration) -----


def union_intervals(intervals: list[tuple[datetime, datetime]],
                    tolerance: float = 1.0) -> list[tuple[datetime, datetime]]:
    """Merge overlapping/adjacent (within tolerance seconds) intervals."""
    if not intervals:
        return []
    ivs = sorted(intervals)
    merged = [ivs[0]]
    for s, e in ivs[1:]:
        ls, le = merged[-1]
        if (s - le).total_seconds() <= tolerance:
            if e > le:
                merged[-1] = (ls, e)
        else:
            merged.append((s, e))
    return merged


def is_covered(start: datetime, end: datetime,
               union: list[tuple[datetime, datetime]],
               ratio: float = 0.9, slack: float = 60.0) -> bool:
    """True if [start, end] is essentially already represented in the union.

    Strict containment is too brittle: different generations of this watcher
    sliced chunks from slightly different line sets (VALID_TYPES changed), so
    re-parsing a file yields boundaries that drift by seconds around events
    inserted earlier. A chunk counts as covered when the union overlaps at
    least `ratio` of its duration, or all but `slack` seconds of it.
    """
    dur = (end - start).total_seconds()
    covered = 0.0
    for s, e in union:
        ov_s = max(start, s)
        ov_e = min(end, e)
        if ov_s < ov_e:
            covered += (ov_e - ov_s).total_seconds()
        if s > end:
            break
    if dur <= slack:
        return covered > 0 or any(
            s - timedelta(seconds=slack) <= start <= e + timedelta(seconds=slack)
            for s, e in union
        )
    return covered >= dur * ratio or covered >= dur - slack


def fetch_bucket_sessions(client: ActivityWatchClient, bucket: str) -> dict[str, list]:
    """Fetch all events of a bucket, grouped per sessionId as
    [(start, end, data, event_id)] lists."""
    resp = client._get(f"buckets/{bucket}/events", params={"limit": "100000"})
    out: dict[str, list] = {}
    for e in resp.json():
        start = parse_ts(e["timestamp"])
        end = start + timedelta(seconds=e.get("duration", 0))
        sid = (e.get("data") or {}).get("sessionId", "unknown")
        out.setdefault(sid, []).append((start, end, e.get("data") or {}, e.get("id")))
    return out


# ----- Backfill mode -----


def load_backfill_state() -> dict:
    if BACKFILL_STATE_FILE.exists():
        try:
            return json.loads(BACKFILL_STATE_FILE.read_text())
        except json.JSONDecodeError:
            log.warning("backfill state file corrupt, starting fresh")
    return {}


def save_backfill_state(state: dict) -> None:
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    tmp = BACKFILL_STATE_FILE.with_suffix(".tmp")
    tmp.write_text(json.dumps(state, indent=2, sort_keys=True))
    tmp.replace(BACKFILL_STATE_FILE)


def run_backfill(client: ActivityWatchClient, dry_run: bool = False) -> None:
    state = load_backfill_state()
    sources = list(iter_backfill_sources())
    log.info("backfill scanning %d top-level JSONL files across %d roots",
             len(sources), len(CONFIG_ROOTS))

    # Existing bucket content — skip chunks whose interval is already covered
    # (previously backfilled, migrated from per-session buckets, or tracked
    # live). Keyed per sessionId.
    existing = fetch_bucket_sessions(client, BUCKET_ID)
    covered_by_sid = {sid: union_intervals([(s, e) for s, e, *_ in evs])
                      for sid, evs in existing.items()}

    total_chunks = 0
    total_skipped_covered = 0
    total_duration = 0.0
    total_skipped = 0
    total_processed = 0
    per_instance: dict[str, tuple[int, float]] = {}

    for path, st, instance in sources:
        key = str(path)
        prior = state.get(key)
        # Skip if mtime unchanged — nothing new
        if prior and prior.get("mtime") == st.st_mtime and prior.get("size") == st.st_size:
            total_skipped += 1
            continue

        _, meta, timestamps = extract_meta_and_timestamps(path, 0)
        if not timestamps:
            state[key] = {"mtime": st.st_mtime, "size": st.st_size,
                          "chunks": 0, "instance": instance, "reason": "no_timestamps"}
            continue

        payload = build_payload(meta, instance=instance)
        sid = payload.get("sessionId", "unknown")
        chunks = slice_into_chunks(timestamps, PULSETIME)
        union = covered_by_sid.get(sid, [])

        for start, dur in chunks:
            end = start + timedelta(seconds=dur)
            if is_covered(start, end, union):
                total_skipped_covered += 1
                continue
            event = {"timestamp": iso(start), "duration": dur, "data": payload}
            if not dry_run:
                try:
                    post_events(client, [event])
                except Exception as e:  # noqa: BLE001
                    log.warning("insert failed for %s: %s", path.name, e)
                    continue
            total_chunks += 1
            total_duration += dur
            ic, id_ = per_instance.get(instance, (0, 0.0))
            per_instance[instance] = (ic + 1, id_ + dur)

        state[key] = {
            "mtime": st.st_mtime,
            "size": st.st_size,
            "chunks": len(chunks),
            "instance": instance,
            "projectName": payload["projectName"],
            "sessionId": payload["sessionId"],
        }
        total_processed += 1
        if total_processed % 50 == 0:
            log.info("progress: %d/%d files, %d chunks so far",
                     total_processed, len(sources) - total_skipped, total_chunks)
            if not dry_run:
                save_backfill_state(state)

    if not dry_run:
        save_backfill_state(state)
    dur_h = total_duration / 3600
    log.info(
        "backfill done: processed=%d skipped(unchanged)=%d skipped(covered)=%d "
        "chunks=%d total=%0.1fh",
        total_processed, total_skipped, total_skipped_covered, total_chunks, dur_h,
    )
    for inst, (cnt, d) in sorted(per_instance.items()):
        log.info("  instance=%s: %d chunks, %.1fh", inst, cnt, d/3600)


# ----- Migration: merge per-session buckets into the main bucket -----


def read_cc_events_from_sqlite(db_path: str) -> list[tuple[datetime, datetime, dict]]:
    """Read all claude-code events (legacy + per-session buckets) straight from
    an aw-server sqlite file (e.g. a .bak snapshot). Returns [(start, end, data)]."""
    out = []
    con = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    try:
        rows = con.execute(
            """SELECT e.starttime, e.endtime, e.data
               FROM events e JOIN buckets b ON e.bucketrow = b.rowid
               WHERE b.name = ? OR (b.name LIKE ? AND b.name LIKE ?)""",
            (BUCKET_ID, SESSION_BUCKET_PREFIX + "%", "%" + SESSION_BUCKET_SUFFIX),
        ).fetchall()
    finally:
        con.close()
    for st_ns, et_ns, data_str in rows:
        start = datetime.fromtimestamp(st_ns / 1e9, tz=timezone.utc)
        end = datetime.fromtimestamp(et_ns / 1e9, tz=timezone.utc)
        try:
            data = json.loads(data_str)
        except json.JSONDecodeError:
            data = {}
        out.append((start, end, data))
    return out


def normalize_payload(data: dict) -> dict:
    """Ensure the payload matches the current schema (old events may lack
    fields added later, e.g. `instance`)."""
    out = {k: data.get(k) or "unknown" for k in PAYLOAD_KEYS}
    if out["instance"] == "unknown":
        out["instance"] = "claude"
    return out


def run_merge_session_buckets(client: ActivityWatchClient,
                              backups: list[str],
                              dry_run: bool = False) -> None:
    """Merge legacy per-session buckets (and optional .bak snapshots) into the
    main bucket, then delete the per-session buckets from the live server.

    Dedup: per sessionId, intervals are union-merged (different backfill
    generations produced overlapping chunks for the same session). Events
    already present in the main bucket are left untouched; merged history
    that they fully cover is dropped.
    """
    # 1. Collect source events
    sources: list[tuple[datetime, datetime, dict]] = []

    resp = client._get("buckets/")
    all_buckets = list(resp.json().keys())
    session_buckets = [b for b in all_buckets
                       if b.startswith(SESSION_BUCKET_PREFIX)
                       and b.endswith(SESSION_BUCKET_SUFFIX)]
    log.info("live per-session buckets: %d", len(session_buckets))
    for b in session_buckets:
        for sid, evs in fetch_bucket_sessions(client, b).items():
            sources.extend((s, e, d) for s, e, d, *_ in evs)

    for bak in backups:
        evs = read_cc_events_from_sqlite(bak)
        log.info("backup %s: %d events", bak, len(evs))
        sources.extend(evs)

    if not sources:
        log.info("nothing to merge")
        return

    # 2. Group by sessionId, union-merge intervals. Payload of a merged event
    #    comes from the source chunk with the latest end (freshest metadata).
    by_sid: dict[str, list[tuple[datetime, datetime, dict]]] = {}
    for start, end, data in sources:
        sid = data.get("sessionId", "unknown")
        by_sid.setdefault(sid, []).append((start, end, data))

    existing = fetch_bucket_sessions(client, BUCKET_ID)
    covered_by_sid = {sid: union_intervals([(s, e) for s, e, *_ in evs])
                      for sid, evs in existing.items()}

    merged_events: list[dict] = []
    total_dur = 0.0
    skipped_covered = 0
    for sid, evs in by_sid.items():
        evs.sort(key=lambda x: x[0])
        cur_s, cur_e, cur_d = evs[0]
        def flush(s, e, d):
            nonlocal skipped_covered, total_dur
            if is_covered(s, e, covered_by_sid.get(sid, [])):
                skipped_covered += 1
                return
            dur = (e - s).total_seconds()
            total_dur += dur
            merged_events.append({
                "timestamp": iso(s),
                "duration": dur,
                "data": normalize_payload(d),
            })
        for s, e, d in evs[1:]:
            if (s - cur_e).total_seconds() <= 1.0:
                if e >= cur_e:
                    cur_e, cur_d = e, d
            else:
                flush(cur_s, cur_e, cur_d)
                cur_s, cur_e, cur_d = s, e, d
        flush(cur_s, cur_e, cur_d)

    log.info("merged: %d source events → %d events, %.1fh "
             "(skipped %d already-covered)",
             len(sources), len(merged_events), total_dur / 3600, skipped_covered)

    if dry_run:
        log.info("dry-run — nothing inserted, nothing deleted")
        return

    # 3. Insert in batches
    BATCH = 500
    inserted = 0
    for i in range(0, len(merged_events), BATCH):
        post_events(client, merged_events[i:i + BATCH])
        inserted += len(merged_events[i:i + BATCH])
        log.info("inserted %d/%d", inserted, len(merged_events))

    # 4. Verify, then delete per-session buckets
    resp = client._get(f"buckets/{BUCKET_ID}/events", params={"limit": "100000"})
    now_count = len(resp.json())
    log.info("main bucket now has %d events", now_count)
    if now_count < inserted:
        log.error("main bucket has fewer events than inserted — NOT deleting "
                  "per-session buckets, investigate first")
        return

    for b in session_buckets:
        client.delete_bucket(b, force=True)
    log.info("deleted %d per-session buckets", len(session_buckets))


# ----- Reconcile: replace fragmented events with canonical chunks -----


def run_reconcile(client: ActivityWatchClient, dry_run: bool = False) -> None:
    """Re-derive canonical events from the transcripts and repair the bucket.

    Earlier heartbeat-based revisions under-merged: sub-pulsetime pauses that
    should have been bridged into one event ended up as dozens of fragments
    with 30-90 s holes. For every transcript chunk that is not essentially
    covered (see is_covered) by the bucket, this deletes the session's events
    overlapping the chunk and inserts the chunk itself. Chunks whose end is
    recent are skipped so the live watcher's open events are never touched.
    """
    existing = fetch_bucket_sessions(client, BUCKET_ID)
    covered_by_sid = {sid: union_intervals([(s, e) for s, e, *_ in evs])
                      for sid, evs in existing.items()}
    now = datetime.now(timezone.utc)
    recent_horizon = timedelta(seconds=2 * PULSETIME)

    replaced = inserted = deleted = skipped_recent = 0
    added_dur = removed_dur = 0.0

    for path, st, instance in iter_backfill_sources():
        _, meta, timestamps = extract_meta_and_timestamps(path, 0)
        if not timestamps:
            continue
        payload = build_payload(meta, instance=instance)
        sid = payload["sessionId"]
        union = covered_by_sid.get(sid, [])
        sess_events = existing.get(sid, [])

        for start, dur in slice_into_chunks(timestamps, PULSETIME):
            end = start + timedelta(seconds=dur)
            if now - end < recent_horizon:
                skipped_recent += 1
                continue
            if is_covered(start, end, union):
                continue
            overlapping = [
                (s, e, d, eid) for s, e, d, eid in sess_events
                if s < end and e > start and eid is not None
            ]
            event = {"timestamp": iso(start), "duration": dur, "data": payload}
            if not dry_run:
                for s, e, d, eid in overlapping:
                    client.delete_event(BUCKET_ID, eid)
                post_events(client, [event])
            deleted += len(overlapping)
            removed_dur += sum((e - s).total_seconds() for s, e, *_ in overlapping)
            added_dur += dur
            if overlapping:
                replaced += 1
            else:
                inserted += 1

    log.info(
        "reconcile%s: chunks replaced=%d (deleted %d fragments, %.1fh) "
        "inserted-new=%d skipped-recent=%d net duration %+.1fh",
        " (dry-run)" if dry_run else "",
        replaced, deleted, removed_dur / 3600, inserted, skipped_recent,
        (added_dur - removed_dur) / 3600,
    )


# ----- Main -----


def setup_bucket(client: ActivityWatchClient) -> None:
    client.create_bucket(BUCKET_ID, event_type=BUCKET_TYPE, queued=False)


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--backfill", action="store_true",
                    help="run historical backfill then exit")
    ap.add_argument("--merge-session-buckets", action="store_true",
                    help="one-off: merge legacy per-session buckets into the "
                         "main bucket and delete them")
    ap.add_argument("--reconcile", action="store_true",
                    help="one-off: replace fragmented events with canonical "
                         "transcript-derived chunks")
    ap.add_argument("--backup", action="append", default=[],
                    help="with --merge-session-buckets: also merge claude-code "
                         "events from this sqlite snapshot (repeatable)")
    ap.add_argument("--dry-run", action="store_true",
                    help="with --backfill/--merge-session-buckets: report only")
    ap.add_argument("--verbose", "-v", action="store_true")
    args = ap.parse_args()

    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.INFO,
        format="%(asctime)s [%(name)s] %(levelname)s: %(message)s",
    )

    # One-shot modes use a separate client_name so the aw-client
    # single-instance lock does not clash with the running service.
    client_name = CLIENT_NAME
    if args.backfill:
        client_name += "-backfill"
    elif args.merge_session_buckets:
        client_name += "-merge"
    elif args.reconcile:
        client_name += "-reconcile"
    client = ActivityWatchClient(client_name, testing=False)
    setup_bucket(client)

    if args.merge_session_buckets:
        run_merge_session_buckets(client, backups=args.backup,
                                  dry_run=args.dry_run)
        return 0
    if args.reconcile:
        run_reconcile(client, dry_run=args.dry_run)
        return 0
    if args.backfill:
        run_backfill(client, dry_run=args.dry_run)
        return 0

    _lock = acquire_live_lock()  # noqa: F841 — held for process lifetime
    with client:
        run_live(client)
    return 0


if __name__ == "__main__":
    sys.exit(main())
