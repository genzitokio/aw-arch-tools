# Codex activity watcher

Tails local Codex rollout JSONL files into one `aw-watcher-codex_<hostname>`
ActivityWatch bucket. Stores session/turn IDs, working directory and version;
never copies prompts, answers, tool arguments or tool outputs.

Task intervals use `task_started`, observed progress, `task_complete` and
`turn_aborted`. A stopped writer does not accumulate time. Subagents are
excluded. Stable event IDs allow safe retry/replay after crashes; incomplete
JSONL lines remain unread until complete. Newly discovered files changed in
the preceding 24 hours are imported; older files are seeded at EOF. Earlier history is not
backfilled automatically; use the explicit historical mode below. A currently running task without new rollout records is only known
through its last recorded timestamp.

Run with Python 3 (stdlib only), after starting ActivityWatch:

```
python3 aw_watcher_codex.py
python3 aw_watcher_codex.py --once
```

By default the watcher reads both `~/.codex/sessions` and
`~/.codex-alt/sessions`. Set `AW_CODEX_HOMES` to a colon-separated list of
profile directories to choose other roots. If `AW_CODEX_HOMES` is unset,
`CODEX_HOME` adds its profile to the two defaults.

Configuration: `AW_CODEX_HOMES`, `CODEX_HOME`, `AW_SERVER_URL` (default
localhost:5600), `XDG_DATA_HOME`. Offsets and poll health live under
`$XDG_DATA_HOME/aw-watcher-codex` (default ~/.local/share). Only one instance may
hold the lock. HTTP failures leave offsets unchanged and appear in health.json.
The health file lists the session roots being scanned.

The daily report uses these intervals for otherwise unattributed terminal or
agent windows. It preserves an editor's explicit project, does not attribute
browser time to background Codex tasks, and leaves parallel ambiguous projects
as Other. Screen focus cannot identify every concurrent agent tab reliably.


## Historical import

```
python3 aw_watcher_codex.py --backfill --dry-run
# Stop only the live Codex watcher before applying; restart it even on failure.
python3 aw_watcher_codex.py --backfill
```

The import scans retained rollouts and archived_sessions, checks every source
before writing, and compares stable task IDs with existing AW events. It only
inserts missing tasks or extends older intervals; it never shortens a newer live
event. It does not change live offsets. Repeating the import produces no duplicate
tasks. Dry-run does not create a bucket or write state.

Synthetic `external-import-turn-*` entries are excluded: their envelope timestamps
can be the conversation import date, weeks after original started_at, and original
completion times can be absent. Counting them would invent activity and duplicate
history from other sources. Real subsequent turns in the same file remain valid.
Files without task boundaries cannot provide task duration and are reported as
uncovered rather than assigned invented hours. Counts in the summary are task
intervals, not working hours; use window/AFK-aware daily reports for time totals.
