# aw-arch-tools

Small self-contained tools around [ActivityWatch](https://activitywatch.net/)
for personal time tracking on Linux. Extracted from a private tracking setup;
**tested only on Arch Linux + Hyprland (Wayland), your mileage may vary.**

| Component | What it does |
|---|---|
| [`watchers/aw-watcher-claude-code`](watchers/aw-watcher-claude-code/) | Turns [Claude Code](https://claude.com/claude-code) sessions into AW events by tailing its JSONL transcripts — no hooks, zero impact on the CLI. Handles parallel sessions, historical backfill. |
| [`watchers/aw-watcher-afk-input`](watchers/aw-watcher-afk-input/) | AFK watcher reading `/dev/input` via evdev — immune to Wayland idle-inhibitor lies (browser playing audio keeps `ext-idle-notify` awake forever; real keyboards/mice don't lie). |
| [`validate-buckets`](validate-buckets/) | Contract validator for your AW buckets: envelope fields, payload schema, enum values, liveness. Exit-code friendly for health-check timers. |
| [`daily`](daily/) | Terminal daily report: proportional per-second time accounting, chronological timeline, project attribution, distraction classification, git-commit + Claude Code intent lines. Ships with a Claude Code skill. |
| [`patches`](patches/) | Five fixes (across three diffs) for [thatmike1/aw-watcher-git](https://github.com/thatmike1/aw-watcher-git), applied into its pipx venv. |

## Requirements

- ActivityWatch running locally (`aw-server` or `aw-server-rust` on `localhost:5600`)
- Python 3.11+
- `pip install -r requirements.txt` — [`aw-client`](https://github.com/ActivityWatch/aw-client)
  for the watchers, `evdev` for the AFK watcher (`validate-buckets` and `daily`
  are stdlib-only)

## Install

```bash
git clone <this-repo> ~/aw-arch-tools
cd ~/aw-arch-tools
python -m pip install --user -r requirements.txt   # or use a venv
```

Then follow each component's README. The watchers ship systemd user units
that assume the repo lives at `~/aw-arch-tools` — adjust `ExecStart` if not.

## Non-goals

No CI, no tests, no packaging. These are working tools from a live setup,
published as-is.
