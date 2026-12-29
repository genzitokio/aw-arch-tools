"""Accounting checks for window samples and Git worktrees."""

import importlib.util
import os
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch


ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "reports/daily.py"
if not SCRIPT.exists():
    SCRIPT = ROOT / "daily/daily.py"
spec = importlib.util.spec_from_file_location("daily_window_test", SCRIPT)
report = importlib.util.module_from_spec(spec)
spec.loader.exec_module(report)


class WindowAccountingTest(unittest.TestCase):
    def setUp(self):
        self.start = datetime(2026, 9, 22, 10, tzinfo=timezone.utc)

    def event(self, second, duration, data):
        return {
            "timestamp": (self.start + timedelta(seconds=second)).isoformat(),
            "duration": duration,
            "data": data,
        }

    def test_short_title_changes_count_once_and_long_gap_stays_unknown(self):
        windows = [
            self.event(0, 0, {"app": "code", "title": "[ . ] Task - alpha - Visual Studio Code"}),
            self.event(1, 0, {"app": "code", "title": "[ ! ] Task - alpha - Visual Studio Code"}),
            self.event(2, 4, {"app": "code", "title": "alpha - Visual Studio Code"}),
            self.event(20, 5, {"app": "google-chrome", "title": "browser"}),
        ]
        afk = [self.event(0, 25, {"status": "not-afk"})]
        result = report.aggregate_proportional(
            windows, [], [], afk, self.start, self.start + timedelta(seconds=25)
        )
        self.assertEqual(result["active_seconds"], 11)
        self.assertEqual(result["total_active_seconds"], 25)
        self.assertEqual(result["unattributed_seconds"], 14)
        self.assertEqual(result["longest_gap_seconds"], 14)
        self.assertEqual(result["by_project"], {"alpha": 6, "Other": 5})

    def test_bridged_time_is_limited_by_not_afk(self):
        windows = [
            self.event(0, 0, {"app": "code", "title": "alpha - Visual Studio Code"}),
            self.event(1, 4, {"app": "code", "title": "alpha - Visual Studio Code"}),
        ]
        afk = [self.event(0, 3, {"status": "not-afk"})]
        result = report.aggregate_proportional(
            windows, [], [], afk, self.start, self.start + timedelta(seconds=5)
        )
        self.assertEqual(result["active_seconds"], 3)
        self.assertEqual(result["total_active_seconds"], 3)
        self.assertEqual(result["unattributed_seconds"], 0)

    def test_afk_disagreement_counts_only_explicit_opposite_status(self):
        windows = [self.event(0, 60, {"app": "code", "title": "alpha - Visual Studio Code"})]
        afk = [
            dict(self.event(0, 40, {"status": "not-afk"}), _afk_source="awatcher"),
            dict(self.event(40, 20, {"status": "afk"}), _afk_source="awatcher"),
            dict(self.event(10, 20, {"status": "afk"}), _afk_source="input"),
            dict(self.event(30, 30, {"status": "not-afk"}), _afk_source="input"),
        ]
        result = report.aggregate_proportional(
            windows, [], [], afk, self.start, self.start + timedelta(seconds=60)
        )
        self.assertEqual(result["total_active_seconds"], 40)
        self.assertEqual(result["active_seconds"], 40)
        self.assertEqual(result["afk_seconds"], 20)
        self.assertEqual(result["aw_active_input_afk_seconds"], 20)
        self.assertEqual(result["input_active_aw_afk_seconds"], 20)
        self.assertTrue(result["has_both_afk_sources"])

        result = report.aggregate_proportional(
            windows, [], [], afk[:2], self.start, self.start + timedelta(seconds=60)
        )
        self.assertFalse(result["has_both_afk_sources"])
        self.assertEqual(result["total_active_seconds"], 40)
        self.assertEqual(result["aw_active_input_afk_seconds"], 0)
        self.assertEqual(result["input_active_aw_afk_seconds"], 0)

    def test_explicit_input_afk_wins_over_overlapping_input_activity(self):
        windows = [self.event(0, 60, {"app": "code", "title": "alpha - Visual Studio Code"})]
        afk = [
            dict(self.event(0, 60, {"status": "not-afk"}), _afk_source="awatcher"),
            dict(self.event(0, 60, {"status": "not-afk"}), _afk_source="input"),
            dict(self.event(20, 20, {"status": "afk"}), _afk_source="input"),
        ]
        result = report.aggregate_proportional(
            windows, [], [], afk, self.start, self.start + timedelta(seconds=60)
        )
        self.assertEqual(result["total_active_seconds"], 40)
        self.assertEqual(result["afk_seconds"], 20)

    def test_afk_conflicts_ignore_self_overlapping_backdated_tails(self):
        windows = [self.event(0, 60, {"app": "code", "title": "alpha - Visual Studio Code"})]
        afk = [
            dict(self.event(0, 30, {"status": "not-afk"}), _afk_source="awatcher"),
            dict(self.event(30, 30, {"status": "afk"}), _afk_source="awatcher"),
            dict(self.event(0, 50, {"status": "not-afk"}), _afk_source="input"),
            dict(self.event(30, 30, {"status": "afk"}), _afk_source="input"),
        ]
        result = report.aggregate_proportional(
            windows, [], [], afk, self.start, self.start + timedelta(seconds=60)
        )
        self.assertEqual(result["total_active_seconds"], 30)
        self.assertEqual(result["afk_seconds"], 30)
        self.assertEqual(result["aw_active_input_afk_seconds"], 0)
        self.assertEqual(result["input_active_aw_afk_seconds"], 0)

    def test_relocated_projects_and_worktree_share_project_name(self):
        home = str(Path.home())
        self.assertEqual(report.project_from_cwd(home + "/Projects/alpha"), "alpha")
        with patch.object(
            report,
            "CWD_CONTAINERS",
            report.CWD_CONTAINERS | {"Projects/nested"},
        ):
            self.assertEqual(
                report.project_from_cwd(home + "/Projects/nested/beta"),
                "beta",
            )
        self.assertEqual(
            report.project_from_cwd(home + "/worktrees/work-app/feature-branch"),
            "work-app",
        )
        with patch.object(report, "WORKTREE_PROJECTS", {"feature-branch": "work-app"}):
            self.assertEqual(
                report.project_from_vscode_title("feature-branch - Visual Studio Code"),
                "work-app",
            )

    def test_stale_browser_tab_does_not_claim_time_before_next_event(self):
        windows = [
            self.event(240, 60, {"app": "google-chrome", "title": "browser"}),
            self.event(600, 60, {"app": "google-chrome", "title": "browser"}),
            self.event(1200, 60, {"app": "google-chrome", "title": "browser"}),
        ]
        chrome = [
            self.event(0, 0, {"url": "https://first.example/page", "title": "First"}),
            self.event(1200, 0, {"url": "https://second.example/page", "title": "Second"}),
        ]
        afk = [self.event(0, 1260, {"status": "not-afk"})]
        result = report.aggregate_proportional(
            windows, chrome, [], afk, self.start, self.start + timedelta(seconds=1260)
        )
        self.assertEqual(result["by_domain"], {"first.example": 60, "second.example": 60})

    def test_chrome_tab_changes_and_newtab_split_one_window(self):
        windows = [self.event(0, 900, {"app": "google-chrome", "title": "browser"})]
        chrome = [
            self.event(0, 0, {"url": "https://first.example", "title": "First"}),
            self.event(200, 0, {"url": "https://second.example", "title": "Second"}),
            self.event(400, 0, {"url": "chrome://newtab/", "title": "New tab"}),
            self.event(700, 0, {"url": "https://third.example", "title": "Third"}),
        ]
        afk = [self.event(0, 900, {"status": "not-afk"})]
        with patch.object(report, "DISTRACTION_DOMAINS", {"second.example"}), \
             patch.object(report, "DISTRACTION_WHITELIST", []):
            result = report.aggregate_proportional(
                windows, chrome, [], afk, self.start, self.start + timedelta(seconds=900)
            )
        self.assertEqual(result["active_seconds"], 900)
        self.assertEqual(result["by_domain"], {
            "first.example": 200, "second.example": 200, "third.example": 200,
        })
        self.assertEqual(result["distraction_seconds"], 200)
        self.assertEqual(result["chrome_without_tab_seconds"], 0)

    def test_expired_chrome_tab_leaves_unknown_tab_time(self):
        windows = [self.event(0, 900, {"app": "google-chrome", "title": "browser"})]
        chrome = [self.event(0, 0, {"url": "https://first.example", "title": "First"})]
        afk = [self.event(0, 900, {"status": "not-afk"})]
        result = report.aggregate_proportional(
            windows, chrome, [], afk, self.start, self.start + timedelta(seconds=900)
        )
        self.assertEqual(result["active_seconds"], 900)
        self.assertEqual(result["by_domain"], {"first.example": 300})
        self.assertEqual(result["chrome_without_tab_seconds"], 600)


class WorktreeCommitsTest(unittest.TestCase):
    def test_commit_on_worktree_branch_is_included_once(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            base = root / "alpha"
            worktrees = root / "worktrees" / "alpha"
            branch = worktrees / "review"
            worktrees.mkdir(parents=True)
            subprocess.run(["git", "init", "-q", str(base)], check=True)
            env = dict(os.environ, GIT_AUTHOR_DATE="2026-09-23T10:00:00+03:00",
                       GIT_COMMITTER_DATE="2026-09-23T10:00:00+03:00")

            def git(where, *args):
                return subprocess.run(["git", "-C", str(where), "-c", "user.name=Test",
                                       "-c", "user.email=test@example.invalid", *args],
                                      check=True, capture_output=True, text=True, env=env)

            git(base, "commit", "--allow-empty", "-qm", "base")
            git(base, "worktree", "add", "-qb", "review", str(branch))
            git(branch, "commit", "--allow-empty", "-qm", "branch")
            config = root / "aw-watcher-git.toml"
            config.write_text(f'[aw-watcher-git]\ndirectories = ["{base}", "{worktrees}"]\n')
            with patch.object(report, "HOME", str(root)), patch.object(report, "WATCHER_GIT_CONFIG", config):
                commits = report.git_commits_for_day(date(2026, 9, 23))
            self.assertEqual(set(commits), {"alpha"})
            self.assertEqual(len(commits["alpha"]), 2)
            self.assertEqual(len({sha for sha, _, _ in commits["alpha"]}), 2)


if __name__ == "__main__":
    unittest.main()
