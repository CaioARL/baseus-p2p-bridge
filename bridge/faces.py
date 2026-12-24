"""Face recognition, done on this PC.

The Baseus cloud has no face data for this HomeStation (its face recognition
is not offered for these cameras), so faces are found here, in the videos the
HomeStation recorded for "pessoa" events:

  1. the video comes over P2P like when it is played (recordings.fetch), both
     lenses at 2560x1440;
  2. a few frames per second go through YuNet (finds faces and five landmarks)
     and the clear, frontal, large enough faces through SFace (a 128-number
     signature, compared by cosine);
  3. the faces of one video are grouped (the same person over several frames
     and both lenses), and each group joins the person whose faces look most
     alike, or becomes a new person without a name.

The user names people, joins two that are the same, takes a wrong face out of
a person and deletes people or everything. Data stays in /data/faces
(faces.json, private, and one small picture per face); nothing is sent out.

Models: OpenCV Zoo, YuNet (MIT) and SFace (Apache-2.0), see tools/fetch_models.py.
"""
from __future__ import annotations

import base64
import json
import logging
import os
import re
import secrets
import shutil
import subprocess
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from . import common as C

log = logging.getLogger("faces")

MODELS = Path(os.environ.get("FACE_MODELS", "/opt/models"))
FACES_DIR = C.DATA_DIR / "faces"

FPS = 2.0                 # frames looked at per second of video
MAX_FRAMES = 90           # per lens; longer videos are sampled more sparsely
DETECT_SCORE = 0.80       # YuNet's own confidence
MIN_FACE = 40             # pixels: smaller faces give unreliable signatures
MIN_SHARP = 25.0          # variance of the Laplacian of the aligned face: below is a blur
SAME_VIDEO = 0.40         # cosine: two faces of one video are the same person
MATCH = 0.42              # cosine: a video's face joins a known person (SFace's own figure is 0.363)
SUGGEST = 0.30            # cosine: "parece com ..." offered to the user
NEW_PERSON = 0.55         # quality a face needs to start a person...
MATCH_POOR = 0.50         # ...worse ones only join a known person, and must look more alike
TRACK_GAP = 3             # frames a face may be lost and still be followed
TRACK_LIKE = 0.35         # cosine: a face followed to the next frame still looks like itself
MATCH_FACES = 8           # best faces of a video person compared with the known ones
KEEP_PER_GROUP = 3        # faces kept per person per video (the best ones)
MAX_GROUPS = 8            # people per video
CROP = 176                # pixels of the stored picture
KEEP_DAYS = 90            # faces and analyzed videos older than this are dropped...
KEEP_NAMED = 24           # ...but a named person keeps their best faces
NAME_MAX = 40
PERSON_ID = re.compile(r"^p[0-9a-f]{10}$")
FACE_ID = re.compile(r"^f[0-9a-f]{12}$")
DAY = 86400
THREADS = 2               # cores one analysis may use, so the PC and the video stay smooth
NICE = 10                 # and at a lower priority than everything else


def _low_priority() -> None:
    """Lower this thread's priority. On Linux the priority belongs to the thread,
    and OpenCV's workers and the ffmpeg it starts inherit it."""
    try:
        os.setpriority(os.PRIO_PROCESS, threading.get_native_id(), NICE)
    except (AttributeError, OSError) as err:
        log.debug("prioridade baixa indisponível: %s", err)


# The analyses run here, one at a time, never in the shared thread pool.
POOL = ThreadPoolExecutor(max_workers=1, thread_name_prefix="faces", initializer=_low_priority)


class FaceError(Exception):
    """Something the user can read."""


# --- looking at a video (blocking: run in a thread) ---

class Analyzer:
    """YuNet + SFace, loaded on first use."""

    def __init__(self, models: Path = MODELS, threads: int = THREADS):
        self.models = models
        self.threads = threads
        self.detector = None
        self.recognizer = None

    def _load(self):
        if self.recognizer is not None:
            return
        import cv2  # noqa: PLC0415 - heavy, only when faces are on
        cv2.setNumThreads(self.threads)
        self.cv2 = cv2
        self.detector = cv2.FaceDetectorYN.create(str(self.models / "yunet.onnx"), "", (320, 320),
                                                  DETECT_SCORE, 0.3, 50)
        self.recognizer = cv2.FaceRecognizerSF.create(str(self.models / "sface.onnx"), "")

    @staticmethod
    def _size(path: Path) -> tuple[int, int, float]:
        out = subprocess.run(["ffprobe", "-v", "error", "-select_streams", "v:0", "-show_entries",
                              "stream=width,height:format=duration", "-of", "json", str(path)],
                             capture_output=True, timeout=30)
        info = json.loads(out.stdout or b"{}")
        st = (info.get("streams") or [{}])[0]
        w, h = int(st.get("width") or 0), int(st.get("height") or 0)
        if not w or not h:
            raise FaceError("vídeo sem imagem")
        return w, h, float((info.get("format") or {}).get("duration") or 0)

    def frames(self, path: Path):
        """(seconds, BGR frame) a few times per second."""
        import numpy as np  # noqa: PLC0415
        w, h, dur = self._size(path)
        fps = FPS if dur * FPS <= MAX_FRAMES else max(0.5, MAX_FRAMES / dur)
        proc = subprocess.Popen(["ffmpeg", "-v", "error", "-threads", str(self.threads), "-i", str(path),
                                 "-vf", f"fps={fps:.3f}", "-frames:v", str(MAX_FRAMES),
                                 "-f", "rawvideo", "-pix_fmt", "bgr24", "pipe:1"],
                                stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
        size = w * h * 3
        n = 0
        try:
            while True:
                buf = proc.stdout.read(size)
                if len(buf) < size:
                    break
                yield n / fps, np.frombuffer(buf, np.uint8).reshape(h, w, 3)
                n += 1
        finally:
            proc.stdout.close()
            proc.kill()
            proc.wait()

    def faces_in(self, path: Path, lens: int) -> list[dict]:
        """Every usable face in one video file."""
        self._load()
        cv2 = self.cv2
        import numpy as np  # noqa: PLC0415
        found = []
        for n, (t, frame) in enumerate(self.frames(path)):
            h, w = frame.shape[:2]
            self.detector.setInputSize((w, h))
            _, dets = self.detector.detect(frame)
            for d in dets if dets is not None else ():
                x, y, bw, bh = (float(v) for v in d[:4])
                score = float(d[14])
                if min(bw, bh) < MIN_FACE:
                    continue
                re_x, le_x, nose_x = float(d[4]), float(d[6]), float(d[8])
                eyes = le_x - re_x
                if eyes < bw * 0.22:
                    continue  # side view: the eyes overlap
                turn = (nose_x - re_x) / eyes
                if not 0.2 <= turn <= 0.8:
                    continue
                aligned = self.recognizer.alignCrop(frame, d)
                sharp = float(cv2.Laplacian(cv2.cvtColor(aligned, cv2.COLOR_BGR2GRAY), cv2.CV_64F).var())
                if sharp < MIN_SHARP:
                    continue
                vec = self.recognizer.feature(aligned).reshape(-1).astype(np.float32)
                vec /= float(np.linalg.norm(vec)) or 1.0
                frontal = 1.0 - abs(turn - 0.5) * 2
                quality = score * min(1.0, min(bw, bh) / 96) * (0.5 + 0.5 * frontal) * min(1.0, sharp / 150)
                found.append({"vec": vec, "quality": round(quality, 4), "size": int(min(bw, bh)),
                              "score": round(score, 3), "t": round(t, 2), "lens": lens,
                              "n": n, "cx": x + bw / 2, "cy": y + bh / 2,
                              "crop": self._crop(frame, x, y, bw, bh)})
        return found

    def _crop(self, frame, x, y, bw, bh) -> bytes:
        cv2 = self.cv2
        h, w = frame.shape[:2]
        side = max(bw, bh) * 1.7
        cx, cy = x + bw / 2, y + bh / 2 - bh * 0.05
        x0, y0 = int(max(0, cx - side / 2)), int(max(0, cy - side / 2))
        x1, y1 = int(min(w, cx + side / 2)), int(min(h, cy + side / 2))
        part = frame[y0:y1, x0:x1]
        s = min(part.shape[0], part.shape[1])
        part = part[(part.shape[0] - s) // 2:(part.shape[0] - s) // 2 + s,
                    (part.shape[1] - s) // 2:(part.shape[1] - s) // 2 + s]
        interp = cv2.INTER_AREA if s > CROP else cv2.INTER_CUBIC
        ok, jpg = cv2.imencode(".jpg", cv2.resize(part, (CROP, CROP), interpolation=interp),
                               [cv2.IMWRITE_JPEG_QUALITY, 88])
        if not ok:
            raise FaceError("falha ao recortar o rosto")
        return jpg.tobytes()

    def video(self, files: dict[int, Path]) -> list[list[dict]]:
        """Faces of one recording (one file per lens), grouped by person, best first."""
        found = []
        for lens, path in files.items():
            found += self.faces_in(path, lens)
        return group(found)


def _tracks(found: list[dict]) -> list[list[dict]]:
    """Follow each face from frame to frame of one lens: same place, same size."""
    tracks: list[list[dict]] = []
    for f in sorted(found, key=lambda f: (f["lens"], f["n"])):
        best, best_d = None, 0.0
        for tr in tracks:
            last = tr[-1]
            if last["lens"] != f["lens"] or not 0 < f["n"] - last["n"] <= TRACK_GAP:
                continue
            d = ((f["cx"] - last["cx"]) ** 2 + (f["cy"] - last["cy"]) ** 2) ** 0.5 / max(f["size"], last["size"])
            ratio = f["size"] / last["size"]
            if d < 1.2 and 0.6 < ratio < 1.6 and float(f["vec"] @ last["vec"]) >= TRACK_LIKE \
                    and (best is None or d < best_d):
                best, best_d = tr, d
        if best is not None:
            best.append(f)
        else:
            tracks.append([f])
    return tracks


def group(found: list[dict]) -> list[list[dict]]:
    """Faces of one video -> people (lists of faces, best first).

    Faces followed from frame to frame are one person; two followed faces
    (also from the other lens) are one person when any of their faces look
    alike (SAME_VIDEO)."""
    tracks = _tracks(found)
    parent = list(range(len(tracks)))

    def root(i: int) -> int:
        while parent[i] != i:
            parent[i] = parent[parent[i]]
            i = parent[i]
        return i
    for i in range(len(tracks)):
        for j in range(i + 1, len(tracks)):
            if root(i) != root(j) and max(float(a["vec"] @ b["vec"]) for a in tracks[i]
                                          for b in tracks[j]) >= SAME_VIDEO:
                parent[root(j)] = root(i)
    people: dict[int, list[dict]] = {}
    for i, tr in enumerate(tracks):
        people.setdefault(root(i), []).extend(tr)
    groups = [sorted(g, key=lambda f: -f["quality"]) for g in people.values()]
    groups.sort(key=lambda g: -g[0]["quality"])
    return groups[:MAX_GROUPS]


# --- what is known ---

def _vec_text(vec) -> str:
    return base64.b64encode(vec.astype("<f4").tobytes()).decode()


def _vec(text: str):
    import numpy as np  # noqa: PLC0415
    return np.frombuffer(base64.b64decode(text), "<f4")


class FaceStore:
    """People, their faces and the recordings already looked at (one JSON file)."""

    def __init__(self, root: Path = FACES_DIR):
        self.root = root
        self.file = root / "faces.json"
        self.crops = root / "crops"
        self.enabled = True
        self.people: dict[str, dict] = {}
        self.faces: dict[str, dict] = {}
        self.events: dict[str, dict] = {}
        self._vecs: dict[str, object] = {}

    def load(self) -> None:
        self.crops.mkdir(parents=True, exist_ok=True)
        os.chmod(self.root, 0o700)
        try:
            raw = json.loads(self.file.read_text())
        except FileNotFoundError:
            raw = {}
        except (OSError, ValueError) as err:
            log.warning("faces.json ilegível (%s); começando do zero", err)
            raw = {}
        self.enabled = bool(raw.get("enabled", True))
        self.people = {k: v for k, v in (raw.get("people") or {}).items() if PERSON_ID.match(k)}
        self.faces = {k: v for k, v in (raw.get("faces") or {}).items()
                      if FACE_ID.match(k) and v.get("person") in self.people}
        self.events = dict(raw.get("events") or {})
        self._vecs = {}
        self.prune()
        log.info("%d pessoas, %d rostos, %d vídeos analisados", len(self.people), len(self.faces),
                 len(self.events))

    def save(self) -> None:
        C.write_private(self.file, json.dumps({
            "version": 1, "enabled": self.enabled, "people": self.people,
            "faces": self.faces, "events": self.events}, separators=(",", ":")))

    def vec(self, fid: str):
        v = self._vecs.get(fid)
        if v is None:
            v = self._vecs[fid] = _vec(self.faces[fid]["vec"])
        return v

    def crop(self, fid: str) -> Path | None:
        path = self.crops / f"{fid}.jpg"
        return path if FACE_ID.match(fid) and fid in self.faces and path.exists() else None

    # people
    def _new_person(self) -> str:
        pid = "p" + secrets.token_hex(5)
        self.people[pid] = {"name": "", "created": round(time.time())}
        return pid

    def faces_of(self, pid: str) -> list[str]:
        return [fid for fid, f in self.faces.items() if f["person"] == pid]

    def best_match(self, vecs: list, exclude: set[str] = frozenset()) -> tuple[str | None, float]:
        """The person whose faces look most like any of `vecs`, and how much."""
        import numpy as np  # noqa: PLC0415
        if not self.faces:
            return None, 0.0
        ids = [fid for fid, f in self.faces.items() if f["person"] not in exclude]
        if not ids:
            return None, 0.0
        known = np.stack([self.vec(fid) for fid in ids])
        sims = (known @ np.stack(vecs).T).max(axis=1)
        best = int(sims.argmax())
        return self.faces[ids[best]]["person"], float(sims[best])

    def add_video(self, rid: str, meta: dict, groups: list[list[dict]]) -> list[str]:
        """Store the faces of one analyzed recording; returns the people seen."""
        seen = []
        face_ids = []
        for g in groups:
            pid, sim = self.best_match([f["vec"] for f in g[:MATCH_FACES]])
            good = g[0]["quality"] >= NEW_PERSON
            if pid is None or sim < (MATCH if good else MATCH_POOR):
                if not good:
                    continue  # a poor view (profile, blur, a hand), like no one known
                pid = self._new_person()
            for f in g[:KEEP_PER_GROUP]:
                fid = "f" + secrets.token_hex(6)
                (self.crops / f".{fid}.jpg").write_bytes(f["crop"])
                os.replace(self.crops / f".{fid}.jpg", self.crops / f"{fid}.jpg")
                self.faces[fid] = {"person": pid, "event": rid, "slug": meta.get("slug"),
                                   "at": round(meta.get("at", 0) + f["t"], 1), "lens": f["lens"],
                                   "quality": f["quality"], "size": f["size"],
                                   "vec": _vec_text(f["vec"])}
                self._vecs[fid] = f["vec"]
                face_ids.append(fid)
            if pid not in seen:
                seen.append(pid)
        self.events[rid] = {**self._event_meta(meta), "state": "done", "faces": len(face_ids),
                            "analyzed": round(time.time())}
        return seen

    @staticmethod
    def _event_meta(meta: dict) -> dict:
        keep = ("slug", "sn", "at", "duration", "labels", "folder", "name")
        return {k: meta.get(k) for k in keep}

    def failed(self, rid: str, meta: dict, error: str, final: bool) -> None:
        old = self.events.get(rid) or {}
        self.events[rid] = {**self._event_meta(meta), "state": "gave_up" if final else "error",
                            "error": error[:200], "tries": int(old.get("tries", 0)) + 1,
                            "analyzed": round(time.time())}

    def rename(self, pid: str, name: str) -> None:
        name = " ".join(name.split())
        if len(name) > NAME_MAX:
            raise FaceError(f"use até {NAME_MAX} letras")
        self.people[pid]["name"] = name

    def merge(self, src: str, dst: str) -> None:
        """Every face of `src` goes to `dst`; `src` is gone."""
        if src == dst:
            raise FaceError("é a mesma pessoa")
        for f in self.faces.values():
            if f["person"] == src:
                f["person"] = dst
        if not self.people[dst].get("name") and self.people[src].get("name"):
            self.people[dst]["name"] = self.people[src]["name"]
        del self.people[src]

    def detach(self, fid: str) -> str:
        """Take a wrong face out of its person, with the person's other faces of
        the same video (one person there, by construction): a new person."""
        face = self.faces[fid]
        old = face["person"]
        pid = self._new_person()
        for f in self.faces.values():
            if f["person"] == old and f["event"] == face["event"]:
                f["person"] = pid
        if not self.faces_of(old):
            del self.people[old]
        return pid

    def delete_person(self, pid: str) -> int:
        gone = self.faces_of(pid)
        for fid in gone:
            self._drop_face(fid)
        del self.people[pid]
        return len(gone)

    def delete_all(self) -> None:
        shutil.rmtree(self.crops, ignore_errors=True)
        self.crops.mkdir(parents=True, exist_ok=True)
        self.people, self.faces, self.events, self._vecs = {}, {}, {}, {}

    def _drop_face(self, fid: str) -> None:
        self.faces.pop(fid, None)
        self._vecs.pop(fid, None)
        (self.crops / f"{fid}.jpg").unlink(missing_ok=True)

    def prune(self, now: float | None = None) -> None:
        """Forget old videos and faces; a named person keeps their best faces."""
        cutoff = (now or time.time()) - KEEP_DAYS * DAY
        self.events = {k: v for k, v in self.events.items() if (v.get("at") or 0) >= cutoff}
        keep = set()
        for pid, p in self.people.items():
            if p.get("name"):
                mine = sorted(self.faces_of(pid), key=lambda fid: -self.faces[fid].get("quality", 0))
                keep.update(mine[:KEEP_NAMED])
        for fid in [k for k, f in self.faces.items() if f.get("at", 0) < cutoff and k not in keep]:
            self._drop_face(fid)
        for pid in [k for k in self.people if not self.faces_of(k)]:
            del self.people[pid]
        on_disk = {p.stem for p in self.crops.glob("f*.jpg")}
        for stray in on_disk - set(self.faces):
            (self.crops / f"{stray}.jpg").unlink(missing_ok=True)

    # what the app shows
    def people_in(self, rid: str) -> list[str]:
        out = []
        for f in sorted((f for f in self.faces.values() if f["event"] == rid), key=lambda f: -f["quality"]):
            if f["person"] not in out:
                out.append(f["person"])
        return out

    def by_person(self) -> dict[str, list[str]]:
        out: dict[str, list[str]] = {}
        for fid, f in self.faces.items():
            out.setdefault(f["person"], []).append(fid)
        return out

    def person_json(self, pid: str, mine: list[str]) -> dict:
        """What the app shows of one person; mine: their face ids."""
        p = self.people[pid]
        faces = [self.faces[fid] for fid in mine]
        last = max(faces, key=lambda f: f["at"]) if faces else {}
        cover = max(mine, key=lambda fid: self.faces[fid].get("quality", 0)) if mine else None
        return {"id": pid, "name": p.get("name", ""), "faces": len(faces),
                "events": len({f["event"] for f in faces}),
                "first": min((f["at"] for f in faces), default=None), "last": last.get("at"),
                "last_slug": last.get("slug"),
                "cover": f"/api/faces/crops/{cover}.jpg" if cover else None}

    def suggestions(self, mine: dict[str, list[str]]) -> dict[str, tuple[str, float]]:
        """For each person without a name, the named person they look most like (SUGGEST or more)."""
        import numpy as np  # noqa: PLC0415
        known = [(pid, fid) for pid, p in self.people.items() if p.get("name") for fid in mine.get(pid, ())]
        if not known:
            return {}
        matrix = np.stack([self.vec(fid) for _, fid in known])
        out = {}
        for pid, p in self.people.items():
            if p.get("name") or not mine.get(pid):
                continue
            best = sorted(mine[pid], key=lambda fid: -self.faces[fid].get("quality", 0))[:MATCH_FACES]
            sims = (matrix @ np.stack([self.vec(fid) for fid in best]).T).max(axis=1)
            i = int(sims.argmax())
            if sims[i] >= SUGGEST:
                out[pid] = (known[i][0], float(sims[i]))
        return out

    def events_of(self, pid: str) -> list[str]:
        out = {}
        for f in self.faces.values():
            if f["person"] == pid:
                out[f["event"]] = max(out.get(f["event"], 0), f["at"])
        return sorted(out, key=lambda rid: -out[rid])
