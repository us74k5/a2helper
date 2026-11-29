"""The chime for 5 Insignia stacks: a short rising two-note bell, made here so it sounds the same
on Windows and Linux and can't be mistaken for the cube alert."""

from __future__ import annotations

import io
import logging
import math
import shutil
import struct
import subprocess
import sys
import wave
from pathlib import Path

log = logging.getLogger("aion2helper")
RATE = 22050
NOTES = ((0.00, 1318.5), (0.07, 1975.5))     # E6 then B6, the second just after the first
LENGTH_S = 0.45
VOLUME = 0.45


def chime_wav() -> bytes:
    n = int(RATE * LENGTH_S)
    frames = bytearray()
    for i in range(n):
        t = i / RATE
        v = 0.0
        for start, freq in NOTES:
            if t >= start:
                u = t - start
                env = math.exp(-u * 9.0) * min(1.0, u / 0.004)   # 4 ms attack: no click
                v += env * (math.sin(2 * math.pi * freq * u) + 0.25 * math.sin(4 * math.pi * freq * u))
        frames += struct.pack("<h", int(max(-1.0, min(1.0, v * VOLUME / 1.6)) * 32767))
    buf = io.BytesIO()
    with wave.open(buf, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(RATE)
        w.writeframes(bytes(frames))
    return buf.getvalue()


def chime_path(folder: Path) -> Path:
    """The chime's file in `folder`, written the first time."""
    path = Path(folder) / "insignia-chime.wav"
    data = chime_wav()
    if not path.exists() or path.read_bytes() != data:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
    return path


def play_chime(folder: Path) -> None:
    """Plays without waiting for it to finish."""
    try:
        path = chime_path(folder)
        if sys.platform == "win32":
            import winsound
            winsound.PlaySound(str(path), winsound.SND_FILENAME | winsound.SND_ASYNC | winsound.SND_NODEFAULT)
            return
        for player in ("pw-play", "paplay", "aplay"):
            if shutil.which(player):
                subprocess.Popen([player, str(path)], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
                return
        log.warning("no sound player found (pw-play, paplay or aplay) for the Insignia chime")
    except Exception as e:     # a sound must never break the overlay
        log.warning("Insignia chime: %s", e)
