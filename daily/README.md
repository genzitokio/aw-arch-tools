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
- **Two AFK sources merged** — `aw-watcher-afk` (compositor) and
  `aw-watcher-afk-input` (evdev) are OR-ed; either one saying "active" counts.
- **Chronological timeline** — work segments merged per project, micro-blips
  absorbed, segments split on long AFK gaps.
- **Intent lines** — git commits (from repos listed in your
  `aw-watcher-git.toml`) and opening prompts of Claude Code sessions, placed
  into the timeline where they happened.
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

Expected buckets: `aw-watcher-window_*`, `aw-watcher-afk_*` and/or
`aw-watcher-afk-input_*`, optionally `aw-watcher-web-chrome_*` (browser
extension) and `aw-watcher-claude-code_*`. Missing buckets degrade
gracefully — the report just loses that dimension.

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
