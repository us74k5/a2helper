"""Runs the minimap reader (minimap_helper.py) under the system Python and passes on its readings.

Linux only: it needs the desktop's screen-sharing portal, PyGObject and GStreamer, which the
system Python has and the app's own environment doesn't. No Qt here.
"""
from __future__ import annotations

import json
import math
import os
import subprocess
import sys
import threading
from pathlib import Path

HELPER = Path(__file__).with_name("minimap_helper.py")
SYSTEM_PYTHON = "/usr/bin/python3"
DEFAULT_REGION = (0.8598, 0.0924, 0.1289, 0.1528)   # 2560x1440, default UI layout
MIN_SCORE = 50.0            # weaker "cones" were seen only where there was no minimap
JUMP_DEG = 100.0            # a reading this far from the last one must be confirmed by the next


def available() -> str:
    """Empty if the reader can run here, else why not."""
    if not sys.platform.startswith("linux"):
        return "reading the minimap is Linux only for now"
    if not os.path.exists(SYSTEM_PYTHON):
        return "no system Python to read the minimap with"
    return ""


class MinimapFeed:
    RETRY_S = 30.0

    def __init__(self, on_cone, on_status):
        self.on_cone = on_cone          # (screen degrees: 0 = right, 90 = down)
        self.on_status = on_status      # (text, is_error)
        self.proc = None
        self._last = None
        self._pending = None
        self._region = DEFAULT_REGION
        self._stopped = True

    @property
    def running(self) -> bool:
        return self.proc is not None and self.proc.poll() is None

    def start(self, region=DEFAULT_REGION) -> None:
        self._region, self._stopped = region, False
        if self.running:
            return
        why = available()
        if why:
            self.on_status(why, True)
            return
        cmd = [SYSTEM_PYTHON, "-I", str(HELPER), "--region", ",".join(f"{v:.4f}" for v in region)]
        try:
            self.proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                                         stdin=subprocess.DEVNULL, text=True, bufsize=1)
        except OSError as e:
            self.on_status(f"can't start the minimap reader: {e}", True)
            return
        threading.Thread(target=self._read, args=(self.proc,), name="minimap", daemon=True).start()

    def stop(self) -> None:
        self._stopped = True
        p, self.proc = self.proc, None
        if p is not None and p.poll() is None:
            p.terminate()
            try:
                p.wait(timeout=2)
            except subprocess.TimeoutExpired:
                p.kill()

    def _read(self, proc) -> None:
        for line in proc.stdout:
            try:
                msg = json.loads(line)
            except ValueError:
                continue
            if msg.get("t") == "cone":
                deg = msg.get("deg")
                if deg is not None and msg.get("score", 0) >= MIN_SCORE and self._steady(deg):
                    self.on_cone(float(deg))
            elif msg.get("t") in ("info", "error"):
                self.on_status(msg.get("msg", ""), msg["t"] == "error")
        if proc is self.proc and not self._stopped:
            self.on_status(f"the minimap reader stopped; trying again in {self.RETRY_S:.0f} s", True)
            t = threading.Timer(self.RETRY_S, self._retry, args=(proc,))
            t.daemon = True
            t.start()

    def _retry(self, dead) -> None:
        if self.proc is dead and not self._stopped:
            self.proc = None
            self.start(self._region)

    def _steady(self, deg: float) -> bool:
        if self._last is None or _gap(deg, self._last) <= JUMP_DEG:
            self._last, self._pending = deg, None
            return True
        if self._pending is not None and _gap(deg, self._pending) <= 30:
            self._last, self._pending = deg, None   # two in a row agree: a real fast turn
            return True
        self._pending = deg
        return False


def _gap(a: float, b: float) -> float:
    return abs((a - b + 180) % 360 - 180)


def screen_to_map_angle(deg: float, m) -> float | None:
    """A minimap screen direction to a map angle, using the map layer's calibration
    (world -> screen [[a, b], [c, d]]; the minimap is drawn the same way up as the world map)."""
    a, b, c, d = m
    det = a * d - b * c
    if abs(det) < 1e-12:
        return None
    sx, sy = math.cos(math.radians(deg)), math.sin(math.radians(deg))
    wx, wy = (d * sx - b * sy) / det, (-c * sx + a * sy) / det
    return math.atan2(wy, wx)
