"""Reading the camera direction from the minimap's view cone."""
import math
import os
import sys
import unittest

HERE = os.path.dirname(__file__)
sys.path.insert(0, os.path.join(HERE, ".."))
from aion2helper.camera import Camera  # noqa: E402
from aion2helper.screen.cone import read_cone  # noqa: E402
from aion2helper.screen.feed import MinimapFeed, screen_to_map_angle  # noqa: E402

M = [0.0, 0.0063, -0.0063, 0.0]     # a real calibration: world +x is screen up, +y screen right


def synthetic_minimap(view_deg, w=330, h=220, half_width=56):
    """Dark map, a lighter wedge toward view_deg with bright edge lines, a bright disc in the middle."""
    cx, cy = w / 2, h / 2

    def luma(x, y):
        dx, dy = x - cx, y - cy
        r = math.hypot(dx, dy)
        if r < 28:
            return 230
        a = math.degrees(math.atan2(dy, dx))
        off = abs((a - view_deg + 180) % 360 - 180)
        if abs(off - half_width) < 1.2:
            return 240
        base = 120 + 25 * math.sin(x / 9.0) * math.cos(y / 13.0)     # some terrain texture
        return base + (45 if off < half_width else 0)
    return luma, cx, cy


class TestCone(unittest.TestCase):
    def test_reads_the_view_in_every_direction(self):
        for view in range(0, 360, 15):
            luma, cx, cy = synthetic_minimap(view)
            deg, score = read_cone(luma, cx, cy, 110)
            self.assertLess(abs((deg - view + 180) % 360 - 180), 3, view)

    def test_no_cone_no_reading(self):
        got = read_cone(lambda x, y: 120 + 25 * math.sin(x / 9.0), 165, 110, 110)
        self.assertTrue(got is None or got[1] < 50)


class TestScreenToMap(unittest.TestCase):
    def test_up_is_world_x_and_right_is_world_y(self):
        self.assertAlmostEqual(screen_to_map_angle(270, M), 0.0)             # screen up
        self.assertAlmostEqual(screen_to_map_angle(0, M), math.pi / 2)       # screen right

    def test_flat_calibration_gives_nothing(self):
        self.assertIsNone(screen_to_map_angle(0, [0, 0, 0, 0]))


class TestJumpGuard(unittest.TestCase):
    def test_one_wild_reading_is_held_back(self):
        got = []
        f = MinimapFeed(got.append, lambda *a: None)
        for deg in (10, 15, 190, 20):
            if f._steady(deg):
                got.append(deg)
        self.assertEqual(got, [10, 15, 20])

    def test_a_real_fast_turn_follows_on_the_second_reading(self):
        got = []
        f = MinimapFeed(got.append, lambda *a: None)
        for deg in (10, 190, 192, 195):
            if f._steady(deg):
                got.append(deg)
        self.assertEqual(got, [10, 192, 195])


class Clock:
    t = 0.0

    def __call__(self):
        return self.t


class TestCameraFromCone(unittest.TestCase):
    def test_cone_is_the_camera_without_any_calibration(self):
        c = Clock()
        cam = Camera({}, clock=c)
        self.assertIsNone(cam.yaw())
        cam.set_cone(1.0)
        self.assertAlmostEqual(cam.yaw(), 1.0)
        cam.on_key("KEY_D", True)
        self.assertAlmostEqual(cam.walk_world(), 1.0 + math.pi / 2)
        c.t += 5                                    # the minimap went away (menu, big map)
        self.assertIsNone(cam.yaw())

    def test_mouse_fills_in_between_readings(self):
        c = Clock()
        cam = Camera({"turn_counts": 3600}, clock=c)
        cam.set_cone(0.0)
        cam.on_rel_x(900)                           # a quarter turn right since that reading
        self.assertAlmostEqual(cam.yaw(), math.pi / 2)
        c.t += 5
        self.assertAlmostEqual(cam.yaw(), math.pi / 2)      # minimap gone: the mouse carries on

    def test_auto_path_walks_where_you_look(self):
        c = Clock()
        cam = Camera({}, clock=c)
        cam.set_cone(0.5)
        self.assertAlmostEqual(cam.walk_world(), 0.5)


if __name__ == "__main__":
    unittest.main()
