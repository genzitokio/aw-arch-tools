#!/usr/bin/env python3
"""Tail Codex rollouts into one ActivityWatch bucket, without prompt/tool text.

Task intervals end at the last observed record, never at the current clock.
Subagents are excluded. Stable event IDs make retries and crash replay idempotent.
The first run imports recently modified rollouts; older files are seeded at EOF.
"""
import argparse
from contextlib import contextmanager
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
import subprocess
import time
import urllib.error
import urllib.request

try:
    from compression import zstd as _stdlib_zstd
except ImportError:
    _stdlib_zstd = None

MAX_TURN_IDLE_GAP = 1800  # seconds: do not stretch an unclosed turn across >30m idle gaps

log = logging.getLogger('aw-watcher-codex')
BUCKET = 'aw-watcher-codex_' + socket.gethostname()
BASE = os.environ.get('AW_SERVER_URL', 'http://localhost:5600').rstrip('/') + '/api/0'
def session_roots():
    configured = os.environ.get('AW_CODEX_HOMES')
    if configured is not None:
        homes = [Path(value).expanduser() for value in configured.split(os.pathsep) if value]
        if not homes:
            raise ValueError('AW_CODEX_HOMES contains no profile directories')
    else:
        homes = [Path.home() / '.codex', Path.home() / '.codex-alt']
        if os.environ.get('CODEX_HOME'):
            homes.append(Path(os.environ['CODEX_HOME']).expanduser())
    return tuple(dict.fromkeys(home / 'sessions' for home in homes))


ROOTS = session_roots()
STATE = Path(os.environ.get('XDG_DATA_HOME', Path.home() / '.local/share')) / 'aw-watcher-codex'


def _is_zst(path):
    return path.name.endswith('.jsonl.zst')


def _rollout_stem(path):
    name = path.name
    if name.endswith('.jsonl.zst'):
        return name[:-len('.jsonl.zst')]
    if name.endswith('.jsonl'):
        return name[:-len('.jsonl')]
    return name


@contextmanager
def _open_rollout_stream(path):
    if not _is_zst(path):
        with path.open('rb') as stream:
            yield stream
        return
    if _stdlib_zstd is not None:
        with _stdlib_zstd.open(path, 'rb') as stream:
            yield stream
        return
    proc = subprocess.Popen(
        ['zstd', '-dc', '--', str(path)],
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
    )
    try:
        assert proc.stdout is not None
        yield proc.stdout
    finally:
        if proc.stdout is not None:
            proc.stdout.close()
        proc.wait()


def discover_rollouts(include_archives=False):
    by_key = {}
    for root in ROOTS:
        candidates = []
        if include_archives:
            candidates.extend(root.rglob('*.jsonl'))
            candidates.extend(root.rglob('*.jsonl.zst'))
            arch = root.parent / 'archived_sessions'
            candidates.extend(arch.glob('*.jsonl'))
            candidates.extend(arch.glob('*.jsonl.zst'))
        else:
            candidates.extend(root.glob('*/*/*/*.jsonl'))
            candidates.extend(root.glob('*/*/*/*.jsonl.zst'))
        for path in candidates:
            key = (path.parent, _rollout_stem(path))
            prev = by_key.get(key)
            if prev is None or (_is_zst(prev) and not _is_zst(path)):
                by_key[key] = path
    return sorted(by_key.values())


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


def consume(entry, record):
    """Update metadata/task state; return the latest event snapshot, if any."""
    kind = record.get('type')
    payload = record.get('payload', {})
    if not isinstance(payload, dict):
        return None
    if kind == 'session_meta':
        source = payload.get('source', '')
        entry['skip'] = payload.get('thread_source') == 'subagent' or isinstance(source, dict)
        entry['meta'] = {'sessionId': payload.get('session_id') or payload.get('id', ''),
                         'cwd': payload.get('cwd', ''), 'instance': 'codex',
                         'version': payload.get('cli_version', '')}
        return None
    if entry.get('skip') or not entry.get('meta', {}).get('sessionId'):
        return None
    if kind == 'turn_context':
        entry['meta']['cwd'] = payload.get('cwd', entry['meta']['cwd'])
    event_type = payload.get('type') if kind == 'event_msg' else None
    ts = record.get('timestamp')
    if not ts:
        return None
    if event_type == 'task_started':
        turn_id = payload.get('turn_id') or ts
        # Imported conversation wrappers use the import date for envelope times,
        # not the original work date. Treating them as live tasks invents weeks
        # of activity and may duplicate Claude history. Real later turns remain valid.
        if str(turn_id).startswith('external-import-turn-'):
            entry.pop('turn', None)
            entry['synthetic_turns_skipped'] = entry.get('synthetic_turns_skipped', 0) + 1
            return None
        start_iso = timestamp(payload.get('started_at') or ts).isoformat()
        entry['turn'] = {'id': turn_id, 'start': start_iso, 'last': start_iso}
    turn = entry.get('turn')
    if not turn:
        return None
    # Only activity records extend an open task, not settings/metadata updates.
    if kind not in ('response_item', 'event_msg', 'turn_context'):
        return None
    if kind == 'event_msg' and event_type not in ('task_started', 'task_complete',
            'turn_aborted', 'item_completed', 'token_count', 'agent_message',
            'agent_reasoning', 'user_message'):
        return None
    if event_type == 'task_complete':
        ts = payload.get('completed_at') or ts
    ts_dt = timestamp(ts)
    last_dt = timestamp(turn.get('last') or turn['start'])
    if event_type != 'task_started' and (ts_dt - last_dt).total_seconds() > MAX_TURN_IDLE_GAP:
        entry.pop('turn', None)
        return None
    if ts_dt > last_dt:
        turn['last'] = ts_dt.isoformat()
    duration = (ts_dt - timestamp(turn['start'])).total_seconds()
    if duration < 0:
        raise ValueError('Codex task ends before it starts')
    key = entry['meta']['sessionId'] + ':' + str(turn['id'])
    event = {'id': int.from_bytes(hashlib.sha256(key.encode()).digest()[:6], 'big'),
             'timestamp': turn['start'], 'duration': duration,
             'data': dict(entry['meta'], turnId=str(turn['id']))}
    if event_type in ('task_complete', 'turn_aborted'):
        entry.pop('turn', None)
    return event


def read_tail(path, entry):
    events = {}
    if _is_zst(path):
        with _open_rollout_stream(path) as stream:
            for line in stream:
                if not line or not line.endswith(b'\n'):
                    break
                if not line.strip(b'\x00 \t\r\n'):
                    continue
                record = json.loads(line)
                event = consume(entry, record)
                if event:
                    events[event['id']] = event
        return list(events.values())
    with path.open('rb') as stream:
        stream.seek(entry.get('offset', 0))
        while True:
            line = stream.readline()
            if not line or not line.endswith(b'\n'):
                break  # partial line stays unread until the writer completes it
            if not line.strip(b'\x00 \t\r\n'):
                # An interrupted write can leave a NUL-filled line; it holds no record.
                entry['offset'] = stream.tell()
                continue
            record = json.loads(line)
            event = consume(entry, record)
            if event:
                events[event['id']] = event
            entry['offset'] = stream.tell()
    return list(events.values())


def read_updates(path, st, entry):
    """Parse new records for a rollout; replay from zero on a stale offset."""
    candidate = copy.deepcopy(entry)
    if not entry and st.st_mtime < time.time() - 86400:
        with _open_rollout_stream(path) as stream:
            first_line = stream.readline()
            if first_line:
                consume(candidate, json.loads(first_line))
        candidate['offset'] = st.st_size
        return candidate, []
    if _is_zst(path):
        candidate = {}
        events = read_tail(path, candidate)
        candidate['offset'] = st.st_size
        return candidate, events
    if st.st_size < candidate.get('offset', 0):
        candidate = {}  # truncated/replaced rollout: stable IDs absorb replay
    try:
        return candidate, read_tail(path, candidate)
    except (UnicodeDecodeError, json.JSONDecodeError):
        if not candidate.get('offset'):
            raise
        # Offsets written by an older watcher generation can point inside a
        # line; rewriting a rollout shifts boundaries the same way. Replay from
        # zero: stable event IDs make the repeated import idempotent.
        candidate = {}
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
        if event['duration'] > previous['duration'] + 1e-6:
            updated += 1
            writes.append(event)
    return writes, inserted, updated


def ensure_bucket(wait=False):
    attempts = 15 if wait else 1
    for attempt in range(attempts):
        try:
            request('buckets/' + BUCKET, {'client': 'aw-watcher-codex', 'type': 'codex.session',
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
    paths = discover_rollouts(include_archives=True)
    desired = {}
    skipped_subagents = no_tasks = synthetic = 0
    for i, path in enumerate(paths):
        entry = {}
        events = read_tail(path, entry)  # fail before any writes on malformed input
        synthetic += entry.get('synthetic_turns_skipped', 0)
        if entry.get('skip'):
            skipped_subagents += 1
        elif not events:
            no_tasks += 1
        for event in events:
            prior = desired.get(event['id'])
            if prior is not None:
                # A rollout can appear both in sessions and its archive.
                plan_backfill({event['id']: event}, {event['id']: prior})
            if prior is None or event['duration'] > prior['duration']:
                desired[event['id']] = event
        if (i + 1) % 200 == 0:
            log.info('backfill scanned %d/%d files', i + 1, len(paths))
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
    summary = {'dry_run': dry_run, 'files': len(paths),
               'subagent_files_excluded': skipped_subagents,
               'files_without_task_boundaries': no_tasks,
               'external_import_turn_occurrences_skipped': synthetic,
               'candidate_tasks': len(desired), 'existing_tasks': len(existing),
               'insert': inserted, 'extend': updated,
               'unchanged_or_newer': len(desired) - len(writes),
               'first_task': min((e['timestamp'] for e in desired.values()), default=None),
               'last_task': max((e['timestamp'] for e in desired.values()), default=None),
               'max_task_seconds': max((e['duration'] for e in desired.values()), default=0)}
    # These counts are task intervals, not user working hours. AFK/window
    # intersection and project attribution belong to the report builder.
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
    mode.add_argument('--backfill', action='store_true', help='import all retained task history, including archives')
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
    paths = []
    discovered_at = 0
    while not stop:
        failures = []
        changed = False
        if time.monotonic() - discovered_at >= 60 or not paths:
            paths = discover_rollouts()
            discovered_at = time.monotonic()
        for path in paths:
            try:
                st = path.stat()
            except FileNotFoundError:
                if state.pop(str(path), None) is not None:
                    changed = True
                continue
            entry = state.get(str(path), {})
            if entry.get('mtime_ns') == st.st_mtime_ns and entry.get('offset') == st.st_size:
                continue
            try:
                candidate, events = read_updates(path, st, entry)
                if events:
                    request('buckets/' + BUCKET + '/events', events)
                candidate['mtime_ns'] = st.st_mtime_ns
                state[str(path)] = candidate
                changed = True
            except Exception as exc:
                # Never move the committed offset past a failed POST or bad record.
                failures.append(path.name)
                log.error('%s: %s', path.name, exc)
        if changed:
            atomic_json(state_path, state)
        atomic_json(STATE / 'health.json', {'checked_at': time.time(), 'failures': failures,
                                          'files': len(paths),
                                          'session_roots': [str(root) for root in ROOTS]})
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
