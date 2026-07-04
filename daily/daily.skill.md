---
name: daily
description: Build and interpret the daily activity report from ActivityWatch data. Use when the user asks "how did my day go", "daily report", "что я сегодня делал", or wants a summary of screen time, projects, and distractions for a given date.
---

# Daily activity report

Run the report script and interpret its output for the user.

## How to run

```bash
<path-to-repo>/daily/daily.py                  # today, project summary + intents
<path-to-repo>/daily/daily.py --timeline       # chronological narrative of the day
<path-to-repo>/daily/daily.py --full           # timeline + apps + web breakdowns
<path-to-repo>/daily/daily.py --short          # one-liner
<path-to-repo>/daily/daily.py --json           # machine-readable (for widgets/caching)
<path-to-repo>/daily/daily.py --date 2026-07-01
```

Pass `--no-color` when capturing output for further processing.

## How to read the output

- **active / productive / distraction / afk** — active is not-AFK screen time;
  distraction is the subset matching `categories.json` rules; productive =
  active − distraction. AFK is derived from the AFK watchers' union.
- **Project lines** — each project's active seconds, attributed per second by
  priority: Claude Code session > VS Code window title > terminal within a
  Claude Code session span > browser host mapping (`chrome_host_project`) >
  "Other".
- **Intent lines** (`git ...` / `cc ...`) — git commits and opening prompts of
  Claude Code sessions, attached to the project/time where they happened.
  They answer "what was I actually doing there".
- **AFK markers** in the timeline split work blocks that span long breaks.

## Interpretation guidance

- Lead with the big picture: total active time, top 2-3 projects, distraction
  share. Then notable intents (what was worked on), then anomalies.
- "Other" dominating usually means unclassified browser/app time — suggest
  adding `chrome_host_project` entries rather than guessing.
- Zero or tiny "active" with the day clearly worked = watcher problem; check
  `systemctl --user status` for the ActivityWatch units before concluding
  anything about the user's day.
- Distraction numbers are rule-based, not moral judgments — if the user says
  a flagged item was work, offer to whitelist it in `categories.json`.
