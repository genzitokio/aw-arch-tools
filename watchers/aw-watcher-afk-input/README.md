# aw-watcher-afk-input

Input-device-based AFK watcher: reads `/dev/input/event*` directly via evdev
to detect real keyboard/mouse activity.

**Why it exists:** on Wayland, `aw-watcher-afk`-style watchers rely on the
`ext-idle-notify` protocol, which is suppressed by idle inhibitors — a browser
tab playing audio (background music, rain sounds) keeps the session "active"
for hours while you're away. Physical input devices don't lie.

## Bucket

- **id**: `aw-watcher-afk-input_<hostname>`, **type**: `afkstatus`
- **payload**: `{"status": "afk" | "not-afk"}` — same shape as
  `aw-watcher-afk`, so downstream consumers can merge both sources.

## Behavior

- Idle timeout **300 s**; heartbeats once per second (client-side pre-merge
  batches the HTTP traffic). The loop runs at a fixed 1 Hz cadence — bursts
  of input events do not spin it.
- Time math uses `CLOCK_BOOTTIME`, so laptop suspend counts as idle time on
  resume instead of "still active".
- Devices are re-scanned every 60 s (bluetooth reconnects, USB hot-plug).
- Only keyboards, mice, touchpads and trackballs count: power buttons, lid
  switches, volume keys, gamepads and audio devices are filtered out so
  background hardware noise doesn't register as activity.

## Permissions

Reading `/dev/input` requires membership in the `input` group:

```bash
sudo usermod -aG input "$USER"
# log out and back in for the group to apply
```

## systemd

```bash
mkdir -p ~/.config/systemd/user
cp aw-watcher-afk-input.service ~/.config/systemd/user/
systemctl --user daemon-reload
systemctl --user enable --now aw-watcher-afk-input.service
```
