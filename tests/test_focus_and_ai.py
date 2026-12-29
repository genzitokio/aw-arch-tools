import importlib.util
from datetime import date, datetime, timedelta, timezone
import json
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]

spec_daily = importlib.util.spec_from_file_location('daily', ROOT / 'daily/daily.py')
daily = importlib.util.module_from_spec(spec_daily)
spec_daily.loader.exec_module(daily)

spec_weekly = importlib.util.spec_from_file_location('weekly', ROOT / 'daily/weekly.py')
weekly = importlib.util.module_from_spec(spec_weekly)
spec_weekly.loader.exec_module(weekly)

spec_afk = importlib.util.spec_from_file_location(
    'aw_watcher_afk_input', ROOT / 'watchers/aw-watcher-afk-input/aw_watcher_afk_input.py'
)
try:
    afk_mod = importlib.util.module_from_spec(spec_afk)
    spec_afk.loader.exec_module(afk_mod)
except ModuleNotFoundError:
    afk_mod = None


@unittest.skipIf(afk_mod is None, 'requires evdev and aw_client venv')
class AfkInputBackdateTest(unittest.TestCase):
    def _make_watcher(self):
        sent = []

        class FakeClient:
            def heartbeat(self, bucket, event, pulsetime=0, queued=True):
                sent.append((event.timestamp, event.duration.total_seconds(), event.data['status'], pulsetime))

        return afk_mod.AfkInputWatcher(FakeClient()), sent

    def test_idle_transition_backdates_afk_without_overlapping_not_afk(self):
        watcher, sent = self._make_watcher()
        watcher.last_input_boottime = 900.0
        t0 = datetime(2026, 11, 29, 10, 0, 0, tzinfo=timezone.utc)

        # Before first real input (e.g. boot before login): stays afk, no phantom not-afk
        watcher.handle_tick(False, 950.0, t0 - timedelta(seconds=50))
        # Active tick at 1000.0
        watcher.handle_tick(True, 1000.0, t0)
        # 299s later: no trailing not-afk heartbeat emitted
        watcher.handle_tick(False, 1299.0, t0 + timedelta(seconds=299))
        # 300s later: transitions to afk and backdates by 300s to t0
        watcher.handle_tick(False, 1300.0, t0 + timedelta(seconds=300))
        # 305s later: still afk, extends from t0+305
        watcher.handle_tick(False, 1305.0, t0 + timedelta(seconds=305))
        # 310s later: user resumes input
        watcher.handle_tick(True, 1310.0, t0 + timedelta(seconds=310))

        self.assertEqual(sent, [
            (t0 - timedelta(seconds=50), 0.0, 'afk', afk_mod.HEARTBEAT_PULSETIME),
            (t0, 0.0, 'afk', afk_mod.HEARTBEAT_PULSETIME),
            (t0, 0.0, 'not-afk', afk_mod.ACTIVE_PULSETIME),
            (t0, 300.0, 'afk', afk_mod.HEARTBEAT_PULSETIME),
            (t0 + timedelta(seconds=305), 0.0, 'afk', afk_mod.HEARTBEAT_PULSETIME),
            (t0 + timedelta(seconds=310), 0.0, 'afk', afk_mod.HEARTBEAT_PULSETIME),
            (t0 + timedelta(seconds=310), 0.0, 'not-afk', afk_mod.ACTIVE_PULSETIME),
        ])

        # Verify daily.py still subtracts legacy overlapping backdated 300s cleanly
        day_s = datetime(2026, 11, 29, 9, 0, 0, tzinfo=timezone.utc)
        day_e = datetime(2026, 11, 29, 11, 0, 0, tzinfo=timezone.utc)
        inp_events = [
            {'timestamp': (t0 - timedelta(seconds=600)).isoformat(), 'duration': 900.0,
             'data': {'status': 'not-afk'}, '_afk_source': 'input'},
            {'timestamp': t0.isoformat(), 'duration': 310.0,
             'data': {'status': 'afk'}, '_afk_source': 'input'},
        ]
        active_iv = daily.build_not_afk_intervals(inp_events, day_s, day_e)
        total_active = sum((e - s).total_seconds() for s, e in active_iv)
        self.assertEqual(total_active, 600.0)

    def test_short_pause_bridges_via_active_pulsetime(self):
        watcher, sent = self._make_watcher()
        t0 = datetime(2026, 11, 29, 10, 0, 0, tzinfo=timezone.utc)

        watcher.handle_tick(True, 1000.0, t0)
        watcher.handle_tick(False, 1200.0, t0 + timedelta(seconds=200))
        watcher.handle_tick(True, 1250.0, t0 + timedelta(seconds=250))

        self.assertEqual(sent, [
            (t0, 0.0, 'afk', afk_mod.HEARTBEAT_PULSETIME),
            (t0, 0.0, 'not-afk', afk_mod.ACTIVE_PULSETIME),
            (t0 + timedelta(seconds=250), 0.0, 'not-afk', afk_mod.ACTIVE_PULSETIME),
        ])
        self.assertGreater(afk_mod.ACTIVE_PULSETIME, 250)

    def test_suspend_wake_with_immediate_input_records_afk_gap(self):
        watcher, sent = self._make_watcher()
        t0 = datetime(2026, 11, 29, 10, 0, 0, tzinfo=timezone.utc)

        watcher.handle_tick(True, 1000.0, t0)
        sent.clear()
        # Wake 1h later and immediately press a key on the first tick
        watcher.handle_tick(True, 4600.0, t0 + timedelta(seconds=3600))

        self.assertEqual(sent, [
            (t0, 3600.0, 'afk', afk_mod.HEARTBEAT_PULSETIME),
            (t0 + timedelta(seconds=3600), 0.0, 'not-afk', afk_mod.ACTIVE_PULSETIME),
        ])

    def test_suspend_while_already_idle_bridges_sleep_gap(self):
        watcher, sent = self._make_watcher()
        t0 = datetime(2026, 11, 29, 10, 0, 0, tzinfo=timezone.utc)

        watcher.handle_tick(False, 1000.0, t0)
        sent.clear()
        watcher.handle_tick(False, 8200.0, t0 + timedelta(seconds=7200))
        self.assertEqual(sent, [
            (t0, 7200.0, 'afk', afk_mod.HEARTBEAT_PULSETIME),
        ])


class FocusAndCategoriesTest(unittest.TestCase):
    def _ev(self, start, secs, data):
        return {'timestamp': start.isoformat(), 'duration': secs, 'data': data}

    def test_obsidian_wayland_and_tor_browser_classification(self):
        start = datetime(2026, 11, 29, 9, 0, 0, tzinfo=timezone.utc)
        wins = [
            self._ev(start, 60, {'app': 'md.obsidian.Obsidian', 'title': 'Notes'}),
            self._ev(start + timedelta(seconds=60), 60, {'app': 'Tor Browser', 'title': 'Tor'}),
        ]
        afk = [self._ev(start, 120, {'status': 'not-afk'})]
        out = daily.aggregate_proportional(wins, [], [], afk, start, start + timedelta(seconds=120))
        self.assertEqual(out['by_project'], {'obsidian': 60, 'Distraction': 60})
        self.assertEqual(out['productive_seconds'], 60)
        self.assertEqual(out['distraction_seconds'], 60)

    def test_chrome_localhost_title_file_url_and_case_insensitive_whitelist(self):
        with (patch.object(daily, 'CHROME_HOST_PROJECT', {'localhost:5173': 'alpha'}),
              patch.object(daily, 'CHROME_LOCALHOST_TITLE_PROJECT', [('beta-app', 'beta')]),
              patch.object(daily, 'CHROME_URL_PREFIX_PROJECT', [('https://github.com/org/alpha', 'alpha')]),
              patch.object(daily, 'DISTRACTION_DOMAINS', {'example.social'}),
              patch.object(daily, 'DISTRACTION_WHITELIST', ['Mail.Example.Social', 'set theory'])):
            self.assertEqual(daily.project_from_chrome('http://localhost:5173/app', 'Beta-App Dashboard'), 'beta')
            self.assertEqual(daily.project_from_chrome('http://localhost:5173/app', 'Alpha UI'), 'alpha')
            self.assertEqual(daily.project_from_chrome(f'file://{Path.home()}/gamma/doc.pdf', ''), 'gamma')
            self.assertEqual(daily.project_from_chrome('https://github.com/org/alpha/pull/1', ''), 'alpha')
            self.assertFalse(daily.is_distraction_url('https://mail.example.social/', 'Inbox'))
            self.assertTrue(daily.is_distraction_url('https://example.social/feed', 'Feed'))
            self.assertFalse(daily.is_distraction_url('https://example.social/video', 'Set Theory Lecture'))

    def test_switches_ignore_micro_glances_and_same_project_app_flips(self):
        start = datetime(2026, 11, 29, 9, 0, 0, tzinfo=timezone.utc)
        blocks = [
            {'start': start, 'end': start + timedelta(seconds=120), 'project': 'alpha',
             'app': 'com.microsoft.VSCode', 'title': 'a', 'host': '', 'distraction': False, 'seconds': 120.0},
            {'start': start + timedelta(seconds=120), 'end': start + timedelta(seconds=240), 'project': 'alpha',
             'app': 'kitty', 'title': 'agy', 'host': '', 'distraction': False, 'seconds': 120.0},
            {'start': start + timedelta(seconds=240), 'end': start + timedelta(seconds=248), 'project': 'beta',
             'app': 'google-chrome', 'title': 'b', 'host': 'b.com', 'distraction': False, 'seconds': 8.0},
            {'start': start + timedelta(seconds=248), 'end': start + timedelta(seconds=368), 'project': 'alpha',
             'app': 'com.microsoft.VSCode', 'title': 'a', 'host': '', 'distraction': False, 'seconds': 120.0},
        ]
        focus = daily.compute_focus_metrics(blocks, active_seconds=368, productive_seconds=368)
        self.assertEqual(focus['project_switches'], 0)
        self.assertEqual(focus['app_switches'], 2)

    def test_deep_work_switches_and_distraction_triggers(self):
        start = datetime(2026, 11, 29, 9, 0, 0, tzinfo=timezone.utc)
        blocks = [
            # 30m uninterrupted deep work on alpha (with a 10s benign detour inside)
            {'start': start, 'end': start + timedelta(minutes=15), 'project': 'alpha',
             'app': 'com.microsoft.VSCode', 'title': 'a', 'host': '', 'distraction': False, 'seconds': 900.0},
            {'start': start + timedelta(minutes=15), 'end': start + timedelta(minutes=15, seconds=10),
             'project': 'Other', 'app': 'kitty', 'title': 'zsh', 'host': '', 'distraction': False, 'seconds': 10.0},
            {'start': start + timedelta(minutes=15, seconds=10), 'end': start + timedelta(minutes=30, seconds=10),
             'project': 'alpha', 'app': 'com.microsoft.VSCode', 'title': 'a', 'host': '', 'distraction': False, 'seconds': 900.0},
            # Then distracted for 5m on youtube
            {'start': start + timedelta(minutes=30, seconds=10), 'end': start + timedelta(minutes=35, seconds=10),
             'project': 'Other', 'app': 'google-chrome', 'title': 'YT', 'host': 'www.youtube.com', 'distraction': True, 'seconds': 300.0},
        ]
        focus = daily.compute_focus_metrics(blocks, active_seconds=2110, productive_seconds=1810)
        self.assertEqual(focus['deep_work_seconds'], 1800)
        self.assertEqual(focus['deep_work_blocks_count'], 1)
        self.assertEqual(focus['longest_focus_seconds'], 1800)
        self.assertGreaterEqual(focus['focus_score'], 70)
        self.assertEqual(len(focus['distraction_triggers']), 1)
        self.assertEqual(focus['distraction_triggers'][0]['from'], 'alpha')
        self.assertEqual(focus['distraction_triggers'][0]['to'], 'www.youtube.com')
        self.assertEqual(focus['distraction_triggers'][0]['count'], 1)

    def test_clean_antigravity_prompt_strips_xml_wrapper(self):
        raw = '<USER_REQUEST>\nFix the tracking bug\n</USER_REQUEST>'
        self.assertEqual(daily._clean_antigravity_prompt(raw), 'Fix the tracking bug')

    def test_ai_usage_includes_subagents_and_tokens(self):
        with tempfile.TemporaryDirectory() as tmp:
            agy_root = Path(tmp) / 'agy'
            agy_root.mkdir()
            con = sqlite3.connect(agy_root / 'conversation_summaries.db')
            con.execute(
                'CREATE TABLE conversation_summaries ('
                'conversation_id TEXT PRIMARY KEY, workspace_uris TEXT, parent_conversation_id TEXT, nesting_depth INT)'
            )
            con.execute("INSERT INTO conversation_summaries VALUES ('r1', '[\"file:///work/alpha\"]', '', 0)")
            con.execute("INSERT INTO conversation_summaries VALUES ('s1', '[]', 'r1', 1)")
            con.commit()
            con.close()

            for cid, t0, t1, in_t, cache_t, out_t in [
                ('r1', '2026-11-29T10:00:00Z', '2026-11-29T10:02:00Z', 1000, 5000, 200),
                ('s1', '2026-11-29T10:00:30Z', '2026-11-29T10:01:30Z', 500, 2000, 100),
            ]:
                tp = agy_root / 'brain' / cid / '.system_generated' / 'logs' / 'transcript.jsonl'
                tp.parent.mkdir(parents=True, exist_ok=True)
                tp.write_text('\n'.join([
                    json.dumps({'step_index': 0, 'type': 'USER_INPUT', 'created_at': t0, 'content': 'hi'}),
                    json.dumps({'step_index': 1, 'type': 'PLANNER_RESPONSE', 'created_at': t1,
                                'model': 'model-x',
                                'input_tokens': in_t, 'cache_read_tokens': cache_t, 'output_tokens': out_t,
                                'tool_calls': [{'name': 'read_file'}]}),
                    json.dumps({'step_index': 2, 'type': 'PLANNER_RESPONSE', 'created_at': t1,
                                'model': 'model-x',
                                'input_tokens': 0, 'cache_read_tokens': 0, 'output_tokens': 0,
                                'tool_calls': []}),
                ]) + '\n')

            with (patch.object(daily, 'ANTIGRAVITY_HOMES', [agy_root]),
                  patch.object(daily, 'CODEX_HOMES', []),
                  patch.object(daily, 'CC_PROJECTS_DIRS', [])):
                usage = daily.ai_usage_for_day(date(2026, 11, 29), active_seconds=3600)

            self.assertEqual(usage['total_compute_seconds'], 180)
            self.assertEqual(usage['subagent_sessions'], 1)
            self.assertEqual(usage['tool_calls'], 2)
            self.assertEqual(usage['by_model']['model-x']['tool_calls'], 2)
            self.assertEqual(usage['input_tokens'], 1500)
            self.assertEqual(usage['cache_read_tokens'], 7000)
            self.assertEqual(usage['output_tokens'], 300)
            self.assertEqual(usage['total_tokens'], 8800)


if __name__ == '__main__':
    unittest.main()
