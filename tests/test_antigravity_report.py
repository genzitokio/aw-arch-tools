import importlib.util
import json
import sqlite3
import tempfile
from datetime import datetime, timedelta, timezone
from pathlib import Path
import unittest
from unittest.mock import patch

spec = importlib.util.spec_from_file_location('daily', Path(__file__).resolve().parents[1] / 'daily/daily.py')
r = importlib.util.module_from_spec(spec)
spec.loader.exec_module(r)


class AntigravityAndVSCodeReportTest(unittest.TestCase):
    def _event(self, start, seconds, data):
        return {'timestamp': start.isoformat(), 'duration': seconds, 'data': data}

    def test_vscode_wayland_app_id_uses_title_project(self):
        start = datetime(2026, 11, 29, 9, tzinfo=timezone.utc)
        win = self._event(start, 60, {'app': 'com.microsoft.VSCode', 'title': 'alpha - Visual Studio Code'})
        afk = self._event(start, 60, {'status': 'not-afk'})
        out = r.aggregate_proportional([win], [], [], [afk], start, start + timedelta(seconds=60))
        self.assertEqual(out['by_project'], {'alpha': 60})

    def test_agy_terminal_exact_and_reading_tail(self):
        start = datetime(2026, 11, 29, 9, tzinfo=timezone.utc)
        # 20s active turn followed by 40s reading response in [kitty] agy
        win = self._event(start, 60, {'app': 'kitty', 'title': 'agy'})
        task = self._event(start, 20, {'sessionId': 's1', 'instance': 'antigravity',
                                       'cwd': str(Path.home() / 'alpha')})
        afk = self._event(start, 60, {'status': 'not-afk'})
        out = r.aggregate_proportional([win], [], [task], [afk], start, start + timedelta(seconds=60))
        self.assertEqual(out['by_project'], {'alpha': 60})

    def test_agy_tail_does_not_claim_plain_terminal_or_browser(self):
        start = datetime(2026, 11, 29, 9, tzinfo=timezone.utc)
        task = self._event(start, 20, {'sessionId': 's1', 'instance': 'antigravity',
                                       'cwd': str(Path.home() / 'alpha')})
        afk = self._event(start, 60, {'status': 'not-afk'})
        # Plain kitty (title != agy) only gets the 20s exact turn, not the 40s tail
        plain_kitty = self._event(start, 60, {'app': 'kitty', 'title': 'zsh'})
        out_k = r.aggregate_proportional([plain_kitty], [], [task], [afk], start, start + timedelta(seconds=60))
        self.assertEqual(out_k['by_project'], {'alpha': 20, 'Other': 40})

        # Chrome never gets claimed by background Antigravity task
        chrome = self._event(start, 60, {'app': 'google-chrome', 'title': 'Docs'})
        out_c = r.aggregate_proportional([chrome], [], [task], [afk], start, start + timedelta(seconds=60))
        self.assertEqual(out_c['by_project'], {'Other': 60})

    def test_parallel_antigravity_projects_stay_other(self):
        start = datetime(2026, 11, 29, 9, tzinfo=timezone.utc)
        win = self._event(start, 60, {'app': 'kitty', 'title': 'agy'})
        tasks = [
            self._event(start, 20, {'sessionId': 's1', 'instance': 'antigravity', 'cwd': str(Path.home() / 'alpha')}),
            self._event(start, 20, {'sessionId': 's2', 'instance': 'antigravity', 'cwd': str(Path.home() / 'beta')}),
        ]
        afk = self._event(start, 60, {'status': 'not-afk'})
        out = r.aggregate_proportional([win], [], tasks, [afk], start, start + timedelta(seconds=60))
        self.assertEqual(out['by_project'], {'Other': 60})

    def test_workflow_non_top_level_excluded_from_intents_and_marked_subagent_in_ai_usage(self):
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
            proj_uri = f'["file://{Path.home()}/alpha"]'
            con.executemany(
                'INSERT INTO conversation_summaries VALUES (?, ?, ?, ?, ?, ?)',
                [
                    ('top-1', proj_uri, '', 0, 0, ''),
                    ('wf-1', '[]', '', 0, 1, 'top-1'),
                ],
            )
            con.commit()
            con.close()

            day = datetime.now(r.LOCAL_TZ).date()
            ts0 = datetime.combine(day, datetime.min.time(), tzinfo=r.LOCAL_TZ) + timedelta(hours=10)
            ts1 = ts0 + timedelta(seconds=30)
            for cid, prompt in [('top-1', 'real user task'), ('wf-1', 'workflow worker prompt')]:
                tp = root / 'brain' / cid / '.system_generated' / 'logs' / 'transcript.jsonl'
                tp.parent.mkdir(parents=True, exist_ok=True)
                tp.write_text(
                    json.dumps({'type': 'USER_INPUT', 'created_at': ts0.isoformat(), 'content': prompt}) + '\n'
                    + json.dumps({'type': 'PLANNER_RESPONSE', 'created_at': ts1.isoformat(), 'tool_calls': [], 'output_tokens': 100}) + '\n'
                )

            with patch.object(r, 'ANTIGRAVITY_HOMES', [root]), patch.object(r, 'CODEX_HOMES', []), patch.object(r, 'CC_PROJECTS_DIRS', []):
                sessions = r.antigravity_sessions_for_day(day)
                self.assertEqual([s['session_id'] for s in sessions], ['top-1'])
                usage = r.ai_usage_for_day(day, active_seconds=600)
                self.assertEqual(usage['subagent_sessions'], 1)
                self.assertEqual(usage['by_agent']['antigravity']['sessions'], 2)
                self.assertIn('alpha', usage['by_project'])

    def test_antigravity_kitty_title_lookup_resolves_parallel_agents(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            db = root / 'conversation_summaries.db'
            con = sqlite3.connect(db)
            con.execute(
                'CREATE TABLE conversation_summaries ('
                'conversation_id TEXT PRIMARY KEY, title TEXT, workspace_uris TEXT, last_modified_time TEXT)'
            )
            con.execute(
                'INSERT INTO conversation_summaries VALUES (?, ?, ?, ?)',
                ('c1', 'Fix telemetry pipeline', f'["file://{Path.home()}/alpha"]', '2026-12-29T10:00:00Z'),
            )
            con.commit()
            con.close()

            start = datetime(2026, 12, 29, 9, tzinfo=timezone.utc)
            wins = [
                self._event(start, 30, {'app': 'kitty', 'title': 'Antigravity CLI · Fix telemetry pipeline'}),
                self._event(start + timedelta(seconds=30), 30, {'app': 'kitty', 'title': '⚑ 1 needs you · Antigravity CLI · Fix telemetry pipe…'}),
            ]
            tasks = [
                self._event(start, 60, {'sessionId': 's1', 'instance': 'antigravity', 'cwd': str(Path.home() / 'alpha')}),
                self._event(start, 60, {'sessionId': 's2', 'instance': 'antigravity', 'cwd': str(Path.home() / 'beta')}),
            ]
            afk = [self._event(start, 60, {'status': 'not-afk'})]
            with patch.object(r, 'ANTIGRAVITY_HOMES', [root]):
                out = r.aggregate_proportional(wins, [], tasks, afk, start, start + timedelta(seconds=60))
            self.assertEqual(out['by_project'], {'alpha': 60})


if __name__ == '__main__':
    unittest.main()
