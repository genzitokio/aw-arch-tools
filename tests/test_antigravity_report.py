import importlib.util
from datetime import datetime, timedelta, timezone
from pathlib import Path
import unittest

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


if __name__ == '__main__':
    unittest.main()
