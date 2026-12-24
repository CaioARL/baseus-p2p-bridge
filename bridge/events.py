"""Motion events kept on disk, so the history survives restarts.

The control service only remembers the last 16 events per camera, in memory.
This store copies each one (time, camera, picture) to the data volume as soon
as it is published, and keeps them for KEEP_DAYS or up to KEEP_MAX events.
"""
from __future__ import annotations

import json
import logging
import os
import re
import time
from pathlib import Path

log = logging.getLogger("events")

KEEP_DAYS = 60
KEEP_MAX = 5000
ID = re.compile(r"^[0-9a-f]{32}$")


class EventStore:
    def __init__(self, root: Path):
        self.root = root
        self.images = root / "img"
        self.index_file = root / "index.json"
        self.items: list[dict] = []      # oldest first
        self.ids: set[str] = set()

    def load(self) -> None:
        self.images.mkdir(parents=True, exist_ok=True)
        try:
            items = json.loads(self.index_file.read_text())
        except (OSError, ValueError):
            items = []
        self.items = [e for e in items if isinstance(e, dict) and ID.match(str(e.get("id", "")))]
        self.items.sort(key=lambda e: e.get("at") or 0)
        self.ids = {e["id"] for e in self.items}
        self._prune()
        log.info("%d eventos guardados", len(self.items))

    def add(self, slug: str, event: dict, image: bytes | None) -> bool:
        event_id = str(event.get("id", ""))
        if not ID.match(event_id) or event_id in self.ids:
            return False
        if image:
            tmp = self.images / f".{event_id}.jpg"
            tmp.write_bytes(image)
            tmp.replace(self.images / f"{event_id}.jpg")
        self.items.append({
            "id": event_id, "slug": slug, "sn": event.get("sn") or None,
            "at": float(event.get("at") or time.time()),
            "channel": event.get("channel"), "has_image": bool(image),
        })
        self.items.sort(key=lambda e: e["at"])
        self.ids.add(event_id)
        self._prune()
        self._save()
        return True

    def relink(self, slug_by_sn: dict[str, str]) -> None:
        """Point events at the cameras' current names (a camera renamed in the
        Baseus app gets a new slug; its serial number stays)."""
        changed = 0
        for e in self.items:
            slug = slug_by_sn.get(e.get("sn") or "")
            if slug and e["slug"] != slug:
                e["slug"] = slug
                changed += 1
        if changed:
            log.info("%d eventos religados ao nome atual da camera", changed)
            self._save()

    def list(self, slug: str | None = None, before: float | None = None,
             limit: int = 60) -> tuple[list[dict], bool]:
        """Newest first, optionally for one camera and older than `before`."""
        out = []
        for e in reversed(self.items):
            if slug and e["slug"] != slug:
                continue
            if before is not None and e["at"] >= before:
                continue
            if len(out) == limit:
                return out, True
            out.append(e)
        return out, False

    def counts(self) -> dict[str, int]:
        out: dict[str, int] = {}
        for e in self.items:
            out[e["slug"]] = out.get(e["slug"], 0) + 1
        return out

    def image(self, event_id: str) -> Path | None:
        if not ID.match(event_id):
            return None
        path = self.images / f"{event_id}.jpg"
        return path if path.exists() else None

    def _prune(self) -> None:
        cutoff = time.time() - KEEP_DAYS * 86400
        drop = [e for e in self.items if e["at"] < cutoff]
        if len(self.items) - len(drop) > KEEP_MAX:
            keep = [e for e in self.items if e["at"] >= cutoff]
            drop += keep[:len(keep) - KEEP_MAX]
        if not drop:
            return
        gone = {e["id"] for e in drop}
        for event_id in gone:
            try:
                (self.images / f"{event_id}.jpg").unlink()
            except FileNotFoundError:
                pass
        self.items = [e for e in self.items if e["id"] not in gone]
        self.ids -= gone

    def _save(self) -> None:
        tmp = self.index_file.with_name(".index.json")
        tmp.write_text(json.dumps(self.items, separators=(",", ":")))
        os.replace(tmp, self.index_file)
