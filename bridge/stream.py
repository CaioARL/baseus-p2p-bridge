"""One camera lens: P2P to the HomeStation -> XM login -> video + audio ->
ffmpeg -> RTSP.

Started by MediaMTX on demand (``runOnDemand``); exits when the player leaves
(MediaMTX sends SIGTERM) or when the stream stalls, and MediaMTX restarts it
while someone is still watching.
"""
from __future__ import annotations

import asyncio
import collections
import hashlib
import json
import os
import queue
import signal
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request

from baseus_bridge import mqtt as bm            # al-wi (MIT): MQTT wake
from baseus_bridge import protocol as P         # al-wi (MIT): XM video framing
from baseus_s1.ppcs_udp import ReceiveTimeout, UdpSession   # gazirov: internet P2P
from baseus_s1.xm_p2p import build_signal_packet, encrypt_signal, login_payload

from . import common as C

CMD_LOGIN, CMD_OPEN, CMD_CLOSE, CMD_HOMEBASE_LIVE, CMD_HEARTBEAT = 1, 2, 3, 390, 2001
CH_COMMAND, CH_VIDEO, CH_AUDIO = 0, 1, 2
VFM_AUDIO = 0x12
AUDIO_WAIT = 1.0  # seconds to wait for real audio before starting with silence
SILENCE_AFTER = 0.7  # seconds without audio before silence fills the gap
# One AAC-LC frame (16 kHz, mono, 64 ms) of digital silence, as the SC0441 sends it.
SILENT_AAC = bytes.fromhex("fff1604001bffc00001483ea1c")


class Stop(Exception):
    pass


def wake(cam: dict, log) -> None:
    """Best effort: wake the camera before connecting.

    The app server (bridge.app) holds the account's only MQTT connection (the
    broker allows one client id per account), so ask it; talk to MQTT directly
    only when the app server is not running.
    """
    url = f"http://127.0.0.1:{C.APP_PORT}/internal/wake/{cam['slug']}"
    try:
        with urllib.request.urlopen(urllib.request.Request(url, method="POST"), timeout=20) as r:
            log.info("camera acordada (%s)", r.read().decode(errors="replace")[:60])
            return
    except urllib.error.HTTPError as err:
        log.warning("app nao acordou a camera: HTTP %s; seguindo", err.code)
        return
    except OSError as err:
        log.warning("app indisponivel (%s); acordando direto pelo MQTT", err)

    async def run():
        loop = asyncio.get_running_loop()
        client = bm.BaseusMqtt(bm.fetch_params(C.cloud()), loop=loop,
                               on_message=lambda _b: None)
        client.start()
        try:
            if await loop.run_in_executor(None, client.wait_connected, 10):
                for sn, pid, key in cam["wake"]:
                    if sn and pid and key:
                        client.publish_wake(sn, pid, key)
                await asyncio.sleep(1.5)
                log.info("camera acordada via nuvem")
            else:
                log.warning("MQTT indisponivel (%s); seguindo sem acordar", client.last_error)
        finally:
            client.stop()
    try:
        asyncio.run(run())
    except Exception as err:  # noqa: BLE001 - wake is optional
        log.warning("wake falhou: %s", err)


class CommandChannel:
    """Tolerant parser for XM replies on PPCS channel 0 (either magic)."""

    def __init__(self, key: bytes):
        self.key = key
        self.buf = bytearray()

    def feed(self, chunk: bytes):
        from Crypto.Cipher import AES
        self.buf += chunk
        out = []
        while True:
            off = next((i for i in range(max(0, len(self.buf) - 3))
                        if int.from_bytes(self.buf[i:i + 4], "little") in P.MAGICS), None)
            if off is None:
                del self.buf[:max(0, len(self.buf) - 3)]
                return out
            del self.buf[:off]
            if len(self.buf) < 24:
                return out
            size = int.from_bytes(self.buf[12:14], "little")
            if len(self.buf) < 24 + size:
                return out
            raw = bytes(self.buf[:24 + size])
            del self.buf[:24 + size]
            parsed = P.parse_command_response(raw)
            if not parsed:
                continue
            cmd, enc, body = parsed
            if enc and body and len(body) % 16 == 0:
                plain = AES.new(self.key, AES.MODE_ECB).decrypt(body)
                if 0 < plain[-1] <= 16:
                    plain = plain[:-plain[-1]]
                body = plain
            try:
                obj = json.loads(body.decode("utf-8", "replace")) if body else {}
            except ValueError:
                obj = {}
            out.append((cmd, obj))


def split_packets(buf: bytearray):
    """Yield complete raw XM packets (24-byte header, payload) from ``buf``."""
    while True:
        off = next((i for i in range(max(0, len(buf) - 3))
                    if int.from_bytes(buf[i:i + 4], "little") in P.MAGICS), None)
        if off is None:
            del buf[:max(0, len(buf) - 3)]
            return
        del buf[:off]
        if len(buf) < 24:
            return
        size = int.from_bytes(buf[12:14], "little")
        if len(buf) < 24 + size:
            return
        hdr, payload = bytes(buf[:24]), bytes(buf[24:24 + size])
        del buf[:24 + size]
        yield hdr, payload


def lens_of(hdr: bytes) -> int:
    """Dual-lens cameras (SC0441) interleave two complete H.264 streams on the
    video channel; bit 6 of header byte 15 tells them apart: 0 = wide, 1 = zoom.
    (Byte 14 is the frame type: 0x1a key frame, 0x2a inter frame.)"""
    return (hdr[15] >> 6) & 1


def path_name(slug: str, lens: int) -> str:
    return slug if lens == 0 else f"{slug}-zoom"


class VideoAssembler:
    """XM video packets of one lens -> (device ms, decrypted Annex-B frame).

    Same rules as al-wi's ``VideoReassembler`` (packets 1..n of a frame in a
    row, whole frame AES-ECB when the header says so, frames that do not start
    with 0x00 are the SD-card pre-roll under another key), but it keeps the
    device timestamp of each frame and only takes the requested lens.
    """

    def __init__(self, key: bytes, lens: int):
        self.key = key
        self.lens = lens
        self.codec: str | None = None
        self._buf = bytearray()
        self._fn = -1
        self._next = 0
        self._en = 0
        self._ts = 0

    def feed(self, hdr: bytes, payload: bytes):
        if hdr[5] not in (1, 2) or lens_of(hdr) != self.lens:
            return None
        fn = int.from_bytes(hdr[6:8], "little")
        count = int.from_bytes(hdr[8:10], "little")
        cur = int.from_bytes(hdr[10:12], "little")
        if cur == 1:
            self._buf = bytearray(payload)
            self._fn, self._en, self._next = fn, hdr[4] & 0x0F, 2
            self._ts = int.from_bytes(hdr[16:24], "little")
        elif self._next and cur == self._next and fn == self._fn:
            self._buf += payload
            self._next += 1
        else:
            self._next = 0  # lost a packet: drop the partial frame
            return None
        if cur != count:
            return None
        self._next = 0
        data = bytes(self._buf)
        if self._en:
            if len(data) % 16:
                return None
            data = P.aes_decrypt(self.key, data)
        if data[:1] != b"\x00":
            return None
        if self.codec is None:
            self.codec = P.detect_param_set(data)
            if self.codec is None:
                return None  # wait for the first frame a decoder can start on
        return self._ts, data


class AudioExtractor:
    """Channel 2 -> ADTS AAC frames (AAC-LC, 16 kHz, mono on the SC0441).

    Each XM packet (frame model 0x12) carries one frame: a 16-byte plain
    sub-header (magic 0x66BB66BB, u32 metadata length at offset 12), then
    AES-ECB(metadata JSON + ADTS frame).

    The device interleaves two byte-identical copies of the audio, one on each
    lens's clock, a fraction of a second apart, and the gap between the clocks
    drifts. So copies are matched by content: every frame passed on is owed
    one twin, and the twin is dropped when it arrives (or forgotten after a few
    seconds, if the other copy lost it).
    """

    TWIN_WINDOW = 12.0  # seconds

    def __init__(self, key: bytes):
        self.key = key
        self.buf = bytearray()
        # digest -> arrival times of frames passed on whose twin has not come yet
        self.owed: dict[bytes, collections.deque[float]] = {}
        self.order: collections.deque[tuple[float, bytes]] = collections.deque()

    def _take_twin(self, digest: bytes) -> bool:
        waiting = self.owed.get(digest)
        if not waiting:
            return False
        waiting.popleft()
        if not waiting:
            del self.owed[digest]
        return True

    def feed(self, chunk: bytes) -> list[bytes]:
        self.buf += chunk
        out = []
        now = time.monotonic()
        while self.order and now - self.order[0][0] > self.TWIN_WINDOW:
            at, digest = self.order.popleft()
            waiting = self.owed.get(digest)
            if waiting and waiting[0] == at:
                self._take_twin(digest)  # its twin never came
        for hdr, payload in split_packets(self.buf):
            if hdr[5] != VFM_AUDIO or len(payload) < 16 + 16:
                continue
            meta_len = int.from_bytes(payload[12:16], "little")
            body = payload[16:]
            plain = P.aes_decrypt(self.key, body) if hdr[4] & 0x0F else body
            frame = plain[meta_len:]
            if len(frame) < 9 or frame[0] != 0xFF or frame[1] & 0xF6 != 0xF0:
                continue  # not ADTS
            digest = hashlib.blake2b(frame, digest_size=12).digest()
            if self._take_twin(digest):
                continue  # the twin of a frame already passed on
            self.owed.setdefault(digest, collections.deque()).append(now)
            self.order.append((now, digest))
            out.append(frame)
        return out


class Clock:
    """Maps a stream's own time (ms) onto the output timeline (ms).

    Anchored to the arrival time of the first frame, then driven by the
    source's own time so playback is smooth; re-anchored when the two drift
    apart (lost packets, a device clock jump)."""

    def __init__(self, max_drift: int = 1500):
        self.offset: int | None = None
        self.last = -1
        self.max_drift = max_drift

    def stamp(self, source_ms: int, arrival_ms: int) -> int:
        out = None if self.offset is None else source_ms + self.offset
        if out is None or out <= self.last or abs(out - arrival_ms) > self.max_drift:
            self.offset = max(arrival_ms, self.last + 1) - source_ms
            out = source_ms + self.offset
        self.last = out
        return out


class AudioClock:
    """Timestamps for audio frames that follow real time.

    The camera sends a few percent more samples than its nominal rate, so
    stamping by sample count drifts ahead of the video for ever. Each frame
    advances the clock by its duration, but by less while the clock is more
    than LEAD ms ahead of arrival, and it jumps to the arrival time after a
    gap; ffmpeg's ``aresample=async`` then fits the samples to the stamps.
    """

    LEAD, GAP = 250, 600

    def __init__(self):
        self.last: int | None = None

    def stamp(self, duration_ms: int, arrival_ms: int) -> int:
        if self.last is None:
            out = arrival_ms
        else:
            out = self.last + duration_ms
            if out > arrival_ms + self.LEAD:
                out = self.last + duration_ms * 3 // 4
            elif out < arrival_ms - self.GAP:
                out = arrival_ms
        out = max(out, (self.last or -1) + 1)
        self.last = out
        return out


def _nals(frame: bytes) -> list[bytes]:
    """Annex-B byte stream -> NAL units (without start codes)."""
    out, i, n = [], 0, len(frame)
    starts = []
    while True:
        j = frame.find(b"\x00\x00\x01", i)
        if j < 0:
            break
        starts.append(j + 3)
        i = j + 3
    for k, s in enumerate(starts):
        e = starts[k + 1] - 3 if k + 1 < len(starts) else n
        nal = frame[s:e]
        while nal.endswith(b"\x00"):
            nal = nal[:-1]  # trailing zero of a 4-byte start code
        if nal:
            out.append(nal)
    return out


class FlvMuxer:
    """Minimal FLV writer: H.264 + AAC with explicit millisecond timestamps.

    A single, timestamped input for ffmpeg; two raw inputs stamped on arrival
    collapse most video frames onto the same timestamp.
    """

    def __init__(self, with_audio: bool):
        self.with_audio = with_audio
        self.sps = self.pps = b""
        self.audio_config = b""

    def header(self) -> bytes:
        flags = 0x05 if self.with_audio else 0x01
        return b"FLV\x01" + bytes([flags]) + (9).to_bytes(4, "big") + bytes(4)

    @staticmethod
    def _tag(kind: int, ts: int, body: bytes) -> bytes:
        ts &= 0xFFFFFFFF
        head = (bytes([kind]) + len(body).to_bytes(3, "big") + (ts & 0xFFFFFF).to_bytes(3, "big")
                + bytes([ts >> 24]) + bytes(3))
        return head + body + (11 + len(body)).to_bytes(4, "big")

    def video(self, ts: int, frame: bytes) -> bytes:
        out = b""
        nals = _nals(frame)
        sps = next((n for n in nals if n[0] & 0x1F == 7), None)
        pps = next((n for n in nals if n[0] & 0x1F == 8), None)
        if sps and pps and (sps != self.sps or pps != self.pps):
            self.sps, self.pps = sps, pps
            record = (bytes([1, sps[1], sps[2], sps[3], 0xFF, 0xE1]) + len(sps).to_bytes(2, "big")
                      + sps + b"\x01" + len(pps).to_bytes(2, "big") + pps)
            out += self._tag(9, ts, b"\x17\x00\x00\x00\x00" + record)
        if not self.sps:
            return out
        key = any(n[0] & 0x1F == 5 for n in nals)
        body = b"".join(len(n).to_bytes(4, "big") + n for n in nals if n[0] & 0x1F not in (7, 8, 9))
        if body:
            out += self._tag(9, ts, (b"\x17" if key else b"\x27") + b"\x01\x00\x00\x00" + body)
        return out

    def audio(self, ts: int, adts: bytes) -> bytes:
        out = b""
        aot = ((adts[2] >> 6) & 3) + 1
        sf = (adts[2] >> 2) & 0x0F
        chans = ((adts[2] & 1) << 2) | (adts[3] >> 6)
        config = ((aot << 11) | (sf << 7) | (chans << 3)).to_bytes(2, "big")
        if config != self.audio_config:  # first frame, or the format changed
            out += self._tag(8, ts, b"\xaf\x00" + config)
            self.audio_config = config
        head = 7 if adts[1] & 1 else 9  # protection_absent
        return out + self._tag(8, ts, b"\xaf\x01" + adts[head:])


AAC_RATES = (96000, 88200, 64000, 48000, 44100, 32000, 24000, 22050, 16000, 12000, 11025, 8000, 7350)


class PipeWriter(threading.Thread):
    """Feeds ffmpeg from a queue so a slow ffmpeg never blocks the P2P loop."""

    def __init__(self, fd: int, maxsize: int = 1200):
        super().__init__(name="ffmpeg-pipe", daemon=True)
        self.file = os.fdopen(fd, "wb", buffering=0)
        self.q: queue.Queue[bytes | None] = queue.Queue(maxsize)
        self.dropped = 0
        self.failed = False

    def put(self, data: bytes) -> None:
        if not data:
            return
        try:
            self.q.put_nowait(data)
        except queue.Full:
            self.dropped += 1

    def close(self) -> None:
        try:
            self.q.put_nowait(None)
        except queue.Full:
            pass

    def run(self) -> None:
        try:
            while (data := self.q.get()) is not None:
                self.file.write(data)
        except OSError:
            self.failed = True
        finally:
            try:
                self.file.close()
            except OSError:
                pass


class Publisher:
    """ffmpeg: FLV (H.264 + AAC) -> RTSP, video copied, audio -> Opus.

    Opus because WebRTC (the browser app) only plays Opus; VLC and HLS play it
    too. HEVC cameras get the raw video path without audio.
    """

    def __init__(self, codec: str, path: str, with_audio: bool):
        self.flv = FlvMuxer(with_audio) if codec == "h264" else None
        self.with_audio = with_audio and self.flv is not None
        rd, wr = os.pipe()
        argv = ["ffmpeg", "-hide_banner", "-loglevel", "error"]
        if self.flv is not None:
            argv += ["-analyzeduration", "2M", "-probesize", "2M", "-f", "flv", "-i", f"pipe:{rd}"]
        else:
            argv += ["-fflags", "+genpts", "-use_wallclock_as_timestamps", "1",
                     "-analyzeduration", "1M", "-probesize", "1M", "-f", codec, "-i", f"pipe:{rd}"]
        argv += ["-map", "0:v:0", "-c:v", "copy"]
        if self.with_audio:
            argv += ["-map", "0:a:0", "-af", "aresample=async=1000:min_hard_comp=0.3",
                     "-c:a", "libopus", "-b:a", "32k", "-ar", "48000",
                     "-ac", "1", "-application", "lowdelay"]
        argv += ["-f", "rtsp", "-rtsp_transport", "tcp", f"rtsp://127.0.0.1:{C.RTSP_PORT}/{path}"]
        self.proc = subprocess.Popen(argv, pass_fds=[rd], stdin=subprocess.DEVNULL)
        os.close(rd)
        self.pipe = PipeWriter(wr)
        self.pipe.start()
        if self.flv is not None:
            self.pipe.put(self.flv.header())

    def video(self, ts: int, frame: bytes) -> None:
        self.pipe.put(self.flv.video(ts, frame) if self.flv is not None else frame)

    def audio(self, ts: int, adts: bytes) -> None:
        if self.with_audio:
            self.pipe.put(self.flv.audio(ts, adts))

    def alive(self) -> bool:
        return self.proc.poll() is None and not self.pipe.failed

    def close(self) -> None:
        self.pipe.close()
        try:
            self.proc.wait(timeout=3)
        except subprocess.TimeoutExpired:
            self.proc.kill()


def run(slug: str, lens: int = 0) -> int:
    path = path_name(slug, lens)
    log = C.setup_logging(path)
    cam = C.load_cameras()[slug]
    pw = cam["p2p_password"]
    key = P.aes_key(pw)

    def on_term(*_):
        raise Stop()
    signal.signal(signal.SIGTERM, on_term)
    signal.signal(signal.SIGINT, on_term)

    pub: Publisher | None = None
    session = None
    try:
        wake(cam, log)
        t0 = time.monotonic()
        session = UdpSession.connect(cam["did"], cam["service_string"], timeout=C.CONNECT_TIMEOUT)
        log.info("P2P conectado em %.1fs", time.monotonic() - t0)

        def send(cmd: int, obj) -> None:
            payload = obj if isinstance(obj, bytes) else json.dumps(obj, separators=(",", ":")).encode()
            session.send(0, build_signal_packet(cmd, encrypt_signal(payload, pw), encrypted=True))

        def heartbeat() -> None:
            hb = bytearray(build_signal_packet(CMD_HEARTBEAT, b""))
            hb[5] = 0xE0  # SDK empty heartbeat: frame model 0xE0, no payload
            session.send(0, bytes(hb))

        def ms() -> int:
            return int((time.monotonic() - t0) * 1000)

        commands = CommandChannel(key)
        video = VideoAssembler(key, lens)
        vbuf = bytearray()
        audio = AudioExtractor(key) if C.AUDIO else None
        vclock, aclock = Clock(), AudioClock()
        audio_seen = False
        last_audio = 0.0
        held: list[tuple[int, str, bytes]] = []   # media waiting for audio to show up
        held_since = 0.0
        open_body = {"channel": cam["channel"], "camera_sn": cam["camera_sn"],
                     "streamType": C.STREAM_TYPE, "videoKeepAlive_2": 0}

        send(CMD_LOGIN, login_payload(cam["station_sn"], pw))
        logged_in = False
        login_ok_at = 0.0
        open_sent_at = None
        login_deadline = time.monotonic() + 15
        next_hb = time.monotonic() + 3
        last_frame = time.monotonic()
        frames = 0

        while True:
            now = time.monotonic()
            if not logged_in and now > login_deadline:
                log.error("HomeStation nao respondeu ao login")
                return 1
            if logged_in and now - last_frame > C.STALL_SECONDS:
                log.error("sem video ha %.0fs; reiniciando", now - last_frame)
                return 1
            if logged_in and open_sent_at is None and now - login_ok_at > 2:
                # No reply to the channel select: open the video anyway.
                send(CMD_OPEN, open_body)
                open_sent_at = now
            if now >= next_hb:
                heartbeat()
                next_hb = now + 3
            try:
                ch, chunk = session.recv(min(next_hb, now + 1))
            except ReceiveTimeout:
                continue

            if ch == CH_COMMAND:
                for cmd, obj in commands.feed(chunk):
                    if cmd == CMD_LOGIN and not logged_in:
                        if str(obj.get("result", "")).lower() not in ("ok", "success"):
                            log.error("login recusado pela HomeStation: %s", obj)
                            return 1
                        logged_in = True
                        login_ok_at = last_frame = time.monotonic()
                        log.info("login ok; abrindo video (canal %s)", cam["channel"])
                        if cam["homebase_child"]:
                            send(CMD_HOMEBASE_LIVE, {
                                "channel": cam["channel"],
                                "list": [{"sn": cam["camera_sn"], "streamType": C.STREAM_TYPE}],
                                "videoKeepAlive_2": 0})
                        else:
                            send(CMD_OPEN, open_body)
                            open_sent_at = time.monotonic()
                    elif cmd == CMD_HOMEBASE_LIVE and open_sent_at is None:
                        send(CMD_OPEN, open_body)
                        open_sent_at = time.monotonic()
                    elif cmd == CMD_OPEN and str(obj.get("result", "ok")).lower() not in ("ok", "success"):
                        log.error("HomeStation recusou abrir o video: %s", obj)
                        return 1
            elif ch == CH_AUDIO and audio is not None:
                for adts in audio.feed(chunk):
                    audio_seen = True
                    last_audio = time.monotonic()
                    rate = AAC_RATES[min((adts[2] >> 2) & 0x0F, len(AAC_RATES) - 1)]
                    ts = aclock.stamp(1024 * 1000 // rate, ms())
                    if pub is not None:
                        pub.audio(ts, adts)
                    elif held:
                        held.append((ts, "a", adts))
            elif ch == CH_VIDEO:
                vbuf += chunk
                for hdr, payload in split_packets(vbuf):
                    got = video.feed(hdr, payload)
                    if got is None:
                        continue
                    last_frame = time.monotonic()
                    ts = vclock.stamp(got[0], ms())
                    if pub is None:
                        if not held:
                            held_since = last_frame
                        held.append((ts, "v", got[1]))
                        continue
                    pub.video(ts, got[1])
                    frames += 1
                    if frames % 1800 == 0:
                        log.info("%d quadros enviados", frames)

            # Start ffmpeg once video is flowing, with audio when it is there.
            if pub is None and held and (audio_seen or audio is None
                                         or time.monotonic() - held_since > AUDIO_WAIT):
                log.info("primeiro quadro (%s%s); publicando em rtsp://.../%s", video.codec,
                         " + audio" if audio_seen else (", audio ainda nao chegou" if audio else ""), path)
                # Always publish an audio track when audio is on: players keep the
                # tracks they first saw, so audio that turns up later needs one.
                pub = Publisher(video.codec or "h264", path, audio is not None)
                for ts, kind, data in sorted(held, key=lambda x: x[0]):
                    (pub.audio if kind == "a" else pub.video)(ts, data)
                    frames += kind == "v"
                held.clear()
            if (pub is not None and pub.with_audio
                    and time.monotonic() - last_audio > SILENCE_AFTER):
                now_ms = ms()
                while aclock.last is None or aclock.last + 64 <= now_ms:
                    pub.audio(aclock.stamp(64, now_ms), SILENT_AAC)
                    if aclock.last >= now_ms:
                        break
            if pub is not None and not pub.alive():
                log.error("ffmpeg terminou (codigo %s)", pub.proc.returncode)
                return 1
    except Stop:
        log.info("encerrando (ninguem assistindo)")
        return 0
    except Exception as err:  # noqa: BLE001 - report and let MediaMTX restart us
        log.error("falha: %s: %s", type(err).__name__, err)
        return 1
    finally:
        if session is not None:
            try:
                payload = json.dumps({"channel": cam["channel"], "camera_sn": cam["camera_sn"]}).encode()
                session.send(0, build_signal_packet(CMD_CLOSE, encrypt_signal(payload, pw), encrypted=True))
            except Exception:  # noqa: BLE001
                pass
            session.close()
        if pub is not None:
            if pub.pipe.dropped:
                log.warning("%d blocos descartados (ffmpeg lento)", pub.pipe.dropped)
            pub.close()


if __name__ == "__main__":
    if len(sys.argv) not in (2, 3):
        raise SystemExit("uso: python -m bridge.stream <camera> [lente: 0=aberta 1=zoom]")
    sys.exit(run(sys.argv[1], int(sys.argv[2]) if len(sys.argv) == 3 else 0))
