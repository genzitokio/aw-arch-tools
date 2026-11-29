import importlib.util
from pathlib import Path
from datetime import datetime, timedelta, timezone
import unittest
from unittest.mock import patch
import urllib.error

spec = importlib.util.spec_from_file_location('daily', Path(__file__).resolve().parents[1] / 'daily/daily.py')
r = importlib.util.module_from_spec(spec)
spec.loader.exec_module(r)


class CodexReportTest(unittest.TestCase):
    def result(self, app='kitty', projects=('alpha',), title='terminal'):
        start = datetime(2026, 9, 8, 9, tzinfo=timezone.utc)
        def event(data):
            return {'timestamp': start.isoformat(), 'duration': 60, 'data': data}
        tasks = [event({'sessionId': p, 'instance': 'codex', 'cwd': str(Path.home()/p)}) for p in projects]
        return r.aggregate_proportional([event({'app': app, 'title': title})], [], tasks,
                   [event({'status':'not-afk'})], start, start+timedelta(seconds=60))

    def test_terminal_project(self):
        out = self.result()
        self.assertEqual(out['by_project'], {'alpha':60})
        self.assertEqual(out['active_seconds'], 60)

    def test_background_task_does_not_claim_browser(self):
        self.assertEqual(self.result(app='google-chrome')['by_project'], {'Other':60})

    def test_parallel_tasks_do_not_guess_project(self):
        self.assertEqual(self.result(projects=('alpha','beta'))['by_project'], {'Other':60})
        self.assertEqual(self.result(projects=('alpha','beta'),title='alpha')['by_project'], {'alpha':60})

    def test_editor_project_remains_authoritative(self):
        self.assertEqual(self.result(app='code',title='file.py - beta - Visual Studio Code')['by_project'], {'beta':60})

    def test_short_task_does_not_claim_entire_window(self):
        start = datetime(2026,9,8,9,tzinfo=timezone.utc)
        def event(data, seconds):
            return {'timestamp': start.isoformat(), 'duration':seconds, 'data':data}
        result = r.aggregate_proportional(
            [event({'app':'com.mitchellh.ghostty','title':'terminal'},60)], [],
            [event({'sessionId':'s1','instance':'codex','cwd':str(Path.home()/'alpha')},20)],
            [event({'status':'not-afk'},60)],start,start+timedelta(seconds=60))
        self.assertEqual(result['active_seconds'],60)
        self.assertEqual(result['by_project'],{'alpha':20,'Other':40})

    def test_splitting_preserves_subsecond_active_fragments(self):
        start = datetime(2026,9,8,9,tzinfo=timezone.utc)
        window={'timestamp':start.isoformat(),'duration':60,'data':{'app':'kitty','title':'terminal'}}
        afk=dict(window,data={'status':'not-afk'})
        tasks=[{'timestamp':(start+timedelta(seconds=i)).isoformat(),'duration':.4,
                'data':{'sessionId':str(i),'instance':'codex','cwd':str(Path.home()/'alpha')}} for i in range(10)]
        result=r.aggregate_proportional([window],[],tasks,[afk],start,start+timedelta(seconds=60))
        self.assertEqual(result['active_seconds'],60)

    def test_server_failure_is_not_empty_report(self):
        now=datetime.now(timezone.utc)
        with patch.object(r.urllib.request,'urlopen',side_effect=urllib.error.URLError('offline')):
            with self.assertRaises(RuntimeError):r.fetch_events(r.WINDOW,now,now)


if __name__ == '__main__':unittest.main()
