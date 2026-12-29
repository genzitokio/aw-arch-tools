#!/usr/bin/env python3
"""aw-watcher-afk-input — input-device-based AFK watcher.

Reads /dev/input/event* directly via evdev to track real keyboard/mouse
activity, bypassing Wayland's idle inhibitor (which causes aw-awatcher to
miss AFK whenever Chrome plays audio/video, e.g. background rain sounds).

Bucket: aw-watcher-afk-input_<host>, type afkstatus (same shape as
aw-watcher-afk so daily.py can swap sources without touching schema).

Time math uses CLOCK_BOOTTIME so that suspend-while-closed-laptop counts
as idle time on resume. Device list is re-scanned every 60s to handle
hot-plug (bluetooth keyboards reconnecting, USB devices being plugged in).

Devices are filtered to keyboards, mice, touchpads, and trackballs only —
power buttons, lid switches, audio mute keys, and gaming pads are skipped
so background hardware events don't masquerade as user activity.
"""
from __future__ import annotations

import logging
import os
import select
import signal
import socket
import sys
import time
from datetime import datetime, timedelta, timezone

import evdev
from aw_client import ActivityWatchClient
from aw_core.models import Event

# ----- Config -----

HOST = socket.gethostname()
CLIENT_NAME = "aw-watcher-afk-input"
BUCKET_ID = f"{CLIENT_NAME}_{HOST}"
BUCKET_TYPE = "afkstatus"

IDLE_TIMEOUT = 300  # seconds - same as aw-awatcher --idle-timeout 300
HEARTBEAT_PULSETIME = 10  # seconds - how long aw-server merges afk heartbeats
SUSPEND_GAP_THRESHOLD = 60  # seconds - tick gap while idle indicating suspend/resume
ACTIVE_PULSETIME = IDLE_TIMEOUT + HEARTBEAT_PULSETIME  # bridges pauses < IDLE_TIMEOUT
DEVICE_RESCAN_INTERVAL = 60  # seconds - how often to rescan /dev/input
TICK_INTERVAL = 1.0  # seconds - heartbeat tick

# evdev capability bits we accept as "real user input"
EV_KEY = evdev.ecodes.EV_KEY
EV_REL = evdev.ecodes.EV_REL
EV_ABS = evdev.ecodes.EV_ABS

# Names that are technically input devices but are NOT user activity —
# excluded so they don't generate phantom not-afk events.
DEVICE_NAME_BLOCKLIST_KEYWORDS = (
    "lid switch",
    "sleep button",
    "power button",
    "video bus",
    "pc speaker",
    "wmi hotkeys",
    "consumer control",   # volume keys etc.
    "system control",     # power off, sleep
    "gaming controller",  # MS gamepad on the desk drifting
    "gamepad",
    "joystick",
    "mic",                # audio inputs (HDA mics, fifine etc.)
    "microphone",
    "headphone",
    "hdmi",
)

logging.basicConfig(
    format="%(asctime)s [%(name)s] %(levelname)s: %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S",
    level=logging.INFO,
)
log = logging.getLogger(CLIENT_NAME)


# ----- Time helpers -----

def boottime() -> float:
    """Monotonic clock that keeps ticking during suspend.

    aw-awatcher uses wall clock + process-monotonic, which means a
    suspended laptop wakes up thinking the user is still active.
    CLOCK_BOOTTIME advances during sleep so 8 hours of suspend → 8 hours
    of idle, which is what we want.
    """
    return time.clock_gettime(time.CLOCK_BOOTTIME)


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


# ----- Device discovery -----

def is_user_input_device(dev: evdev.InputDevice) -> bool:
    """True for keyboards, mice, touchpads, trackballs.

    Filter strategy: name blocklist (cheap rejection of system buttons and
    audio devices), then a positive capability check — must have either
    EV_REL (mouse-like motion) or EV_KEY with at least one key in the
    KEY_A..KEY_Z range or BTN_LEFT/BTN_TOUCH (real keyboards/pointing).
    """
    name = (dev.name or "").lower()
    for keyword in DEVICE_NAME_BLOCKLIST_KEYWORDS:
        if keyword in name:
            return False

    caps = dev.capabilities()
    if EV_REL in caps:
        # Anything with relative motion = mouse, trackball, scroll wheel
        return True
    if EV_KEY in caps:
        keys = set(caps[EV_KEY])
        # Real keyboard if it has letter keys
        if evdev.ecodes.KEY_A in keys or evdev.ecodes.KEY_SPACE in keys:
            return True
        # Mouse buttons or touch
        if evdev.ecodes.BTN_LEFT in keys or evdev.ecodes.BTN_TOUCH in keys:
            return True
    return False


def discover_devices() -> dict[str, evdev.InputDevice]:
    """Return {path: InputDevice} for every accepted user-input device."""
    found: dict[str, evdev.InputDevice] = {}
    for path in evdev.list_devices():
        try:
            dev = evdev.InputDevice(path)
        except (PermissionError, OSError) as e:
            log.warning("cannot open %s: %s", path, e)
            continue
        if is_user_input_device(dev):
            found[path] = dev
        else:
            dev.close()
    return found


# ----- Main loop -----

class AfkInputWatcher:
    def __init__(self, client: ActivityWatchClient):
        self.client = client
        self.devices: dict[str, evdev.InputDevice] = {}
        self.last_input_boottime = boottime()
        self.last_input_utc: datetime | None = None
        self.last_tick_boottime: float | None = None
        self.last_tick_utc: datetime | None = None
        self.is_idle = True  # stay idle until real input arrives (no phantom boot active time)
        self.next_rescan = 0.0
        self._stopping = False

    def stop(self, *_):
        log.info("stopping")
        self._stopping = True

    def rescan_devices(self):
        new = discover_devices()
        # Close devices that disappeared
        gone = set(self.devices) - set(new)
        for path in gone:
            try:
                self.devices[path].close()
            except Exception:
                pass
            log.info("device gone: %s", path)
        # Adopt new devices
        added = set(new) - set(self.devices)
        for path in added:
            log.info("device added: %s %r", path, new[path].name)
        self.devices = new
        self.next_rescan = boottime() + DEVICE_RESCAN_INTERVAL

    def drain_input(self, timeout: float) -> bool:
        """Block up to `timeout` seconds waiting for any input event.

        Returns True if at least one event was read (user is active),
        False on timeout. All pending events are consumed (we don't care
        what they are, only that they happened).
        """
        if not self.devices:
            time.sleep(timeout)
            return False
        fds = {dev.fd: dev for dev in self.devices.values()}
        try:
            ready, _, _ = select.select(fds.keys(), [], [], timeout)
        except (OSError, ValueError) as e:
            log.warning("select failed, rescanning: %s", e)
            self.next_rescan = 0
            return False
        if not ready:
            return False
        any_event = False
        for fd in ready:
            dev = fds[fd]
            try:
                for _ in dev.read():
                    any_event = True
            except OSError as e:
                log.warning("read %s failed: %s", dev.path, e)
                self.next_rescan = 0
        return any_event

    def heartbeat(self, status: str, timestamp: datetime | None = None, duration: float = 0.0, pulsetime: float | None = None):
        """Send a heartbeat for the current AFK status.

        AW server merges consecutive heartbeats with the same payload
        into one event as long as gaps are <= pulsetime. So a 3-hour
        not-afk run becomes one event of duration 3h.
        """
        ts = timestamp if timestamp is not None else utcnow()
        pt = HEARTBEAT_PULSETIME if pulsetime is None else pulsetime
        event = Event(timestamp=ts, duration=duration, data={"status": status})
        try:
            self.client.heartbeat(BUCKET_ID, event, pulsetime=pt, queued=True)
        except Exception as e:
            log.warning("heartbeat failed: %s", e)

    def handle_tick(self, had_input: bool, now_bt: float, now_utc: datetime):
        """Process one tick of input state and emit heartbeats.

        While active, emit not-afk only on ticks with real input using
        ACTIVE_PULSETIME (> IDLE_TIMEOUT), so short pauses merge on resume
        while idle transitions never leave a trailing not-afk tail overlapping
        the backdated afk event. Check IDLE_TIMEOUT before handling input so
        waking from suspend with an immediate keypress still records the sleep
        gap as afk.
        """
        emitted_afk_now = False
        seconds_idle = max(0.0, now_bt - self.last_input_boottime)
        if (
            self.is_idle
            and self.last_tick_boottime is not None
            and self.last_tick_utc is not None
            and (now_bt - self.last_tick_boottime) > SUSPEND_GAP_THRESHOLD
        ):
            tick_gap = max(0.0, now_bt - self.last_tick_boottime)
            if self.last_tick_utc <= now_utc:
                sleep_start = self.last_tick_utc
                sleep_dur = (now_utc - sleep_start).total_seconds()
            else:
                sleep_start = now_utc - timedelta(seconds=tick_gap)
                sleep_dur = tick_gap
            log.info("afk (bridged %ds suspend gap while idle)", int(sleep_dur))
            self.heartbeat("afk", timestamp=sleep_start, duration=sleep_dur)
            emitted_afk_now = True
        elif not self.is_idle and seconds_idle >= IDLE_TIMEOUT:
            log.info("afk (no input for %ds)", int(seconds_idle))
            self.is_idle = True
            if self.last_input_utc is not None and self.last_input_utc <= now_utc:
                afk_start = self.last_input_utc
                afk_duration = (now_utc - afk_start).total_seconds()
            else:
                afk_start = now_utc - timedelta(seconds=seconds_idle)
                afk_duration = seconds_idle
            self.heartbeat("afk", timestamp=afk_start, duration=afk_duration)
            if not had_input:
                self.last_tick_boottime = now_bt
                self.last_tick_utc = now_utc
                return
            emitted_afk_now = True

        self.last_tick_boottime = now_bt
        self.last_tick_utc = now_utc

        if had_input:
            self.last_input_boottime = now_bt
            self.last_input_utc = now_utc
            if self.is_idle:
                log.info("not-afk (input resumed)")
                if not emitted_afk_now:
                    self.heartbeat("afk", timestamp=now_utc, duration=0.0)
                self.is_idle = False
            self.heartbeat(
                "not-afk",
                timestamp=now_utc,
                duration=0.0,
                pulsetime=ACTIVE_PULSETIME,
            )
            return

        if self.is_idle and not emitted_afk_now:
            self.heartbeat("afk", timestamp=now_utc, duration=0.0)

    def run(self):
        signal.signal(signal.SIGTERM, self.stop)
        signal.signal(signal.SIGINT, self.stop)

        self.client.create_bucket(BUCKET_ID, event_type=BUCKET_TYPE, queued=False)
        log.info("bucket ready: %s", BUCKET_ID)

        self.rescan_devices()
        log.info("watching %d input devices, idle_timeout=%ds", len(self.devices), IDLE_TIMEOUT)

        while not self._stopping:
            if boottime() >= self.next_rescan:
                self.rescan_devices()

            # Fixed-cadence tick. select() returns on the FIRST event batch,
            # which during active mouse use is within milliseconds — without
            # the sleep below the loop would spin at input-batch rate
            # (hundreds of iterations/sec), burning CPU on heartbeats that
            # all pre-merge anyway. Once we know "there was input this tick"
            # we sleep out the tick's remainder: we never parse event
            # contents, so kernel-side buffer overflow (SYN_DROPPED) while
            # we sleep is harmless — leftovers are drained next tick.
            tick_end = boottime() + TICK_INTERVAL
            had_input = self.drain_input(TICK_INTERVAL)
            if had_input:
                remaining = tick_end - boottime()
                if remaining > 0:
                    time.sleep(remaining)

            self.handle_tick(had_input, boottime(), utcnow())

        # cleanup
        for dev in self.devices.values():
            try:
                dev.close()
            except Exception:
                pass


def main():
    if not evdev.list_devices():
        log.error(
            "no input devices visible — check that user is in group 'input' "
            "and has logged in fresh after group change"
        )
        sys.exit(1)

    client = ActivityWatchClient(CLIENT_NAME, testing=False)
    client.connect()
    watcher = AfkInputWatcher(client)
    try:
        watcher.run()
    finally:
        try:
            client.disconnect()
        except Exception:
            pass


if __name__ == "__main__":
    main()
