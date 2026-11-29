"""Your position only from records that are certainly yours; outgoing packets counted."""
import os
import socket
import struct
import sys
import threading
import unittest
from pathlib import Path

HERE = os.path.dirname(__file__)
sys.path.insert(0, os.path.join(HERE, ".."))
from aion2helper.capture import core  # noqa: E402
from aion2helper.capture.core import OwnPosition, varint  # noqa: E402

REAL_PARSER = Path(os.environ.get("XDG_DATA_HOME") or Path.home() / ".local/share") / "aion2-helper/upstream"
REAL_CAPTURE = Path.home() / "aion-walk.pcap"
ME, MOB = 2622, 7003


def effect(target, caster, xyz, op=core.OP_BUFF_A):
    """Shaped like real 2a 38 records: target, stuff, caster, 01 00, x y z."""
    return (struct.pack("<H", op) + varint(target) + bytes.fromhex("0111ce08e7000000c80000000000")
            + varint(caster) + b"\x01\x00" + struct.pack("<fff", *xyz))


class TestOwnPosition(unittest.TestCase):
    def setUp(self):
        self.o = OwnPosition()

    def test_dash_gives_your_position(self):
        self.o.on_s2c(effect(ME, ME, (23607.4, -106110.0, 169.9)))
        self.assertEqual(self.o.me, ME)
        self.assertAlmostEqual(self.o.pos[0], 23607.4, places=1)
        self.assertEqual(self.o.fixes, 1)

    def test_a_mob_debuffing_you_is_not_your_position(self):
        self.o.on_s2c(effect(ME, ME, (1000.0, 2000.0, 0.0)))
        self.o.on_s2c(effect(ME, MOB, (5000.0, 9000.0, 0.0)))      # the mob's spot
        self.assertEqual(self.o.pos[:2], (1000.0, 2000.0))

    def test_your_debuff_on_a_mob_is_your_position(self):
        self.o.on_s2c(effect(ME, ME, (1000.0, 2000.0, 0.0)))
        self.o.on_s2c(effect(MOB, ME, (1500.0, 2500.0, 0.0)))      # you cast it: your spot
        self.assertEqual(self.o.pos[:2], (1500.0, 2500.0))

    def test_someone_else_self_buffing_once_does_not_take_over(self):
        for _ in range(3):
            self.o.on_s2c(effect(ME, ME, (1000.0, 2000.0, 0.0)))
        self.o.on_s2c(effect(MOB, MOB, (5000.0, 9000.0, 0.0)))
        self.assertEqual(self.o.me, ME)
        self.assertEqual(self.o.pos[:2], (1000.0, 2000.0))

    def test_map_load_is_your_position_and_forgets_ids(self):
        self.o.on_s2c(effect(ME, ME, (1000.0, 2000.0, 0.0)))
        body = struct.pack("<H", core.OP_MAP_LOAD) + struct.pack("<IIII", 3, 1010, 0, 0) \
            + struct.pack("<ffff", 50000.0, -60000.0, 1200.0, 0.5)
        self.o.on_s2c(body)
        self.assertIsNone(self.o.me)
        self.assertEqual(self.o.pos, (50000.0, -60000.0, 1200.0))


class FakeState:
    def __init__(self):
        self.lock = threading.Lock()
        self.player_pos = None
        self.cubes = {}


class FakeEngine:
    def __init__(self, state):
        self.state = state

    def feed_payload(self, *a):
        pass


class TestWalkingPackets(unittest.TestCase):
    def test_only_walking_sized_client_packets_count(self):
        s = core.Session(type("War", (), {"RadarState": FakeState, "PureStreamEngine": FakeEngine}), lambda m: None)

        def ip(size):
            tcp = struct.pack("!HHIIBBHHH", 50000, 13328, 0, 0, 5 << 4, 0x18, 1000, 0, 0)
            hdr = struct.pack("!BBHHHBBH4s4s", 0x45, 0, 20 + len(tcp) + size, 0, 0, 64, 6, 0,
                              socket.inet_aton("10.0.0.2"), socket.inet_aton("1.1.1.1"))
            return hdr + tcp + bytes(size)
        for size in (31, 30, 29, 37, 42, 68, 22, 11):
            s.handle(ip(size))
        self.assertEqual(s.walk_pkts, 3)


@unittest.skipUnless((REAL_PARSER / core.PARSER_FILE).is_file() and REAL_CAPTURE.is_file(),
                     "needs the downloaded parser and the 2026-11-28 walking capture")
class TestRealCapture(unittest.TestCase):
    def test_finds_you_and_your_three_dash_positions(self):
        snaps = []
        s = core.Session(core.load_parser(str(REAL_PARSER)), snaps.append)
        for linktype, ip in _packets(REAL_CAPTURE):
            s.handle(ip)
            s.maybe_send(force=True)
        self.assertEqual(s.own.me, ME)
        self.assertEqual(s.own.fixes, 3)
        self.assertGreater(s.walk_pkts, 250)
        self.assertEqual([round(v) for v in s.own.pos[:2]], [22841, -102991])


def _packets(path):
    with open(path, "rb") as f:
        head = f.read(24)
        linktype = struct.unpack("<I", head[20:24])[0]
        while True:
            rec = f.read(16)
            if len(rec) < 16:
                return
            incl = struct.unpack("<IIII", rec)[2]
            ip = core.strip_link(linktype, f.read(incl))
            if ip is not None:
                yield linktype, ip


if __name__ == "__main__":
    unittest.main()
