#!/usr/bin/env python3
"""Tail Antigravity CLI transcripts into one ActivityWatch bucket, without text.

Task intervals end at the last observed record, never at the current clock.
Subagents are excluded using conversation_summaries.db metadata. Stable event IDs
make retries and crash replay idempotent. The first live run imports recently
modified transcripts; older files are seeded at EOF (use --backfill for history).
"""
import argparse
import copy
from datetime import datetime, timezone
import fcntl
import hashlib
import json
import logging
import os
from pathlib import Path
import signal
import socket
import sqlite3
import time
import urllib.error
from urllib.parse import unquote, urlparse
import urllib.request

log = logging.getLogger('aw-watcher-antigravity')
BUCKET = 'aw-watcher-antigravity_' + socket.gethostname()
BASE = os.environ.get('AW_SERVER_URL', 'http://localhost:5600').rstrip('/') + '/api/0'
ACTIVITY_TYPES = ('PLANNER_RESPONSE', 'GENERIC', 'SYSTEM_MESSAGE', 'ERROR_MESSAGE', 'CHECKPOINT')


def session_roots():
    configured = os.environ.get('AW_ANTIGRAVITY_HOMES')
    if configured is not None:
        homes = [Path(value).expanduser() for value in configured.split(os.pathsep) if value]
        if not homes:
            raise ValueError('AW_ANTIGRAVITY_HOMES contains no profile directories')
    else:
        homes = [Path.home() / '.gemini' / 'antigravity-cli']
    return tuple(dict.fromkeys(homes))


ROOTS = session_roots()
STATE = Path(os.environ.get('XDG_DATA_HOME', Path.home() / '.local/share')) / 'aw-watcher-antigravity'


def parse_workspace_uri(raw):
    if not raw or not isinstance(raw, str):
        return ''
    if raw.startswith('file://'):
        return unquote(urlparse(raw).path)
    return raw


def _metadata_signature(root):
    sig = []
    for name in ('conversation_summaries.db', 'conversation_summaries.db-wal', 'history.jsonl'):
        try:
            st = (root / name).stat()
            sig.append((st.st_mtime_ns, st.st_size))
        except OSError:
            sig.append(None)
    return tuple(sig)


def load_root_metadata(root):
    """Read subagent flags and workspaces from conversation_summaries.db and history.jsonl.

    Opens SQLite strictly read-only so it never competes for write locks with
    the live Antigravity CLI process.
    """
    meta = {}
    db_path = root / 'conversation_summaries.db'
    if db_path.exists():
        con = sqlite3.connect(f'file:{db_path}?mode=ro', uri=True, timeout=2.0)
        try:
            cols = {row[1] for row in con.execute('PRAGMA table_info(conversation_summaries)').fetchall()}
            has_ntl = 'non_top_level' in cols
            has_spawner = 'spawner_conversation_id' in cols
            select_cols = [
                'conversation_id',
                'workspace_uris',
                'parent_conversation_id',
                'nesting_depth',
                'non_top_level' if has_ntl else '0',
                'spawner_conversation_id' if has_spawner else "''",
            ]
            cur = con.execute(f"SELECT {', '.join(select_cols)} FROM conversation_summaries")
            for cid, uris_raw, parent_id, depth, non_top_level, spawner_id in cur.fetchall():
                cwd = ''
                if uris_raw:
                    try:
                        uris = json.loads(uris_raw)
                        if isinstance(uris, list) and uris:
                            cwd = parse_workspace_uri(uris[0])
                    except json.JSONDecodeError:
                        pass
                is_subagent = (
                    bool(parent_id)
                    or int(depth or 0) > 0
                    or bool(non_top_level)
                    or bool(spawner_id)
                )
                meta[cid] = {'cwd': cwd, 'skip': is_subagent, 'from_db': True}
        finally:
            con.close()

    history_path = root / 'history.jsonl'
    if history_path.exists():
        try:
            with history_path.open('r', encoding='utf-8', errors='replace') as stream:
                for line in stream:
                    if not line.strip():
                        continue
                    try:
                        rec = json.loads(line)
                    except json.JSONDecodeError:
                        continue
                    cid = rec.get('conversationId')
                    ws = rec.get('workspace')
                    if not cid or not ws:
                        continue
                    existing = meta.get(cid)
                    if existing is None:
                        meta[cid] = {'cwd': ws, 'skip': False, 'from_db': False}
                    elif not existing['cwd']:
                        existing['cwd'] = ws
        except OSError:
            pass
    return meta


def discover_transcripts():
    found = []
    for root in ROOTS:
        brain = root / 'brain'
        if not brain.is_dir():
            continue
        paths = []
        try:
            with os.scandir(brain) as entries:
                for entry in entries:
                    if not entry.is_dir():
                        continue
                    tp = Path(entry.path) / '.system_generated' / 'logs' / 'transcript.jsonl'
                    if tp.is_file():
                        paths.append((entry.name, tp))
        except OSError:
            continue
        paths.sort(key=lambda pair: pair[0])
        for cid, path in paths:
            found.append((root, cid, path))
    return found


def request(path, data=None):
    body = json.dumps(data).encode() if data is not None else None
    req = urllib.request.Request(BASE + '/' + path, body,
                                 {'Content-Type': 'application/json'})
    with urllib.request.urlopen(req, timeout=10) as response:
        raw = response.read()
        return json.loads(raw) if raw else None


def timestamp(raw):
    if isinstance(raw, (int, float)):
        return datetime.fromtimestamp(raw, timezone.utc)
    return datetime.fromisoformat(raw.replace('Z', '+00:00'))


def _make_event(meta, turn, min_duration=0.0):
    start_dt = timestamp(turn['start'])
    end_dt = timestamp(turn['end'])
    duration = (end_dt - start_dt).total_seconds()
    if duration < 0:
        raise ValueError('Antigravity task ends before it starts')
    if min_duration and duration < min_duration:
        duration = min_duration
    key = meta['sessionId'] + ':' + str(turn['id'])
    return {
        'id': int.from_bytes(hashlib.sha256(key.encode()).digest()[:6], 'big'),
        'timestamp': turn['start'],
        'duration': duration,
        'data': dict(meta, turnId=str(turn['id'])),
    }


def consume(entry, record):
    """Update task state for one transcript step; return the event snapshot, if any."""
    if entry.get('skip') or not entry.get('meta', {}).get('sessionId'):
        return None
    ts_raw = record.get('created_at')
    if not ts_raw:
        return None
    ts = timestamp(ts_raw)
    kind = record.get('type')
    step_idx = record.get('step_index')
    has_tools = bool(record.get('tool_calls'))

    if kind == 'USER_INPUT':
        turn_id = f'{step_idx}:{ts.isoformat()}'
        entry['turn'] = {'id': turn_id, 'start': ts.isoformat(), 'end': ts.isoformat()}
        return _make_event(entry['meta'], entry['turn'])

    if kind == 'SYSTEM_MESSAGE' and not entry.get('turn'):
        turn_id = f'{step_idx}:{ts.isoformat()}'
        entry['turn'] = {'id': turn_id, 'start': ts.isoformat(), 'end': ts.isoformat()}
        return _make_event(entry['meta'], entry['turn'])

    turn = entry.get('turn')
    if not turn or kind not in ACTIVITY_TYPES:
        return None

    start_dt = timestamp(turn['start'])
    if ts < start_dt:
        # Late-flushed step from an earlier turn after a rewind; ignore without failing.
        return None
    end_dt = timestamp(turn['end'])
    if ts > end_dt:
        turn['end'] = ts.isoformat()

    completed = kind == 'PLANNER_RESPONSE' and not has_tools
    event = _make_event(entry['meta'], turn, min_duration=1.0 if completed else 0.0)
    if completed:
        entry.pop('turn', None)
    return event


def read_tail(path, entry):
    events = {}
    with path.open('rb') as stream:
        stream.seek(entry.get('offset', 0))
        while True:
            line = stream.readline()
            if not line or not line.endswith(b'\n'):
                break  # partial line stays unread until the writer completes it
            if not line.strip(b'\x00 \t\r\n'):
                entry['offset'] = stream.tell()
                continue
            record = json.loads(line)
            event = consume(entry, record)
            if event:
                events[event['id']] = event
            entry['offset'] = stream.tell()
    return list(events.values())


def seed_entry_meta(entry, cid, conv_meta):
    entry['skip'] = bool(conv_meta.get('skip', False))
    entry['meta'] = {
        'sessionId': cid,
        'cwd': conv_meta.get('cwd', ''),
        'instance': 'antigravity',
    }


def read_updates(path, st, entry, cid, conv_meta):
    """Parse new records for a transcript; replay from zero on truncation or stale offset."""
    candidate = copy.deepcopy(entry)
    prev_cwd = candidate.get('meta', {}).get('cwd', '')
    seed_entry_meta(candidate, cid, conv_meta)

    if not entry and st.st_mtime < time.time() - 86400:
        candidate['offset'] = st.st_size
        return candidate, []
    if candidate['skip']:
        candidate['offset'] = st.st_size
        return candidate, []

    if st.st_size < candidate.get('offset', 0):
        candidate = {}
        seed_entry_meta(candidate, cid, conv_meta)
    elif entry and not prev_cwd and candidate['meta']['cwd']:
        # Workspace appeared after initial read; replay so earlier turns get the cwd.
        candidate = {}
        seed_entry_meta(candidate, cid, conv_meta)

    try:
        return candidate, read_tail(path, candidate)
    except (UnicodeDecodeError, json.JSONDecodeError):
        if not candidate.get('offset'):
            raise
        candidate = {}
        seed_entry_meta(candidate, cid, conv_meta)
        return candidate, read_tail(path, candidate)


def atomic_json(path, value):
    tmp = path.with_suffix('.tmp')
    tmp.write_text(json.dumps(value))
    tmp.replace(path)


def plan_backfill(desired, existing):
    """Insert missing tasks and extend known ones; never shorten live intervals."""
    writes = []
    inserted = updated = 0
    for event_id, event in desired.items():
        previous = existing.get(event_id)
        if previous is None:
            inserted += 1
            writes.append(event)
            continue
        keys = ('sessionId', 'turnId')
        if (any(event['data'].get(k) != previous['data'].get(k) for k in keys)
                or timestamp(event['timestamp']) != timestamp(previous['timestamp'])):
            raise ValueError(f'Conflicting task identity for event {event_id}')
        if (event['duration'] > previous['duration'] + 1e-6
                or (not previous['data'].get('cwd') and event['data'].get('cwd'))):
            updated += 1
            writes.append(event)
    return writes, inserted, updated


def ensure_bucket(wait=False):
    attempts = 15 if wait else 1
    for attempt in range(attempts):
        try:
            request('buckets/' + BUCKET, {'client': 'aw-watcher-antigravity',
                                         'type': 'antigravity.session',
                                         'hostname': socket.gethostname()})
            return
        except urllib.error.HTTPError as exc:
            if exc.code != 304:
                raise
            request('buckets/' + BUCKET)
            return
        except (urllib.error.URLError, TimeoutError, OSError):
            if attempt + 1 >= attempts:
                raise
            time.sleep(2)


def run_backfill(dry_run=False):
    items = discover_transcripts()
    meta_by_root = {root: load_root_metadata(root) for root in ROOTS}
    desired = {}
    skipped_subagents = no_tasks = 0
    for i, (root, cid, path) in enumerate(items):
        conv_meta = meta_by_root.get(root, {}).get(cid, {'cwd': '', 'skip': False})
        entry = {}
        seed_entry_meta(entry, cid, conv_meta)
        if entry['skip']:
            skipped_subagents += 1
            continue
        events = read_tail(path, entry)
        if not events:
            no_tasks += 1
        for event in events:
            prior = desired.get(event['id'])
            if prior is not None:
                plan_backfill({event['id']: event}, {event['id']: prior})
            if prior is None or event['duration'] > prior['duration']:
                desired[event['id']] = event
        if (i + 1) % 200 == 0:
            log.info('backfill scanned %d/%d files', i + 1, len(items))
    try:
        count = request('buckets/' + BUCKET + '/events/count')
        limit = max(int(count) + 1000, 100000)
        rows = request('buckets/' + BUCKET + f'/events?limit={limit}')
        if len(rows) < count or len(rows) >= limit:
            raise RuntimeError('Incomplete existing-event inventory; refusing unsafe dedup')
    except urllib.error.HTTPError as exc:
        if exc.code != 404:
            raise
        rows = []
    existing = {event['id']: event for event in rows}
    writes, inserted, updated = plan_backfill(desired, existing)
    summary = {
        'dry_run': dry_run,
        'files': len(items),
        'subagent_files_excluded': skipped_subagents,
        'files_without_task_boundaries': no_tasks,
        'candidate_tasks': len(desired),
        'existing_tasks': len(existing),
        'insert': inserted,
        'extend': updated,
        'unchanged_or_newer': len(desired) - len(writes),
        'first_task': min((e['timestamp'] for e in desired.values()), default=None),
        'last_task': max((e['timestamp'] for e in desired.values()), default=None),
        'max_task_seconds': max((e['duration'] for e in desired.values()), default=0),
    }
    if not dry_run:
        ensure_bucket()
        for start in range(0, len(writes), 100):
            batch = writes[start:start + 100]
            result = request('buckets/' + BUCKET + '/events', batch)
            if not isinstance(result, list) or len(result) != len(batch):
                raise RuntimeError('Incomplete event write response; retry is idempotent')
    print(json.dumps(summary, indent=2))
    return 0


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument('--once', action='store_true')
    mode.add_argument('--backfill', action='store_true', help='import all retained task history')
    parser.add_argument('--dry-run', action='store_true', help='with --backfill: inspect without writing')
    args = parser.parse_args()
    if args.dry_run and not args.backfill:
        parser.error('--dry-run requires --backfill')
    if args.backfill and args.dry_run:
        return run_backfill(dry_run=True)
    STATE.mkdir(parents=True, exist_ok=True)
    lock = (STATE / 'watcher.lock').open('w')
    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    if args.backfill:
        return run_backfill()
    state_path = STATE / 'offsets.json'
    state = json.loads(state_path.read_text()) if state_path.exists() else {}
    stop = False

    def shutdown(*_):
        nonlocal stop
        stop = True

    signal.signal(signal.SIGTERM, shutdown)
    signal.signal(signal.SIGINT, shutdown)
    ensure_bucket(wait=not args.once)
    items = []
    discovered_at = 0
    meta_cache = {}
    while not stop:
        failures = []
        changed = False
        if time.monotonic() - discovered_at >= 60 or not items:
            items = discover_transcripts()
            discovered_at = time.monotonic()
        meta_by_root = {}
        for root in ROOTS:
            sig = _metadata_signature(root)
            cached = meta_cache.get(root)
            if cached is not None and cached[0] == sig:
                meta_by_root[root] = cached[1]
                continue
            try:
                loaded = load_root_metadata(root)
                meta_cache[root] = (sig, loaded)
                meta_by_root[root] = loaded
            except Exception as exc:
                failures.append(f'{root.name}:metadata')
                log.error('metadata %s: %s', root, exc)
                meta_by_root[root] = cached[1] if cached is not None else {}

        now = time.time()
        for root, cid, path in items:
            try:
                st = path.stat()
            except FileNotFoundError:
                if state.pop(str(path), None) is not None:
                    changed = True
                continue
            entry = state.get(str(path), {})
            conv_meta = meta_by_root.get(root, {}).get(cid)
            if conv_meta is None:
                # Fresh transcript may appear before conversation_summaries.db flushes.
                if now - st.st_mtime < 30:
                    continue
                conv_meta = {'cwd': '', 'skip': False}
            if (entry.get('mtime_ns') == st.st_mtime_ns
                    and entry.get('offset') == st.st_size
                    and entry.get('meta', {}).get('cwd', '') == conv_meta.get('cwd', '')
                    and bool(entry.get('skip', False)) == bool(conv_meta.get('skip', False))):
                continue
            try:
                candidate, events = read_updates(path, st, entry, cid, conv_meta)
                if events:
                    request('buckets/' + BUCKET + '/events', events)
                candidate['mtime_ns'] = st.st_mtime_ns
                state[str(path)] = candidate
                changed = True
            except Exception as exc:
                failures.append(path.parent.parent.parent.name)
                log.error('%s: %s', cid, exc)
        if changed:
            atomic_json(state_path, state)
        atomic_json(STATE / 'health.json', {
            'checked_at': time.time(),
            'failures': failures,
            'files': len(items),
            'session_roots': [str(root) for root in ROOTS],
        })
        if args.once:
            return 1 if failures else 0
        for _ in range(20):
            if stop:
                break
            time.sleep(.5)
    return 0


if __name__ == '__main__':
    logging.basicConfig(level=logging.INFO)
    raise SystemExit(main())
