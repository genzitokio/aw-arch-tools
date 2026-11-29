# daily

Terminal daily-activity report built from raw ActivityWatch events.

```
=== 2026-07-01 (Wed) ===
active 6h53m  productive 4h38m  distraction 2h15m  afk 9h02m

09:12—11:40  my-project  2h19m  code
  09:14  cc  fix the flaky auth test and refactor the retry logic
  10:52  git fix(auth): make token refresh idempotent
11:40—12:10  AFK (30m)
...
=== projects ===
  my-project              3h35m  ██████████··········
  ...
```

## What it does

- **Proportional time engine** — no lossy slot grid: every window event is
  intersected with not-AFK intervals and attributed second-by-second to
  exactly one project. Attribution priority: Claude Code session > VS Code
  window title > terminal inside a Claude Code session span > browser host
  mapping > `Other`.
- **Visible coverage gaps** - neighboring window samples can bridge gaps up
  to 3 seconds; longer gaps remain in `unattributed_seconds` and are never
  assigned to a project. `total_active_seconds` is the chosen active time;
  `active_seconds` is the part attributed to windows and projects.
- **Input-priority AFK** - `aw-watcher-afk-input` (evdev) decides where it has
  recorded a status. `aw-watcher-afk` (compositor) fills only uncovered spans.
  Explicit input AFK excludes that time even when awatcher reports activity.
  The report and JSON expose `aw_active_input_afk_seconds` and
  `input_active_aw_afk_seconds` when both sources have events. These measure
  explicit conflicting statuses; missing sensor coverage is not counted as
  agreement or disagreement.
- **Chronological timeline** — work segments merged per project, micro-blips
  absorbed, segments split on long AFK gaps.
- **Intent lines** — git commits (from repos listed in your
  `aw-watcher-git.toml`) and opening prompts of Claude Code sessions, placed
  into the timeline where they happened. Git worktree branches are included;
  commits shared by worktrees are counted once.
- **Distraction classification** — rule-based via `categories.json`
  (domains, title whitelist, apps). URL-opaque browsers (no extension →
  no URL) are counted as distraction by default.

## Usage

```bash
cp categories.example.json categories.json   # then edit
./daily.py                    # today: summary + intents
./daily.py --timeline         # chronological day narrative
./daily.py --full             # + apps and web breakdowns
./daily.py --short            # one-liner
./daily.py --json             # for widgets/caching
./daily.py --date 2026-07-01
```

Expected buckets: `aw-watcher-window_*`, `aw-watcher-afk_*`,
`aw-watcher-afk-input_*`, `aw-watcher-web-chrome_*` (browser extension),
and `aw-watcher-claude-code_*`. The `aw-watcher-codex_*` bucket is optional.
A missing required bucket or API failure stops the report with an error.

Browser windows are split at tab changes and five minutes after the last
extension heartbeat. New-tab events stop attribution to the previous URL.
`chrome_without_tab_seconds` reports active Chrome time with no usable tab URL.

If you follow several Claude Code installations, set the same
`AW_CLAUDE_ROOTS` used by the watcher so intent lines cover all of them.

## Claude Code skill

`daily.skill.md` teaches Claude Code to run and interpret the report:

```bash
mkdir -p ~/.claude/skills/daily
cp daily.skill.md ~/.claude/skills/daily/SKILL.md
```

Then ask Claude "как прошёл день?" / "daily report".

## Caveats

Tested with google-chrome + the AW web extension, kitty, VS Code and Hyprland
window titles. Other browsers/terminals may classify worse (see
`OPAQUE_BROWSERS` and `TERMINAL_APPS` at the top of the script).
