#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Smoke tests for mod_tsfile (stdlib only).

Usage:
    python3 tests/smoke_test.py [path-to-binary]

Default binary is ./mod_tsfile (resolved against the current directory). If that
does not exist, ./build_msvc/mod_tsfile.exe (relative to the repository root,
which is derived from this script's own location) is tried. Exits 2 if no
binary is found.

The script builds its own synthetic MPEG-TS files (PAT/PMT with MPEG-2 CRC32,
H.264 video PID + AAC audio PID PES packets carrying PTS+DTS), runs the binary
in per-test temporary directories (so the ./log directory the tool creates
never pollutes the repository), verifies outputs and removes all temp data at
the end.
"""

import glob
import json
import math
import os
import shutil
import struct
import subprocess
import sys
import tempfile
import traceback

# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------

TS_LEN = 188
MOD = 1 << 33
MASK = MOD - 1
PAT_PID = 0x0000
VIDEO_PID = 0x0100
AUDIO_PID = 0x0101
PMT_PID = 0x1000
NULL_PID = 0x1FFF
OTHER_VIDEO_PID = 0x1234
OTHER_AUDIO_PID = 0x1235
ST_H264 = 0x1B
ST_AAC = 0x0F
FRAME_TICKS = 3600            # 25 fps at 90 kHz
NULL_PACKET = bytes([0x47, 0x1F, 0xFF, 0x10]) + b"\xFF" * (TS_LEN - 4)

EXCLUDED_STREAM_IDS = {0xBC, 0xBE, 0xBF, 0xF0, 0xF1, 0xF2, 0xF8, 0xFF}


# ---------------------------------------------------------------------------
# Small assertion / generic helpers
# ---------------------------------------------------------------------------

def check(cond, msg=""):
    if not cond:
        raise AssertionError(msg)


def to_tool_path(p):
    return os.path.abspath(p).replace("\\", "/")


def write_file(path, data):
    with open(path, "wb") as f:
        f.write(data)


def split_packets(data, label=""):
    check(len(data) % TS_LEN == 0,
          "%s: output size %d is not a multiple of 188" % (label, len(data)))
    pkts = [data[i:i + TS_LEN] for i in range(0, len(data), TS_LEN)]
    for i, p in enumerate(pkts):
        check(p[0] == 0x47, "%s: packet %d sync byte is 0x%02X" % (label, i, p[0]))
    return pkts


def find_log_text(d):
    parts = []
    for path in sorted(glob.glob(os.path.join(d, "log", "*", "*.log"))):
        with open(path, "rb") as f:
            parts.append(f.read().decode("utf-8", errors="replace"))
    return "\n".join(parts)


# ---------------------------------------------------------------------------
# TS / PSI / PES synthesis
# ---------------------------------------------------------------------------

def crc32_mpeg(data):
    crc = 0xFFFFFFFF
    for byte in data:
        crc ^= (byte << 24) & 0xFFFFFFFF
        for _ in range(8):
            if crc & 0x80000000:
                crc = ((crc << 1) ^ 0x04C11DB7) & 0xFFFFFFFF
            else:
                crc = (crc << 1) & 0xFFFFFFFF
    return crc


def make_pat_section(pmt_pid=PMT_PID, program=1, tsid=1, version=0):
    body = struct.pack(">H", tsid)
    body += bytes([0xC1 | ((version & 0x1F) << 1), 0x00, 0x00])
    body += struct.pack(">HH", program, 0xE000 | (pmt_pid & 0x1FFF))
    sec_len = len(body) + 4
    head = bytes([0x00, 0xB0 | ((sec_len >> 8) & 0x0F), sec_len & 0xFF])
    sec = head + body
    return sec + struct.pack(">I", crc32_mpeg(sec))


def make_pmt_section(streams, pcr_pid=VIDEO_PID, program=1, version=0, program_info=b""):
    body = struct.pack(">H", program)
    body += bytes([0xC1 | ((version & 0x1F) << 1), 0x00, 0x00])
    body += struct.pack(">H", 0xE000 | (pcr_pid & 0x1FFF))
    body += struct.pack(">H", 0xF000 | (len(program_info) & 0x0FFF))
    body += program_info
    for stype, pid, desc in streams:
        body += bytes([stype])
        body += struct.pack(">H", 0xE000 | (pid & 0x1FFF))
        body += struct.pack(">H", 0xF000 | (len(desc) & 0x0FFF))
        body += desc
    sec_len = len(body) + 4
    head = bytes([0x02, 0xB0 | ((sec_len >> 8) & 0x0F), sec_len & 0xFF])
    sec = head + body
    return sec + struct.pack(">I", crc32_mpeg(sec))


def default_pmt_section(big=False):
    if not big:
        streams = [(ST_H264, VIDEO_PID, b""), (ST_AAC, AUDIO_PID, b"")]
        return make_pmt_section(streams)
    streams = [(ST_H264, VIDEO_PID, b"\x05\x04HDMV"), (ST_AAC, AUDIO_PID, b"")]
    program_info = b"\x05\x04\x00\x00\x00" * 34  # 170 bytes -> section > 183 bytes
    sec = make_pmt_section(streams, program_info=program_info)
    assert len(sec) > 183, len(sec)
    return sec


def encode_ts(pts, prefix):
    pts &= MASK
    b = bytearray(5)
    b[0] = ((prefix & 0x0F) << 4) | (((pts >> 30) & 0x07) << 1) | 0x01
    b[1] = (pts >> 22) & 0xFF
    b[2] = 0x01 | ((pts >> 14) & 0xFE)
    b[3] = (pts >> 7) & 0xFF
    b[4] = ((pts & 0x7F) << 1) | 0x01
    return bytes(b)


def decode_ts(b):
    return (((b[0] & 0x0E) << 29) | ((b[1] & 0xFF) << 22) |
            ((b[2] & 0xFE) << 14) | ((b[3] & 0xFF) << 7) | ((b[4] & 0xFE) >> 1))


def make_pes_payload(pts, dts, stream_id):
    if dts is not None:
        flags = 0xC0
        hdr_len = 10
    else:
        flags = 0x80
        hdr_len = 5
    data = b"\x00\x00\x01" + bytes([stream_id]) + b"\x00\x00" + bytes([0x80, flags, hdr_len])
    data += encode_ts(pts, 0x3 if dts is not None else 0x2)
    if dts is not None:
        data += encode_ts(dts, 0x1)
    return data


class TsBuilder(object):
    def __init__(self):
        self.pkts = []
        self.cc = {}

    def next_cc(self, pid):
        c = self.cc.get(pid, 0)
        self.cc[pid] = (c + 1) & 0x0F
        return c

    @staticmethod
    def _hdr(pid, pusi, afc, cc):
        return bytes([0x47,
                      (0x40 if pusi else 0x00) | ((pid >> 8) & 0x1F),
                      pid & 0xFF,
                      ((afc & 0x03) << 4) | (cc & 0x0F)])

    def add_raw(self, pkt):
        assert len(pkt) == TS_LEN, len(pkt)
        self.pkts.append(bytes(pkt))

    def add_psi_packets(self, pid, section):
        """Packetize a PSI section (PUSI pointer_field=0, multi-packet continuation)."""
        off = 0
        first = True
        while first or off < len(section):
            if first:
                chunk = section[0:183]
                payload = b"\x00" + chunk   # pointer_field = 0
                pusi = 1
            else:
                chunk = section[off:off + 184]
                payload = chunk
                pusi = 0
            off += len(chunk)
            cc = self.next_cc(pid)
            payload = payload + b"\xFF" * (184 - len(payload))
            self.pkts.append(self._hdr(pid, pusi, 1, cc) + payload)
            first = False
            if off >= len(section):
                break

    def add_tables(self, pmt_pid=PMT_PID, pmt_section=None):
        self.add_psi_packets(PAT_PID, make_pat_section(pmt_pid))
        self.add_psi_packets(pmt_pid, pmt_section if pmt_section is not None
                             else default_pmt_section())

    def add_pes(self, pid, stream_id, pts, dts):
        cc = self.next_cc(pid)
        payload = make_pes_payload(pts, dts, stream_id)
        assert len(payload) <= 184
        pkt = self._hdr(pid, 1, 1, cc) + payload + b"\xFF" * (184 - len(payload))
        self.add_raw(pkt)

    def add_video(self, pts, dts=None):
        if dts is None:
            dts = (pts - FRAME_TICKS) & MASK
        self.add_pes(VIDEO_PID, 0xE0, pts, dts)

    def add_audio(self, pts, dts=None):
        if dts is None:
            dts = (pts - FRAME_TICKS) & MASK
        self.add_pes(AUDIO_PID, 0xC0, pts, dts)

    def add_other_pes(self, pid, stream_id, pts, dts):
        self.add_pes(pid, stream_id, pts, dts)


def make_standard_ts(base_pts=90000, n_frames=100, pat_every=25, big_pmt=False):
    b = TsBuilder()
    pmt_sec = default_pmt_section(big=big_pmt)

    def tables():
        b.add_tables(PMT_PID, pmt_sec)

    tables()
    for i in range(n_frames):
        if pat_every and i > 0 and i % pat_every == 0:
            tables()
        pts = (base_pts + i * FRAME_TICKS) & MASK
        dts = (pts - FRAME_TICKS) & MASK
        b.add_video(pts, dts)
        b.add_audio(pts, dts)
    return b.pkts


def make_afc3_packet(pid, cc, afl, payload_after, pusi=True):
    assert len(payload_after) == TS_LEN - 5 - afl, (len(payload_after), afl)
    if afl >= 1:
        adapt = bytes([0x00]) + b"\xFF" * (afl - 1)
    else:
        adapt = b""
    hdr = bytes([0x47, (0x40 if pusi else 0) | ((pid >> 8) & 0x1F), pid & 0xFF,
                 0x30 | (cc & 0x0F), afl])
    return hdr + adapt + payload_after


def make_afc2_packet(pid, cc, body_from_byte4, pusi=True):
    """afc=2 packet: body_from_byte4 starts at offset 4 (its first byte is adaptation_field_length)."""
    assert len(body_from_byte4) <= 184
    body = body_from_byte4 + b"\xFF" * (184 - len(body_from_byte4))
    hdr = bytes([0x47, (0x40 if pusi else 0) | ((pid >> 8) & 0x1F), pid & 0xFF,
                 0x20 | (cc & 0x0F)])
    return hdr + body


# ---------------------------------------------------------------------------
# TS / PES parsing (mirrors fixed C++ behaviour)
# ---------------------------------------------------------------------------

def parse_pkt(pkt):
    b1 = pkt[1]
    return {
        "tei": (b1 >> 7) & 0x01,
        "pusi": (b1 >> 6) & 0x01,
        "pid": ((b1 & 0x1F) << 8) | pkt[2],
        "tsc": (pkt[3] >> 6) & 0x03,
        "afc": (pkt[3] >> 4) & 0x03,
        "cc": pkt[3] & 0x0F,
    }


def payload_pos(pkt):
    afc = (pkt[3] >> 4) & 0x03
    if afc == 1:
        return 4
    if afc == 3:
        afl = pkt[4]
        pos = 5 + afl
        if pos >= TS_LEN:
            return None
        return pos
    return None


def valid_ts_field(b, is_dts):
    if is_dts:
        return (b[0] & 0xF0) == 0x10 and (b[0] & 1) and (b[2] & 1) and (b[4] & 1)
    return (b[0] & 0xE0) == 0x20 and (b[0] & 1) and (b[2] & 1) and (b[4] & 1)


def extract_pes(pkt):
    """Return (pts, dts_or_None) if the packet would be parsed as PES w/ PTS by the tool."""
    info = parse_pkt(pkt)
    if info["afc"] not in (1, 3) or not info["pusi"]:
        return None
    pp = payload_pos(pkt)
    if pp is None:
        return None
    buf = pkt[pp:]
    if len(buf) < 9:
        return None
    if buf[0] != 0 or buf[1] != 0 or buf[2] != 1:
        return None
    if buf[3] in EXCLUDED_STREAM_IDS:
        return None
    if ((buf[6] >> 6) & 3) != 2:
        return None
    flag = (buf[7] >> 6) & 3
    base = 9
    if flag == 3:
        if len(buf) - base < 10:
            return None
        if not valid_ts_field(buf[base:base + 5], False):
            return None
        if not valid_ts_field(buf[base + 5:base + 10], True):
            return None
        return decode_ts(buf[base:base + 5]), decode_ts(buf[base + 5:base + 10])
    if flag == 2:
        if len(buf) - base < 5:
            return None
        if not valid_ts_field(buf[base:base + 5], False):
            return None
        return decode_ts(buf[base:base + 5]), None
    return None


def patch_timestamps(pkt, new_pts, new_dts):
    pp = payload_pos(pkt)
    check(pp is not None, "patch_timestamps: packet has no payload")
    b = bytearray(pkt)
    off = pp + 9
    b[off:off + 5] = encode_ts(new_pts, 0x3)
    b[off + 5:off + 10] = encode_ts(new_dts, 0x1)
    return bytes(b)


# ---------------------------------------------------------------------------
# Reference simulation of the C++ logic (for expected values)
# ---------------------------------------------------------------------------

def compute_times(pkts, pes_pids):
    """Replicates cur_time_ evolution (getTimeDiff relative to first PTS seen)."""
    times = []
    start = None
    t = 0.0
    for p in pkts:
        info = parse_pkt(p)
        if info["afc"] in (1, 3) and info["pusi"] and info["pid"] in pes_pids:
            pes = extract_pes(p)
            if pes is not None:
                pts = pes[0]
                if start is None:
                    start = pts
                d = (pts - start) % MOD
                if d > MOD // 2:
                    d -= MOD
                t = d / 90000.0
        times.append(t)
    return times


def in_window(start_sec, end_sec, t):
    if start_sec >= 0 and t < float(start_sec):
        return False
    if end_sec >= 0 and t > float(end_sec):
        return False
    return True


def compute_delta(pat, pts, t):
    func = pat["func"]
    base = pat["pts_base"]
    if func == "add":
        return int(base)
    if func == "minus":
        return -int(base)
    if func == "mult":
        new_raw = float(base) * float(pts)
        if not math.isfinite(new_raw) or new_raw < 0.0 or new_raw > 9.0e18:
            return None
        return int(new_raw) - int(pts)
    if func == "sin":
        return int(math.sin(t) * float(base))
    if func == "pulse":
        return int(base) if math.sin(t) >= 0.0 else -int(base)
    raise ValueError("unsupported pts func in simulation: %r" % func)


def expected_pts_changes(in_pkts, times, pat, role_of_pid):
    """Single pts pattern (add/minus/mult/sin/pulse). Returns {index: (new_pts, new_dts)}."""
    changes = {}
    s = pat.get("start_sec", -1)
    e = pat.get("end_sec", -1)
    for i, p in enumerate(in_pkts):
        info = parse_pkt(p)
        pid = info["pid"]
        role = role_of_pid.get(pid)
        if role is None:
            continue
        pes = extract_pes(p)
        if pes is None:
            continue
        pts, dts = pes
        if "pid" in pat:
            if pat["pid"] != pid:
                continue
        else:
            if pat.get("media", "all") not in ("all", role):
                continue
        t = times[i]
        if not in_window(s, e, t):
            continue
        delta = compute_delta(pat, pts, t)
        if delta is None:
            continue
        new_pts = (pts + delta) % MOD
        new_dts = (dts + delta) % MOD if dts is not None else None
        changes[i] = (new_pts, new_dts)
    return changes


def expected_filtered_pkts(in_pkts, changes, deleted):
    out = []
    for i, p in enumerate(in_pkts):
        if i in deleted:
            continue
        if i in changes:
            out.append(patch_timestamps(p, *changes[i]))
        else:
            out.append(p)
    return b"".join(out)


def expected_delete_indices(in_pkts, times, patterns, role_of_pid, pmt_pid=PMT_PID):
    """Replicates shouldDeleteThisPack for deterministic pat_delete/pmt_delete patterns."""
    deleted = []
    for i, p in enumerate(in_pkts):
        info = parse_pkt(p)
        pid = info["pid"]
        t = times[i]
        media = None
        if info["afc"] not in (1, 3) or info["tsc"] != 0:
            media = None
        elif info["afc"] == 3 and payload_pos(p) is None:
            media = None
        elif pid == PAT_PID:
            media = "all"
        elif pid == pmt_pid:
            media = "all"
        elif pid in role_of_pid:
            media = role_of_pid[pid]
        if media is None:
            continue
        do_delete = False
        for pat in patterns:
            func = pat["func"]
            if func not in ("pat_delete", "pmt_delete"):
                raise AssertionError("simulation only supports deterministic table deletes")
            s = pat.get("start_sec", -1)
            e = pat.get("end_sec", -1)
            if e >= 0 and t > float(e):
                continue
            if s >= 0 and t < float(s):
                continue
            if "pid" in pat:
                if pat["pid"] != pid:
                    continue
            else:
                if pat.get("media", "all") not in ("all", media):
                    continue
            if func == "pat_delete" and pid == 0:
                do_delete = True
            if func == "pmt_delete" and pid == pmt_pid:
                do_delete = True
        if do_delete:
            deleted.append(i)
    return deleted


def expected_repeat_bytes(in_pkts, repeat_indices, null_pid=NULL_PID):
    """Replicates repeate + cc_shift_ semantics (writePacket/cc_shift_)."""
    out = []
    shift = {}
    for i, p in enumerate(in_pkts):
        pid = ((p[1] & 0x1F) << 8) | p[2]
        if i in repeat_indices:
            base = bytearray(p)
            c = ((p[3] & 0x0F) + shift.get(pid, 0)) & 0x0F
            base[3] = (base[3] & 0xF0) | c
            out.append(bytes(base))
            dup = bytearray(base)
            dup[3] = (dup[3] & 0xF0) | ((c + 1) & 0x0F)
            out.append(bytes(dup))
            if pid != null_pid:
                shift[pid] = (shift.get(pid, 0) + 1) & 0x0F
        else:
            if pid != null_pid and shift.get(pid, 0):
                base = bytearray(p)
                base[3] = (base[3] & 0xF0) | (((p[3] & 0x0F) + shift[pid]) & 0x0F)
                out.append(bytes(base))
            else:
                out.append(p)
    return b"".join(out)


def expected_cut_indices(in_pkts, times, pes_pids, cut_start, cut_end):
    kept = []
    for i, p in enumerate(in_pkts):
        info = parse_pkt(p)
        t = times[i]
        processed_pes = (info["afc"] in (1, 3) and info["pusi"] == 1 and
                         info["pid"] in pes_pids and extract_pes(p) is not None)
        if processed_pes and cut_end >= 0 and t >= float(cut_end):
            break
        if cut_start > 0 and t < float(cut_start):
            continue
        kept.append(i)
    return kept


# ---------------------------------------------------------------------------
# Context / invocation helpers
# ---------------------------------------------------------------------------

class Ctx(object):
    def __init__(self, exe, root):
        self.exe = exe
        self.root = root
        self.counter = 0

    def newdir(self, name):
        self.counter += 1
        safe = "".join(c if (c.isalnum() or c in "_-") else "_" for c in name)
        d = os.path.join(self.root, "%03d_%s" % (self.counter, safe))
        os.makedirs(d)
        return d

    def run_raw(self, args, cwd, timeout=120):
        return subprocess.run([self.exe] + list(args), cwd=cwd,
                              stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                              timeout=timeout)

    def run_conf(self, d, conf, args=None, conf_name="config.json"):
        cf = os.path.join(d, conf_name)
        if isinstance(conf, (dict, list)):
            text = json.dumps(conf, indent=1)
        else:
            text = conf
        with open(cf, "w", encoding="utf-8") as f:
            f.write(text)
        return self.run_raw(list(args or []) + [cf], cwd=d)


def dec(b):
    return b.decode("utf-8", errors="replace")


def task(inp, out, patterns, tid=0):
    return {"id": tid, "input_file": to_tool_path(inp),
            "output_file": to_tool_path(out), "pattern": patterns}


def pat(start, end, func, pts_base, media=None, pid=None):
    d = {"start_sec": start, "end_sec": end}
    if media is not None:
        d["media"] = media
    if pid is not None:
        d["pid"] = pid
    d["func"] = func
    d["pts_base"] = pts_base
    return d


def run_expect_ok(ctx, d, conf, args=None, label=""):
    p = ctx.run_conf(d, conf, args=args)
    check(p.returncode == 0,
          "%s: expected exit 0, got %d\nstdout: %s\nstderr: %s" %
          (label, p.returncode, dec(p.stdout), dec(p.stderr)))
    return p


def read_out(d, name="out.ts"):
    path = os.path.join(d, name)
    check(os.path.isfile(path), "output file %s was not created" % path)
    with open(path, "rb") as f:
        return f.read()


ROLE_STD = {VIDEO_PID: "video", AUDIO_PID: "audio"}


def assert_transform(in_pkts, out_bytes, pat_obj, role_map, label=""):
    """Strict byte-exact check for single pts pattern (no packet count change)."""
    out_pkts = split_packets(out_bytes, label)
    check(len(out_pkts) == len(in_pkts),
          "%s: packet count changed: in=%d out=%d" % (label, len(in_pkts), len(out_pkts)))
    times = compute_times(in_pkts, set(role_map.keys()))
    changes = expected_pts_changes(in_pkts, times, pat_obj, role_map)
    for i, (ip, op) in enumerate(zip(in_pkts, out_pkts)):
        if i in changes:
            exp = patch_timestamps(ip, changes[i][0], changes[i][1])
        else:
            exp = ip
        if op != exp:
            info = parse_pkt(ip)
            in_pes = extract_pes(ip)
            out_pes = extract_pes(op)
            raise AssertionError(
                "%s: packet %d (pid %d) mismatch: expected pts/dts=%r got %r (input was %r)" %
                (label, i, info["pid"],
                 (changes[i] if i in changes else in_pes),
                 out_pes, in_pes))
    return changes, out_pkts


def assert_valid_pes_timestamps(out_pkts, pids, label=""):
    """Checks every PTS+DTS field has correct marker bits and a legal 33-bit prefix."""
    checked = 0
    for i, p in enumerate(out_pkts):
        info = parse_pkt(p)
        if info["pid"] not in pids:
            continue
        if info["afc"] not in (1, 3) or not info["pusi"]:
            continue
        pp = payload_pos(p)
        check(pp is not None, "%s: packet %d has payload mismatch" % (label, i))
        buf = p[pp:]
        if not (len(buf) >= 19 and buf[0:3] == b"\x00\x00\x01" and
                ((buf[7] >> 6) & 3) == 3):
            continue
        pts5 = buf[9:14]
        dts5 = buf[14:19]
        check((pts5[0] & 0xF0) == 0x30,
              "%s: packet %d PTS prefix nibble 0x%X != 0x3" % (label, i, pts5[0] >> 4))
        check((pts5[0] & 1) and (pts5[2] & 1) and (pts5[4] & 1),
              "%s: packet %d PTS marker bits wrong" % (label, i))
        check((dts5[0] & 0xF0) == 0x10,
              "%s: packet %d DTS prefix nibble 0x%X != 0x1" % (label, i, dts5[0] >> 4))
        check((dts5[0] & 1) and (dts5[2] & 1) and (dts5[4] & 1),
              "%s: packet %d DTS marker bits wrong" % (label, i))
        pts = decode_ts(pts5)
        dts = decode_ts(dts5)
        check(0 <= pts < MOD and 0 <= dts < MOD,
              "%s: packet %d pts/dts out of 33-bit range" % (label, i))
        checked += 1
    check(checked > 0, "%s: no PES packets with PTS+DTS found to validate" % label)


def is_null_packet(pkt):
    return (pkt[0] == 0x47 and pkt[1] == 0x1F and pkt[2] == 0xFF and
            pkt[3] == 0x10 and all(b == 0xFF for b in pkt[4:]))


# ---------------------------------------------------------------------------
# Tests
# ---------------------------------------------------------------------------

def test_cli(ctx):
    """1. CLI: help, no args, unknown option, missing config, --help must not create log/."""
    fails = []

    def sub(name, fn):
        d = ctx.newdir("cli_" + name)
        try:
            fn(d)
        except AssertionError as e:
            fails.append("%s: %s" % (name, e))

    def t_help_short(d):
        p = ctx.run_raw(["-h"], cwd=d)
        check(p.returncode == 0, "rc=%d stderr=%s" % (p.returncode, dec(p.stderr)))
        check("USAGE" in dec(p.stdout), "USAGE missing in stdout: %r" % dec(p.stdout)[:200])
        check(not os.path.exists(os.path.join(d, "log")), "log/ created by -h")

    def t_help_long(d):
        p = ctx.run_raw(["--help"], cwd=d)
        check(p.returncode == 0, "rc=%d stderr=%s" % (p.returncode, dec(p.stderr)))
        check("USAGE" in dec(p.stdout), "USAGE missing in stdout")
        check(not os.path.exists(os.path.join(d, "log")), "--help created log/ directory")

    def t_no_args(d):
        p = ctx.run_raw([], cwd=d)
        check(p.returncode == 0, "rc=%d stderr=%s" % (p.returncode, dec(p.stderr)))
        check("USAGE" in dec(p.stdout), "USAGE missing in stdout")

    def t_unknown_opt(d):
        p = ctx.run_raw(["--frobnicate"], cwd=d)
        check(p.returncode == 1, "expected rc=1, got %d" % p.returncode)
        check("Unknown option" in dec(p.stderr),
              "stderr missing 'Unknown option': %r" % dec(p.stderr))

    def t_unknown_short(d):
        p = ctx.run_raw(["-x"], cwd=d)
        check(p.returncode == 1, "expected rc=1, got %d" % p.returncode)
        check("Unknown option" in dec(p.stderr), "stderr missing error")

    def t_missing_config(d):
        p = ctx.run_raw([os.path.join(d, "does_not_exist.json")], cwd=d)
        check(p.returncode == 1, "expected rc=1, got %d" % p.returncode)
        err = dec(p.stderr)
        check("Failed to open config file" in err, "stderr=%r" % err)
        logtxt = find_log_text(d)
        check("Failed to open config file" in logtxt,
              "log file missing error message; log=%r" % logtxt[:200])

    def t_too_many_args(d):
        p = ctx.run_raw(["a.json", "b.json"], cwd=d)
        check(p.returncode == 1, "expected rc=1, got %d" % p.returncode)
        check("Too many arguments" in dec(p.stderr), "stderr=%r" % dec(p.stderr))

    sub("help_short", t_help_short)
    sub("help_long", t_help_long)
    sub("no_args", t_no_args)
    sub("unknown_long_option", t_unknown_opt)
    sub("unknown_short_option", t_unknown_short)
    sub("missing_config", t_missing_config)
    sub("too_many_args", t_too_many_args)
    check(not fails, "; ".join(fails))


def test_config_validation(ctx):
    """2. Config validation (P1-1/P1-12 + related): all invalid configs exit 1 with error text."""
    fails = []

    def base_pattern(media="video", func="add", pts_base=9000, start=0, end=-1):
        return pat(start, end, func, pts_base, media=media)

    def make_cases():
        cases = []

        def add(name, builder):
            cases.append((name, builder))

        add("root_array", lambda i, o: [])
        add("root_number", lambda i, o: "42")
        add("root_null", lambda i, o: "null")
        add("missing_task_array", lambda i, o: {})
        add("task_array_not_array", lambda i, o: {"task_array": {}})
        add("task_array_empty", lambda i, o: {"task_array": []})
        add("invalid_json", lambda i, o: '{"task_array": [ ')
        add("task_not_object", lambda i, o: {"task_array": [123]})
        add("task_missing_output", lambda i, o: {"task_array": [{
            "id": 0, "input_file": to_tool_path(i), "pattern": [base_pattern()]}]})
        add("task_missing_input", lambda i, o: {"task_array": [{
            "id": 0, "output_file": to_tool_path(o), "pattern": [base_pattern()]}]})
        add("task_missing_id", lambda i, o: {"task_array": [{
            "id": "zero", "input_file": to_tool_path(i), "output_file": to_tool_path(o),
            "pattern": [base_pattern()]}]})
        add("empty_input_file", lambda i, o: {"task_array": [{
            "id": 0, "input_file": "", "output_file": to_tool_path(o),
            "pattern": [base_pattern()]}]})
        add("pattern_not_array", lambda i, o: {"task_array": [{
            "id": 0, "input_file": to_tool_path(i), "output_file": to_tool_path(o),
            "pattern": {}}]})
        add("pattern_not_object", lambda i, o: {"task_array": [{
            "id": 0, "input_file": to_tool_path(i), "output_file": to_tool_path(o),
            "pattern": [1]}]})

        def single_pattern(patterns, raw=False):
            if raw:
                return lambda i, o: '{"task_array": [{"id": 0, "input_file": "%s", "output_file": "%s", "pattern": [%s]}]}' % (
                    to_tool_path(i), to_tool_path(o), patterns)
            return lambda i, o: {"task_array": [task(i, o, patterns)]}

        add("missing_pts_base",
            single_pattern('{"start_sec": 0, "end_sec": -1, "media": "video", "func": "add"}', raw=True))
        add("pts_base_string",
            single_pattern('{"start_sec": 0, "end_sec": -1, "media": "video", "func": "add", "pts_base": "100"}', raw=True))
        add("pts_base_bool",
            single_pattern('{"start_sec": 0, "end_sec": -1, "media": "video", "func": "add", "pts_base": true}', raw=True))
        add("pts_base_null",
            single_pattern('{"start_sec": 0, "end_sec": -1, "media": "video", "func": "add", "pts_base": null}', raw=True))
        add("unknown_func_ad", lambda i, o: {"task_array": [task(i, o, [
            {"start_sec": 0, "end_sec": -1, "media": "video", "func": "ad", "pts_base": 100}])]})
        add("unknown_func_repeat", lambda i, o: {"task_array": [task(i, o, [
            {"start_sec": 0, "end_sec": -1, "media": "video", "func": "repeat", "pts_base": 100}])]})
        add("unknown_media", lambda i, o: {"task_array": [task(i, o, [
            {"start_sec": 0, "end_sec": -1, "media": "bogus", "func": "add", "pts_base": 100}])]})
        add("missing_media_no_pid", lambda i, o: {"task_array": [task(i, o, [
            {"start_sec": 0, "end_sec": -1, "func": "add", "pts_base": 100}])]})
        add("media_wrong_type", lambda i, o: {"task_array": [task(i, o, [
            {"start_sec": 0, "end_sec": -1, "media": 123, "func": "add", "pts_base": 100}])]})
        add("pid_too_large", lambda i, o: {"task_array": [task(i, o, [
            {"start_sec": 0, "end_sec": -1, "pid": 8192, "func": "add", "pts_base": 100}])]})
        add("pid_negative", lambda i, o: {"task_array": [task(i, o, [
            {"start_sec": 0, "end_sec": -1, "pid": -1, "func": "add", "pts_base": 100}])]})
        add("pid_string", lambda i, o: {"task_array": [task(i, o, [
            {"start_sec": 0, "end_sec": -1, "pid": "256", "func": "add", "pts_base": 100}])]})
        add("pid_float", lambda i, o: {"task_array": [task(i, o, [
            {"start_sec": 0, "end_sec": -1, "pid": 256.0, "func": "add", "pts_base": 100}])]})
        add("start_gt_end", lambda i, o: {"task_array": [task(i, o, [
            base_pattern(start=3, end=2)])]})
        add("start_sec_minus2", lambda i, o: {"task_array": [task(i, o, [
            base_pattern(start=-2, end=-1)])]})
        add("end_sec_minus2", lambda i, o: {"task_array": [task(i, o, [
            base_pattern(start=0, end=-2)])]})
        add("missing_start_sec", lambda i, o: {"task_array": [task(i, o, [
            {"end_sec": -1, "media": "video", "func": "add", "pts_base": 100}])]})
        add("missing_end_sec", lambda i, o: {"task_array": [task(i, o, [
            {"start_sec": 0, "media": "video", "func": "add", "pts_base": 100}])]})
        add("add_float_pts_base", lambda i, o: {"task_array": [task(i, o, [
            base_pattern(pts_base=10.5)])]})
        add("add_pts_base_too_big", lambda i, o: {"task_array": [task(i, o, [
            base_pattern(pts_base=(1 << 33) + 1)])]})
        add("loss_101", lambda i, o: {"task_array": [task(i, o, [
            base_pattern(func="loss", pts_base=101)])]})
        add("loss_negative", lambda i, o: {"task_array": [task(i, o, [
            base_pattern(func="loss", pts_base=-1)])]})
        add("repeate_101", lambda i, o: {"task_array": [task(i, o, [
            base_pattern(func="repeate", pts_base=101)])]})
        add("null_101", lambda i, o: {"task_array": [task(i, o, [
            base_pattern(func="null", pts_base=101)])]})
        add("mult_zero", lambda i, o: {"task_array": [task(i, o, [
            base_pattern(func="mult", pts_base=0)])]})
        add("mult_101", lambda i, o: {"task_array": [task(i, o, [
            base_pattern(func="mult", pts_base=101)])]})
        add("mult_string", lambda i, o: {"task_array": [task(i, o, [
            base_pattern(func="mult", pts_base="0.8")])]})
        add("two_cut_patterns", lambda i, o: {"task_array": [task(i, o, [
            pat(0, 2, "cut", 0, media="all"),
            pat(0, 3, "cut", 0, media="all")])]})
        add("unknown_func_in_second_pattern", lambda i, o: {"task_array": [task(i, o, [
            base_pattern(), pat(0, -1, "nope", 0, media="video")])]})

        def second_task_invalid(i, o):
            return {"task_array": [
                task(i, o, [base_pattern()], tid=0),
                task(i, o, [pat(0, -1, "add", 100, media="video", pid=9000)], tid=1)]}

        add("second_task_invalid", second_task_invalid)

        def input_missing(i, o):
            return {"task_array": [task(os.path.join(os.path.dirname(i), "missing_input.ts"),
                                        o, [base_pattern()])]}

        add("input_file_missing", input_missing)
        return cases

    for name, builder in make_cases():
        d = ctx.newdir("val_" + name)
        inp = os.path.join(d, "in.ts")
        out = os.path.join(d, "out.ts")
        write_file(inp, b"".join(make_standard_ts(90000, 5, pat_every=0)))
        conf = builder(inp, out)
        try:
            p = ctx.run_conf(d, conf)
            check(p.returncode == 1,
                  "expected rc=1, got %d (stderr=%r)" % (p.returncode, dec(p.stderr)))
            err = dec(p.stderr)
            check("ERROR" in err and err.strip(),
                  "stderr has no error message: %r" % err)
            if name == "second_task_invalid":
                check(not os.path.exists(out),
                      "output file created although a later task failed to parse")
            if name == "input_file_missing":
                check(not os.path.exists(out),
                      "output file created although input could not be opened")
        except AssertionError as e:
            fails.append("%s: %s" % (name, e))
    check(not fails, "; ".join(fails))


def test_add_video_only(ctx):
    """3a. add media=video: all video PTS/DTS +delta (mod 2^33), audio/PAT/PMT untouched."""
    d = ctx.newdir("add_video_only")
    inp = os.path.join(d, "in.ts")
    out = os.path.join(d, "out.ts")
    in_pkts = make_standard_ts(90000, 100, pat_every=25)
    write_file(inp, b"".join(in_pkts))
    p_obj = pat(0, -1, "add", 18000, media="video")
    run_expect_ok(ctx, d, {"task_array": [task(inp, out, [p_obj])]}, label="add_video_only")
    changes, out_pkts = assert_transform(in_pkts, read_out(d), p_obj, ROLE_STD, "add_video_only")
    check(len(changes) == 100, "expected 100 changed video packets, got %d" % len(changes))
    # explicit sample: first video frame PTS 90000 -> 108000, DTS 86400 -> 104400
    check(changes[2] == (90000 + 18000, 86400 + 18000), "frame0 change %r" % (changes[2],))
    # audio packets untouched
    for i, pk in enumerate(in_pkts):
        if parse_pkt(pk)["pid"] == AUDIO_PID:
            check(out_pkts[i] == pk, "audio packet %d modified" % i)


def test_minus_all_windowed(ctx):
    """3b. minus media=all within [1,2]: both video and audio changed only inside window."""
    d = ctx.newdir("minus_all_window")
    inp = os.path.join(d, "in.ts")
    out = os.path.join(d, "out.ts")
    in_pkts = make_standard_ts(90000, 100, pat_every=25)
    write_file(inp, b"".join(in_pkts))
    p_obj = pat(1, 2, "minus", 9000, media="all")
    run_expect_ok(ctx, d, {"task_array": [task(inp, out, [p_obj])]}, label="minus_all_window")
    changes, out_pkts = assert_transform(in_pkts, read_out(d), p_obj, ROLE_STD, "minus_all_window")
    active = [i for i, pk in enumerate(in_pkts)
              if parse_pkt(pk)["pid"] in (VIDEO_PID, AUDIO_PID) and i in changes]
    check(len(active) == 26 * 2, "expected 52 changed packets (26 frames x 2), got %d" % len(active))
    for i in active:
        info = parse_pkt(in_pkts[i])
        orig = extract_pes(in_pkts[i])
        if info["pid"] == VIDEO_PID:
            check(changes[i] == ((orig[0] - 9000) % MOD, (orig[1] - 9000) % MOD),
                  "video packet %d expected minus 9000" % i)


def test_add_wrap(ctx):
    """3c. add across the 33-bit PTS wrap boundary (mod 2^33), window [0,1]."""
    d = ctx.newdir("add_wrap")
    inp = os.path.join(d, "in.ts")
    out = os.path.join(d, "out.ts")
    base = MOD - 45000
    n_frames = 50
    in_pkts = make_standard_ts(base, n_frames, pat_every=0)
    write_file(inp, b"".join(in_pkts))
    p_obj = pat(0, 1, "add", 90000, media="video")
    run_expect_ok(ctx, d, {"task_array": [task(inp, out, [p_obj])]}, label="add_wrap")
    changes, out_pkts = assert_transform(in_pkts, read_out(d), p_obj, ROLE_STD, "add_wrap")
    # frames 0..25 (t <= 1.0) changed
    video_idx = [i for i, pk in enumerate(in_pkts) if parse_pkt(pk)["pid"] == VIDEO_PID]
    check(len(video_idx) == n_frames, "video count")
    for k, i in enumerate(video_idx):
        if k <= 25:
            check(i in changes, "frame %d (t=%.2f) should be changed" % (k, k * 0.04))
        else:
            check(i not in changes, "frame %d should not be changed" % k)
    # frame 0: (MOD-45000+90000) mod MOD == 45000 (positive wrap)
    orig0 = extract_pes(in_pkts[video_idx[0]])[0]
    check(orig0 == base, "frame0 pts")
    check(changes[video_idx[0]][0] == 45000,
          "wrapped pts expected 45000 got %d" % changes[video_idx[0]][0])
    # frame 13 crosses the wrap (pts small after wrap)
    orig13 = extract_pes(in_pkts[video_idx[13]])[0]
    check(orig13 < 90000, "frame13 should be after wrap, pts=%d" % orig13)
    check(changes[video_idx[13]][0] == (orig13 + 90000) % MOD, "frame13 wrap transform")


def test_mult_video_window(ctx):
    """4a. mult 0.8 media=video in [1,2]: PTS scaled, DTS shifted by same delta."""
    d = ctx.newdir("mult_0_8")
    inp = os.path.join(d, "in.ts")
    out = os.path.join(d, "out.ts")
    in_pkts = make_standard_ts(90000, 100, pat_every=25)
    write_file(inp, b"".join(in_pkts))
    p_obj = pat(1, 2, "mult", 0.8, media="video")
    run_expect_ok(ctx, d, {"task_array": [task(inp, out, [p_obj])]}, label="mult_0_8")
    changes, out_pkts = assert_transform(in_pkts, read_out(d), p_obj, ROLE_STD, "mult_0_8")
    video_idx = [i for i, pk in enumerate(in_pkts) if parse_pkt(pk)["pid"] == VIDEO_PID]
    check(len(changes) == 26, "expected 26 changed video packets, got %d" % len(changes))
    for k, i in enumerate(video_idx):
        orig_pts, orig_dts = extract_pes(in_pkts[i])
        if 25 <= k <= 50:
            exp_pts = int(0.8 * float(orig_pts))
            delta = exp_pts - orig_pts
            check(changes[i] == (exp_pts, (orig_dts + delta) % MOD),
                  "frame %d mult expected pts=%d got %r" % (k, exp_pts, changes[i]))
            check(orig_pts != exp_pts, "frame %d pts unchanged" % k)
        else:
            check(i not in changes, "frame %d should be unchanged" % k)


def test_mult_all_smoke(ctx):
    """4b. mult 1.2 media=all in [1,2]: both streams scaled with DTS following the PTS delta."""
    d = ctx.newdir("mult_1_2_all")
    inp = os.path.join(d, "in.ts")
    out = os.path.join(d, "out.ts")
    in_pkts = make_standard_ts(90000, 100, pat_every=25)
    write_file(inp, b"".join(in_pkts))
    p_obj = pat(1, 2, "mult", 1.2, media="all")
    run_expect_ok(ctx, d, {"task_array": [task(inp, out, [p_obj])]}, label="mult_1_2_all")
    changes, out_pkts = assert_transform(in_pkts, read_out(d), p_obj, ROLE_STD, "mult_1_2_all")
    check(len(changes) == 26 * 2, "expected 52 changed packets, got %d" % len(changes))
    # explicit sample: frame 25 video pts=90000+90000=180000 -> 216000, dts+36000
    for i in changes:
        orig_pts, orig_dts = extract_pes(in_pkts[i])
        exp_pts = int(1.2 * float(orig_pts))
        delta = exp_pts - orig_pts
        check(changes[i] == (exp_pts, (orig_dts + delta) % MOD),
              "packet %d mult1.2 mismatch" % i)
        check(delta > 0, "frame should grow with factor 1.2")


def test_sin_and_pulse(ctx):
    """4c. sin / pulse: values per source semantics, legal 33-bit marker-correct timestamps."""
    # --- sin ---
    d = ctx.newdir("sin_video")
    inp = os.path.join(d, "in.ts")
    out = os.path.join(d, "out.ts")
    in_pkts = make_standard_ts(90000, 120, pat_every=0)
    write_file(inp, b"".join(in_pkts))
    p_obj = pat(0, -1, "sin", 45000, media="video")
    run_expect_ok(ctx, d, {"task_array": [task(inp, out, [p_obj])]}, label="sin")
    out_bytes = read_out(d)
    changes, out_pkts = assert_transform(in_pkts, out_bytes, p_obj, ROLE_STD, "sin")
    assert_valid_pes_timestamps(out_pkts, {VIDEO_PID}, "sin")
    video_idx = [i for i, pk in enumerate(in_pkts) if parse_pkt(pk)["pid"] == VIDEO_PID]
    check(len(changes) == len(video_idx), "sin should touch every video frame")
    for k, i in enumerate(video_idx):
        t = k * FRAME_TICKS / 90000.0
        exp_delta = int(math.sin(t) * 45000.0)
        orig_pts, orig_dts = extract_pes(in_pkts[i])
        check(changes[i] == ((orig_pts + exp_delta) % MOD, (orig_dts + exp_delta) % MOD),
              "sin frame %d expected delta %d got %r" % (k, exp_delta, changes[i]))
    # audio untouched
    for i, pk in enumerate(in_pkts):
        if parse_pkt(pk)["pid"] == AUDIO_PID:
            check(out_pkts[i] == pk, "sin: audio packet %d modified" % i)

    # --- pulse ---
    d = ctx.newdir("pulse_video")
    inp = os.path.join(d, "in.ts")
    out = os.path.join(d, "out.ts")
    in_pkts = make_standard_ts(90000, 120, pat_every=0)
    write_file(inp, b"".join(in_pkts))
    p_obj = pat(1, 4, "pulse", 22500, media="video")
    run_expect_ok(ctx, d, {"task_array": [task(inp, out, [p_obj])]}, label="pulse")
    out_bytes = read_out(d)
    changes, out_pkts = assert_transform(in_pkts, out_bytes, p_obj, ROLE_STD, "pulse")
    assert_valid_pes_timestamps(out_pkts, {VIDEO_PID}, "pulse")
    video_idx = [i for i, pk in enumerate(in_pkts) if parse_pkt(pk)["pid"] == VIDEO_PID]
    pos_cnt = 0
    neg_cnt = 0
    for k, i in enumerate(video_idx):
        t = k * FRAME_TICKS / 90000.0
        if 1.0 <= t <= 4.0:
            exp_delta = 22500 if math.sin(t) >= 0.0 else -22500
            orig_pts, orig_dts = extract_pes(in_pkts[i])
            check(changes[i] == ((orig_pts + exp_delta) % MOD,
                                 (orig_dts + exp_delta) % MOD),
                  "pulse frame %d t=%.2f expected delta %d got %r" % (k, t, exp_delta, changes[i]))
            if exp_delta > 0:
                pos_cnt += 1
            else:
                neg_cnt += 1
        else:
            check(i not in changes, "pulse frame %d (t=%.2f) should be outside window" % (k, t))
    check(pos_cnt > 0 and neg_cnt > 0,
          "pulse test should exercise both + and - branches (pos=%d neg=%d)" % (pos_cnt, neg_cnt))


def test_zero_start_pts_boundary(ctx):
    """9. P1-7: first PTS == 0 must still build a valid time base."""
    # Case A: window [1,2] on a stream whose first PTS is 0.
    d = ctx.newdir("zero_pts_window")
    inp = os.path.join(d, "in.ts")
    out = os.path.join(d, "out.ts")
    in_pkts = make_standard_ts(0, 100, pat_every=25)
    check(extract_pes(in_pkts[2])[0] == 0, "first video PTS should be 0")
    write_file(inp, b"".join(in_pkts))
    p_obj = pat(1, 2, "add", 18000, media="video")
    run_expect_ok(ctx, d, {"task_array": [task(inp, out, [p_obj])]},
                  label="zero_start_pts_window")
    changes, out_pkts = assert_transform(in_pkts, read_out(d), p_obj, ROLE_STD,
                                         "zero_start_pts_window")
    video_idx = [i for i, pk in enumerate(in_pkts) if parse_pkt(pk)["pid"] == VIDEO_PID]
    for k, i in enumerate(video_idx):
        if 25 <= k <= 50:
            check(i in changes, "zero-base frame %d should be in [1,2] window" % k)
        else:
            check(i not in changes, "zero-base frame %d should be outside window" % k)
    check(len(changes) == 26, "expected 26 changed frames, got %d" % len(changes))

    # Case B: window [0,0] on a stream whose first PTS is 0: only frame 0 modified.
    d = ctx.newdir("zero_pts_window0")
    inp = os.path.join(d, "in.ts")
    out = os.path.join(d, "out.ts")
    in_pkts = make_standard_ts(0, 50, pat_every=0)
    write_file(inp, b"".join(in_pkts))
    p_obj = pat(0, 0, "add", 9000, media="video")
    run_expect_ok(ctx, d, {"task_array": [task(inp, out, [p_obj])]},
                  label="zero_pts_window0")
    changes, out_pkts = assert_transform(in_pkts, read_out(d), p_obj, ROLE_STD,
                                         "zero_pts_window0")
    check(len(changes) == 1, "expected exactly frame0 changed, got %d" % len(changes))
    check(changes[2] == (9000, (0 - FRAME_TICKS + 9000) % MOD),
          "frame0 pts 0 + 9000 expected, got %r" % (changes.get(2),))


def test_expired_patterns(ctx):
    """5. P0-2: patterns past end_sec are dropped safely and stop affecting later packets."""
    in_pkts = make_standard_ts(90000, 60, pat_every=25)
    video_idx = [i for i, pk in enumerate(in_pkts) if parse_pkt(pk)["pid"] == VIDEO_PID]
    first_video = video_idx[0]
    check(first_video == 2, "unexpected layout")
    times = compute_times(in_pkts, {VIDEO_PID, AUDIO_PID})

    # (a) add [0,0]: only frame0 modified, processing continues to EOF
    d = ctx.newdir("expired_add")
    inp = os.path.join(d, "in.ts")
    out = os.path.join(d, "out.ts")
    write_file(inp, b"".join(in_pkts))
    p_obj = pat(0, 0, "add", 18000, media="video")
    run_expect_ok(ctx, d, {"task_array": [task(inp, out, [p_obj])]}, label="expired_add")
    changes, out_pkts = assert_transform(in_pkts, read_out(d), p_obj, ROLE_STD, "expired_add")
    check(set(changes.keys()) == {first_video},
          "expired add: expected only frame0 changed, got indices %r" % sorted(changes.keys()))
    check(len(out_pkts) == len(in_pkts), "expired add: packet count changed")

    # (b) loss 100 [0,0]: only frame0 video deleted; later packets untouched
    d = ctx.newdir("expired_loss")
    inp = os.path.join(d, "in.ts")
    out = os.path.join(d, "out.ts")
    write_file(inp, b"".join(in_pkts))
    p_obj = pat(0, 0, "loss", 100, media="video")
    run_expect_ok(ctx, d, {"task_array": [task(inp, out, [p_obj])]}, label="expired_loss")
    out_pkts = split_packets(read_out(d), "expired_loss")
    exp = [p for i, p in enumerate(in_pkts) if i != first_video]
    check(len(out_pkts) == len(in_pkts) - 1,
          "expired loss: expected %d packets, got %d" % (len(in_pkts) - 1, len(out_pkts)))
    for i, (a, b) in enumerate(zip(out_pkts, exp)):
        check(a == b, "expired loss: output differs from expected at %d" % i)

    # (c) repeate 100 [0,0]: only frame0 video duplicated once, later packets keep CC shifted
    d = ctx.newdir("expired_repeat")
    inp = os.path.join(d, "in.ts")
    out = os.path.join(d, "out.ts")
    write_file(inp, b"".join(in_pkts))
    p_obj = pat(0, 0, "repeate", 100, media="video")
    run_expect_ok(ctx, d, {"task_array": [task(inp, out, [p_obj])]}, label="expired_repeat")
    out_bytes = read_out(d)
    exp_bytes = expected_repeat_bytes(in_pkts, {first_video})
    check(out_bytes == exp_bytes,
          "expired repeate: output mismatch (len out=%d exp=%d)" % (len(out_bytes), len(exp_bytes)))
    check(len(out_bytes) == (len(in_pkts) + 1) * TS_LEN,
          "expired repeate: expected %d packets" % (len(in_pkts) + 1))

    # (d) null 100 [0,0]: only frame0 video replaced by null packet
    d = ctx.newdir("expired_null")
    inp = os.path.join(d, "in.ts")
    out = os.path.join(d, "out.ts")
    write_file(inp, b"".join(in_pkts))
    p_obj = pat(0, 0, "null", 100, media="video")
    run_expect_ok(ctx, d, {"task_array": [task(inp, out, [p_obj])]}, label="expired_null")
    out_pkts = split_packets(read_out(d), "expired_null")
    check(len(out_pkts) == len(in_pkts), "expired null: count changed")
    for i, (ip, op) in enumerate(zip(in_pkts, out_pkts)):
        exp = NULL_PACKET if i == first_video else ip
        check(op == exp, "expired null: packet %d mismatch" % i)
    check(is_null_packet(out_pkts[first_video]), "expired null: frame0 not null packet")


def test_cut_semantics(ctx):
    """5. cut keeps [start_sec, end_sec) on PES timestamps; start>0 and end=0 cases."""
    in_pkts = make_standard_ts(90000, 100, pat_every=25)
    check(len(in_pkts) == 208, "unexpected standard layout: %d" % len(in_pkts))
    in_bytes = b"".join(in_pkts)
    times = compute_times(in_pkts, {VIDEO_PID, AUDIO_PID})

    cases = [
        # (name, start, end, expected_count)
        ("cut_0_2", 0, 2, 106),
        ("cut_1_3", 1, 3, 104),
        ("cut_0_0", 0, 0, 2),
        ("cut_2_2", 2, 2, 0),
    ]
    for name, s, e, exp_count in cases:
        d = ctx.newdir(name)
        inp = os.path.join(d, "in.ts")
        out = os.path.join(d, "out.ts")
        write_file(inp, in_bytes)
        p_obj = pat(s, e, "cut", 0, media="all")
        run_expect_ok(ctx, d, {"task_array": [task(inp, out, [p_obj])]}, label=name)
        out_bytes = read_out(d)
        kept = expected_cut_indices(in_pkts, times, {VIDEO_PID, AUDIO_PID}, s, e)
        check(len(kept) == exp_count,
              "%s: simulation kept %d, expected %d" % (name, len(kept), exp_count))
        exp = b"".join(in_pkts[i] for i in kept)
        check(out_bytes == exp,
              "%s: output mismatch (len out=%d exp=%d)" % (name, len(out_bytes), len(exp)))
    # Extra explicit: cut [1,3] first output packet is frame 25 video (t=1.0).
    kept = expected_cut_indices(in_pkts, times, {VIDEO_PID, AUDIO_PID}, 1, 3)
    first = parse_pkt(in_pkts[kept[0]])
    check(first["pid"] == VIDEO_PID, "cut_1_3 first kept packet should be video frame25")
    check(extract_pes(in_pkts[kept[0]])[0] == 90000 + 25 * FRAME_TICKS,
          "cut_1_3 first kept PTS should be frame25 PTS")
    last = parse_pkt(in_pkts[kept[-1]])
    check(last["pid"] == PMT_PID, "cut_1_3 last kept packet should be PMT before frame75")
    kept22 = expected_cut_indices(in_pkts, times, {VIDEO_PID, AUDIO_PID}, 2, 2)
    check(kept22 == [], "cut_2_2 expected empty output")


def test_loss(ctx):
    """6a. loss 100% drops exactly matching packets; loss 0% is a byte-identical no-op."""
    in_pkts = make_standard_ts(90000, 60, pat_every=25)
    n_video = sum(1 for p in in_pkts if parse_pkt(p)["pid"] == VIDEO_PID)
    check(n_video == 60, "expected 60 video packets, got %d" % n_video)
    in_bytes = b"".join(in_pkts)
    exp_filtered = b"".join(p for p in in_pkts if parse_pkt(p)["pid"] != VIDEO_PID)

    # media=video 100%
    d = ctx.newdir("loss_100_video")
    inp = os.path.join(d, "in.ts")
    out = os.path.join(d, "out.ts")
    write_file(inp, in_bytes)
    run_expect_ok(ctx, d, {"task_array": [task(inp, out, [pat(0, -1, "loss", 100, media="video")])]},
                  label="loss_100_video")
    out_bytes = read_out(d)
    check(len(out_bytes) == len(exp_filtered),
          "loss 100 video: out size %d expected %d" % (len(out_bytes), len(exp_filtered)))
    check(out_bytes == exp_filtered, "loss 100 video: output packets differ from expected")

    # pid=VIDEO_PID 100%
    d = ctx.newdir("loss_100_pid")
    inp = os.path.join(d, "in.ts")
    out = os.path.join(d, "out.ts")
    write_file(inp, in_bytes)
    run_expect_ok(ctx, d, {"task_array": [task(inp, out, [pat(0, -1, "loss", 100, pid=VIDEO_PID)])]},
                  label="loss_100_pid")
    out_bytes = read_out(d)
    check(out_bytes == exp_filtered, "loss 100 pid: output packets differ from expected")

    # 0% no-ops for loss / repeate / null (probability uses < percent, not <=)
    d = ctx.newdir("zero_probability_noop")
    inp = os.path.join(d, "in.ts")
    write_file(inp, in_bytes)
    out_a = os.path.join(d, "out_loss.ts")
    out_b = os.path.join(d, "out_repeat.ts")
    out_c = os.path.join(d, "out_null.ts")
    conf = {"task_array": [
        task(inp, out_a, [pat(0, -1, "loss", 0, media="video")], tid=0),
        task(inp, out_b, [pat(0, -1, "repeate", 0, media="video")], tid=1),
        task(inp, out_c, [pat(0, -1, "null", 0, media="video")], tid=2),
    ]}
    run_expect_ok(ctx, d, conf, label="zero_probability_noop")
    for label, path in [("loss 0%", out_a), ("repeate 0%", out_b), ("null 0%", out_c)]:
        with open(path, "rb") as f:
            got = f.read()
        check(got == in_bytes,
              "%s: output differs from input (len %d vs %d)" % (label, len(got), len(in_bytes)))


def test_repeate_cc(ctx):
    """6b. P1-4: repeate duplicates packets and keeps CC continuous per PID."""
    in_pkts = make_standard_ts(90000, 40, pat_every=20)
    n_video = sum(1 for p in in_pkts if parse_pkt(p)["pid"] == VIDEO_PID)
    check(n_video == 40, "expected 40 video packets")
    in_bytes = b"".join(in_pkts)
    d = ctx.newdir("repeate_100_video")
    inp = os.path.join(d, "in.ts")
    out = os.path.join(d, "out.ts")
    write_file(inp, in_bytes)
    run_expect_ok(ctx, d, {"task_array": [task(inp, out, [pat(0, -1, "repeate", 100, media="video")])]},
                  label="repeate_100_video")
    out_bytes = read_out(d)
    exp_bytes = expected_repeat_bytes(in_pkts, set(
        i for i, p in enumerate(in_pkts) if parse_pkt(p)["pid"] == VIDEO_PID))
    check(len(out_bytes) == (len(in_pkts) + n_video) * TS_LEN,
          "repeate: expected %d packets, got %d" %
          (len(in_pkts) + n_video, len(out_bytes) // TS_LEN))
    out_pkts = split_packets(out_bytes, "repeate")
    check(out_bytes == exp_bytes, "repeate: byte-exact output mismatch")

    # explicit CC continuity per PID across the entire output
    last_cc = {}
    for i, p in enumerate(out_pkts):
        info = parse_pkt(p)
        pid = info["pid"]
        if pid == VIDEO_PID:
            if pid in last_cc:
                check(info["cc"] == (last_cc[pid] + 1) & 0x0F,
                      "video CC not continuous at output packet %d: prev=%d cur=%d" %
                      (i, last_cc[pid], info["cc"]))
            last_cc[pid] = info["cc"]
    # Every original video packet is followed by a duplicate differing only in CC (+1)
    pair_positions = [i for i, p in enumerate(out_pkts) if parse_pkt(p)["pid"] == VIDEO_PID]
    check(len(pair_positions) == 2 * n_video, "video output packet count")
    for k in range(0, len(pair_positions), 2):
        a_idx, b_idx = pair_positions[k], pair_positions[k + 1]
        check(b_idx == a_idx + 1, "duplicate must immediately follow original at %d" % a_idx)
        a, b = out_pkts[a_idx], out_pkts[b_idx]
        check(a[:3] == b[:3] and a[4:] == b[4:], "duplicate payload differs at %d" % a_idx)
        check(parse_pkt(b)["cc"] == (parse_pkt(a)["cc"] + 1) & 0x0F,
              "duplicate CC must be original+1 at %d" % a_idx)
    # non-video packets byte-identical to input
    non_video_in = [p for p in in_pkts if parse_pkt(p)["pid"] != VIDEO_PID]
    non_video_out = [p for p in out_pkts if parse_pkt(p)["pid"] != VIDEO_PID]
    check(non_video_in == non_video_out, "non-video packets must remain untouched")


def test_null(ctx):
    """6c. null 100% replaces matching packets in-place with standard 0x1FFF null packets."""
    in_pkts = make_standard_ts(90000, 40, pat_every=20)
    n_video = sum(1 for p in in_pkts if parse_pkt(p)["pid"] == VIDEO_PID)
    in_bytes = b"".join(in_pkts)
    d = ctx.newdir("null_100_video")
    inp = os.path.join(d, "in.ts")
    out = os.path.join(d, "out.ts")
    write_file(inp, in_bytes)
    run_expect_ok(ctx, d, {"task_array": [task(inp, out, [pat(0, -1, "null", 100, media="video")])]},
                  label="null_100_video")
    out_bytes = read_out(d)
    out_pkts = split_packets(out_bytes, "null_100_video")
    check(len(out_pkts) == len(in_pkts), "null: packet count must stay the same")
    null_cnt = 0
    for i, (ip, op) in enumerate(zip(in_pkts, out_pkts)):
        if parse_pkt(ip)["pid"] == VIDEO_PID:
            check(is_null_packet(op),
                  "null: video packet %d was not replaced with null packet: %s" %
                  (i, op[:8].hex()))
            null_cnt += 1
        else:
            check(op == ip, "null: non-video packet %d modified" % i)
    check(null_cnt == n_video, "null: expected %d null packets, got %d" % (n_video, null_cnt))


def test_pat_pmt_delete(ctx):
    """7. pat_delete / pmt_delete: delete in window, keep outside; pid:0 works (P1-11)."""
    in_pkts = make_standard_ts(90000, 100, pat_every=25)
    check(len(in_pkts) == 208, "layout changed")
    in_bytes = b"".join(in_pkts)
    times = compute_times(in_pkts, {VIDEO_PID, AUDIO_PID})
    pat_indices = [i for i, p in enumerate(in_pkts) if parse_pkt(p)["pid"] == PAT_PID]
    pmt_indices = [i for i, p in enumerate(in_pkts) if parse_pkt(p)["pid"] == PMT_PID]
    check(pat_indices == [0, 52, 104, 156], "unexpected PAT positions %r" % pat_indices)
    check(pmt_indices == [1, 53, 105, 157], "unexpected PMT positions %r" % pmt_indices)

    def run_delete_case(name, patterns, exp_deleted, exp_counts):
        d = ctx.newdir(name)
        inp = os.path.join(d, "in.ts")
        out = os.path.join(d, "out.ts")
        write_file(inp, in_bytes)
        run_expect_ok(ctx, d, {"task_array": [task(inp, out, patterns)]}, label=name)
        out_bytes = read_out(d)
        out_pkts = split_packets(out_bytes, name)
        deleted = expected_delete_indices(in_pkts, times, patterns, ROLE_STD)
        check(deleted == exp_deleted,
              "%s: simulation deleted %r, expected %r" % (name, deleted, exp_deleted))
        exp = [p for i, p in enumerate(in_pkts) if i not in deleted]
        check(out_pkts == exp, "%s: output differs from expected filtered stream" % name)
        for pid, cnt in exp_counts.items():
            got = sum(1 for p in out_pkts if parse_pkt(p)["pid"] == pid)
            check(got == cnt, "%s: PID %d count expected %d got %d" % (name, pid, cnt, got))

    # pat_delete media=all in [0,1]: PAT at t=0 and t=0.96 removed; ones at 1.96/2.96 kept
    run_delete_case("pat_delete_window",
                    [pat(0, 1, "pat_delete", 0, media="all")],
                    [0, 52],
                    {PAT_PID: 2, PMT_PID: 4, VIDEO_PID: 100, AUDIO_PID: 100})
    # pmt_delete media=all in [0,1]
    run_delete_case("pmt_delete_window",
                    [pat(0, 1, "pmt_delete", 0, media="all")],
                    [1, 53],
                    {PAT_PID: 4, PMT_PID: 2, VIDEO_PID: 100, AUDIO_PID: 100})
    # pat_delete via pid: 0 (whole stream)
    run_delete_case("pat_delete_pid0",
                    [pat(0, -1, "pat_delete", 0, pid=0)],
                    [0, 52, 104, 156],
                    {PAT_PID: 0, PMT_PID: 4, VIDEO_PID: 100, AUDIO_PID: 100})


def test_pid_mode(ctx):
    """8. pid mode: works without PAT/PMT; pid overrides media; PMT pid null/delete work."""
    # (1) no PAT/PMT at all: only PES packets on OTHER_VIDEO_PID / OTHER_AUDIO_PID
    d = ctx.newdir("pid_no_pat")
    inp = os.path.join(d, "in.ts")
    out = os.path.join(d, "out.ts")
    b = TsBuilder()
    base = 500000
    n = 50
    for i in range(n):
        pts = (base + i * FRAME_TICKS) & MASK
        dts = (pts - FRAME_TICKS) & MASK
        b.add_other_pes(OTHER_VIDEO_PID, 0xE0, pts, dts)
        # decoy stream with a huge PTS on a PID not referenced by any pattern
        decoy_pts = (base + 70 * 90000 + i * FRAME_TICKS) & MASK
        b.add_other_pes(OTHER_AUDIO_PID, 0xC0, decoy_pts, (decoy_pts - FRAME_TICKS) & MASK)
    in_pkts = b.pkts
    write_file(inp, b"".join(in_pkts))
    p_obj = pat(0, -1, "add", 12345, pid=OTHER_VIDEO_PID)
    run_expect_ok(ctx, d, {"task_array": [task(inp, out, [p_obj])]}, label="pid_no_pat")
    changes, out_pkts = assert_transform(in_pkts, read_out(d), p_obj,
                                         {OTHER_VIDEO_PID: "other"}, "pid_no_pat")
    check(len(changes) == n, "pid_no_pat: expected %d changed packets, got %d" % (n, len(changes)))
    for i, pk in enumerate(in_pkts):
        if parse_pkt(pk)["pid"] != OTHER_VIDEO_PID:
            check(out_pkts[i] == pk, "pid_no_pat: decoy packet %d modified" % i)

    # (2) pid takes precedence over media
    d = ctx.newdir("pid_overrides_media")
    inp = os.path.join(d, "in.ts")
    out = os.path.join(d, "out.ts")
    in_pkts = make_standard_ts(90000, 60, pat_every=0)
    write_file(inp, b"".join(in_pkts))
    p_obj = pat(1, 2, "add", 9000, media="audio", pid=VIDEO_PID)
    run_expect_ok(ctx, d, {"task_array": [task(inp, out, [p_obj])]}, label="pid_overrides_media")
    changes, out_pkts = assert_transform(in_pkts, read_out(d), p_obj, ROLE_STD,
                                         "pid_overrides_media")
    check(len(changes) == 26, "pid_overrides_media: expected 26 video frames changed, got %d" %
          len(changes))
    for i in changes:
        check(parse_pkt(in_pkts[i])["pid"] == VIDEO_PID, "pid_overrides_media: non-video changed")
    for i, pk in enumerate(in_pkts):
        if parse_pkt(pk)["pid"] == AUDIO_PID:
            check(out_pkts[i] == pk, "pid_overrides_media: audio packet %d modified" % i)

    # (3) null on PMT pid
    d = ctx.newdir("pmt_null_pid")
    inp = os.path.join(d, "in.ts")
    out = os.path.join(d, "out.ts")
    in_pkts = make_standard_ts(90000, 40, pat_every=20)
    pmt_indices = {i for i, p in enumerate(in_pkts) if parse_pkt(p)["pid"] == PMT_PID}
    check(len(pmt_indices) == 2, "expected 2 PMT packets, got %d" % len(pmt_indices))
    write_file(inp, b"".join(in_pkts))
    p_obj = pat(-1, -1, "null", 100, pid=PMT_PID)
    run_expect_ok(ctx, d, {"task_array": [task(inp, out, [p_obj])]}, label="pmt_null_pid")
    out_pkts = split_packets(read_out(d), "pmt_null_pid")
    check(len(out_pkts) == len(in_pkts), "pmt_null_pid: count changed")
    for i, (ip, op) in enumerate(zip(in_pkts, out_pkts)):
        exp = NULL_PACKET if i in pmt_indices else ip
        check(op == exp, "pmt_null_pid: packet %d mismatch" % i)

    # (4) delete PMT via pid + modify video via media in the same task
    d = ctx.newdir("pmt_delete_pid_plus_add")
    inp = os.path.join(d, "in.ts")
    out = os.path.join(d, "out.ts")
    in_pkts = make_standard_ts(90000, 60, pat_every=25)
    times = compute_times(in_pkts, {VIDEO_PID, AUDIO_PID})
    patterns = [pat(0, -1, "pmt_delete", 0, pid=PMT_PID),
                pat(0, -1, "add", 9000, media="video")]
    write_file(inp, b"".join(in_pkts))
    run_expect_ok(ctx, d, {"task_array": [task(inp, out, patterns)]}, label="pmt_delete_pid_plus_add")
    out_bytes = read_out(d)
    out_pkts = split_packets(out_bytes, "pmt_delete_pid_plus_add")
    deleted = expected_delete_indices(in_pkts, times, [patterns[0]], ROLE_STD)
    check(deleted == [1, 53, 105],
          "pmt_delete_pid: expected PMT indices [1, 53, 105], got %r" % deleted)
    changes = expected_pts_changes(in_pkts, times, patterns[1], ROLE_STD)
    check(len(changes) == 60, "pmt_delete_pid_plus_add: expected 60 video frames changed, got %d" %
          len(changes))
    exp_bytes = expected_filtered_pkts(in_pkts, changes, set(deleted))
    check(out_bytes == exp_bytes, "pmt_delete_pid_plus_add: output mismatch")
    check(sum(1 for p in out_pkts if parse_pkt(p)["pid"] == PMT_PID) == 0,
          "pmt_delete_pid_plus_add: PMT still present")


def test_big_pmt_reassembly(ctx):
    """11/P1-3: PMT section spanning two TS packets is reassembled (pointer_field + continuation)."""
    d = ctx.newdir("big_pmt")
    inp = os.path.join(d, "in.ts")
    out = os.path.join(d, "out.ts")
    # sanity-check the constructed PMT indeed needs 2 TS packets
    sec = default_pmt_section(big=True)
    check(len(sec) > 183, "big PMT section must exceed 183 bytes, got %d" % len(sec))
    in_pkts = make_standard_ts(90000, 100, pat_every=25, big_pmt=True)
    pmt_cnt = sum(1 for p in in_pkts if parse_pkt(p)["pid"] == PMT_PID)
    check(pmt_cnt == 8, "expected 4 PMT cycles x 2 packets = 8, got %d" % pmt_cnt)
    # confirm PUSI pattern: first packet of each cycle PUSI=1, continuation PUSI=0
    flags = [(parse_pkt(p)["pusi"], parse_pkt(p)["afc"], parse_pkt(p)["cc"])
             for p in in_pkts if parse_pkt(p)["pid"] == PMT_PID]
    for k in range(0, len(flags), 2):
        check(flags[k][0] == 1 and flags[k + 1][0] == 0,
              "big PMT packetization wrong: %r" % (flags[k:k + 2],))
    write_file(inp, b"".join(in_pkts))
    p_obj = pat(1, 2, "add", 18000, media="video")
    run_expect_ok(ctx, d, {"task_array": [task(inp, out, [p_obj])]}, label="big_pmt")
    changes, out_pkts = assert_transform(in_pkts, read_out(d), p_obj, ROLE_STD, "big_pmt")
    check(len(changes) == 26,
          "big_pmt: ES PID not recognized through reassembled PMT (changed=%d)" % len(changes))
    logtxt = find_log_text(d)
    check("Failed to parse PMT" not in logtxt,
          "big_pmt: PMT parse failure logged: %r" % logtxt[:300])


def test_malformed_pes_p0_1(ctx):
    """10. P0-1: afc=3 with large adaptation_field_length and PUSI=1 must not crash/overflow."""
    d = ctx.newdir("malformed_pes")
    inp = os.path.join(d, "in.ts")
    out = os.path.join(d, "out.ts")
    b = TsBuilder()
    b.add_tables()
    base = 90000
    b.add_video(base)  # normal frame 0
    malformed = []

    def next_cc():
        return b.next_cc(VIDEO_PID)

    pts_field = encode_ts(100000, 0x3)
    dts_field = encode_ts(96400, 0x1)

    # (a) afl=165 -> 18-byte payload: PES header + PTS + truncated DTS (needs 19)
    pkt = make_afc3_packet(VIDEO_PID, next_cc(), 165,
                           b"\x00\x00\x01\xe0\x00\x00\x80\xc0\x0a" + pts_field + dts_field[:4],
                           pusi=True)
    b.add_raw(pkt); malformed.append(pkt)
    # (h) afl=169 -> 14-byte payload: header + PTS, but flags claim PTS+DTS
    pkt = make_afc3_packet(VIDEO_PID, next_cc(), 169,
                           b"\x00\x00\x01\xe0\x00\x00\x80\xc0\x0a" + pts_field, pusi=True)
    b.add_raw(pkt); malformed.append(pkt)
    # (b) afl=174 -> 9-byte payload: only flags bytes, no timestamp bytes
    pkt = make_afc3_packet(VIDEO_PID, next_cc(), 174,
                           b"\x00\x00\x01\xe0\x00\x00\x80\xc0\x0a", pusi=True)
    b.add_raw(pkt); malformed.append(pkt)
    # (d) afl=176 -> 7-byte payload (< 9 bytes minimum)
    pkt = make_afc3_packet(VIDEO_PID, next_cc(), 176,
                           b"\x00\x00\x01\xe0\x00\x00\x80", pusi=True)
    b.add_raw(pkt); malformed.append(pkt)
    # (e) afl=181 -> 2-byte payload
    pkt = make_afc3_packet(VIDEO_PID, next_cc(), 181, b"\x00\x00", pusi=True)
    b.add_raw(pkt); malformed.append(pkt)
    # (f) afl=182 -> 1-byte payload
    pkt = make_afc3_packet(VIDEO_PID, next_cc(), 182, b"\x00", pusi=True)
    b.add_raw(pkt); malformed.append(pkt)
    # (c) afl=183 -> adaptation field fills the packet, no payload at all
    pkt = make_afc3_packet(VIDEO_PID, next_cc(), 183, b"", pusi=True)
    b.add_raw(pkt); malformed.append(pkt)
    # (i) afl=200 -> invalid adaptation_field_length (4 + 1 + 200 > 188)
    hdr = bytes([0x47, 0x40 | ((VIDEO_PID >> 8) & 0x1F), VIDEO_PID & 0xFF,
                 0x30 | (next_cc() & 0x0F), 200])
    pkt = hdr + bytes([0x00, 0x00, 0x01, 0xE0]) + b"\xFF" * (TS_LEN - len(hdr) - 4)
    b.add_raw(pkt); malformed.append(pkt)

    # normal frames 1..9
    for i in range(1, 10):
        pts = (base + i * FRAME_TICKS) & MASK
        b.add_video(pts, (pts - FRAME_TICKS) & MASK)
    # (g) afl=164 -> exactly 19-byte payload: PES PTS+DTS ends at byte 187 (valid boundary)
    g_pts = base + 10 * FRAME_TICKS
    g_dts = g_pts - FRAME_TICKS
    g_payload = make_pes_payload(g_pts, g_dts, 0xE0)
    check(len(g_payload) == 19, "boundary payload must be 19 bytes")
    g_pkt = make_afc3_packet(VIDEO_PID, next_cc(), 164, g_payload, pusi=True)
    b.add_raw(g_pkt)
    # normal frames 10..29
    for i in range(10, 30):
        pts = (base + i * FRAME_TICKS) & MASK
        b.add_video(pts, (pts - FRAME_TICKS) & MASK)

    in_pkts = b.pkts
    write_file(inp, b"".join(in_pkts))
    p_obj = pat(0, -1, "add", 18000, media="video")
    run_expect_ok(ctx, d, {"task_array": [task(inp, out, [p_obj])]}, label="malformed_pes")
    changes, out_pkts = assert_transform(in_pkts, read_out(d), p_obj, ROLE_STD, "malformed_pes")
    check(len(out_pkts) == len(in_pkts), "malformed_pes: packet count changed")
    # malformed packets must be byte-identical to input
    for idx, p in enumerate(in_pkts):
        if p in malformed:
            check(out_pkts[idx] == p, "malformed packet at %d was modified" % idx)
    # the afl=164 boundary packet must have been transformed
    g_idx = None
    for idx, p in enumerate(in_pkts):
        if idx > 0 and parse_pkt(p)["afc"] == 3 and p[4] == 164:
            g_idx = idx
            break
    check(g_idx is not None, "boundary packet not found")
    check(g_idx in changes, "afl=164 boundary packet (19-byte payload) was not modified")
    check(changes[g_idx] == ((g_pts + 18000) % MOD, (g_dts + 18000) % MOD),
          "afl=164 boundary packet delta wrong: %r" % (changes[g_idx],))


def test_afc2_adaptation_only(ctx):
    """11/P1-6: afc=2 packets are passed through unchanged, never treated as payload."""
    base = 90000
    # --- subcase A: add pattern; afc=2 packets untouched and must not pollute cur_time_ ---
    d = ctx.newdir("afc2_add")
    inp = os.path.join(d, "in.ts")
    out = os.path.join(d, "out.ts")
    b = TsBuilder()
    b.add_tables()
    # spec-shaped adaptation-only packet (afl=183, PCR flag + 6 bytes + stuffing)
    pcr_body = bytes([183, 0x10]) + b"\x00\x00\x00\x00\x00\x01" + b"\xFF" * (184 - 2 - 6)
    p1 = make_afc2_packet(VIDEO_PID, b.next_cc(VIDEO_PID), pcr_body, pusi=False)
    b.add_raw(p1)
    afc2_pkts = [p1]
    for i in range(0, 31):
        if i == 6:
            fake_pts = (base + 50 * 90000) & MASK
            fake_dts = (fake_pts - FRAME_TICKS) & MASK
            # afl byte = 0x00, then PES-like bytes: old buggy code parsed at offset 4
            body = (b"\x00\x00\x01\xe0\x00\x00\x80\xc0\x0a" + encode_ts(fake_pts, 0x3) +
                    encode_ts(fake_dts, 0x1))
            p2 = make_afc2_packet(VIDEO_PID, b.next_cc(VIDEO_PID), body, pusi=True)
            b.add_raw(p2); afc2_pkts.append(p2)
        if i == 21:
            fake_pts = (base + 60 * 90000) & MASK
            fake_dts = (fake_pts - FRAME_TICKS) & MASK
            body = (b"\x00\x00\x01\xe0\x00\x00\x80\xc0\x0a" + encode_ts(fake_pts, 0x3) +
                    encode_ts(fake_dts, 0x1))
            p3 = make_afc2_packet(VIDEO_PID, b.next_cc(VIDEO_PID), body, pusi=True)
            b.add_raw(p3); afc2_pkts.append(p3)
        pts = (base + i * FRAME_TICKS) & MASK
        b.add_video(pts, (pts - FRAME_TICKS) & MASK)
    in_pkts = b.pkts
    write_file(inp, b"".join(in_pkts))
    p_obj = pat(0, 1, "add", 18000, media="video")
    run_expect_ok(ctx, d, {"task_array": [task(inp, out, [p_obj])]}, label="afc2_add")
    changes, out_pkts = assert_transform(in_pkts, read_out(d), p_obj, ROLE_STD, "afc2_add")
    check(len(changes) == 26, "afc2_add: expected 26 video frames in [0,1], got %d" % len(changes))
    for idx, p in enumerate(in_pkts):
        if parse_pkt(p)["afc"] == 2:
            check(out_pkts[idx] == p, "afc2_add: afc=2 packet %d was modified" % idx)
            check(idx not in changes, "afc2_add: afc=2 packet %d flagged as changed" % idx)
    # the fake PES bytes inside the afl=0 afc=2 packets were not touched either
    check(all(out_pkts[idx] == p for idx, p in enumerate(in_pkts)
              if parse_pkt(p)["afc"] == 2),
          "afc2_add: some afc=2 packet changed")

    # --- subcase B: null 100% media=video; afc=2 packets are not replaced ---
    d = ctx.newdir("afc2_null")
    inp = os.path.join(d, "in.ts")
    out = os.path.join(d, "out.ts")
    b = TsBuilder()
    b.add_tables()
    pcr_body = bytes([183, 0x10]) + b"\x00\x00\x00\x00\x00\x01" + b"\xFF" * (184 - 2 - 6)
    afc2_b = [make_afc2_packet(VIDEO_PID, b.next_cc(VIDEO_PID), pcr_body, pusi=False)]
    b.add_raw(afc2_b[0])
    for i in range(0, 12):
        if i == 4:
            fake_pts = (base + 30 * 90000) & MASK
            fake_dts = (fake_pts - FRAME_TICKS) & MASK
            body = (b"\x00\x00\x01\xe0\x00\x00\x80\xc0\x0a" + encode_ts(fake_pts, 0x3) +
                    encode_ts(fake_dts, 0x1))
            p = make_afc2_packet(VIDEO_PID, b.next_cc(VIDEO_PID), body, pusi=True)
            b.add_raw(p); afc2_b.append(p)
        pts = (base + i * FRAME_TICKS) & MASK
        b.add_video(pts, (pts - FRAME_TICKS) & MASK)
    in_pkts = b.pkts
    write_file(inp, b"".join(in_pkts))
    run_expect_ok(ctx, d, {"task_array": [task(inp, out, [pat(0, -1, "null", 100, media="video")])]},
                  label="afc2_null")
    out_pkts = split_packets(read_out(d), "afc2_null")
    check(len(out_pkts) == len(in_pkts), "afc2_null: count changed")
    null_cnt = 0
    for i, (ip, op) in enumerate(zip(in_pkts, out_pkts)):
        info = parse_pkt(ip)
        if info["afc"] == 2:
            check(op == ip, "afc2_null: afc=2 packet %d was modified/replaced" % i)
        elif info["pid"] == VIDEO_PID:
            check(is_null_packet(op), "afc2_null: normal video packet %d not nulled" % i)
            null_cnt += 1
        else:
            check(op == ip, "afc2_null: non-video packet %d modified" % i)
    check(null_cnt == 12, "afc2_null: expected 12 null packets, got %d" % null_cnt)


def test_multitask_and_logs(ctx):
    """12. Multi-task config (3 tasks, distinct outputs) all succeed; exit 0; logs written."""
    d = ctx.newdir("multitask")
    in_a = os.path.join(d, "a.ts")
    in_b = os.path.join(d, "b.ts")
    in_c = os.path.join(d, "c.ts")
    out_a = os.path.join(d, "out_a.ts")
    out_b = os.path.join(d, "out_b.ts")
    out_c = os.path.join(d, "out_c.ts")

    pkts_a = make_standard_ts(90000, 60, pat_every=25)
    pkts_b = make_standard_ts(500000, 60, pat_every=0)
    pkts_c = make_standard_ts(0, 40, pat_every=25)
    write_file(in_a, b"".join(pkts_a))
    write_file(in_b, b"".join(pkts_b))
    write_file(in_c, b"".join(pkts_c))

    p_a = pat(0, -1, "add", 12000, media="video")
    p_b = pat(1, 2, "minus", 5000, media="audio")
    p_c = pat(1, 2, "add", 7000, media="all")
    conf = {"task_array": [
        task(in_a, out_a, [p_a], tid=0),
        task(in_b, out_b, [p_b], tid=1),
        task(in_c, out_c, [p_c], tid=2),
    ]}
    p = run_expect_ok(ctx, d, conf, label="multitask")
    check(p.stdout == b"", "multitask: unexpected stdout %r" % dec(p.stdout)[:200])
    check(p.stderr == b"", "multitask: unexpected stderr %r" % dec(p.stderr)[:200])

    for path, pkts, p_obj, label in [
        (out_a, pkts_a, p_a, "task0"),
        (out_b, pkts_b, p_b, "task1"),
        (out_c, pkts_c, p_c, "task2"),
    ]:
        with open(path, "rb") as f:
            data = f.read()
        changes, _ = assert_transform(pkts, data, p_obj, ROLE_STD, "multitask_" + label)
        check(len(changes) > 0, "multitask_%s: no packets changed" % label)
    # task0: all video changed (60); task1: audio frames 25..50 (26)
    with open(out_a, "rb") as f:
        ch_a, _ = assert_transform(pkts_a, f.read(), p_a, ROLE_STD, "multitask_task0")
    check(len(ch_a) == 60, "task0 changed %d != 60" % len(ch_a))
    with open(out_b, "rb") as f:
        ch_b, _ = assert_transform(pkts_b, f.read(), p_b, ROLE_STD, "multitask_task1")
    check(len(ch_b) == 26, "task1 changed %d != 26" % len(ch_b))

    logtxt = find_log_text(d)
    check(bool(logtxt.strip()), "multitask: no log file content found")
    check("Success to finish all the tasks" in logtxt,
          "multitask: success message missing from log")
    check(logtxt.count("write ts cnt:") == 3,
          "multitask: expected 3 'write ts cnt' lines, got %d" % logtxt.count("write ts cnt:"))

    # single normal task exit code 0, log stats present
    d2 = ctx.newdir("single_task")
    inp = os.path.join(d2, "in.ts")
    out = os.path.join(d2, "out.ts")
    in_pkts = make_standard_ts(90000, 10, pat_every=0)
    write_file(inp, b"".join(in_pkts))
    p_obj = pat(0, -1, "add", 900, media="video")
    p = run_expect_ok(ctx, d2, {"task_array": [task(inp, out, [p_obj])]}, label="single_task")
    log2 = find_log_text(d2)
    n_pkts = len(in_pkts)
    check(("get ts cnt: %d" % n_pkts) in log2,
          "single_task: 'get ts cnt: %d' missing from log" % n_pkts)
    check(("write ts cnt: %d" % n_pkts) in log2,
          "single_task: 'write ts cnt: %d' missing from log" % n_pkts)


# ---------------------------------------------------------------------------
# Runner
# ---------------------------------------------------------------------------

TESTS = [
    ("cli_help_and_options", test_cli),
    ("config_validation", test_config_validation),
    ("add_video_only", test_add_video_only),
    ("minus_all_windowed", test_minus_all_windowed),
    ("add_wrap_mod_2_33", test_add_wrap),
    ("mult_video_window", test_mult_video_window),
    ("mult_all_smoke", test_mult_all_smoke),
    ("sin_and_pulse", test_sin_and_pulse),
    ("zero_start_pts_boundary", test_zero_start_pts_boundary),
    ("expired_patterns_p0_2", test_expired_patterns),
    ("cut_semantics", test_cut_semantics),
    ("loss_and_zero_probability", test_loss),
    ("repeate_cc_p1_4", test_repeate_cc),
    ("null_semantics", test_null),
    ("pat_pmt_delete", test_pat_pmt_delete),
    ("pid_mode", test_pid_mode),
    ("big_pmt_reassembly_p1_3", test_big_pmt_reassembly),
    ("malformed_pes_p0_1", test_malformed_pes_p0_1),
    ("afc2_adaptation_only_p1_6", test_afc2_adaptation_only),
    ("multitask_and_logs", test_multitask_and_logs),
]


def resolve_binary(argv):
    script_dir = os.path.dirname(os.path.abspath(__file__))
    repo_root = os.path.dirname(script_dir)
    given = argv[1] if len(argv) > 1 else "./mod_tsfile"
    candidates = [
        given,
        os.path.join(repo_root, "build_msvc", "mod_tsfile.exe"),
        os.path.join(repo_root, "build_msvc", "mod_tsfile"),
        os.path.join(os.getcwd(), "build_msvc", "mod_tsfile.exe"),
    ]
    for c in candidates:
        if c and os.path.isfile(c):
            return os.path.abspath(c)
    return None


def main():
    if len(sys.argv) > 2:
        sys.stderr.write("Usage: python3 tests/smoke_test.py [path-to-binary]\n")
        return 2
    exe = resolve_binary(sys.argv)
    if exe is None:
        sys.stderr.write("ERROR: mod_tsfile binary not found "
                         "(tried given path, ./build_msvc/mod_tsfile.exe)\n")
        return 2
    print("binary: %s" % exe)

    root = tempfile.mkdtemp(prefix="mod_tsfile_smoke_")
    ctx = Ctx(exe, root)
    results = []
    try:
        for name, fn in TESTS:
            try:
                fn(ctx)
            except AssertionError as e:
                results.append((name, False, str(e)))
            except Exception as e:
                results.append((name, False, "exception: %s\n%s" %
                                (e, traceback.format_exc(limit=4))))
            else:
                results.append((name, True, ""))
    finally:
        shutil.rmtree(root, ignore_errors=True)

    print("")
    print("=" * 60)
    passed = 0
    failed = 0
    for name, ok, msg in results:
        if ok:
            passed += 1
            print("PASS  %s" % name)
        else:
            failed += 1
            print("FAIL  %s" % name)
            for line in msg.splitlines():
                print("      %s" % line)
    print("=" * 60)
    print("SUMMARY: %d passed, %d failed, %d total" % (passed, failed, len(results)))
    return 0 if failed == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
