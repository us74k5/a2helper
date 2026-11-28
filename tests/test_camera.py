"""Camera direction from your own mouse and keys, lined up with the map by real positions."""
import math
import os
import sys
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
from aion2helper.camera import Camera  # noqa: E402
from aion2helper.tracker import PositionTracker  # noqa: E402

TURN = 3600          # mouse counts per full camera turn in these tests
SPEED = 650.0        # cm/s, the tracker's starting guess, so distances match


class Clock:
    t = 0.0

    def __call__(self):
        return self.t


class World:
    """You, walking with keys and turning with the mouse; the tracker sees only those and
    the occasional real reading (a dash or skill)."""

    def __init__(self, true_offset_deg=37.0):
        self.c = Clock()
        self.cam = Camera({"turn_counts": TURN}, clock=self.c)
        self.tr = PositionTracker(clock=self.c, camera=self.cam)
        self.true_offset = math.radians(true_offset_deg)   # unknown to the app
        self.x, self.y = 100000.0, -50000.0
        self.tr.update((self.x, self.y, 0.0))

    def turn(self, degrees):
        self.cam.on_key("BTN_RIGHT", True)
        counts = degrees / 360 * TURN
        for _ in range(10):
            self.cam.on_rel_x(counts / 10)
        self.cam.on_key("BTN_RIGHT", False)

    def walk(self, seconds, key="KEY_W", dt=0.05):
        self.cam.on_key(key, True)
        rel = self.cam.walk_rel()
        a = (rel if rel is not None else 0.0) + self.true_offset
        for _ in range(int(seconds / dt)):
            self.c.t += dt
            self.x += math.cos(a) * SPEED * dt
            self.y += math.sin(a) * SPEED * dt
            self.tr.note_movement()
            self.tr.advance()
        self.cam.on_key(key, False)
        self.c.t += 0.5
        self.tr.advance()

    def dash(self):
        self.c.t += 0.1
        self.tr.update((self.x, self.y, 0.0))

    def error_m(self):
        return math.hypot(self.tr.estimate[0] - self.x, self.tr.estimate[1] - self.y) / 100


class TestCamera(unittest.TestCase):
    def test_mouse_turns_the_camera(self):
        cam = Camera({"turn_counts": TURN})
        cam.on_rel_x(900)
        self.assertAlmostEqual(cam.rel_yaw(), math.pi / 2)

    def test_drag_to_turn_games_count_only_with_the_button_held(self):
        cam = Camera({"turn_counts": TURN, "turn_needs_button": True})
        cam.on_rel_x(900)
        self.assertEqual(cam.rel_yaw(), 0.0)
        cam.on_key("BTN_RIGHT", True)
        cam.on_rel_x(900)
        self.assertAlmostEqual(cam.rel_yaw(), math.pi / 2)

    def test_keys_give_direction_relative_to_camera(self):
        cam = Camera({"turn_counts": TURN})
        cam.on_key("KEY_D", True)
        self.assertAlmostEqual(cam.walk_rel(), math.pi / 2)
        cam.on_key("KEY_W", True)
        self.assertAlmostEqual(cam.walk_rel(), math.pi / 4)
        cam.on_key("KEY_W", False)
        cam.on_key("KEY_D", False)
        self.assertIsNone(cam.walk_rel())

    def test_calibration_one_full_circle(self):
        cfg = {}
        cam = Camera(cfg)
        self.assertIsNone(cam.walk_rel())
        cam.start_calibration()
        cam.on_key("BTN_RIGHT", True)
        for _ in range(30):
            cam.on_rel_x(-150)              # turning left works too
        cam.on_key("BTN_RIGHT", False)
        self.assertIn("4500", cam.finish_calibration())
        self.assertEqual(cfg["turn_counts"], 4500)

    def test_tiny_calibration_is_refused(self):
        cfg = {}
        cam = Camera(cfg)
        cam.start_calibration()
        self.assertIn("hardly any", cam.finish_calibration())
        self.assertNotIn("turn_counts", cfg)


class TestWalkingWithCamera(unittest.TestCase):
    def test_lines_up_with_the_map_then_follows_turns(self):
        w = World()
        w.walk(3.0)
        w.dash()                            # first real reading after walking: lines the camera up
        self.assertIsNotNone(w.cam.yaw())
        self.assertAlmostEqual(math.degrees(w.cam.yaw()) % 360, 37.0, delta=1.0)
        # the case that broke on a real recording: walk, turn around, walk back
        w.turn(180)
        w.walk(8.0)
        self.assertLess(w.error_m(), 2.0)
        w.turn(-90)
        w.walk(5.0, key="KEY_S")            # backwards and turned: still follows
        self.assertLess(w.error_m(), 2.0)

    def test_arrow_forward_is_the_camera(self):
        w = World(true_offset_deg=0)
        w.walk(3.0)
        w.dash()
        w.turn(90)                          # camera turned right without walking
        self.assertAlmostEqual(math.degrees(w.cam.yaw()), 90, delta=1.0)

    def test_without_calibration_old_behaviour(self):
        w = World()
        w.cam.cfg.clear()
        w.walk(3.0)
        w.dash()
        self.assertIsNone(w.cam.yaw())

    def test_unseen_turn_is_doubted_once(self):
        w = World(true_offset_deg=0)
        w.walk(3.0)
        w.dash()
        w.true_offset = math.radians(120)   # the character turned without the mouse (knockback, A/D turn…)
        w.walk(3.0)
        w.dash()
        self.assertAlmostEqual(math.degrees(w.cam.yaw()), 0, delta=1.0)    # one odd reading: kept
        w.walk(3.0)
        w.dash()
        self.assertAlmostEqual(math.degrees(w.cam.yaw()), 120, delta=1.0)  # it repeats: believed


if __name__ == "__main__":
    unittest.main()
