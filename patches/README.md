# patches — aw-watcher-git fixes

Local patches for [thatmike1/aw-watcher-git](https://github.com/thatmike1/aw-watcher-git),
applied into its pipx venv (patches are lost on `pipx reinstall` — re-run the
applier after).

> **Honest caveat:** these diffs were generated against the upstream code as
> of mid-2026. Upstream may drift; if a patch stops applying, regenerate it
> against your installed version — the descriptions below say what each one
> is supposed to do.

1. **`aw-watcher-git-config.patch`** — user config was silently ignored.
   Upstream passes a Python `dict` into `aw_core.config.load_config_toml()`,
   which expects a TOML *string*; parsing fails silently and defaults are
   always used. Fix: load the TOML directly via stdlib `tomllib`.

2. **`aw-watcher-git-git_utils.patch`** — repo discovery misses two cases:
   a watched directory that *is itself* a git repo, and symlinked repos
   (`is_dir(follow_symlinks=False)`). Fix: check root-as-repo first, then
   scan children with `follow_symlinks=True`.

3. **`aw-watcher-git-watcher.patch`** — one combined diff for `watcher.py`
   covering three fixes (one file so `patch`-level idempotence checks don't
   fight over overlapping hunks):

   - **dedup**: the git-status phase re-heartbeated repos already
     heartbeated by the window-crossref phase in the same loop iteration.
     Fix: track window-heartbeated repo names, skip them in phase 3.
   - **inotify-ignore**: watchdog's recursive `schedule()` puts an inotify
     watch on **every** directory before any event filtering happens; with a
     few JS/Python repos that's tens of thousands of kernel watches, and
     every `npm install` / vite rebuild / `uv sync` storm wakes the process
     just to discard events by name. Fix: monkeypatch
     `watchdog.observers.inotify_c.Inotify` to prune `ignore_dirs` names at
     watch-creation time (`.git` is never pruned — branch-change detection
     watches it). On one real setup this dropped 42.8k watches to 10.8k.
     No-op on non-inotify platforms.
   - **unique-heartbeat-ts**: the loop stamped every phase's heartbeat with
     one shared `now`. aw-server ≤0.13.2 `replace_last_event` updates rows by
     `endtime = max(endtime)`, so two same-instant events for different repos
     get clobbered together by the next merge — events were silently
     overwritten and duplicated. Fix: fresh `datetime.now()` per heartbeat.
     Upstream fixed the server side in master (update by id), unreleased as
     of 2026-07.

## Applying

```bash
./apply-patches.sh            # idempotent apply (patch --forward semantics)
./apply-patches.sh --verify   # dry-run: report which patches are applied
```

The script locates the venv at `~/.local/share/pipx/venvs/aw-watcher-git`,
handles the python version in the path, and clears `__pycache__` afterwards.
Restart the watcher service after applying.

## When to reapply

After any `pipx reinstall aw-watcher-git` / `pipx upgrade aw-watcher-git` —
patched files live inside the venv and are overwritten by reinstalls.
