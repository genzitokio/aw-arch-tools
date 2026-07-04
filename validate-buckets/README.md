# validate-buckets

Contract validator for ActivityWatch buckets. Checks, for each configured
bucket:

- **envelope** — `id` / `timestamp` / `duration` present with correct types;
- **payload schema** — required `data` fields and their types;
- **enum values** — e.g. `status ∈ {afk, not-afk}`;
- **liveness** — for buckets marked `active`, the last event must have ended
  recently. Age is measured from the **end** of the latest event
  (`timestamp + duration`), not its start: AW watchers emit long-lived
  heartbeat events whose duration keeps growing, so the start can be hours
  old while the event is still live.

## Usage

```bash
./validate_buckets.py                 # human-readable report
./validate_buckets.py --exit-nonzero  # exit 1 on any violation (for timers/CI)
./validate_buckets.py --last 200      # validate a bigger sample per bucket
```

## Configuration

Edit the `SCHEMAS` dict at the top of the script to match *your* buckets —
the defaults describe a setup with `awatcher` (window+afk), the
`aw-watcher-web` browser extension, `aw-watcher-git`, and the watchers from
this repo. Bucket names are `<watcher>_<hostname>`; the hostname is taken
from `socket.gethostname()` at runtime.

A typical use is a systemd user timer that runs it every few minutes and
fires a desktop notification on failures.
