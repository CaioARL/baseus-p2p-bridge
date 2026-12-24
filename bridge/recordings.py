"""Videos recorded on the HomeStation's disk.

Listing: the cloud's GetEventList (the same list the Baseus app shows). Each
event names the file on the HomeStation (`folder`, `name`), its start and end,
labels (motion, person, vehicle...) and a signed URL of its picture. The call
reuses the saved session and never logs in.

Playback: P2P to the HomeStation, XM login (cmd 1), then XM cmd 200
{camera_sn, channel 0, dirname, filename, type 1}. The HomeStation answers with
a token and sends the file's frames on the usual channels, about 2.5 times
faster than real time: video on channel 1 (both lenses of a dual-lens camera,
told apart by bit 6 of header byte 15), AAC audio on channel 2, then an empty
video packet of frame model 0xE0 when the file ends. cmd 201 {token, ctrlcmd 2}
stops it early. Frames are AES under the P2P password, in the SDK's modes 1
(ECB), 4 (CBC) or 5 (CBC over the first 128 bytes only).

Only these read commands are sent; delete (120), format (302), reboot (314)
and the rest are never used here.
"""
from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import subprocess
import time
from pathlib import Path

from Crypto.Cipher import AES

from baseus_bridge import protocol as P                         # al-wi (MIT)
from baseus_s1.ppcs_udp import ReceiveTimeout, UdpSession        # gazirov
from baseus_s1.xm_p2p import build_signal_packet, encrypt_signal, login_payload

from . import common as C
from .stream import CH_AUDIO, CH_COMMAND, CH_VIDEO, CommandChannel, FlvMuxer, split_packets

log = logging.getLogger("recordings")

CMD_LOGIN, CMD_RECORD_PLAY, CMD_RECORD_PLAY_CTRL, CMD_HEARTBEAT = 1, 200, 201, 2001
CMD_PLAY_END = 101          # device push when a playback ends (not always sent)
FRAME_END = 0xE0            # empty video packet after the last frame
VFM_AUDIO = 0x12
LABELS = {2: "movimento", 4: "pessoa", 14: "veículo", 15: "animal", 28: "patrulha"}
FOLDER = re.compile(r"^\d{8}$")
NAME = re.compile(r"^[A-Za-z0-9_-]{1,40}\.mp4$")
IV = hashlib.md5(b"xmitech").digest()
STALL = 10.0                 # seconds without data: the file is over (or the device gave up)
CLIP_CACHE_BYTES = 3 * 1024 ** 3
THUMB_CACHE_FILES = 6000


class RecordingError(Exception):
    """Something the user can read: why a recording could not be listed or played."""


def xm_decrypt(key: bytes, mode: int, data: bytes) -> bytes | None:
    """Decrypt one XM frame or audio body in the SDK's modes 0, 1, 4 and 5."""
    if mode == 0:
        return data
    try:
        if mode == 1:
            return P.aes_decrypt(key, data) if len(data) % 16 == 0 else None
        if mode == 4:
            if len(data) % 16:
                return None
            plain = AES.new(key, AES.MODE_CBC, IV).decrypt(data)
            if not plain:
                return None
            pad = plain[-1]
            return plain[:-pad] if 1 <= pad <= 16 else plain
        if mode == 5:
            if len(data) < 128:
                return None
            return AES.new(key, AES.MODE_CBC, IV).decrypt(data[:128]) + data[128:]
    except ValueError:
        return None
    return None


def cache_key(sn: str, folder: str, name: str) -> str:
    return f"{hashlib.sha1(sn.encode()).hexdigest()[:10]}_{folder}_{name[:-4]}"


# --- listing (cloud) ---

def list_events(cloud, sns: list[str], start_ms: int, end_ms: int, size: int,
                labels: tuple[int, ...] = ()) -> list[dict]:
    """Raw history items from the cloud, newest first.

    ``labels`` keeps only items carrying one of them (the cloud filters: [4]
    returns the items with a person, alone or with a vehicle)."""
    cloud._load_session()  # a newer token saved by another process, if any
    if not cloud.token:
        raise RecordingError("sem sessão da nuvem salva")
    body = {"size": size, "read_all": False, "devices": sns, "start_time": start_ms,
            "end_time": end_ms, "sort": 0,  # 0: newest first (1 is oldest first)
            "filters": {"label": sorted(labels or LABELS), "event": [], "face_id": []}}
    resp = cloud._xm_post("GetEventList", body)
    if resp.get("code") not in (0, None) or resp.get("result") is False:
        code = resp.get("code")
        if code == 100401:
            raise RecordingError("a nuvem encerrou a sessão deste PC porque o app do celular "
                                 "entrou na mesma conta")
        raise RecordingError(f"a nuvem recusou a lista de eventos (código {code})")
    items = (resp.get("payload") or {}).get("history_list") or []
    return sorted(items, key=lambda e: -(e.get("timestamp") or 0))


def describe(item: dict, slug_by_sn: dict[str, str]) -> dict | None:
    """One cloud history item -> what the app shows."""
    pl = item.get("payload") or {}
    sn = pl.get("sn") or item.get("sn") or ""
    slug = slug_by_sn.get(sn)
    if not slug:
        return None
    start = pl.get("start_time") or item.get("timestamp") or 0
    end = pl.get("end_time") or start
    folder, name = str(pl.get("folder") or ""), str(pl.get("name") or "")
    playable = bool(FOLDER.match(folder) and NAME.match(name))
    labels = [LABELS[x] for x in (pl.get("label") or []) if x in LABELS]
    return {
        "slug": slug,
        "sn": sn,
        "at": start / 1000,
        "duration": max(0.0, (end - start) / 1000),
        "labels": labels or ["movimento"],
        "folder": folder if playable else None,
        "name": name if playable else None,
        "thumb_url": pl.get("thumb_path") or None,
        "key": cache_key(sn, folder, name) if playable else None,
    }


# --- playback (P2P) ---

class _Frames:
    """XM video packets of one lens -> (device ms, Annex-B frame)."""

    def __init__(self, key: bytes):
        self.key = key
        self.partial: dict[int, list] = {}
        self.frames: dict[int, list[tuple[int, bytes]]] = {0: [], 1: []}
        self.codec: dict[int, str] = {}
        self.lost = 0

    def feed(self, hdr: bytes, payload: bytes) -> None:
        if hdr[5] not in (1, 2):
            return
        lens = (hdr[15] >> 6) & 1
        fn = int.from_bytes(hdr[6:8], "little")
        count = int.from_bytes(hdr[8:10], "little")
        cur = int.from_bytes(hdr[10:12], "little")
        part = self.partial.get(lens)
        if cur == 1:
            part = self.partial[lens] = [fn, bytearray(payload), hdr[4] & 0x0F,
                                         int.from_bytes(hdr[16:24], "little"), 2]
        elif part and part[0] == fn and part[4] == cur:
            part[1] += payload
            part[4] += 1
        else:
            self.partial.pop(lens, None)
            self.lost += 1
            return
        if cur != count:
            return
        self.partial.pop(lens, None)
        plain = xm_decrypt(self.key, part[2], bytes(part[1]))
        if not plain or plain[:1] != b"\x00":
            self.lost += 1
            return
        if lens not in self.codec:
            codec = P.detect_param_set(plain)
            if codec is None:
                return  # wait for a frame a decoder can start on
            self.codec[lens] = codec
        self.frames[lens].append((part[3], plain))


def _is_adts(frame: bytes | None) -> bool:
    return bool(frame) and len(frame) >= 9 and frame[0] == 0xFF and frame[1] & 0xF6 == 0xF0


def _audio_frames(key: bytes, hdr: bytes, payload: bytes) -> bytes | None:
    """One XM audio packet -> its ADTS AAC frame.

    Recorded files send the ADTS frame itself, encrypted whole. (Live video
    adds a 16-byte plain sub-header and a metadata JSON before the frame;
    that layout is accepted too.) A 16-byte packet that decrypts to nothing
    is an empty frame."""
    if hdr[5] != VFM_AUDIO or len(payload) < 16:
        return None
    mode = hdr[4] & 0x0F
    whole = xm_decrypt(key, mode, payload)
    if _is_adts(whole):
        return whole
    if len(payload) < 32:
        return None
    meta_len = int.from_bytes(payload[12:16], "little")
    plain = xm_decrypt(key, mode, payload[16:])
    frame = plain[meta_len:] if plain and meta_len < len(plain) else None
    return frame if _is_adts(frame) else None


def fetch(cam: dict, folder: str, name: str, expect_s: float, progress=None) -> tuple[_Frames, list]:
    """Play one recorded file over P2P and return its frames (blocking)."""
    pw = cam["p2p_password"]
    key = P.aes_key(pw)
    t0 = time.monotonic()
    try:
        session = UdpSession.connect(cam["did"], cam["service_string"], timeout=C.CONNECT_TIMEOUT)
    except Exception as err:  # noqa: BLE001 - surface why
        raise RecordingError(f"não deu para conectar na HomeStation ({type(err).__name__})") from None
    log.info("P2P para gravação em %.1fs: %s/%s", time.monotonic() - t0, folder, name)

    def send(cmd: int, obj) -> None:
        payload = obj if isinstance(obj, bytes) else json.dumps(obj, separators=(",", ":")).encode()
        session.send(0, build_signal_packet(cmd, encrypt_signal(payload, pw), encrypted=True))

    def heartbeat() -> None:
        hb = bytearray(build_signal_packet(CMD_HEARTBEAT, b""))
        hb[5] = 0xE0
        session.send(0, bytes(hb))

    commands = CommandChannel(key)
    video = _Frames(key)
    audio: list[tuple[int, bytes]] = []
    vbuf, abuf = bytearray(), bytearray()
    token = None
    logged_in = False
    ended = False
    first_ts = last_ts = None
    deadline = time.monotonic() + 30 + expect_s * 1.5 + 60
    login_deadline = time.monotonic() + 15
    last_data = time.monotonic()
    next_hb = time.monotonic() + 3
    send(CMD_LOGIN, login_payload(cam["station_sn"], pw))
    try:
        while not ended:
            now = time.monotonic()
            if not logged_in and now > login_deadline:
                raise RecordingError("a HomeStation não respondeu ao login")
            if now > deadline:
                break
            if logged_in and now - last_data > STALL:
                break
            if now >= next_hb:
                heartbeat()
                next_hb = now + 3
            try:
                ch, chunk = session.recv(min(next_hb, now + 1))
            except ReceiveTimeout:
                continue
            if ch == CH_COMMAND:
                for cmd, obj in commands.feed(chunk):
                    if not isinstance(obj, dict):
                        obj = {}
                    ok = str(obj.get("result", "ok")).lower() in ("ok", "success")
                    if cmd == CMD_LOGIN and not logged_in:
                        if not ok:
                            raise RecordingError("a HomeStation recusou o login")
                        logged_in = True
                        last_data = time.monotonic()
                        send(CMD_RECORD_PLAY, {"camera_sn": cam["camera_sn"], "channel": 0,
                                               "dirname": folder, "filename": name, "type": 1})
                    elif cmd == CMD_RECORD_PLAY:
                        if not ok:
                            raise RecordingError("a HomeStation não achou esse vídeo no disco "
                                                 f"({obj.get('errno', obj.get('result', '?'))})")
                        if "token" in obj:
                            token = obj["token"]
                    elif cmd == CMD_PLAY_END:
                        ended = True
            elif ch == CH_VIDEO:
                vbuf += chunk
                for hdr, payload in split_packets(vbuf):
                    last_data = time.monotonic()
                    if hdr[5] == FRAME_END:
                        ended = True
                        continue
                    video.feed(hdr, payload)
                    ts = int.from_bytes(hdr[16:24], "little")
                    if ts:
                        first_ts = ts if first_ts is None else min(first_ts, ts)
                        last_ts = ts if last_ts is None else max(last_ts, ts)
                        if progress and expect_s > 0:
                            progress(min(0.99, (last_ts - first_ts) / 1000 / expect_s))
            elif ch == CH_AUDIO:
                abuf += chunk
                for hdr, payload in split_packets(abuf):
                    last_data = time.monotonic()
                    frame = _audio_frames(key, hdr, payload)
                    if frame:
                        audio.append((int.from_bytes(hdr[16:24], "little"), frame))
    finally:
        if token is not None and not ended:
            try:
                send(CMD_RECORD_PLAY_CTRL, {"camera_sn": cam["camera_sn"], "token": token,
                                            "ctrlcmd": 2, "channel": 0})
            except Exception:  # noqa: BLE001
                pass
        session.close()
    if not any(video.frames.values()):
        raise RecordingError("a HomeStation não mandou nenhum quadro desse vídeo")
    log.info("gravação recebida em %.1fs: %d + %d quadros, %d de áudio, %d perdidos",
             time.monotonic() - t0, len(video.frames[0]), len(video.frames[1]), len(audio), video.lost)
    return video, audio


def mux(frames: list[tuple[int, bytes]], codec: str, audio: list[tuple[int, bytes]],
        base: int, out: Path) -> None:
    """Frames (+ audio) with device timestamps -> MP4 at `out` (atomic)."""
    tmp = out.with_name(f".{out.name}")
    if codec == "h264":
        flv = FlvMuxer(bool(audio))
        tags = sorted([(ts - base, 0, data) for ts, data in frames]
                      + [(ts - base, 1, data) for ts, data in audio], key=lambda t: (t[0], t[1]))
        stream = bytearray(flv.header())
        for ts, kind, data in tags:
            stream += flv.audio(max(0, ts), data) if kind else flv.video(max(0, ts), data)
        argv = ["ffmpeg", "-v", "error", "-y", "-f", "flv", "-i", "pipe:0", "-map", "0:v:0"]
        if audio:
            argv += ["-map", "0:a:0"]
        argv += ["-c", "copy", "-movflags", "+faststart", "-f", "mp4", str(tmp)]
    else:
        stream = bytearray(b"".join(data for _, data in frames))
        span = (frames[-1][0] - frames[0][0]) / 1000 if len(frames) > 1 else 1
        rate = max(1, round((len(frames) - 1) / span)) if span > 0 else 15
        argv = ["ffmpeg", "-v", "error", "-y", "-framerate", str(rate), "-f", codec, "-i", "pipe:0",
                "-c", "copy", "-movflags", "+faststart", "-f", "mp4", str(tmp)]
    done = subprocess.run(argv, input=bytes(stream), capture_output=True, timeout=120)
    if done.returncode != 0 or not tmp.exists():
        tmp.unlink(missing_ok=True)
        raise RecordingError(f"falha ao montar o MP4: {done.stderr.decode(errors='replace')[-200:]}")
    os.replace(tmp, out)


def save_clip(video: _Frames, audio: list, out_dir: Path, key: str) -> list[int]:
    """Write one MP4 per lens that has frames; returns the lenses written."""
    out_dir.mkdir(parents=True, exist_ok=True)
    starts = [f[0][0] for f in video.frames.values() if f] + ([audio[0][0]] if audio else [])
    base = min(starts)
    lenses = []
    for lens, frames in video.frames.items():
        if not frames:
            continue
        mux(frames, video.codec.get(lens, "h264"), audio, base, out_dir / f"{key}_{lens}.mp4")
        lenses.append(lens)
    return lenses


def prune(directory: Path, max_bytes: int = 0, max_files: int = 0) -> None:
    """Drop the oldest files once the folder is over its size or file budget."""
    try:
        files = sorted((p for p in directory.iterdir() if p.is_file() and not p.name.startswith(".")),
                       key=lambda p: p.stat().st_mtime)
    except FileNotFoundError:
        return
    total = sum(p.stat().st_size for p in files)
    while files and ((max_bytes and total > max_bytes) or (max_files and len(files) > max_files)):
        p = files.pop(0)
        total -= p.stat().st_size
        p.unlink(missing_ok=True)
