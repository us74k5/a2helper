"""Turning captured packets into cube snapshots. Standard library only.

This file is also installed root-owned next to the Linux capture helper, which imports it
after it has dropped root. It never sends or changes any traffic.

Snapshots are dicts:
  {"t":"snap","player":[x,y,z] | None,"cubes":[[eid,npc_id,x,y,z,name],...],"pkts":n,"mv":n,
   "pid":n,"fix":n,"own":bool}
  ("pid": your entity ID; "fix": counts your real positions, so a new one is seen even at the
   same spot; "own": the position is certainly yours, from OwnPosition)
  ("ins": your Insignia stacks on the enemy you're stacking, 0-5; "ins_tgt": that enemy's id)
  ("mv": how many walking packets your client has sent; the overlay estimates walking from it)
  {"t":"info","msg":"..."}   {"t":"error","msg":"..."}
"""

from __future__ import annotations

import json
import os
import socket
import struct
import sys
import threading
import time
import types

SERVER_PORTS = (13328, 13320)
PARSER_FILE = "working_aion_radar.py"

# link-layer type -> bytes before the IPv4 header (None: look at the ethertype)
LINK_OFFSETS = {0: 4, 1: None, 12: 0, 14: 0, 101: 0, 108: 4, 113: 16, 228: 0, 276: 20}


def strip_link(linktype: int, data: bytes) -> bytes | None:
    """The IPv4 packet inside one captured frame, or None."""
    if linktype == 1:  # ethernet, with up to two VLAN tags
        off = 12
        while len(data) >= off + 2 and data[off:off + 2] in (b"\x81\x00", b"\x88\xa8"):
            off += 4
        if data[off:off + 2] != b"\x08\x00":
            return None
        return data[off + 2:]
    off = LINK_OFFSETS.get(linktype)
    if off is None:
        return None
    return data[off:]


def split_ipv4_tcp(pkt: bytes):
    """Return (src_ip, sport, dst_ip, dport, payload) or None."""
    if len(pkt) < 20 or (pkt[0] >> 4) != 4:
        return None
    ihl = (pkt[0] & 0x0F) * 4
    if pkt[9] != 6 or ihl < 20:
        return None
    total = struct.unpack_from("!H", pkt, 2)[0]
    if total and total <= len(pkt):
        pkt = pkt[:total]
    frag = struct.unpack_from("!H", pkt, 6)[0]
    if frag & 0x1FFF:  # non-first fragment; no TCP header
        return None
    if len(pkt) < ihl + 20:
        return None
    sport, dport = struct.unpack_from("!HH", pkt, ihl)
    doff = (pkt[ihl + 12] >> 4) * 4
    payload = pkt[ihl + doff:]
    return socket.inet_ntoa(pkt[12:16]), sport, socket.inet_ntoa(pkt[16:20]), dport, payload


def iter_pcap(path: str):
    """Minimal classic-pcap reader yielding IPv4 packets (offline testing)."""
    with open(path, "rb") as f:
        head = f.read(24)
        magic = head[:4]
        if magic in (b"\xd4\xc3\xb2\xa1", b"\x4d\x3c\xb2\xa1"):
            endian = "<"
        elif magic in (b"\xa1\xb2\xc3\xd4", b"\xa1\xb2\x3c\x4d"):
            endian = ">"
        else:
            raise ValueError("not a classic pcap file (pcapng is not supported)")
        linktype = struct.unpack(endian + "I", head[20:24])[0]
        while True:
            rec = f.read(16)
            if len(rec) < 16:
                return
            incl = struct.unpack(endian + "IIII", rec)[2]
            ip = strip_link(linktype, f.read(incl))
            if ip is not None:
                yield ip


def read_varint(data: bytes, at: int = 0):
    """(value, next offset) for the game's unsigned varint."""
    value = shift = 0
    while at < len(data) and shift < 35:
        byte = data[at]
        at += 1
        value |= (byte & 0x7F) << shift
        if not byte & 0x80:
            return value, at
        shift += 7
    raise ValueError("invalid varint")


def iter_frames(payload: bytes):
    """Complete game frames (opcode + body) in one TCP payload."""
    at = 0
    while at < len(payload):
        try:
            encoded, body_at = read_varint(payload, at)
        except ValueError:
            return
        body_len = encoded - 4
        if body_len < 2 or body_at + body_len > len(payload):
            return
        yield payload[body_at:body_at + body_len]
        at = body_at + body_len


# Your client's own packets are encrypted; only their size is readable. In a real capture
# (2026-11-28) walking sent a steady ~8/s of 29-31 byte payloads and nothing else did:
# skills were 37 bytes, dashes 41-42 and 68-69, the 30 s heartbeat 22.
WALK_SIZES = frozenset((29, 30, 31))

OP_BUFF_A = 0x382A          # 2a 38: an effect landed; ends with the CASTER's id, then x y z
OP_BUFF_B = 0x382B          # 2b 38: an effect changed; same tail idea
OP_MAP_LOAD = 0x3621        # 21 36: map load: load count, map id, u32, u32, x y z (yours)
OP_TELEPORT = 0x3623        # 23 36: placed after a teleport: 6 bytes, x y z (yours)
CASTER_WINDOW = 12          # the caster's id sits within this many bytes before x y z
SWITCH_FACTOR = 2           # another id must self-buff this many times more often to take over


def varint(v: int) -> bytes:
    out = bytearray()
    while True:
        b = v & 0x7F
        v >>= 7
        out.append(b | (0x80 if v else 0))
        if not v:
            return bytes(out)


def _xyz(body: bytes, at: int):
    if at < 0 or at + 12 > len(body):
        return None
    x, y, z = struct.unpack_from("<fff", body, at)
    if all(v == v and abs(v) < 500000.0 for v in (x, y, z)) and (abs(x) > 100 or abs(y) > 100):
        return (x, y, z)
    return None


class OwnPosition:
    """Your position, only from records that are certainly about you.

    The parser takes the position at the end of every effect record whose first id is you. But
    that position is the CASTER's: a mob debuffing you gave the mob's spot as yours, so your
    position jumped between you and whatever hit you, and real dashes then looked like
    impossible jumps. (AION 2 cube radars documented this; a real capture here agrees: each
    dash sent an effect record whose caster was you, with your position.)

    * You are the entity that keeps casting effects on itself (dashes, self-buffs). Counted
      per map; another entity takes over only by doing it clearly more often.
    * Positions come from effect records you cast, map loads and teleports.
    """

    def __init__(self):
        self.me = None
        self.pos = None
        self.fixes = 0              # how many positions were taken (a new one = a new fix)
        self._counts = {}

    def on_s2c(self, body: bytes) -> None:
        if len(body) < 3:
            return
        op = body[0] | body[1] << 8
        if op == OP_MAP_LOAD:
            self._counts.clear()    # entity ids start over on a new map
            self.me = None
            self._take(_xyz(body, 2 + 16))
        elif op == OP_TELEPORT:
            self._take(_xyz(body, 2 + 6))
        elif op in (OP_BUFF_A, OP_BUFF_B) and len(body) >= 2 + 12 + 3:
            try:
                target = read_varint(body, 2)[0]
            except ValueError:
                return
            tail = body[-12 - CASTER_WINDOW:-12]
            if target > 100 and varint(target) + b"\x01" in tail:
                self._count(target)         # it cast an effect on itself
            if self.me is not None and varint(self.me) + b"\x01" in tail:
                self._take(_xyz(body, len(body) - 12))

    def _count(self, eid: int) -> None:
        n = self._counts[eid] = self._counts.get(eid, 0) + 1
        if self.me is None or (eid != self.me and n >= SWITCH_FACTOR * max(1, self._counts.get(self.me, 0))
                               and n >= 3):
            self.me = eid

    def _take(self, xyz) -> None:
        if xyz is not None:
            self.pos = xyz
            self.fixes += 1


# ── buffs and debuffs ("abnormals") ─────────────────────────────────────────
# Layout from A2Tools DPS Meter / Seralth's Daevalog (both GPL-3.0), which read every add,
# change and removal in 19 captures to the last byte with it:
#   2a 38 <target> 01 <flags u8> <instance> <abnormal u32> <length i64> <end i64>
#         <caster> <level u8> [flags & 2: <skill u32>] <u8> <x f32> <y f32> <z f32>   added
#   2b 38 <target> <flags u8> <instance> ...the same from <abnormal> on                changed
#   2c 38 <target> <n u8> (<kind u8> <instance> <reason u8>
#         [kind & 7 == 7: <by> <skill u32> <effect u32>])*                             removed
# A stacking abnormal is one instance per stack; `end` is the server's clock (ms since the epoch),
# and `length` runs from the instance's start to `end` (-1: never ends).
OP_ABN_REMOVED = 0x382C
INSIGNIA = 130000011        # the Assassin's Insignia on a target (SkillAbnormal id; stacks to 5)
INSIGNIA_MAX = 5


def parse_abnormal(body: bytes):
    """("set", target, instance, abnormal, length_ms, end_ms, caster) for an add or change,
    ("removed", target, [instance, ...]) for a removal, or None (another record, or one that
    does not end where the layout says)."""
    if len(body) < 3:
        return None
    op = body[0] | body[1] << 8
    try:
        if op in (OP_BUFF_A, OP_BUFF_B):
            target, at = read_varint(body, 2)
            if op == OP_BUFF_A:
                if body[at] != 1:
                    return None
                at += 1
            flags = body[at]
            instance, at = read_varint(body, at + 1)
            abnormal, length, end = struct.unpack_from("<Iqq", body, at)
            caster, at = read_varint(body, at + 20)
            at += 1 + (4 if flags & 2 else 0) + 1        # level, skill, the byte before x y z
            if at + 12 != len(body):
                return None
            return ("set", target, instance, abnormal, length, end, caster)
        if op == OP_ABN_REMOVED:
            target, at = read_varint(body, 2)
            n = body[at]
            at += 1
            gone = []
            for _ in range(n):
                kind = body[at]
                instance, at = read_varint(body, at + 1)
                at += 1                                   # reason
                if kind & 7 == 7:
                    at = read_varint(body, at)[1] + 8
                gone.append(instance)
            return ("removed", target, gone) if at == len(body) else None
    except (ValueError, IndexError, struct.error):
        return None
    return None


class Insignia:
    """How many of your Insignia stacks are on the enemy you're putting them on.

    Each stack is a live instance of the Insignia abnormal on the target, cast by you. "The
    enemy" is the one that got your newest stack (Insignia Explosion hits your target, and that
    is who you are stacking). A stack goes when its removal record comes or its time runs out;
    a sixth pushes out the oldest without any record, so only the newest five count.
    """

    def __init__(self, wall_ms=lambda: time.time() * 1000.0):
        self.wall_ms = wall_ms
        self.target = None
        self._stacks = {}           # target -> {instance: local end in ms, or None}
        self._skew = 0.0            # server clock minus ours, from fresh adds

    def on_s2c(self, body: bytes, me) -> bool:
        """Feed one record; True if your stacks may have changed."""
        if len(body) >= 2 and (body[0] | body[1] << 8) == OP_MAP_LOAD:
            changed = bool(self._stacks)
            self._stacks.clear()
            self.target = None
            return changed
        rec = parse_abnormal(body)
        if rec is None:
            return False
        if rec[0] == "removed":
            on = self._stacks.get(rec[1])
            if not on:
                return False
            hit = [inst for inst in rec[2] if inst in on]
            for inst in hit:
                del on[inst]
            return bool(hit)
        _, target, instance, abnormal, length, end, caster = rec
        if abnormal != INSIGNIA or me is None or caster != me:
            return False
        now = self.wall_ms()
        if body[0] == (OP_BUFF_A & 0xFF) and length >= 0:
            self._skew = (end - length) - now   # a new stack starts about now
        on = self._stacks.setdefault(target, {})
        on.pop(instance, None)                  # renewed: it is the newest again
        on[instance] = (end - self._skew) if length >= 0 else None
        while len(on) > INSIGNIA_MAX:
            on.pop(next(iter(on)))
        self.target = target
        return True

    def count(self) -> int:
        on = self._stacks.get(self.target)
        if not on:
            return 0
        now = self.wall_ms()
        for inst in [i for i, end in on.items() if end is not None and end <= now]:
            del on[inst]
        return min(len(on), INSIGNIA_MAX)


def load_parser(parser_dir: str):
    """Import the upstream Aion2CubeGPS parser without its Windows/Tk dependencies."""
    # It imports tkinter, psutil and scapy at the top but only uses them in its own window and
    # sniffer, which this program replaces. Stub them so neither system needs them.
    sys.modules.setdefault("tkinter", types.ModuleType("tkinter"))
    if "psutil" not in sys.modules:
        try:
            import psutil  # noqa: F401
        except ImportError:
            sys.modules["psutil"] = types.ModuleType("psutil")
    if "scapy.all" not in sys.modules:
        scapy = types.ModuleType("scapy")
        scapy_all = types.ModuleType("scapy.all")
        for name in ("sniff", "IP", "TCP", "PcapReader"):
            setattr(scapy_all, name, None)
        scapy.all = scapy_all
        sys.modules["scapy"] = scapy
        sys.modules["scapy.all"] = scapy_all
    parser_dir = os.path.abspath(parser_dir)
    if not os.path.isfile(os.path.join(parser_dir, PARSER_FILE)):
        raise FileNotFoundError(f"the cube parser is not downloaded yet ({PARSER_FILE} not in {parser_dir})")
    if parser_dir not in sys.path:
        sys.path.insert(0, parser_dir)
    sys.modules.pop("working_aion_radar", None)
    import working_aion_radar as war
    war.play_cube_sound = lambda *a, **k: None  # the overlay plays its own alert
    war.print = lambda *a, **k: None            # keep stdout clean for JSON
    return war


class Session:
    """One parser, fed packets from any number of capture threads, emitting snapshots."""

    def __init__(self, war, emit, char: str = "", ports=SERVER_PORTS, max_hz: float = 15.0):
        self.emit = emit
        self.ports = tuple(ports)
        self.state = war.RadarState()
        self.state.extrapolation_enabled = False  # only show real decoded positions
        self.state.target_char_name = char.strip()
        self.engine = war.PureStreamEngine(self.state)
        self.state.on_update_callback = self.mark
        # Your position is read here, not taken from the parser (see OwnPosition).
        self.own = OwnPosition()
        self.insignia = Insignia()      # your Insignia stacks on your target (Assassin)
        self.ins_sent = 0
        orig = getattr(self.engine, "handle_frame", None)
        if orig is not None:
            def handle_frame(body, *a, **k):
                self.own.on_s2c(body)
                if self.insignia.on_s2c(body, self.own.me):
                    self.dirty = True
                orig(body, *a, **k)
            self.engine.handle_frame = handle_frame   # the parser's nested calls go through here too
        self.pkts = 0
        self.walk_pkts = 0
        self.min_dt = 1.0 / max_hz
        self.last_sent = 0.0
        self.last_key = None
        self.dirty = True
        self.feed_lock = threading.Lock()

    def mark(self) -> None:
        self.dirty = True

    def handle(self, ip_packet: bytes) -> None:
        parts = split_ipv4_tcp(ip_packet)
        if not parts:
            return
        src, sport, dst, dport, payload = parts
        if not payload or (sport not in self.ports and dport not in self.ports):
            return
        with self.feed_lock:
            self.pkts += 1
            if dport in self.ports and len(payload) in WALK_SIZES:
                self.walk_pkts += 1
            try:
                self.engine.feed_payload(src, sport, dst, dport, payload)
            except Exception:
                pass

    def maybe_send(self, force: bool = False) -> None:
        now = time.monotonic()
        ins = self.insignia.count()     # stacks also run out with no packet saying so
        if ins != self.ins_sent:
            self.dirty = True
            force = True                # the macro waits on this: don't hold it back
        if not (self.dirty or force) or (now - self.last_sent < self.min_dt and not force):
            return
        with self.state.lock:
            parser_pos = self.state.player_pos
            cubes = [[c.entity_id, c.npc_id, round(c.x, 1), round(c.y, 1), round(c.z, 1), c.name]
                     for c in self.state.cubes.values()]
            moves = self.walk_pkts
        own = self.own
        # until a record of yours arrives, the parser's guess (zone entry is reliable there)
        pos = own.pos or parser_pos
        payload = {"t": "snap", "player": [round(v, 1) for v in pos] if pos else None, "cubes": cubes,
                   "pid": own.me, "fix": own.fixes, "own": own.pos is not None,
                   "ins": ins, "ins_tgt": self.insignia.target}
        if moves is not None:
            payload["mv"] = moves   # your client's movement packets: the overlay estimates walking from them
        key = json.dumps(payload, sort_keys=True)
        if key != self.last_key or force:
            payload["pkts"] = self.pkts
            self.emit(payload)
            self.last_key = key
            self.ins_sent = ins
        self.last_sent = now
        self.dirty = False
