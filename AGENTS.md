# AGENTS.md

Guidance for AI coding agents working in this repository. This is the sanitized,
public version of an internal working doc - it captures the architecture, the
decisions that are already settled, and the sharp edges of hacking on a **live**
time-tracking stack.

## What this project is

Self-contained tools around [ActivityWatch](https://activitywatch.net/) for
total personal activity tracking on Linux (developed on Arch + Hyprland /
Wayland). Everything writes to a local ActivityWatch server; the reports are
terminal scripts.

```text
awatcher (window + afk, upstream) --+
aw-watcher-afk-input   (evdev)    --+
aw-watcher-claude-code (jsonl)    --+-> HTTP -> aw-server(-rust) :5600 -> sqlite.db
aw-watcher-codex       (jsonl)    --+                                        |
aw-watcher-antigravity (jsonl)    --+                                        v
aw-watcher-git         (patched)  --+      daily/daily.py, weekly.py, validate_buckets.py
aw-watcher-web         (browser)  --+
```

**Buckets** are named `<watcher>_<hostname>` where hostname is
`socket.gethostname()` at runtime - never hardcode it. Relevant buckets:
`aw-watcher-window_*`, `aw-watcher-afk_*`, `aw-watcher-afk-input_*`,
`aw-watcher-git_*`, `aw-watcher-web-*`, `aw-watcher-claude-code_*`,
`aw-watcher-codex_*`, `aw-watcher-antigravity_*` (one shared bucket per agent
watcher - **not** per-session; see below).

`awatcher` (upstream AUR `aw-awatcher`) replaces `aw-watcher-window` +
`aw-watcher-afk` in a single binary. Do not run the old separate watchers
alongside it - you will get duplicate window/afk buckets.

## Repository layout

- **`watchers/aw-watcher-claude-code/`** - tail-based watcher for Claude Code
  sessions (`<config-root>/projects/*/<uuid>.jsonl`, polled every 10 s,
  pulsetime 300 s), with `aw-watcher-claude-code.service`. **One bucket,
  client-side merge**: the watcher remembers the open event id per file and
  extends it via `INSERT OR REPLACE` on event id - parallel sessions do not
  clobber each other. Server-side heartbeats are *not* used (server merge only
  considers a bucket's last event). Modes: live (service), `--backfill` (dedup
  by interval coverage), `--reconcile` (defragment events from earlier watcher
  generations), `--merge-session-buckets` (one-off migration off the old
  per-session-bucket design). Multiple Claude Code installs via
  `AW_CLAUDE_ROOTS` (colon-separated). Subagent transcripts
  (`*/subagents/*.jsonl`) are ignored - they would double-count wall clock.
- **`watchers/aw-watcher-codex/`** - stdlib-only tail-based watcher for local
  Codex rollout JSONL sessions (`~/.codex/sessions`, `~/.codex-alt/sessions`,
  configurable via `AW_CODEX_HOMES` / `CODEX_HOME`). Emits task intervals into
  one `aw-watcher-codex_<hostname>` bucket with stable event IDs and zero prompt
  or tool-output text. Excludes subagents. Retries `ensure_bucket(wait=True)` on
  cold start. Writes state and `health.json` to
  `$XDG_DATA_HOME/aw-watcher-codex`. Modes: live, `--once`,
  `--backfill [--dry-run]`.
- **`watchers/aw-watcher-antigravity/`** - stdlib-only tail-based watcher for
  local Antigravity CLI transcripts
  (`~/.gemini/antigravity-cli/brain/*/.system_generated/logs/transcript.jsonl`).
  Emits task intervals into one `aw-watcher-antigravity_<hostname>` bucket with
  stable SHA-256 event IDs and zero prompt or tool-output text. Excludes
  subagents via read-only `conversation_summaries.db` (`mode=ro`) and reads
  workspace from `workspace_uris` (fallback: `history.jsonl`). Retries
  `ensure_bucket(wait=True)` on cold start. Writes state and `health.json` to
  `$XDG_DATA_HOME/aw-watcher-antigravity`. Modes: live, `--once`,
  `--backfill [--dry-run]`.
- **`watchers/aw-watcher-afk-input/`** - AFK via `/dev/input` (evdev), with
  `aw-watcher-afk-input.service`. Bypasses the Wayland idle-inhibitor problem (a
  browser playing audio suppresses `ext-idle-notify`). Fixed 1 Hz cadence (does
  not spin on input bursts), `CLOCK_BOOTTIME` (suspend counts as idle), device
  rescan every 60 s. On AFK transition (and after suspend), rolls the AFK event
  start back to the last input time (`now - seconds_idle`), eliminating phantom
  +5 min active tails. Requires the `input` group.
- **`daily/daily.py`** - daily terminal report (stdlib-only). Per-second
  attribution: window events intersect input-based active intervals, with
  `awatcher` filling uncovered input spans. Recognizes Wayland VS Code
  (`com.microsoft.VSCode` alongside `code`), Obsidian (`md.obsidian.Obsidian`),
  and `Tor Browser` (opaque browser). Attributes agent sessions and intent lines
  from git commits plus Claude Code, Codex (`kind="cx"`), and Antigravity
  (`kind="agy"`), while keeping ambiguous parallel projects as `Other` and never
  attributing browser time to background agent tasks. Computes Deep Work blocks
  (>= 25m), context switches, distraction triggers, Focus Score, and AI leverage
  (compute time + tokens, including subagents). Propagates server errors rather
  than emitting empty success output; callers should replace cache files
  atomically. Modes: default / `--short` / `--timeline` / `--full` / `--json` /
  `--date YYYY-MM-DD` / `--no-color`.
- **`daily/weekly.py`** - multi-day terminal summary (`--days N`,
  `--end YYYY-MM-DD`, `--json`, `--no-color`) with daily table, projects,
  agents, hourly productive vs distraction profile, and top distraction
  triggers.
- **`daily/categories.json`** - distraction rules + `chrome_host_project`
  (host -> project). Copied from `daily/categories.example.json`; **gitignored**
  (it is personal - keep it out of the repo).
- **`daily/daily.skill.md`** - optional agent skill wrapping `daily.py`.
- **`validate-buckets/validate_buckets.py`** - schema, liveness, and poll-loop
  health validator (stdlib-only). `age_end` is measured from the **end** of the
  last event (`timestamp + duration`), because AW heartbeat events keep a
  long-lived start. Checks poll-loop health files for Git, Codex, and
  Antigravity, not just service existence.
- **`patches/`** - fixes for `aw-watcher-git` (upstream `thatmike1`), lost on
  `pipx reinstall` -> `apply-patches.sh` (idempotent). Three diff files, five
  logical fixes plus 5-minute automatic root rescan (excluding hidden child
  directories while supporting explicit hidden roots such as dotfiles repos) and
  poll-loop health output. Watcher fixes are collapsed into one file on purpose
  (overlapping hunks broke apply-idempotence when split). Deploy the Git patch
  and updated validator together.
- **`tests/`** - unittest suite covering Codex/Antigravity watchers and reports,
  window reporting, focus/AI metrics, and Git discovery. Run with
  `python3 -m unittest discover -s tests` (use an `aw-watcher-git` virtualenv to
  include the real inotify discovery test).

## Known aw-server bugs and our workarounds

Some setups run `aw-server-rust` **v0.13.2** (e.g. the AUR `activitywatch-bin`
at time of writing). Both bugs below are fixed in upstream master but were
unreleased as of 2026-07. If you are on a newer release, you may not need these.

1. **No composite indexes** -> every heartbeat re-sorts the whole bucket (server
   burns CPU and disk read bandwidth on a large bucket). Workaround: manually
   create `events_bucketrow_starttime_endtime_index` (the name matches the
   future v5 migration, so an upgrade is seamless) and
   `events_bucketrow_endtime_index` (for v0.13.2's `replace_last_event`). These
   live in `sqlite.db`, not in git.
2. **`replace_last_event` updates by `endtime = max(endtime)`** -> events with
   an identical endtime get clobbered together. Bit `aw-watcher-git` (one shared
   `now` across repos in a loop). Workaround: the `unique-heartbeat-ts` patch
   (fresh `datetime.now()` per heartbeat).

**After upgrading past the fix:** the v5 migration recreates the indexes;
`events_bucketrow_endtime_index` can be dropped; the unique-ts patch becomes
redundant but harmless.

## Editing the sqlite database directly

If you ever need to touch `sqlite.db` by hand (create indexes, migrate, inspect
with a write lock): **you must stop `aw-server` first.** Its datastore holds an
`IMMEDIATE` transaction almost continuously (commit every ~15 s, immediate
re-BEGIN), so you cannot get a write lock from outside while it runs. Procedure:
stop the watchers + timers -> stop `aw-server` -> do your sqlite work -> start
everything back up.

## Design decisions that are settled (do not relitigate)

- **One bucket per AI agent watcher, not per-session.** An early revision made a
  bucket per Claude Code session and it grew into the thousands. Client-side
  merge / stable event IDs per bucket are deliberate.
- **No agent CLI hooks.** Hooks (`PreToolUse`, etc.) add latency to every tool
  call. Tracking is external (tailing transcripts) on purpose - zero impact on
  the CLI.
- **No YAML/DSL config, no backups of sqlite, no custom web UI.** Keep it small.
- The dead `aw-watcher-vscode` bucket (extension vanished in a VS Code update)
  is intentionally not restored - window titles + agent watchers cover that
  time; per-file granularity is not wanted.

## Gotchas of a live tracking stack

- **`pkill -f` on AW processes can kill your shell session** (broad pattern
  match). Use `systemctl --user stop <unit>` or `kill <PID>` with an explicit
  PID instead.
- **`awatcher` can wedge on stale Wayland toplevel handles** if restarted with
  no focused window. Restart it only while a window is focused.
- The process is literally named `aw-watcher-git` (hyphens) -
  `pgrep -f aw_watcher_git` (underscores) will not find it.
- After **any** `pipx reinstall`/`upgrade` of `aw-watcher-git`, the patched
  files in its venv are overwritten - re-run `patches/apply-patches.sh`.
- Git repo discovery watches configured roots in
  `~/.config/activitywatch/aw-watcher-git/aw-watcher-git.toml` (root + immediate
  non-hidden children; explicit hidden roots remain supported) and rescans every
  5 minutes without restarting. New repos without a first commit show up as
  `@unknown`.

## Log noise that is NOT a bug (ignore it)

- `awatcher` at startup: `Error on idle iteration: Failed to send heartbeat` -
  one-time race creating the afk bucket.
- `awatcher`: `Window is not found: zwlr_foreign_toplevel_handle_v1@...` - stale
  handle noise, harmless.
- The afk bucket "lagging" 0-300 s behind now - that is the phase of its
  5-minute heartbeat cycle, not a wedge (`afk-input` mirrors the signal at 1 s
  resolution).
- `persistqueue` warnings about `aiofiles`/`aiosqlite`/`DBUtils` - sync mode,
  fine.

## Runtime state and system files (not in git)

- `~/.local/share/activitywatch/aw-server-rust/sqlite.db` - all events (+ any
  indexes you add by hand).
- `~/.local/share/aw-watcher-claude-code/{live-offsets,backfill-state}.json` -
  Claude Code watcher state.
- `~/.local/share/aw-watcher-codex/` - Codex watcher state and `health.json`.
- `~/.local/share/aw-watcher-antigravity/` - Antigravity watcher state and
  `health.json`.
- `~/.config/activitywatch/aw-watcher-git/aw-watcher-git.toml` - tracked root
  directories / repos.
- systemd user units under `~/.config/systemd/user/` (copied from each
  component's directory where shipped).

## Conventions when contributing

- Keep scripts stdlib-first: `daily`, `validate-buckets`, `aw-watcher-codex`,
  and `aw-watcher-antigravity` are dependency-free; only `aw-watcher-claude-code`
  and `aw-watcher-afk-input` pull external deps from `requirements.txt`
  (`aw-client`, `evdev`).
- Do not hardcode a hostname, a home path, or any personal identifiers - read
  the hostname at runtime, take roots from env (`AW_CLAUDE_ROOTS`,
  `AW_CODEX_HOMES`, `CODEX_HOME`, `XDG_DATA_HOME`), and keep personal config in
  the gitignored `daily/categories.json`.
- Analysis / one-off exploration: prefer inline `python3` over committing
  throwaway scripts.
