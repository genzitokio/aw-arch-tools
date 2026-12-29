import importlib.util
import io
import json
import os
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import patch
import urllib.error

spec = importlib.util.spec_from_file_location(
    'aw_watcher_antigravity',
    Path(__file__).resolve().parents[1] / 'watchers/aw-watcher-antigravity/aw_watcher_antigravity.py',
)
w = importlib.util.module_from_spec(spec)
spec.loader.exec_module(w)


def _create_db(root: Path, rows: list[tuple]):
    db = root / 'conversation_summaries.db'
    con = sqlite3.connect(db)
    con.execute(
        'CREATE TABLE conversation_summaries ('
        'conversation_id TEXT PRIMARY KEY, '
        'workspace_uris TEXT NOT NULL DEFAULT "[]", '
        'parent_conversation_id TEXT NOT NULL DEFAULT "", '
        'nesting_depth INTEGER NOT NULL DEFAULT 0)'
    )
    con.executemany(
        'INSERT INTO conversation_summaries '
        '(conversation_id, workspace_uris, parent_conversation_id, nesting_depth) '
        'VALUES (?, ?, ?, ?)',
        rows,
    )
    con.commit()
    con.close()


def _write_transcript(root: Path, cid: str, records: list[dict]) -> Path:
    path = root / 'brain' / cid / '.system_generated' / 'logs' / 'transcript.jsonl'
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(''.join(json.dumps(r) + '\n' for r in records))
    return path


class AntigravityWatcherTest(unittest.TestCase):
    def test_turn_boundaries_and_no_private_content(self):
        entry = {}
        w.seed_entry_meta(entry, 'c1', {'cwd': '/work/u/proj', 'skip': False})
        records = [
            {'step_index': 0, 'type': 'USER_INPUT', 'created_at': '2026-11-29T10:00:00Z', 'content': 'TOP SECRET'},
            {'step_index': 1, 'type': 'PLANNER_RESPONSE', 'created_at': '2026-11-29T10:00:05Z',
             'thinking': 'PRIVATE', 'tool_calls': [{'name': 'run_command'}]},
            {'step_index': 2, 'type': 'GENERIC', 'created_at': '2026-11-29T10:00:20Z', 'content': 'TOOL OUT'},
            {'step_index': 3, 'type': 'PLANNER_RESPONSE', 'created_at': '2026-11-29T10:00:45Z',
             'content': 'FINAL ANSWER', 'tool_calls': []},
            # Wakeup 15 min later must start a separate turn, not bridge 15 min of idle.
            {'step_index': 4, 'type': 'SYSTEM_MESSAGE', 'created_at': '2026-11-29T10:15:45Z', 'content': 'WAKEUP'},
            {'step_index': 5, 'type': 'PLANNER_RESPONSE', 'created_at': '2026-11-29T10:16:00Z', 'tool_calls': []},
        ]
        events = {}
        for rec in records:
            ev = w.consume(entry, rec)
            if ev:
                events[ev['id']] = ev

        ordered = sorted(events.values(), key=lambda e: e['timestamp'])
        self.assertEqual(len(ordered), 2)
        self.assertEqual(ordered[0]['duration'], 45.0)
        self.assertEqual(ordered[1]['duration'], 15.0)
        blob = json.dumps(ordered)
        for secret in ('TOP SECRET', 'PRIVATE', 'TOOL OUT', 'FINAL ANSWER', 'WAKEUP'):
            self.assertNotIn(secret, blob)
        self.assertEqual(set(ordered[0]['data']), {'sessionId', 'turnId', 'cwd', 'instance'})
        self.assertEqual(ordered[0]['data']['instance'], 'antigravity')

    def test_rewind_and_out_of_order_timestamps_do_not_fail_or_collide(self):
        entry = {}
        w.seed_entry_meta(entry, 'c-rewind', {'cwd': '/work/u/proj', 'skip': False})
        records = [
            {'step_index': 10, 'type': 'USER_INPUT', 'created_at': '2026-11-29T10:00:00Z'},
            {'step_index': 11, 'type': 'PLANNER_RESPONSE', 'created_at': '2026-11-29T10:00:10Z', 'tool_calls': []},
            # Rewind reuses step_index 10 at a later timestamp
            {'step_index': 10, 'type': 'USER_INPUT', 'created_at': '2026-11-29T10:05:00Z'},
            # Late-flushed step from before 10:05:00 must be ignored safely
            {'step_index': 9, 'type': 'PLANNER_RESPONSE', 'created_at': '2026-11-29T10:01:00Z', 'tool_calls': [{'name': 'x'}]},
            {'step_index': 11, 'type': 'PLANNER_RESPONSE', 'created_at': '2026-11-29T10:05:25Z', 'tool_calls': []},
        ]
        events = {}
        for rec in records:
            ev = w.consume(entry, rec)
            if ev:
                events[ev['id']] = ev
        ordered = sorted(events.values(), key=lambda e: e['timestamp'])
        self.assertEqual(len(ordered), 2)
        self.assertEqual(ordered[0]['duration'], 10.0)
        self.assertEqual(ordered[1]['duration'], 25.0)
        self.assertNotEqual(ordered[0]['id'], ordered[1]['id'])

    def test_subagents_excluded_and_workspace_fallback(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _create_db(root, [
                ('root-1', '["file:///work/u/my%20repo"]', '', 0),
                ('root-empty', '[]', '', 0),
                ('sub-1', '["file:///work/u/my%20repo"]', 'root-1', 1),
            ])
            (root / 'history.jsonl').write_text(
                json.dumps({'conversationId': 'root-empty', 'workspace': '/work/u/from-history'}) + '\n'
            )
            meta = w.load_root_metadata(root)
            self.assertEqual(meta['root-1']['cwd'], '/work/u/my repo')
            self.assertFalse(meta['root-1']['skip'])
            self.assertEqual(meta['root-empty']['cwd'], '/work/u/from-history')
            self.assertFalse(meta['root-empty']['skip'])
            self.assertTrue(meta['sub-1']['skip'])

    def test_workflow_non_top_level_and_spawner_excluded(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            db = root / 'conversation_summaries.db'
            con = sqlite3.connect(db)
            con.execute(
                'CREATE TABLE conversation_summaries ('
                'conversation_id TEXT PRIMARY KEY, '
                'workspace_uris TEXT NOT NULL DEFAULT "[]", '
                'parent_conversation_id TEXT NOT NULL DEFAULT "", '
                'nesting_depth INTEGER NOT NULL DEFAULT 0, '
                'non_top_level NUMERIC NOT NULL DEFAULT 0, '
                'spawner_conversation_id TEXT NOT NULL DEFAULT "")'
            )
            con.executemany(
                'INSERT INTO conversation_summaries VALUES (?, ?, ?, ?, ?, ?)',
                [
                    ('top-1', '["file:///work/u/proj"]', '', 0, 0, ''),
                    ('wf-ntl', '["file:///work/u/proj"]', '', 0, 1, ''),
                    ('wf-spawner', '["file:///work/u/proj"]', '', 0, 0, 'top-1'),
                ],
            )
            con.commit()
            con.close()
            meta = w.load_root_metadata(root)
            self.assertFalse(meta['top-1']['skip'])
            self.assertTrue(meta['wf-ntl']['skip'])
            self.assertTrue(meta['wf-spawner']['skip'])

    def test_partial_line_and_replay_have_same_id(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / 'transcript.jsonl'
            l1 = json.dumps({'step_index': 0, 'type': 'USER_INPUT', 'created_at': '2026-11-29T10:00:00Z'})
            l2 = json.dumps({'step_index': 1, 'type': 'PLANNER_RESPONSE', 'created_at': '2026-11-29T10:00:30Z', 'tool_calls': []})
            path.write_text(l1 + '\n' + l2[:20])
            entry = {}
            w.seed_entry_meta(entry, 'c-part', {'cwd': '/work/u/p', 'skip': False})
            first = w.read_tail(path, entry)
            self.assertEqual(len(first), 1)
            self.assertEqual(first[0]['duration'], 0.0)
            path.write_text(l1 + '\n' + l2 + '\n')
            second = w.read_tail(path, entry)
            self.assertEqual(len(second), 1)
            self.assertEqual(second[0]['id'], first[0]['id'])
            self.assertEqual(second[0]['duration'], 30.0)

    def test_dry_run_backfill_does_not_write_or_create_bucket(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _create_db(root, [
                ('root-1', '["file:///work/u/alpha"]', '', 0),
                ('sub-1', '["file:///work/u/alpha"]', 'root-1', 1),
            ])
            _write_transcript(root, 'root-1', [
                {'step_index': 0, 'type': 'USER_INPUT', 'created_at': '2026-11-29T10:00:00Z'},
                {'step_index': 1, 'type': 'PLANNER_RESPONSE', 'created_at': '2026-11-29T10:00:40Z', 'tool_calls': []},
            ])
            _write_transcript(root, 'sub-1', [
                {'step_index': 0, 'type': 'USER_INPUT', 'created_at': '2026-11-29T10:00:05Z'},
                {'step_index': 1, 'type': 'PLANNER_RESPONSE', 'created_at': '2026-11-29T10:00:25Z', 'tool_calls': []},
            ])
            calls = []

            def fake_request(path, data=None):
                calls.append((path, data))
                if data is not None:
                    raise AssertionError('dry-run must not write')
                raise urllib.error.HTTPError('http://x', 404, 'Not Found', {}, None)

            with patch.object(w, 'ROOTS', (root,)), patch.object(w, 'request', side_effect=fake_request):
                buf = io.StringIO()
                with patch('sys.stdout', buf):
                    rc = w.run_backfill(dry_run=True)
            self.assertEqual(rc, 0)
            summary = json.loads(buf.getvalue())
            self.assertTrue(summary['dry_run'])
            self.assertEqual(summary['files'], 2)
            self.assertEqual(summary['subagent_files_excluded'], 1)
            self.assertEqual(summary['candidate_tasks'], 1)
            self.assertEqual(summary['insert'], 1)
            self.assertTrue(all(data is None for _, data in calls))

    def test_plan_backfill_never_shortens_and_rejects_collision(self):
        ev = {'id': 1, 'timestamp': '2026-11-29T10:00:00+00:00', 'duration': 20.0,
              'data': {'sessionId': 's1', 'turnId': '0:t', 'cwd': '/work/u/a', 'instance': 'antigravity'}}
        newer = dict(ev, duration=50.0)
        writes, ins, upd = w.plan_backfill({1: ev}, {1: newer})
        self.assertEqual((writes, ins, upd), ([], 0, 0))

        # Backfilling missing cwd into existing event updates it
        no_cwd = dict(ev, data=dict(ev['data'], cwd=''))
        writes, ins, upd = w.plan_backfill({1: ev}, {1: no_cwd})
        self.assertEqual((len(writes), ins, upd), (1, 0, 1))

        # Identity collision raises
        other = dict(ev, data=dict(ev['data'], sessionId='s2'))
        with self.assertRaises(ValueError):
            w.plan_backfill({1: ev}, {1: other})


if __name__ == '__main__':
    unittest.main()
