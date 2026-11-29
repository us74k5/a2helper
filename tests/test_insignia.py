"""Assassin: Insignia stacks read from abnormal records, the chime, and auto Insignia Explosion."""
import io
import os
import struct
import sys
import tempfile
import threading
import unittest
import wave
from pathlib import Path
from unittest import mock

HERE = os.path.dirname(__file__)
sys.path.insert(0, os.path.join(HERE, ".."))
from aion2helper import settings as S  # noqa: E402
from aion2helper.capture import core  # noqa: E402
from aion2helper.capture.core import INSIGNIA, Insignia, parse_abnormal, varint  # noqa: E402
from aion2helper.chime import chime_wav  # noqa: E402
from aion2helper.macro import Macro  # noqa: E402

ME, OTHER, MOB, MOB2 = 2622, 3100, 7003, 7044
NOW = 1_795_000_000_000.0       # our wall clock, ms


def applied(target, instance, caster, abnormal=INSIGNIA, length=10_000, end=None, op=core.OP_BUFF_A,
            skill=13110000, restarted=1):
    """A 2a 38 (added) or 2b 38 (changed) record in the A2Tools/Daevalog layout."""
    end = NOW + length if end is None else end
    flags = 0x02 if skill is not None else 0x00
    body = struct.pack("<H", op) + varint(target) + (b"\x01" if op == core.OP_BUFF_A else b"")
    body += bytes([flags]) + varint(instance) + struct.pack("<Iqq", abnormal, length, int(end))
    body += varint(caster) + b"\x0a" + (struct.pack("<I", skill) if skill is not None else b"")
    return body + bytes([restarted]) + struct.pack("<fff", 1000.0, 2000.0, 30.0)


def removed(target, *instances, by_skill=False):
    body = struct.pack("<H", core.OP_ABN_REMOVED) + varint(target) + bytes([len(instances)])
    for inst in instances:
        if by_skill:
            body += b"\x07" + varint(inst) + b"\x0b" + varint(ME) + struct.pack("<II", 13130000, 1)
        else:
            body += b"\x01" + varint(inst) + b"\x01"
    return body


class TestParse(unittest.TestCase):
    def test_add_and_change(self):
        self.assertEqual(parse_abnormal(applied(MOB, 40, ME)),
                         ("set", MOB, 40, INSIGNIA, 10_000, int(NOW + 10_000), ME))
        rec = parse_abnormal(applied(MOB, 300, ME, op=core.OP_BUFF_B, skill=None))
        self.assertEqual(rec[:3], ("set", MOB, 300))

    def test_removal_both_kinds(self):
        self.assertEqual(parse_abnormal(removed(MOB, 40, 41)), ("removed", MOB, [40, 41]))
        self.assertEqual(parse_abnormal(removed(MOB, 40, by_skill=True)), ("removed", MOB, [40]))

    def test_wrong_length_is_refused(self):
        self.assertIsNone(parse_abnormal(applied(MOB, 40, ME) + b"\x00"))
        self.assertIsNone(parse_abnormal(applied(MOB, 40, ME)[:-1]))
        self.assertIsNone(parse_abnormal(removed(MOB, 40) + b"\x00"))
        self.assertIsNone(parse_abnormal(b"\x2a\x38"))


class TestInsignia(unittest.TestCase):
    def setUp(self):
        self.now = NOW
        self.ins = Insignia(wall_ms=lambda: self.now)

    def stack(self, n, target=MOB, start=0, caster=ME):
        for i in range(start, start + n):
            self.assertTrue(self.ins.on_s2c(applied(target, 100 + i, caster), ME) or caster != ME)

    def test_counts_your_stacks_to_five(self):
        self.stack(4)
        self.assertEqual(self.ins.count(), 4)
        self.stack(1, start=4)
        self.assertEqual(self.ins.count(), 5)

    def test_someone_elses_insignia_and_other_buffs_do_not_count(self):
        self.stack(3, caster=OTHER)
        self.ins.on_s2c(applied(MOB, 1, ME, abnormal=231), ME)
        self.assertEqual(self.ins.count(), 0)
        self.assertFalse(self.ins.on_s2c(applied(MOB, 2, ME), None))   # who you are is not known yet

    def test_explosion_takes_stacks_off(self):
        self.stack(5)
        self.assertTrue(self.ins.on_s2c(removed(MOB, 100, 101, 102, by_skill=True), ME))
        self.assertEqual(self.ins.count(), 2)                          # the specialty keeps two

    def test_stacks_run_out(self):
        self.stack(5)
        self.now += 10_001
        self.assertEqual(self.ins.count(), 0)

    def test_a_sixth_pushes_out_the_oldest(self):
        self.stack(7)
        self.assertEqual(self.ins.count(), 5)
        self.ins.on_s2c(removed(MOB, 106), ME)
        self.assertEqual(self.ins.count(), 4)

    def test_renewing_a_stack_keeps_the_count(self):
        self.stack(3)
        self.ins.on_s2c(applied(MOB, 101, ME, op=core.OP_BUFF_B, end=NOW + 20_000), ME)
        self.assertEqual(self.ins.count(), 3)
        self.now += 15_000                                             # only the renewed one is left
        self.assertEqual(self.ins.count(), 1)

    def test_server_clock_ahead_of_ours(self):
        skew = 90_000.0
        for i in range(5):
            self.ins.on_s2c(applied(MOB, i, ME, end=NOW + skew + 10_000), ME)
        self.assertEqual(self.ins.count(), 5)
        self.now += 9_000
        self.assertEqual(self.ins.count(), 5)
        self.now += 2_000
        self.assertEqual(self.ins.count(), 0)

    def test_follows_the_enemy_you_are_stacking(self):
        self.stack(5)
        self.stack(1, target=MOB2)
        self.assertEqual((self.ins.target, self.ins.count()), (MOB2, 1))

    def test_map_load_forgets(self):
        self.stack(5)
        body = struct.pack("<H", core.OP_MAP_LOAD) + bytes(32)
        self.assertTrue(self.ins.on_s2c(body, ME))
        self.assertEqual(self.ins.count(), 0)


class FakeState:
    def __init__(self):
        self.lock = threading.Lock()
        self.player_pos = None
        self.cubes = {}


class FakeEngine:
    def __init__(self, state):
        self.state = state

    def handle_frame(self, body, *a, **k):
        pass

    def feed_payload(self, *a):
        pass


class TestSnapshot(unittest.TestCase):
    def test_stacks_go_out_at_once(self):
        snaps = []
        s = core.Session(type("War", (), {"RadarState": FakeState, "PureStreamEngine": FakeEngine}), snaps.append)
        s.own.me = ME
        s.insignia.wall_ms = lambda: NOW
        s.maybe_send(force=True)
        self.assertEqual(snaps[-1]["ins"], 0)
        for i in range(5):
            s.engine.handle_frame(applied(MOB, i, ME))
            s.maybe_send()          # well inside the 15-a-second limit: stack changes still go out
        self.assertEqual([m["ins"] for m in snaps], [0, 1, 2, 3, 4, 5])
        self.assertEqual(snaps[-1]["ins_tgt"], MOB)


class FakeOutput:
    def __init__(self, keys):
        self.keys = keys
        self.events = []

    def key_down(self, k):
        self.events.append(("down", k))

    def key_up(self, k):
        self.events.append(("up", k))

    def tap(self, k, hold_s):
        self.events.append(("tap", k))

    def close(self):
        pass


class Clock:
    t = 100.0

    def __call__(self):
        return self.t


class TestAutoExplosion(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.env = mock.patch.dict(os.environ, {"XDG_CONFIG_HOME": self.tmp.name, "APPDATA": self.tmp.name})
        self.env.start()
        self.outs = []

    def tearDown(self):
        self.env.stop()
        self.tmp.cleanup()

    def macro(self, **m):
        st = S.Settings(Path(self.tmp.name) / "config.json")
        if m:
            st.update("macro", m)
        clock = Clock()
        mac = Macro(st, output_factory=lambda keys: self.outs.append(FakeOutput(keys)) or self.outs[-1], clock=clock)
        mac.start()
        mac._stop.set()
        mac._thread.join()
        return mac, clock, self.outs[-1]

    @staticmethod
    def taps(out):
        return [e for e in out.events if e == ("tap", "KEY_4")]

    def test_taps_at_five_while_playing(self):
        mac, clock, out = self.macro(insignia_key="KEY_4", insignia_auto=True)
        self.assertEqual(out.keys, ["KEY_F9", "BTN_LEFT", "KEY_4"])
        mac.set_insignia(5)
        mac.step(clock())
        self.assertEqual(self.taps(out), [])           # not playing: nothing
        mac.on_key("BTN_RIGHT", True)
        mac.set_insignia(4)
        mac.step(clock())
        self.assertEqual(self.taps(out), [])
        mac.set_insignia(5)
        mac.step(clock())
        self.assertEqual(len(self.taps(out)), 1)
        clock.t += 0.1
        mac.step(clock())
        self.assertEqual(len(self.taps(out)), 1)       # not hammered
        clock.t += 0.25
        mac.step(clock())
        self.assertEqual(len(self.taps(out)), 2)       # still 5 (on cooldown?): tried again

    def test_explosion_then_the_next_five_fire_at_once(self):
        mac, clock, out = self.macro(insignia_key="KEY_4", insignia_auto=True)
        mac.on_key("BTN_RIGHT", True)
        mac.set_insignia(5)
        mac.step(clock())
        mac.set_insignia(2)
        clock.t += 0.05
        mac.step(clock())
        mac.set_insignia(5)
        clock.t += 0.05
        mac.step(clock())
        self.assertEqual(len(self.taps(out)), 2)

    def test_toggle_off_never_taps(self):
        mac, clock, out = self.macro(insignia_key="KEY_4", insignia_auto=False)
        mac.on_key("BTN_RIGHT", True)
        mac.set_insignia(5)
        mac.step(clock())
        self.assertEqual(self.taps(out), [])

    def test_old_count_is_not_trusted(self):
        mac, clock, out = self.macro(insignia_key="KEY_4", insignia_auto=True)
        mac.on_key("BTN_RIGHT", True)
        mac.set_insignia(5)
        clock.t += 10                                  # the capture went quiet
        mac.step(clock())
        self.assertEqual(self.taps(out), [])
        self.assertIsNone(mac.status()["insignia"])

    def test_settings(self):
        st = S.Settings(Path(self.tmp.name) / "config.json")
        self.assertEqual((st.data["macro"]["insignia_auto"], st.data["macro"]["insignia_key"]), (False, ""))
        for bad in ({"insignia_auto": True}, {"insignia_key": "KEY_F9"}, {"insignia_key": "BTN_RIGHT"},
                    {"insignia_key": "KEY_NOPE"}, {"insignia_key": "KEY_4", "insignia_auto": "yes"}):
            with self.assertRaises(S.SettingsError, msg=bad):
                st.update("macro", bad)
        st.update("macro", {"insignia_key": "KEY_4", "insignia_auto": True})
        self.assertTrue(st.data["macro"]["insignia_auto"])


class TestDisplay(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
        from PySide6.QtWidgets import QApplication
        cls.app = QApplication.instance() or QApplication([])

    def test_five_circles_fit_and_moving_saves_the_spot(self):
        from aion2helper.overlay import InsigniaWindow, Model
        saved = []
        cfg = {"visible": True, "x": 300, "y": 400, "size": 200}
        w = InsigniaWindow(Model(), cfg, lambda: saved.append(1))
        size, rc, _, pts, height = w._layout()
        self.assertEqual(len(pts), 5)
        for pt in pts:
            self.assertTrue(rc <= pt.x() <= size - rc and rc <= pt.y() <= height - rc)
        self.assertLess(pts[2].y(), pts[0].y())        # an arc: the middle one is highest
        w.set_moving(True)
        w.move(640, 360)
        w.set_moving(False)
        self.assertEqual((cfg["x"], cfg["y"], saved), (640, 360, [1]))


class FakeFeed:
    def __init__(self, parser_dir, *callbacks):
        self.parser_dir, self.running, self.starts = parser_dir, False, 0

    def start(self, *a):
        self.running, self.starts = True, self.starts + 1

    def stop(self):
        self.running = False


class TestWithoutCubeOverlay(unittest.TestCase):
    """The stack display and auto Insignia Explosion work with the cube overlay switched off."""

    @classmethod
    def setUpClass(cls):
        os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
        from PySide6.QtWidgets import QApplication
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.env = mock.patch.dict(os.environ, {"XDG_CONFIG_HOME": self.tmp.name,
                                                "AION2_HELPER_DATA": self.tmp.name})
        self.env.start()
        Path(self.tmp.name, "upstream").mkdir()
        Path(self.tmp.name, "upstream", core.PARSER_FILE).write_text("")

    def tearDown(self):
        self.env.stop()
        self.tmp.cleanup()

    def controller(self, **overlay):
        from aion2helper import overlay as O
        st = S.Settings(Path(self.tmp.name) / "config.json")
        st.data["overlay"].update(overlay)
        with mock.patch("aion2helper.capture.feed.CaptureFeed", FakeFeed):
            c = O.OverlayController(st, Path(self.tmp.name, "upstream"))
        c.minimap.start = c.minimap.stop = lambda *a: None     # no real screen reader in tests
        c.start()
        return c, st

    def test_display_on_starts_the_capture_and_shows_at_once(self):
        c, _ = self.controller(enabled=False)
        self.assertTrue(c.feed.running)
        self.assertTrue(c.ins_win.isVisible())          # no waiting for a first stack
        self.assertFalse(c.radar.isVisible())
        c.command("insignia-move")
        self.assertTrue(c.ins_win.moving)
        c.command("insignia-move")
        c.command("insignia")                           # display off, auto off: nothing needs it
        self.assertFalse(c.ins_win.isVisible())
        self.assertFalse(c.feed.running)

    def test_auto_alone_keeps_the_capture(self):
        c, st = self.controller(enabled=False)
        c.command("insignia")
        st.update("macro", {"insignia_key": "KEY_E", "insignia_auto": True})
        c.command("insignia-sync")
        self.assertTrue(c.feed.running)

    def test_cube_overlay_off_keeps_the_capture_for_insignia(self):
        c, _ = self.controller(enabled=True)
        c.command("disable")
        self.assertTrue(c.feed.running)
        self.assertTrue(c.ins_win.isVisible())
        self.assertFalse(c.radar.isVisible())


class TestChime(unittest.TestCase):
    def test_is_a_short_wav(self):
        with wave.open(io.BytesIO(chime_wav())) as w:
            self.assertEqual((w.getnchannels(), w.getsampwidth()), (1, 2))
            self.assertLess(w.getnframes() / w.getframerate(), 1.0)


if __name__ == "__main__":
    unittest.main()
