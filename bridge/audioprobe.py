"""Diagnostic: capture what arrives on PPCS channels other than video.

    python -m bridge.audioprobe <camera> [--seconds N]

Prints the XM header fields of every non-video packet, and saves the
(decrypted) payloads of each group to /data/probe/<camera>_audio_<group>.bin.
"""
from __future__ import annotations

import collections
import json
import struct
import sys
import time
from pathlib import Path

from Crypto.Cipher import AES

from baseus_bridge import protocol as P
from baseus_s1.ppcs_udp import ReceiveTimeout, UdpSession
from baseus_s1.xm_p2p import build_signal_packet, encrypt_signal, login_payload

from . import common as C
from .stream import CommandChannel, split_packets


def main(argv):
    slug = argv[0]
    seconds = float(argv[argv.index("--seconds") + 1]) if "--seconds" in argv else 8
    out = Path("/data/probe"); out.mkdir(parents=True, exist_ok=True)
    cam = C.load_cameras()[slug]
    pw = cam["p2p_password"]; key = P.aes_key(pw)
    s = UdpSession.connect(cam["did"], cam["service_string"], timeout=30)

    def send(cmd, obj):
        payload = obj if isinstance(obj, bytes) else json.dumps(obj, separators=(",", ":")).encode()
        s.send(0, build_signal_packet(cmd, encrypt_signal(payload, pw), encrypted=True))

    cmdch = CommandChannel(key)
    bufs = collections.defaultdict(bytearray)
    groups = collections.Counter(); sizes = collections.defaultdict(collections.Counter)
    first = {}
    files = {}
    raw_first = {}
    send(1, login_payload(cam["station_sn"], pw))
    end = time.monotonic() + seconds + 10; hb = time.monotonic() + 3; opened = False
    try:
        while time.monotonic() < end:
            if time.monotonic() >= hb:
                h = bytearray(build_signal_packet(2001, b"")); h[5] = 0xE0
                s.send(0, bytes(h)); hb = time.monotonic() + 3
            try:
                ch, chunk = s.recv(min(hb, time.monotonic() + 1))
            except ReceiveTimeout:
                continue
            if ch == 0:
                for c, obj in cmdch.feed(chunk):
                    if c != 2001:
                        print(f"  [cmd {c}] {json.dumps(obj)[:200]}")
                    if c == 1 and not opened:
                        opened = True
                        send(390, {"channel": cam["channel"], "list": [{"sn": cam["camera_sn"], "streamType": 1}],
                                   "videoKeepAlive_2": 0})
                        time.sleep(0.5)
                        send(2, {"channel": cam["channel"], "camera_sn": cam["camera_sn"],
                                 "streamType": 1, "videoKeepAlive_2": 0})
                        end = time.monotonic() + seconds
                continue
            if ch not in raw_first:
                raw_first[ch] = chunk[:48].hex()
            bufs[ch] += chunk
            for hdr, payload in split_packets(bufs[ch]):
                magic, flags, vfm, fn, cnt, cur, size = struct.unpack_from("<IBBHHHH", hdr)
                if ch == 1 and vfm in (1, 2):
                    continue
                g = f"ch{ch}_vfm{vfm}_fl{flags:02x}_b14{hdr[14]:02x}_b15{hdr[15]:02x}"
                groups[g] += 1
                sizes[g][size] += 1
                data = payload
                if g not in first:
                    first[g] = (hdr.hex(), data[:32].hex(), struct.unpack_from("<Q", hdr, 16)[0])
                if g not in files:
                    files[g] = (out / f"{slug}_audio_{g}.bin").open("wb")
                files[g].write(len(hdr + data).to_bytes(2, "little") + hdr + data)
    finally:
        s.close()
        for f in files.values():
            f.close()
    print("\nprimeiros bytes crus por canal:", raw_first)
    print("\n=== pacotes que nao sao video ===")
    for g, n in groups.most_common():
        print(f"{g}: {n} pacotes ({n / seconds:.1f}/s); tamanhos={dict(sizes[g].most_common(4))}")
        h, d, ts = first[g]
        print(f"   header={h}\n   payload[0:32]={d}\n   ts={ts}")


if __name__ == "__main__":
    main(sys.argv[1:])
