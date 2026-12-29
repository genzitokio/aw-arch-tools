# aw-arch-tools

Small, self-contained tools around [ActivityWatch](https://activitywatch.net/)
for **total personal time tracking on Linux** — with first-class tracking of
[Claude Code](https://claude.com/claude-code) sessions and an AFK detector that
doesn't get fooled by Wayland idle inhibitors.

Extracted from a private daily-tracking setup and published as-is.
**Developed and tested on Arch Linux + Hyprland (Wayland).** Most of it is
compositor-agnostic, but the AFK watcher and window-title heuristics are where
your mileage may vary.

---

## Is this for you?

You'll get the most out of this if you are:

- On **Linux** (ideally **Wayland**, especially **Hyprland**), already running
  or willing to run **ActivityWatch** locally.
- A heavy **Claude Code** user who wants those sessions to show up as tracked
  activity — *this is the headline feature; no other watcher does this.*
- Annoyed that stock AFK detection **lies**: a browser tab playing audio
  (music, rain sounds, a paused video) holds an idle inhibitor and keeps you
  "active" for hours while you're away from the keyboard.
- Living in the **terminal** and wanting a dense daily report instead of the
  ActivityWatch web UI.

If you're on macOS/Windows, or you just want vanilla ActivityWatch, upstream's
own watchers are the better starting point. Come here for the Claude Code
watcher, the evdev AFK watcher, and the terminal report.

---

## What's in the box

| Component | What it does |
|---|---|
| [`watchers/aw-watcher-claude-code`](watchers/aw-watcher-claude-code/) | Turns Claude Code sessions into AW events by tailing its JSONL transcripts — **no hooks, zero latency on the CLI**. Handles parallel sessions, multiple installs, historical backfill. |
| [`watchers/aw-watcher-afk-input`](watchers/aw-watcher-afk-input/) | AFK watcher reading `/dev/input` via evdev — immune to Wayland idle-inhibitor lies. Real keyboards and mice don't lie; `ext-idle-notify` does. |
| [`daily`](daily/) | Terminal daily report: proportional per-second time accounting, chronological timeline, project attribution, distraction classification, git-commit + Claude Code intent lines. Ships with a Claude Code skill. |
| [`validate-buckets`](validate-buckets/) | Contract validator for your AW buckets: envelope fields, payload schema, enum values, liveness. Exit-code friendly for health-check timers. |
| [`patches`](patches/) | Five fixes (across three diffs) for [thatmike1/aw-watcher-git](https://github.com/thatmike1/aw-watcher-git), applied into its pipx venv. |

---

## How the pieces fit together

Everything talks to a single local `aw-server` over HTTP. The **watchers write**
events into their own buckets; **`daily` reads** all of them and builds one
report; **`validate-buckets` checks** that the buckets are alive and well-shaped.

```
   ┌─────────────────────────────────┐   writes    ┌───────────────────────┐
   │ awatcher (window + afk)      ────┼──────────►  │                       │
   │   ── upstream, not in this repo  │             │                       │
   ├─────────────────────────────────┤             │                       │
   │ aw-watcher-afk-input   (evdev)───┼──────────►  │   aw-server           │
   │ aw-watcher-claude-code (jsonl)───┼──────────►  │   localhost:5600      │
   │ aw-watcher-git         (patched)─┼──────────►  │   → sqlite.db         │
   │ aw-watcher-web (browser ext) ────┼──────────►  │                       │
   │   ── optional, upstream          │             │                       │
   └─────────────────────────────────┘             └───────────┬───────────┘
                                                                │ reads
                                              ┌─────────────────┴───────────────┐
                                              ▼                                 ▼
                                    ┌──────────────────┐            ┌──────────────────────┐
                                    │  daily.py        │            │  validate_buckets.py │
                                    │  terminal report │            │  contract / liveness │
                                    └──────────────────┘            └──────────────────────┘
```

**Which components you actually need depends on what you want:**

- Minimum useful setup: `awatcher` (upstream — window + basic AFK) + `daily`.
- Trustworthy AFK on Wayland: add **`aw-watcher-afk-input`** (`daily` uses its
  recorded status first and awatcher only where input status is missing).
- Claude Code time: add **`aw-watcher-claude-code`**.
- Git commits as intent lines in the report: add **`aw-watcher-git`** (+ our
  patches).
- Browser URL attribution / distraction detection: add the upstream
  **`aw-watcher-web`** browser extension.

`daily` degrades gracefully — every bucket that's missing just drops one
dimension of the report; nothing crashes.

Bucket names are always `<watcher>_<hostname>`, where the hostname comes from
`socket.gethostname()` at runtime. Nothing in this repo hardcodes a hostname.

---

## Requirements

- **ActivityWatch** running locally - `aw-server` or `aw-server-rust` on
  `localhost:5600`. (`aw-server-rust` recommended; see the bug notes in
  [`AGENTS.md`](AGENTS.md).)
- **Python 3.11+** (the watchers use stdlib `tomllib`; `daily` uses modern
  typing).
- Python deps: `pip install -r requirements.txt`
  - [`aw-client`](https://github.com/ActivityWatch/aw-client) — needed by both
    watchers.
  - `evdev` — needed only by `aw-watcher-afk-input`.
  - `validate-buckets` and `daily` are **stdlib-only** (no deps).
- For `aw-watcher-afk-input`: membership in the **`input`** group (to read
  `/dev/input`).
- Optional, for git intent lines: [`aw-watcher-git`](https://github.com/thatmike1/aw-watcher-git)
  installed via pipx, then patched (see [`patches/`](patches/)).

---

## Quick start

This walks the full setup. Skip any component you don't want.

```bash
# 0. Get the repo (path matters — the systemd units assume ~/aw-arch-tools)
git clone https://github.com/genzitokio/aw-arch-tools ~/aw-arch-tools
cd ~/aw-arch-tools
python -m pip install --user -r requirements.txt   # or use a venv

# 1. Make sure ActivityWatch is up
#    (install aw-server / aw-server-rust however your distro does it)
curl -s localhost:5600/api/0/info | head -c 200 ; echo   # should return JSON

# 2. AFK-by-input watcher  ── needs the `input` group
sudo usermod -aG input "$USER"          # then LOG OUT and back in
mkdir -p ~/.config/systemd/user
cp watchers/aw-watcher-afk-input/aw-watcher-afk-input.service ~/.config/systemd/user/
systemctl --user daemon-reload
systemctl --user enable --now aw-watcher-afk-input.service

# 3. Claude Code watcher
cp watchers/aw-watcher-claude-code/aw-watcher-claude-code.service ~/.config/systemd/user/
systemctl --user enable --now aw-watcher-claude-code.service
# seed history (past sessions) — safe to re-run, dedups by interval:
watchers/aw-watcher-claude-code/aw_watcher_claude_code.py --backfill

# 4. Daily report
cp daily/categories.example.json daily/categories.json    # then edit it
daily/daily.py                # today's report
daily/daily.py --timeline     # chronological narrative
daily/daily.py --date 2026-07-01

# 5. (optional) Bucket validator on a timer
validate-buckets/validate_buckets.py --exit-nonzero
```

Each component has its own README with the full detail — start there for
anything beyond the happy path:

- [Claude Code watcher](watchers/aw-watcher-claude-code/) — event model,
  parallel sessions, `--backfill` / `--reconcile`, multiple installs.
- [AFK-input watcher](watchers/aw-watcher-afk-input/) — device filtering,
  suspend handling, permissions.
- [daily](daily/) — attribution priority, `categories.json` format, the
  Claude Code skill.
- [validate-buckets](validate-buckets/) — editing the `SCHEMAS` dict for your
  own buckets.
- [patches](patches/) — what each aw-watcher-git fix does and when to reapply.

---

## Configuration you must touch

Two files are **yours** and start from examples/defaults:

- **`daily/categories.json`** — copy from `categories.example.json`. Maps
  distraction domains/apps and `host → project` browser attribution. This is
  gitignored so your personal rules never get committed back.
- **`validate-buckets/validate_buckets.py`** — edit the `SCHEMAS` dict at the
  top to match the buckets you actually run.

---

## Working on this repo with AI coding agents

There's an [`AGENTS.md`](AGENTS.md) at the root - a sanitized guide describing
the architecture, the design decisions that are settled (and shouldn't be
relitigated), the known upstream aw-server bugs and our workarounds, and the
gotchas of touching a live tracking stack. If you fork this and hack on it with
an AI coding agent, point it there.

---

## Non-goals

No CI, no tests, no packaging, no config DSL, no web UI of our own. These are
working tools lifted from a live setup and published as-is. Read the code — it's
small and commented — before wiring it into your own tracking.
