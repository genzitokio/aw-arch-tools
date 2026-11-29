"""Run with the aw-watcher-git venv; no real AW service is contacted."""
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
import json
import os

try:
    from aw_watcher_git import watcher, git_utils
except ImportError:
    watcher = None


@unittest.skipIf(watcher is None, 'requires aw-watcher-git venv')
class GitDiscoveryTest(unittest.TestCase):
    def test_discovery_refreshes_without_restart(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            for name in ['one', 'two', '.hidden']:
                (root/name/'.git').mkdir(parents=True)
            self.assertEqual(set(git_utils.find_git_repos(td)), {str(root/'one'), str(root/'two')})
            cfg = {'directories':[td], 'poll_time':.01, 'pulsetime':300,
                   'ignore_dirs':['node_modules'], 'window_crossref':False}
            class Client:
                def __init__(self, *a, **k):pass
                def get_info(self):return {}
                def create_bucket(self,*a,**k):pass
                def heartbeat(self,*a,**k):pass
            scans = [[str(root/'one')], [str(root/'two')]]
            def discover(_):
                return scans.pop(0) if scans else [str(root/'two')]
            with patch.object(watcher,'load_config',return_value=cfg), \
                 patch('aw_client.ActivityWatchClient',Client), \
                 patch.object(watcher,'find_git_repos',side_effect=discover), \
                 patch.dict(os.environ,{'XDG_RUNTIME_DIR':td}):
                instance = watcher.GitActivityWatcher()
                # Advance only the discovery clock; the real inotify observer
                # still schedules and unschedules temporary directories.
                clock=iter([0,301,301])
                def stop(_):instance._running=False
                with patch.object(watcher.time,'monotonic',side_effect=lambda:next(clock,301)), \
                     patch.object(watcher.time,'sleep',side_effect=stop):
                    instance.run()
            status=json.loads((root/f'aw-watcher-git-{os.getuid()}.json').read_text())
            self.assertEqual(status['repos'],[str(root/'two')])


if __name__ == '__main__':unittest.main()
