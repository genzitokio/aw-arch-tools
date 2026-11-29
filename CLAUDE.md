# CLAUDE.md

Guidance for [Claude Code](https://claude.com/claude-code) (and any AI coding
agent) working in this repository. This is the sanitized, public version of an
internal working doc — it captures the architecture, the decisions that are
already settled, and the sharp edges of hacking on a **live** time-tracking
stack.

## What this project is

Self-contained tools around [ActivityWatch](https://activitywatch.net/) for
total personal activity tracking on Linux (developed on Arch + Hyprland /
Wayland). Everything writes to a local ActivityWatch server; the report is a
terminal script.

```
awatcher (window + afk, upstream) ──┐
aw-watcher-afk-input   (evdev) ─────┤
aw-watcher-claude-code (jsonl)─────┼─→ HTTP → aw-server(-rust) :5600 → sqlite.db
aw-watcher-git         (patched)───┤                                     │
aw-watcher-web         (browser) ──┘                                     ▼
                                            daily.py / validate_buckets.py
```

**Buckets** are named `<watcher>_<hostname>` where hostname is
`socket.gethostname()` at runtime — never hardcode it. Relevant buckets:
`aw-watcher-window_*`, `aw-watcher-afk_*`, `aw-watcher-afk-input_*`,
`aw-watcher-git_*`, `aw-watcher-web-*`, `aw-watcher-claude-code_*`
(one shared bucket — **not** per-session; see below).

`awatcher` (upstream AUR `aw-awatcher`) replaces `aw-watcher-window` +
`aw-watcher-afk` in a single binary. Don't run the old separate watchers
alongside it — you'll get duplicate window/afk buckets.

## Repository layout

- **`watchers/aw-watcher-claude-code/`** — tail-based watcher for Claude Code
  sessions (`<config-root>/projects/*/<uuid>.jsonl`, polled every 10 s,
  pulsetime 300 s). **One bucket, client-side merge**: the watcher remembers
  the open event id per file and extends it via `INSERT OR REPLACE` on event
  id — parallel sessions don't clobber each other. Server-side heartbeats are
  *not* used (server merge only considers a bucket's last event). Modes: live
  (service), `--backfill` (dedup by interval coverage), `--reconcile`
  (defragment events from earlier watcher generations), `--merge-session-buckets`
  (one-off migration off the old per-session-bucket design). Multiple Claude
  Code installs via `AW_CLAUDE_ROOTS` (colon-separated). Subagent transcripts
  (`*/subagents/*.jsonl`) are ignored — they'd double-count wall clock.
- **`watchers/aw-watcher-afk-input/`** — AFK via `/dev/input` (evdev), bypasses
  the Wayland idle-inhibitor problem (a browser playing audio suppresses
  `ext-idle-notify`). Fixed 1 Hz cadence (doesn't spin on input bursts),
  `CLOCK_BOOTTIME` (suspend counts as idle), device rescan every 60 s.
  Requires the `input` group.
- **`daily/daily.py`** — daily report. Per-second attribution: window events
  intersect input-based active intervals, with awatcher filling uncovered
  input spans; classification priority
  CC-session > VS Code title > terminal inside a CC-session span >
  browser host (`categories.json` `chrome_host_project`) > Other. Intent lines
  from git commits and first prompts of CC sessions. Modes: default / `--short`
  / `--timeline` / `--full` / `--json`.
- **`daily/categories.json`** — distraction rules + `chrome_host_project`
  (host → project). Copied from `categories.example.json`; **gitignored** (it's
  personal — keep it out of the repo).
- **`validate-buckets/validate_buckets.py`** — schema/liveness validator.
  `age_end` is measured from the **end** of the last event (timestamp +
  duration), because AW heartbeat events keep a long-lived start.
- **`patches/`** — fixes for `aw-watcher-git` (upstream thatmike1), lost on
  `pipx reinstall` → `apply-patches.sh` (idempotent). Three diff files, five
  logical fixes; watcher fixes are collapsed into one file on purpose
  (overlapping hunks broke apply-idempotence when split).

## Known aw-server bugs and our workarounds

Some setups run `aw-server-rust` **v0.13.2** (e.g. the AUR `activitywatch-bin`
at time of writing). Both bugs below are fixed in upstream master but were
unreleased as of 2026-07. If you're on a newer release, you may not need these.

1. **No composite indexes** → every heartbeat re-sorts the whole bucket
   (server burns CPU and disk read bandwidth on a large bucket). Workaround:
   manually create `events_bucketrow_starttime_endtime_index` (the name matches
   the future v5 migration, so an upgrade is seamless) and
   `events_bucketrow_endtime_index` (for v0.13.2's `replace_last_event`). These
   live in `sqlite.db`, not in git.
2. **`replace_last_event` updates by `endtime = max(endtime)`** → events with an
   identical endtime get clobbered together. Bit `aw-watcher-git` (one shared
   `now` across repos in a loop). Workaround: the `unique-heartbeat-ts` patch
   (fresh `datetime.now()` per heartbeat).

**After upgrading past the fix:** the v5 migration recreates the indexes;
`events_bucketrow_endtime_index` can be dropped; the unique-ts patch becomes
redundant but harmless.

## Editing the sqlite database directly

If you ever need to touch `sqlite.db` by hand (create indexes, migrate, inspect
with a write lock): **you must stop aw-server first.** Its datastore holds an
IMMEDIATE transaction almost continuously (commit every ~15 s, immediate
re-BEGIN), so you cannot get a write lock from outside while it runs. Procedure:
stop the watchers + timers → stop aw-server → do your sqlite work → start
everything back up.

## Design decisions that are settled (don't relitigate)

- **One Claude Code bucket, not per-session.** An early revision made a bucket
  per session and it grew into the thousands. The merge design (client-side, by
  event id) is deliberate.
- **No Claude Code hooks.** Hooks (`PreToolUse` etc.) add latency to every tool
  call. Tracking is external (tailing transcripts) on purpose — zero impact on
  the CLI.
- **No YAML/DSL config, no backups of sqlite, no custom web UI.** Keep it small.
- The dead `aw-watcher-vscode` bucket (extension vanished in a VS Code update)
  is intentionally not restored — window titles + the CC watcher cover that
  time; per-file granularity isn't wanted.

## Gotchas of a live tracking stack

- **`pkill -f` on AW processes can kill your shell session** (broad pattern
  match). Use `systemctl --user stop <unit>` or `kill <PID>` with an explicit
  PID instead.
- **`awatcher` can wedge on stale Wayland toplevel handles** if restarted with
  no focused window. Restart it only while a window is focused.
- The process is literally named `aw-watcher-git` (hyphens) —
  `pgrep -f aw_watcher_git` (underscores) won't find it.
- After **any** `pipx reinstall`/`upgrade` of `aw-watcher-git`, the patched
  files in its venv are overwritten — re-run `patches/apply-patches.sh`.
- Adding a new git repo to track: add it to
  `~/.config/activitywatch/aw-watcher-git/aw-watcher-git.toml` (the watcher is
  **not** recursive — root + immediate children only) and make a first commit
  immediately (otherwise it shows up as `@unknown`).

## Log noise that is NOT a bug (ignore it)

- awatcher at startup: `Error on idle iteration: Failed to send heartbeat` —
  one-time race creating the afk bucket.
- awatcher: `Window is not found: zwlr_foreign_toplevel_handle_v1@...` — stale
  handle noise, harmless.
- The afk bucket "lagging" 0–300 s behind now — that's the phase of its
  5-minute heartbeat cycle, not a wedge (afk-input mirrors the signal at 1 s
  resolution).
- persistqueue warnings about aiofiles/aiosqlite/DBUtils — sync mode, fine.

## Runtime state and system files (not in git)

- `~/.local/share/activitywatch/aw-server-rust/sqlite.db` — all events (+ any
  indexes you add by hand).
- `~/.local/share/aw-watcher-claude-code/{live-offsets,backfill-state}.json` —
  watcher state.
- `~/.config/activitywatch/aw-watcher-git/aw-watcher-git.toml` — tracked repos.
- systemd user units under `~/.config/systemd/user/` (copied from each
  component's directory).

## Conventions when contributing

- The watcher/daily/validator scripts are stdlib-first; only the two watchers
  pull external deps (`aw-client`, `evdev`). Keep `daily` and `validate-buckets`
  dependency-free.
- Don't hardcode a hostname, a home path, or any personal identifiers — read the
  hostname at runtime, take roots from env (`AW_CLAUDE_ROOTS`), keep personal
  config in the gitignored `categories.json`.
- Analysis/one-off exploration: prefer inline `python3` over committing throwaway
  scripts.

## 2026-09-08 tracking maintenance

- `watchers/aw-watcher-codex/` adds local task intervals without transcript text.
- Git discovery excludes hidden child directories, rescans configured roots every
  five minutes and updates inotify subscriptions without restarting. Explicit
  hidden roots (such as a dotfiles repository) remain supported.
- Validator checks poll-loop health, not just service existence. The Git patch
  and updated validator should be deployed together.
- Reports propagate server errors; callers should replace cache files atomically.
- Tests: `python3 -m unittest discover -s tests`; use an aw-watcher-git virtualenv
  to include the real inotify discovery test.
