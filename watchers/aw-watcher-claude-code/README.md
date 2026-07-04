# aw-watcher-claude-code

External tail-based ActivityWatch watcher that turns Claude Code sessions into
AW events by reading `<config-dir>/projects/*/<session-uuid>.jsonl` transcripts.

**Why external:** Claude Code hooks (`PreToolUse` etc. in `settings.json`)
add latency to every tool call. The JSONL transcripts already contain
everything needed — per-message timestamps, `sessionId`, `cwd`, `gitBranch`,
`version`, `entrypoint` — and tailing them out-of-process has zero impact on
Claude Code itself.

## Bucket

- **id**: `aw-watcher-claude-code_<hostname>`, **type**: `claude-code.session`
- **payload**:
  ```json
  {
    "sessionId": "b479a132-64b7-41f9-b014-4dbb8e3414c1",
    "cwd": "/home/user/my-project",
    "projectName": "my-project",
    "gitBranch": "main",
    "version": "2.1.97",
    "entrypoint": "cli",
    "instance": "claude"
  }
  ```

`projectName` is the last segment of `cwd`; sessions launched from `$HOME`
become `home`. `instance` identifies the Claude Code installation when you
follow several (see below).

## Event model

Pulsetime is **300 s** — one continuous stretch of work (no gap > 5 min
between transcript lines) becomes one AW event whose duration grows; a longer
gap starts a new event.

Merging is **client-side**: the watcher remembers the id of the open event
per session file and extends it in place (aw-server's insert is
`INSERT OR REPLACE` keyed on event id). Server-side heartbeat merge only
considers the last event of a bucket, so parallel sessions would break each
other's chains — this design keeps one bucket and any number of parallel
sessions.

## Usage

```bash
./aw_watcher_claude_code.py                 # live mode (what the unit runs)
./aw_watcher_claude_code.py --backfill      # one-off: ingest all history
./aw_watcher_claude_code.py --backfill --dry-run
```

Live mode polls every 10 s, keeps per-file byte offsets in
`~/.local/share/aw-watcher-claude-code/live-offsets.json` (written at most
once per minute, pruned of deleted files), and never replays history — the
first-ever run seeds offsets at current file sizes. Use `--backfill` once to
ingest the past; it skips intervals already present in the bucket, so
re-running is safe.

### Multiple Claude Code installations

```bash
AW_CLAUDE_ROOTS="$HOME/.claude:$HOME/.claude-work" ./aw_watcher_claude_code.py
```

Set the same variable in the systemd unit via
`Environment=AW_CLAUDE_ROOTS=...`. The `instance` field is derived from each
root's dir name.

### What is NOT tracked

- Subagent transcripts (`<session>/subagents/*.jsonl`) — they overlap the
  parent session's wall clock; counting them would double-count.
- `memory/` dirs, message content, token usage, individual tool calls.

## systemd

```bash
mkdir -p ~/.config/systemd/user
cp aw-watcher-claude-code.service ~/.config/systemd/user/
systemctl --user daemon-reload
systemctl --user enable --now aw-watcher-claude-code.service
```

## Migration from per-session buckets

Early revisions of this watcher created one bucket per session. If you ran
one of those: `--merge-session-buckets` merges them (and optional sqlite
snapshots passed via `--backup`) into the main bucket with per-session
interval dedup, then deletes them. `--dry-run` first.

Heartbeat-era revisions also under-merged (sub-pulsetime pauses became dozens
of event fragments with small holes). `--reconcile [--dry-run]` re-derives
canonical events from the transcripts and replaces fragmented stretches
in-place; chunks near "now" are skipped so live tracking is never disturbed.
