"""Watches the minimap's view cone and prints which way your camera looks (Linux, GNOME/KDE Wayland).

Runs under the system Python (it needs PyGObject and GStreamer, which the desktop already has),
started by the overlay. One screen-share stream through the desktop portal stays open; only the
minimap's corner of each frame is read. The first start shows the desktop's "share your screen"
question once; the answer is remembered (restore token in the helper's config folder).

Prints one JSON line per reading on stdout:
  {"t":"cone","deg":<0..360, 0 = screen right, 90 = screen down>|null,"score":n}
  {"t":"info"|"error","msg":"..."}
  --once PATH: also saves the minimap crop as a PPM image there and exits.

It only looks at the screen; it never sends input or touches the game.
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import threading
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))

import gi  # noqa: E402

gi.require_version("Gio", "2.0")
gi.require_version("Gst", "1.0")
from gi.repository import Gio, GLib, Gst  # noqa: E402

from aion2helper.screen.cone import read_cone  # noqa: E402

PORTAL = "org.freedesktop.portal.Desktop"
ROOT = "/org/freedesktop/portal/desktop"
SC = "org.freedesktop.portal.ScreenCast"
DIALOG_WAIT = 120


def emit(obj):
    sys.stdout.write(json.dumps(obj) + "\n")
    sys.stdout.flush()


class PortalError(RuntimeError):
    pass


class Portal:
    def __init__(self):
        Gst.init(None)
        self.bus = Gio.bus_get_sync(Gio.BusType.SESSION, None)
        self.sender = self.bus.get_unique_name()[1:].replace(".", "_")
        self.responses = {}
        self.n = 0
        self.bus.signal_subscribe(PORTAL, "org.freedesktop.portal.Request", "Response", None, None,
                                  Gio.DBusSignalFlags.NONE, self._on_response, None)

    def _on_response(self, conn, snd, path, iface, sig, params, data):
        self.responses[path] = params.unpack()

    def request(self, method, args, opts, wait=15):
        self.n += 1
        token = f"a2h{os.getpid()}_{self.n}"
        opts["handle_token"] = GLib.Variant("s", token)
        handle = f"/org/freedesktop/portal/desktop/request/{self.sender}/{token}"
        sig = "(" + "".join(a[0] for a in args) + "a{sv})"
        self.bus.call_sync(PORTAL, ROOT, SC, method, GLib.Variant(sig, tuple(a[1] for a in args) + (opts,)),
                           None, Gio.DBusCallFlags.NONE, 30000, None)
        deadline = time.monotonic() + wait
        ctx = GLib.MainContext.default()
        while handle not in self.responses and time.monotonic() < deadline:
            while ctx.iteration(False):
                pass
            time.sleep(0.05)
        if handle not in self.responses:
            raise PortalError(f"the desktop didn't answer {method}")
        code, body = self.responses.pop(handle)
        if code != 0:
            raise PortalError("screen sharing was declined" if code == 1 else f"{method} failed ({code})")
        return body

    def open_stream(self, token_path):
        self.n += 1
        session = self.request("CreateSession", [], {
            "session_handle_token": GLib.Variant("s", f"a2hs{os.getpid()}_{self.n}")})["session_handle"]
        src = {"types": GLib.Variant("u", 1), "multiple": GLib.Variant("b", False),
               "cursor_mode": GLib.Variant("u", 1), "persist_mode": GLib.Variant("u", 2)}
        tok = None
        if os.path.exists(token_path):
            tok = open(token_path).read().strip() or None
        if tok:
            src["restore_token"] = GLib.Variant("s", tok)
        self.request("SelectSources", [("o", session)], src)
        if not tok:
            emit({"t": "info", "msg": "Allow screen sharing in the desktop's dialog (once) so the "
                                      "arrow can read your minimap"})
        try:
            body = self.request("Start", [("o", session), ("s", "")], {}, DIALOG_WAIT)
        except PortalError as e:
            # Only a real "no" means the saved permission is useless. A dialog nobody saw
            # (behind the game) times out; keep the permission for the next try.
            if tok and "declined" in str(e):
                os.remove(token_path)
            raise
        if "restore_token" in body:
            os.makedirs(os.path.dirname(token_path), exist_ok=True)
            with open(token_path, "w") as f:
                f.write(body["restore_token"])
        node = int(body["streams"][0][0])
        reply, fds = self.bus.call_with_unix_fd_list_sync(
            PORTAL, ROOT, SC, "OpenPipeWireRemote", GLib.Variant("(oa{sv})", (session, {})),
            GLib.VariantType.new("(h)"), Gio.DBusCallFlags.NONE, 30000, None, None)
        return fds.get(reply.unpack()[0]), node


class Frames:
    """Keeps only the newest frame's minimap crop (BGRx rows, as bytes).

    The desktop is asked for at most MAX_FPS frames, and GStreamer cuts out the minimap
    before Python sees anything. Copying every whole frame into Python (about 14 MB, at
    the game's frame rate) took half a CPU core and could cost the game frames."""
    MAX_FPS = 15

    def __init__(self, fd, node, region):
        self.region = region            # fractions of the monitor: x, y, w, h
        self.lock = threading.Lock()
        self.latest = None              # (width, height, bytes)
        self.count = 0
        w, h = self._screen_size(fd, node)
        fx, fy, fw, fh = region
        x0, y0 = int(fx * w), int(fy * h)
        cw, ch = max(8, int(fw * w)), max(8, int(fh * h))
        self.pipeline = Gst.parse_launch(
            f"pipewiresrc fd={os.dup(fd)} path={node} ! video/x-raw,max-framerate={self.MAX_FPS}/1 ! "
            f"videocrop left={x0} top={y0} right={max(0, w - x0 - cw)} bottom={max(0, h - y0 - ch)} ! "
            "videoconvert ! video/x-raw,format=BGRx ! "
            "appsink name=sink max-buffers=1 drop=true sync=false")
        self.sink = self.pipeline.get_by_name("sink")
        self.pipeline.set_state(Gst.State.PLAYING)
        threading.Thread(target=self._pump, daemon=True).start()

    @staticmethod
    def _screen_size(fd, node):
        """The shared screen's size, from one frame (nothing is copied)."""
        probe = Gst.parse_launch(f"pipewiresrc fd={os.dup(fd)} path={node} ! "
                                 "video/x-raw,max-framerate=5/1 ! appsink name=sink max-buffers=1 drop=true sync=false")
        sink = probe.get_by_name("sink")
        probe.set_state(Gst.State.PLAYING)
        try:
            sample = sink.emit("try-pull-sample", 10 * Gst.SECOND)
            if sample is None:
                raise PortalError("screen sharing started but sent no picture")
            s = sample.get_caps().get_structure(0)
            return s.get_value("width"), s.get_value("height")
        finally:
            probe.set_state(Gst.State.NULL)

    def _pump(self):
        while True:
            sample = self.sink.emit("try-pull-sample", Gst.SECOND // 2)
            if sample is None:
                if self.sink.get_property("eos"):
                    return
                continue
            s = sample.get_caps().get_structure(0)
            w, h = s.get_value("width"), s.get_value("height")
            buf = sample.get_buffer()
            ok, info = buf.map(Gst.MapFlags.READ)
            if not ok:
                continue
            try:
                data = info.data
                stride = info.size // h
                crop = data if stride == w * 4 else b"".join(
                    data[row * stride:row * stride + w * 4] for row in range(h))
            finally:
                buf.unmap(info)
            with self.lock:
                self.latest = (w, h, crop)
                self.count += 1


def cone_of(crop):
    w, h, px = crop

    def luma(x, y):
        xi, yi = int(x), int(y)
        if 0 <= xi < w and 0 <= yi < h:
            i = (yi * w + xi) * 4
            return (29 * px[i] + 150 * px[i + 1] + 77 * px[i + 2]) >> 8
        return 0
    return read_cone(luma, w / 2, h / 2, min(w, h) / 2 * 0.9)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--region", default="0.793,0.151,0.199,0.304",
                    help="minimap area as fractions of the monitor: x,y,w,h")
    ap.add_argument("--token", default=os.path.expanduser("~/.config/aion2-helper/screencast_token"))
    ap.add_argument("--hz", type=float, default=15.0)
    ap.add_argument("--once", help="save the minimap crop (PPM) here, print one reading, exit")
    args = ap.parse_args()
    region = tuple(float(v) for v in args.region.split(","))
    try:
        fd, node = Portal().open_stream(args.token)
    except (PortalError, GLib.Error) as e:
        emit({"t": "error", "msg": f"can't read the minimap: {e}"})
        return 1
    try:
        frames = Frames(fd, node, region)
    except (PortalError, GLib.Error) as e:
        emit({"t": "error", "msg": f"can't read the minimap: {e}"})
        return 1
    end = time.monotonic() + 10
    while frames.latest is None and time.monotonic() < end:
        time.sleep(0.05)
    if frames.latest is None:
        emit({"t": "error", "msg": "screen sharing started but sent no picture"})
        return 1
    emit({"t": "info", "msg": "reading the minimap"})
    if args.once:
        w, h, px = frames.latest
        rgb = bytearray(w * h * 3)
        rgb[0::3], rgb[1::3], rgb[2::3] = px[2::4], px[1::4], px[0::4]
        with open(args.once, "wb") as f:
            f.write(b"P6 %d %d 255\n" % (w, h) + bytes(rgb))
    period = 1.0 / args.hz
    last = -1
    while True:
        t0 = time.monotonic()
        with frames.lock:
            crop, n = frames.latest, frames.count
        if n != last:
            last = n
            got = cone_of(crop)
            emit({"t": "cone", "deg": round(got[0], 1) if got else None,
                  "score": round(got[1], 1) if got else 0})
            if args.once:
                return 0
        time.sleep(max(0.0, period - (time.monotonic() - t0)))


if __name__ == "__main__":
    sys.exit(main())
