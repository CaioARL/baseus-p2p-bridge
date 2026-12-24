"""Diagnostic: dump how the HomeStation labels video packets.

    python -m bridge.probe <camera> [streamType ...] [--seconds N] [--out DIR]

For each requested streamType it opens the video for N seconds and groups the
raw XM packets on PPCS channel 1 by their header fields, saving each group of
video packets (reassembled per group) to its own .h264 file.
"""
from __future__ import annotations

import collections
import json
import struct
import sys
import time
from pathlib import Path

from baseus_bridge import protocol as P
from baseus_s1.ppcs_udp import ReceiveTimeout, UdpSession
from baseus_s1.xm_p2p import build_signal_packet, encrypt_signal, login_payload

from . import common as C
from .stream import CommandChannel


def scan(buf: bytearray):
    """Yield raw XM packets (header, payload) from a growing buffer."""
    while True:
        off = next((i for i in range(max(0, len(buf) - 3))
                    if int.from_bytes(buf[i:i + 4], "little") in P.MAGICS), None)
        if off is None:
            del buf[:max(0, len(buf) - 3)]
            return
        del buf[:off]
        if len(buf) < 24:
            return
        size = struct.unpack_from("<H", buf, 12)[0]
        if len(buf) < 24 + size:
            return
        hdr, payload = bytes(buf[:24]), bytes(buf[24:24 + size])
        del buf[:24 + size]
        yield hdr, payload


def probe(cam: dict, stream_type: int, seconds: float, out: Path) -> None:
    pw = cam["p2p_password"]
    key = P.aes_key(pw)
    session = UdpSession.connect(cam["did"], cam["service_string"], timeout=30)

    def send(cmd, obj):
        payload = obj if isinstance(obj, bytes) else json.dumps(obj, separators=(",", ":")).encode()
        session.send(0, build_signal_packet(cmd, encrypt_signal(payload, pw), encrypted=True))

    commands = CommandChannel(key)
    vbuf = bytearray()
    groups = collections.Counter()
    sizes = collections.Counter()
    reasm = {}
    files = {}
    frames = collections.Counter()
    send(1, login_payload(cam["station_sn"], pw))
    opened = False
    end = time.monotonic() + seconds + 10
    hb = time.monotonic() + 3
    try:
        while time.monotonic() < end:
            if time.monotonic() >= hb:
                h = bytearray(build_signal_packet(2001, b"")); h[5] = 0xE0
                session.send(0, bytes(h)); hb = time.monotonic() + 3
            try:
                ch, chunk = session.recv(min(hb, time.monotonic() + 1))
            except ReceiveTimeout:
                continue
            if ch == 0:
                for cmd, obj in commands.feed(chunk):
                    print(f"  [cmd {cmd}] {json.dumps(obj)[:300]}")
                    if cmd == 1 and not opened:
                        opened = True
                        if cam["homebase_child"]:
                            send(390, {"channel": cam["channel"],
                                       "list": [{"sn": cam["camera_sn"], "streamType": stream_type}],
                                       "videoKeepAlive_2": 0})
                            time.sleep(0.5)
                        send(2, {"channel": cam["channel"], "camera_sn": cam["camera_sn"],
                                 "streamType": stream_type, "videoKeepAlive_2": 0})
                        end = time.monotonic() + seconds
                continue
            if ch != 1:
                groups[("other-ch", ch)] += 1
                continue
            vbuf += chunk
            for hdr, payload in scan(vbuf):
                magic, flags, vfm, fn, cnt, cur, size, cmd = struct.unpack_from("<IBBHHHHH", hdr)
                gkey = (f"vfm={vfm}", f"flags={flags:#04x}", f"b14={hdr[14]:#04x}", f"b15={hdr[15]:#04x}")
                groups[gkey] += 1
                sizes[gkey] += size
                if vfm in (1, 2):
                    for g in (f"A-b14_{hdr[14]:02x}", f"B-b15bit6_{(hdr[15] >> 6) & 1}",
                              f"C-b14_{hdr[14]:02x}_b15_{hdr[15]:02x}"):
                        r = reasm.setdefault(g, P.VideoReassembler(key, start_on_sps=True))
                        for frame in r.feed(hdr + payload):
                            frames[g] += 1
                            if P.detect_param_set(frame):
                                frames[g + " [com SPS]"] += 1
                            if g not in files:
                                files[g] = (out / f"{cam['slug']}_st{stream_type}_{g}.h264").open("wb")
                            files[g].write(frame)
    finally:
        session.close()
        for fh in files.values():
            fh.close()
    print(f"\n=== streamType={stream_type}: grupos de pacotes no canal de video ===")
    print("  (vfm, flags, cmd, codecbit, bytes16-17) -> pacotes / bytes")
    for k, v in groups.most_common():
        print(f"  {k} -> {v} pkts / {sizes[k]} bytes")
    for g, n in frames.items():
        print(f"  arquivo {g}: {n} quadros")


def main(argv: list[str]) -> None:
    seconds, out = 8.0, Path("/data/probe")
    args = []
    it = iter(argv)
    for a in it:
        if a == "--seconds":
            seconds = float(next(it))
        elif a == "--out":
            out = Path(next(it))
        else:
            args.append(a)
    slug, types = args[0], [int(x) for x in args[1:]] or [1, 0]
    out.mkdir(parents=True, exist_ok=True)
    cam = C.load_cameras()[slug]
    for st in types:
        probe(cam, st, seconds, out)


if __name__ == "__main__":
    main(sys.argv[1:])
