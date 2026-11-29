# aw-watcher-antigravity

Tail-based ActivityWatch watcher for local Antigravity CLI transcripts (`~/.gemini/antigravity-cli/brain/*/.system_generated/logs/transcript.jsonl`).

## Design

- Single bucket `aw-watcher-antigravity_<hostname>` with stable SHA-256-derived event IDs per `(sessionId, turnId)`.
- Subagents are excluded via `conversation_summaries.db` (`parent_conversation_id` / `nesting_depth > 0`), opened strictly read-only (`mode=ro`).
- Workspace (`cwd`) is read from `conversation_summaries.db` (`workspace_uris`) with `history.jsonl` as fallback.
- No prompt text, reasoning, or tool output is sent to ActivityWatch - only timestamps, durations, `sessionId`, `turnId`, `cwd`, and `instance="antigravity"`.
- Task intervals start on `USER_INPUT` (or an idle wakeup `SYSTEM_MESSAGE`) and end at the final `PLANNER_RESPONSE` without `tool_calls` (or the last observed step). Silence never extends a turn to `now`.
- Modes:
  - Live service (default): polls every 10s, rescans transcripts every 60s, writes state and `health.json` to `~/.local/share/aw-watcher-antigravity/`.
  - `--once`: single poll pass.
  - `--backfill --dry-run`: inspect historical turns without creating the bucket or writing events.
  - `--backfill`: idempotently import all retained root transcripts.
