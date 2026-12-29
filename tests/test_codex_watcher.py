import importlib.util
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
import contextlib
import io

spec = importlib.util.spec_from_file_location('watcher', Path(__file__).resolve().parents[1] / 'watchers/aw-watcher-codex/aw_watcher_codex.py')
w = importlib.util.module_from_spec(spec)
spec.loader.exec_module(w)


def rec(kind, payload, sec=0):
    return {'type': kind, 'timestamp': f'2026-09-08T09:00:{sec:02d}Z', 'payload': payload}


def records():
    return [rec('session_meta', {'id': 's1', 'cwd': '/project', 'source': 'cli'}),
            rec('event_msg', {'type': 'task_started', 'turn_id': 't1'}),
            rec('response_item', {'type': 'message', 'content': 'private'}, 10),
            rec('event_msg', {'type': 'task_complete'}, 20)]


class CodexWatcherTest(unittest.TestCase):
    def test_task_boundary_and_no_private_content(self):
        state = {}
        out = [w.consume(state, r) for r in records()]
        self.assertEqual(out[-1]['duration'], 20)
        self.assertNotIn('private', json.dumps(out))
        self.assertNotIn('turn', state)
        self.assertIsNone(w.consume(state, rec('response_item', {}, 40)))

    def test_epoch_task_timestamps(self):
        state = {}
        items = records()
        items[1]['payload']['started_at'] = 1788858000
        items[-1]['payload']['completed_at'] = 1788858020
        for item in items:
            event = w.consume(state, item)
        self.assertEqual(event['duration'], 20)
        self.assertIsInstance(event['timestamp'], str)

    def test_import_wrapper_dates_do_not_create_month_long_activity(self):
        state = {}
        items = records()
        items[1]['payload'].update(turn_id='external-import-turn-1', started_at=1785867693)
        self.assertTrue(all(w.consume(state, item) is None for item in items))
        self.assertEqual(state['synthetic_turns_skipped'], 1)
        event = w.consume(state, rec('event_msg', {'type':'task_started','turn_id':'real'}, 30))
        self.assertEqual(event['duration'], 0)
        self.assertEqual(event['data']['turnId'], 'real')

    def test_subagents_excluded(self):
        state = {}
        items = records()
        items[0]['payload']['source'] = {'subagent': {'thread_spawn': {}}}
        self.assertTrue(all(w.consume(state, r) is None for r in items))

    def test_abort_and_parallel_sessions(self):
        states = [{}, {}]
        ids = []
        for i, state in enumerate(states):
            items = records()
            items[0]['payload']['id'] = f's{i}'
            items[-1]['payload']['type'] = 'turn_aborted'
            for r in items:
                event = w.consume(state, r)
            ids.append(event['id'])
            self.assertNotIn('turn', state)
        self.assertNotEqual(*ids)

    def test_partial_line_and_replay_have_same_id(self):
        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / 'rollout.jsonl'
            lines = [json.dumps(r).encode() + b'\n' for r in records()]
            p.write_bytes(b''.join(lines[:-1]) + lines[-1][:-1])
            state = {}
            first = w.read_tail(p, state)
            self.assertEqual(first[-1]['duration'], 10)
            self.assertEqual(state['offset'], len(b''.join(lines[:-1])))
            with p.open('ab') as f:
                f.write(b'\n')
            last = w.read_tail(p, state)
            replay = w.read_tail(p, {})
            self.assertEqual(last, replay)
            self.assertEqual(first[-1]['id'], last[-1]['id'])
            self.assertEqual(last[-1]['duration'], 20)


    def test_nul_filled_line_from_interrupted_write_is_skipped(self):
        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / 'rollout.jsonl'
            lines = [json.dumps(r).encode() + b'\n' for r in records()]
            p.write_bytes(b''.join(lines[:2]) + b'\x00' * 628 + b'\n' + b''.join(lines[2:]))
            st = p.stat()
            candidate, events = w.read_updates(p, st, {})
            self.assertEqual([e['duration'] for e in events], [20])
            self.assertEqual(candidate['offset'], st.st_size)

    def test_stale_misaligned_offset_replays_from_zero(self):
        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / 'rollout.jsonl'
            lines = [json.dumps(r).encode() + b'\n' for r in records()]
            p.write_bytes(b''.join(lines))
            st = p.stat()
            entry = {'offset': len(lines[0]) + 5}
            candidate, events = w.read_updates(p, st, entry)
            self.assertEqual([e['duration'] for e in events], [20])
            self.assertEqual(candidate['offset'], st.st_size)
            self.assertEqual(w.read_updates(p, st, candidate)[1], [])

    def test_new_old_file_is_seeded_even_with_existing_watcher_state(self):
        with tempfile.TemporaryDirectory() as td:
            path = Path(td)/'rollout.jsonl'
            path.write_text(''.join(json.dumps(item)+'\n' for item in records()))
            old = 1788858000
            w.os.utime(path, (old, old))
            candidate, events = w.read_updates(path, path.stat(), {})
            self.assertEqual(events, [])
            self.assertEqual(candidate['offset'], path.stat().st_size)


class BackfillPlanTest(unittest.TestCase):
    def event(self, duration=20, sid='s1'):
        return {'id': 42, 'timestamp': '2026-09-08T09:00:00Z',
                'duration': duration, 'data': {'sessionId': sid, 'turnId': 't1'}}

    def test_missing_then_repeat(self):
        event = self.event()
        writes, added, extended = w.plan_backfill({42:event}, {})
        self.assertEqual((added, extended), (1,0))
        self.assertEqual(w.plan_backfill({42:event}, {42:writes[0]}), ([],0,0))

    def test_never_shortens_newer_live_event(self):
        self.assertEqual(w.plan_backfill({42:self.event(10)}, {42:self.event(20)}), ([],0,0))
        writes,added,extended = w.plan_backfill({42:self.event(30)}, {42:self.event(20)})
        self.assertEqual((added,extended), (0,1))
        self.assertEqual(writes[0]['duration'],30)

    def test_rounding_does_not_trigger_extension(self):
        self.assertEqual(w.plan_backfill({42:self.event(20.00000000001)},
                                         {42:self.event(20)}), ([],0,0))

    def test_dry_run_does_not_write_or_create_bucket(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)/'sessions'
            root.mkdir()
            (root/'rollout.jsonl').write_text(''.join(json.dumps(r)+'\n' for r in records()))
            paths = []
            def readonly(path, data=None):
                self.assertIsNone(data)
                paths.append(path)
                return 0 if path.endswith('/count') else []
            with patch.object(w,'ROOTS',(root,)), patch.object(w,'request',side_effect=readonly), \
                 patch.object(w,'ensure_bucket') as create, contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(w.run_backfill(dry_run=True),0)
            create.assert_not_called()
            self.assertEqual(len(paths),2)

    def test_both_profiles_are_scanned_live_and_in_backfill(self):
        with tempfile.TemporaryDirectory() as td:
            homes = [Path(td)/'.codex', Path(td)/'.codex-alt']
            live = []
            for index, home in enumerate(homes):
                path = home/'sessions/2026/09/23'/f'rollout-{index}.jsonl'
                path.parent.mkdir(parents=True)
                items = records()
                items[0]['payload']['id'] = f's{index}'
                path.write_text(''.join(json.dumps(item)+'\n' for item in items))
                live.append(path)
            with patch.object(w, 'ROOTS', tuple(home/'sessions' for home in homes)):
                self.assertEqual(w.discover_rollouts(), sorted(live))
                with patch.object(w, 'request', side_effect=lambda path, data=None: 0 if path.endswith('/count') else []), \
                     contextlib.redirect_stdout(io.StringIO()) as output:
                    self.assertEqual(w.run_backfill(dry_run=True), 0)
            summary = json.loads(output.getvalue())
            self.assertEqual(summary['files'], 2)
            self.assertEqual(summary['candidate_tasks'], 2)

    def test_explicit_profile_roots_override_default(self):
        with patch.dict(w.os.environ, {'AW_CODEX_HOMES': '/tmp/first:/tmp/second'}, clear=True):
            self.assertEqual(w.session_roots(),
                             (Path('/tmp/first/sessions'), Path('/tmp/second/sessions')))

    def test_codex_home_does_not_hide_other_profiles(self):
        with patch.dict(w.os.environ, {'CODEX_HOME': '/tmp/third'}, clear=True):
            roots = w.session_roots()
        self.assertIn(Path.home()/'.codex/sessions', roots)
        self.assertIn(Path.home()/'.codex-alt/sessions', roots)
        self.assertIn(Path('/tmp/third/sessions'), roots)

    def test_identity_collision_is_rejected(self):
        with self.assertRaises(ValueError):
            w.plan_backfill({42:self.event(sid='different')}, {42:self.event()})

    def test_unclosed_turn_idle_gap_is_capped(self):
        state = {}
        w.consume(state, rec('session_meta', {'id': 's1', 'cwd': '/project', 'source': 'cli'}))
        e1 = w.consume(state, rec('event_msg', {'type': 'task_started', 'turn_id': 't1'}, 0))
        e2 = w.consume(state, rec('response_item', {'type': 'message'}, 20))
        late = {'type': 'response_item', 'timestamp': '2026-09-08T11:05:00Z', 'payload': {'type': 'message'}}
        e3 = w.consume(state, late)
        self.assertEqual(e1['duration'], 0)
        self.assertEqual(e2['duration'], 20)
        self.assertIsNone(e3)
        self.assertNotIn('turn', state)

    def test_zst_rollout_read_and_discovery(self):
        if w._stdlib_zstd is None:
            self.skipTest('stdlib compression.zstd not available')
        with tempfile.TemporaryDirectory() as td:
            root = Path(td) / 'sessions'
            day_dir = root / '2026' / '12' / '15'
            day_dir.mkdir(parents=True)
            zpath = day_dir / 'rollout-1.jsonl.zst'
            raw = b''.join(json.dumps(r).encode() + b'\n' for r in records())
            zpath.write_bytes(w._stdlib_zstd.compress(raw))
            with patch.object(w, 'ROOTS', (root,)):
                self.assertEqual(w.discover_rollouts(), [zpath])
            events = w.read_tail(zpath, {})
            self.assertEqual([e['duration'] for e in events], [20])


if __name__ == '__main__':
    unittest.main()
