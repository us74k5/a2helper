"""Which way your camera looks: read from the minimap's view cone, filled in by your mouse and keys.

The minimap draws the camera's view cone; screen/minimap_helper.py reads it about 15 times a
second (set_cone). That is the source of truth whenever it's fresh. Between readings, or when
the minimap can't be read, the mouse and keys below carry it.

The game never sends camera direction or facing, and your client's packets are encrypted.
But the camera turns with the mouse, and you walk with W/A/S/D relative to it. So:

  * camera turn = sideways mouse movement times the turn per mouse count (measured once: you
    turn one full circle and say when you're done). With "turn_needs_button" set in the arrow
    settings, only movement while the right button is held counts (games that drag to turn);
  * which way that is on the map (the "offset") is learned from real positions: the way you
    really went between two of them, against the way your keys and camera said you walked.

No Qt here, so it can be tested on its own. Angles are radians in map coordinates, measured
like the position tracker's facing: atan2(dy, dx), growing as you turn right.
"""
from __future__ import annotations

import math
import threading
import time

CAMERA_BUTTON = "BTN_RIGHT"
# (forward, right) for each movement key
MOVE_KEYS = {"KEY_W": (1, 0), "KEY_S": (-1, 0), "KEY_A": (0, -1), "KEY_D": (0, 1)}
WATCHED = frozenset({CAMERA_BUTTON, *MOVE_KEYS})
MIN_TURN_COUNTS = 200       # a "full circle" smaller than this was a mistake
OFFSET_SMOOTH = 0.5         # share of each new offset reading that is taken
OFFSET_JUMP = math.radians(60)  # a reading this far off the current offset is doubted
OFFSET_CONFIRM = 2          # ...unless this many in a row agree with each other
RELEASE_S = 0.5             # just let go of the movement keys: you stopped, the packets trail off
CONE_FRESH_S = 0.6          # a minimap reading this recent is trusted outright


class Camera:
    def __init__(self, cfg: dict, clock=time.monotonic):
        self.clock = clock
        self.cone = None                # map angle from the minimap's view cone
        self.cone_time = -1e9
        self.cfg = cfg                  # the arrow settings; "turn_counts" = mouse counts per full turn
        self.lock = threading.Lock()
        self.counts = 0.0               # sideways mouse movement while turning, since start
        self.turning = False
        self.keys: set[str] = set()
        self.offset = None              # map angle the camera faces when counts == 0
        self._released = -1e9
        self._cal_start = None
        self._doubts: list[float] = []

    # -- input (key watcher thread)
    def on_key(self, name: str, down: bool) -> None:
        with self.lock:
            if name == CAMERA_BUTTON:
                self.turning = down
            elif name in MOVE_KEYS:
                (self.keys.add if down else self.keys.discard)(name)
                if not self.keys:
                    self._released = self.clock()

    def on_rel_x(self, dx: int) -> None:
        with self.lock:
            if self.turning or not self.cfg.get("turn_needs_button", False):
                self.counts += dx

    def set_cone(self, yaw: float) -> None:
        """A minimap reading: the map angle your camera looks."""
        self.cone, self.cone_time = yaw, self.clock()
        rel = self.rel_yaw()
        if rel is not None:
            self.offset = _wrap(yaw - rel)  # keeps the mouse lined up for between readings
            self._doubts.clear()

    @property
    def cone_fresh(self) -> bool:
        return self.cone is not None and self.clock() - self.cone_time <= CONE_FRESH_S

    # -- calibration: one full circle
    @property
    def calibrated(self) -> bool:
        return bool(self.cfg.get("turn_counts"))

    @property
    def calibrating(self) -> bool:
        return self._cal_start is not None

    def start_calibration(self) -> None:
        with self.lock:
            self._cal_start = self.counts

    def finish_calibration(self) -> str:
        with self.lock:
            if self._cal_start is None:
                return "camera calibration was not started"
            turn = abs(self.counts - self._cal_start)
            self._cal_start = None
            if turn < MIN_TURN_COUNTS:
                return ("hardly any camera turn was seen: turn the camera one full circle with "
                        "the mouse, then press Done")
            self.cfg["turn_counts"] = round(turn, 1)
            self.offset = None          # the old alignment used the old scale
            self._doubts.clear()
        return f"camera calibrated: {turn:.0f} mouse counts per full turn"

    # -- reading it
    def rel_yaw(self):
        """Camera turn since start (radians, right = +), or None if not calibrated."""
        per = self.cfg.get("turn_counts")
        if not per:
            return None
        with self.lock:
            return self.counts * 2 * math.pi / per

    def yaw(self):
        """Map angle the camera faces, or None if nothing tells us."""
        if self.cone_fresh:
            rel = self.rel_yaw()
            # plus any mouse turn since that reading, if the mouse is calibrated
            return self.cone if rel is None or self.offset is None else rel + self.offset
        rel = self.rel_yaw()
        if rel is None or self.offset is None:
            return None
        return rel + self.offset

    def walk_world(self, at=None):
        """Map angle your keys walk you, or None. With no key held (autorun, auto-path), the
        way the camera looks is the best guess."""
        yaw = self.yaw()
        if yaw is None:
            return None
        with self.lock:
            f = sum(MOVE_KEYS[k][0] for k in self.keys)
            r = sum(MOVE_KEYS[k][1] for k in self.keys)
        if f or r:
            return yaw + math.atan2(r, f)
        if (self.clock() if at is None else at) - self._released < RELEASE_S:
            return None                 # you just stopped
        return yaw

    def walk_rel(self):
        """Direction your keys are walking you, relative to the camera's start, or None."""
        rel = self.rel_yaw()
        if rel is None:
            return None
        with self.lock:
            f = sum(MOVE_KEYS[k][0] for k in self.keys)
            r = sum(MOVE_KEYS[k][1] for k in self.keys)
        if f == 0 and r == 0:
            return None
        return rel + math.atan2(r, f)

    # -- alignment with the map, from real positions
    def learn_offset(self, reading: float) -> None:
        """reading = (way you really went) - (way the keys and camera said), map radians."""
        if self.offset is None:
            self.offset = reading
            return
        diff = _wrap(reading - self.offset)
        if abs(diff) > OFFSET_JUMP:
            # a turn the mouse didn't show (or a knockback): believe it only if it repeats
            self._doubts = [d for d in self._doubts if abs(_wrap(d - reading)) <= OFFSET_JUMP]
            self._doubts.append(reading)
            if len(self._doubts) >= OFFSET_CONFIRM:
                self.offset = reading
                self._doubts.clear()
            return
        self._doubts.clear()
        self.offset = _wrap(self.offset + diff * OFFSET_SMOOTH)


def _wrap(a: float) -> float:
    return (a + math.pi) % (2 * math.pi) - math.pi
