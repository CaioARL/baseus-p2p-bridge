"""Talk through a camera's speaker.

What the Baseus app does (XM SDK, `startTalkback` / `sendTalkbackAudioData`):
P2P to the HomeStation, XM login (cmd 1), then cmd 10 {channel, camera_sn}
opens the camera's speaker and cmd 11 closes it. The voice goes on P2P
channel 2 as AAC-LC, 16 kHz, mono, one ADTS frame per packet, behind the
same 24-byte header the camera uses for its own frames: magic 0x55AA55AA,
flags 0x10 | cipher (1: AES-ECB under the P2P key), frame model 0x10, a packet
number, "packet 1 of 1", the encrypted length and a zero timestamp.

The microphone audio comes from the app as 16 kHz mono PCM; ffmpeg turns it
into ADTS frames (see App.talk).
"""
from __future__ import annotations

import json
import logging
import queue
import struct
import threading
import time

from Crypto.Cipher import AES
from Crypto.Util.Padding import pad

from baseus_bridge import protocol as P                          # al-wi (MIT)
from baseus_s1.ppcs_udp import ReceiveTimeout, UdpSession         # gazirov
from baseus_s1.xm_p2p import build_signal_packet, encrypt_signal, login_payload

from . import common as C
from .stream import CH_AUDIO, CH_COMMAND, CommandChannel

CMD_LOGIN, CMD_TALK_OPEN, CMD_TALK_CLOSE, CMD_HEARTBEAT = 1, 10, 11, 2001
MAGIC = 0x55AA55AA
FRAME_TALK = 0x10            # AAC talk frame (0x12 is the other audio model the SDK knows)
CIPHER_ECB = 1
MAX_TALK_S = 10 * 60         # a forgotten open microphone closes itself
OPEN_TIMEOUT = 20.0


class TalkError(Exception):
    """Something the user can read: why the camera's speaker could not be opened."""


def talk_packet(key: bytes, number: int, adts: bytes) -> bytes:
    body = AES.new(key, AES.MODE_ECB).encrypt(pad(adts, 16))
    header = struct.pack("<IBBHHHHHQ", MAGIC, 0x10 | CIPHER_ECB, FRAME_TALK,
                         number & 0xFFFF, 1, 1, len(body), 0, 0)
    return header + body


def adts_frames(buf: bytearray):
    """Pull whole ADTS frames out of `buf` (it keeps any partial tail)."""
    while True:
        start = buf.find(b"\xff")
        while start >= 0 and (start + 1 >= len(buf) or buf[start + 1] & 0xF6 != 0xF0):
            start = buf.find(b"\xff", start + 1)
        if start < 0:
            del buf[:max(0, len(buf) - 1)]
            return
        del buf[:start]
        if len(buf) < 7:
            return
        size = ((buf[3] & 0x03) << 11) | (buf[4] << 3) | (buf[5] >> 5)
        if size < 7:
            del buf[:1]
            continue
        if len(buf) < size:
            return
        yield bytes(buf[:size])
        del buf[:size]


class Talk(threading.Thread):
    """One conversation with one camera. `push()` ADTS frames once `ready` is set;
    `stop()` closes the speaker and the P2P session."""

    def __init__(self, cam: dict, log: logging.Logger):
        super().__init__(name=f"talk-{cam['slug']}", daemon=True)
        self.cam = cam
        self.log = log
        self.frames: queue.Queue[bytes] = queue.Queue(maxsize=64)
        self.ready = threading.Event()
        self.done = threading.Event()
        self.error: str | None = None
        self.sent = 0
        self._stop = threading.Event()

    def push(self, adts: bytes) -> None:
        try:
            self.frames.put_nowait(adts)
        except queue.Full:  # the link is slower than the voice: drop rather than lag
            pass

    def stop(self) -> None:
        self._stop.set()

    def run(self) -> None:
        try:
            self._talk()
        except TalkError as err:
            self.error = str(err)
        except Exception as err:  # noqa: BLE001 - tell the user, keep the app alive
            self.log.exception("conversa falhou")
            self.error = f"falha inesperada ({type(err).__name__})"
        finally:
            self.done.set()
            self.ready.set()  # wake anyone waiting; they look at `error`

    def _talk(self) -> None:
        cam, pw = self.cam, self.cam["p2p_password"]
        key = P.aes_key(pw)
        t0 = time.monotonic()
        try:
            session = UdpSession.connect(cam["did"], cam["service_string"], timeout=C.CONNECT_TIMEOUT)
        except Exception as err:  # noqa: BLE001
            raise TalkError(f"não deu para conectar na HomeStation ({type(err).__name__})") from None

        def send(cmd: int, obj) -> None:
            body = obj if isinstance(obj, bytes) else json.dumps(obj, separators=(",", ":")).encode()
            session.send(CH_COMMAND, build_signal_packet(cmd, encrypt_signal(body, pw), encrypted=True))

        def heartbeat() -> None:
            hb = bytearray(build_signal_packet(CMD_HEARTBEAT, b""))
            hb[5] = 0xE0
            session.send(CH_COMMAND, bytes(hb))

        channel = {"channel": cam["channel"], "camera_sn": cam["camera_sn"]}
        commands = CommandChannel(key)
        opened = False
        number = 0
        deadline = time.monotonic() + OPEN_TIMEOUT
        next_hb = time.monotonic() + 3
        send(CMD_LOGIN, login_payload(cam["station_sn"], pw))
        try:
            while not self._stop.is_set():
                now = time.monotonic()
                if not opened and now > deadline:
                    raise TalkError("a câmera não respondeu ao pedido para falar")
                if opened and now - t0 > MAX_TALK_S:
                    self.log.info("conversa encerrada depois de %d minutos", MAX_TALK_S // 60)
                    break
                if now >= next_hb:
                    heartbeat()
                    next_hb = now + 3
                if opened:  # voice first: it is what the user is waiting on
                    while True:
                        try:
                            adts = self.frames.get_nowait()
                        except queue.Empty:
                            break
                        number += 1
                        session.send(CH_AUDIO, talk_packet(key, number, adts))
                        self.sent += 1
                try:
                    ch, chunk = session.recv(time.monotonic() + 0.02)
                except ReceiveTimeout:
                    continue
                if ch != CH_COMMAND:
                    continue
                for cmd, obj in commands.feed(chunk):
                    obj = obj if isinstance(obj, dict) else {}
                    ok = str(obj.get("result", "ok")).lower() in ("ok", "success")
                    if cmd == CMD_LOGIN and not opened:
                        if not ok:
                            raise TalkError("a HomeStation recusou o login")
                        send(CMD_TALK_OPEN, channel)
                    elif cmd == CMD_TALK_OPEN:
                        if not ok:
                            raise TalkError("a câmera recusou abrir o alto-falante "
                                            f"({obj.get('errno', obj.get('result', '?'))})")
                        if not opened:
                            opened = True
                            self.log.info("alto-falante aberto em %.1fs", time.monotonic() - t0)
                            self.ready.set()
                    elif cmd == CMD_TALK_CLOSE:
                        self.log.info("a camera fechou o alto-falante: %s", obj)
                        return
        finally:
            if opened:
                try:
                    send(CMD_TALK_CLOSE, channel)
                    end = time.monotonic() + 0.6  # let the close reach the camera
                    while time.monotonic() < end:
                        try:
                            session.recv(end)
                        except ReceiveTimeout:
                            break
                except Exception:  # noqa: BLE001
                    pass
            session.close()
            self.log.info("conversa encerrada: %d quadros de voz em %.0fs", self.sent, time.monotonic() - t0)
