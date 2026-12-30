"""Scheduled motion detection: a time window per camera.

Each camera can have one window, for example 18:00 to 07:00 (crossing
midnight is fine). Inside it the camera detects motion at one sensitivity,
outside it at another, or not at all (0 = detection off), so it records at
night and saves battery by day.

The PC applies it: at each change of window it sends the camera its motion
detection and sensitivity over MQTT, the same way the settings panel does.
It acts only when the window changes (or when the schedule is saved, or the
PC comes back after missing a change), so a setting changed by hand in the
meantime stays until the next change. It always sends both values, since the
state the cloud reports can be stale: two wakes a day per camera.

Stored in /data/schedule.json:
    {"rules":   {slug: {"on", "start": "HH:MM", "end": "HH:MM", "inside", "outside"}},
     "applied": {slug: {"phase": "inside"|"outside", "at": ms}}}
"""
from __future__ import annotations

import json
import logging
import re
import time
from datetime import datetime
from pathlib import Path

log = logging.getLogger("schedule")

HHMM = re.compile(r"^([01]\d|2[0-3]):([0-5]\d)$")
DEFAULT = {"on": False, "start": "18:00", "end": "07:00", "inside": 70, "outside": 0}


def minutes(hhmm: str) -> int:
    h, m = hhmm.split(":")
    return int(h) * 60 + int(m)


def phase(rule: dict, now: datetime) -> str:
    """"inside" the window or "outside" it, at this local time."""
    start, end, t = minutes(rule["start"]), minutes(rule["end"]), now.hour * 60 + now.minute
    inside = start <= t < end if start < end else (t >= start or t < end)
    return "inside" if inside else "outside"


def next_change(rule: dict, now: datetime) -> str:
    """The time ("HH:MM") the current phase ends."""
    return rule["end"] if phase(rule, now) == "inside" else rule["start"]


def clean(body: dict) -> dict:
    """A rule from the app, checked; ValueError explains what is wrong."""
    if not isinstance(body, dict):
        raise ValueError("envie um objeto")
    rule = {}
    rule["on"] = bool(body.get("on"))
    for key in ("start", "end"):
        value = str(body.get(key, ""))
        if not HHMM.match(value):
            raise ValueError("horário inválido: use HH:MM")
        rule[key] = value
    if rule["start"] == rule["end"]:
        raise ValueError("o início e o fim não podem ser iguais")
    for key in ("inside", "outside"):
        try:
            value = int(body.get(key))
        except (TypeError, ValueError):
            raise ValueError("sensibilidade inválida") from None
        if not 0 <= value <= 100:
            raise ValueError("sensibilidade de 0 a 100 (0 desliga)")
        rule[key] = value
    if rule["inside"] == 0 and rule["outside"] == 0:
        raise ValueError("a detecção ficaria desligada o dia todo")
    return rule


class Schedule:
    def __init__(self, path: Path):
        self.path = path
        self.rules: dict[str, dict] = {}
        self.applied: dict[str, dict] = {}
        self.errors: dict[str, str] = {}      # slug -> last failure (not saved)
        self.tried: dict[str, float] = {}     # slug -> monotonic time of the last attempt

    def load(self) -> None:
        try:
            raw = json.loads(self.path.read_text())
        except (OSError, ValueError):
            raw = {}
        for slug, rule in (raw.get("rules") or {}).items():
            try:
                self.rules[str(slug)] = clean(rule)
            except ValueError:
                log.warning("agendamento de %s ignorado: invalido", slug)
        self.applied = {str(k): v for k, v in (raw.get("applied") or {}).items() if isinstance(v, dict)}

    def save(self) -> None:
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.path.with_name(f".{self.path.name}")
            tmp.write_text(json.dumps({"rules": self.rules, "applied": self.applied}, ensure_ascii=False))
            tmp.replace(self.path)
        except OSError as err:
            log.warning("agendamento: %s", err)

    def rule(self, slug: str) -> dict:
        return {**DEFAULT, **self.rules.get(slug, {})}

    def set(self, slug: str, rule: dict) -> None:
        self.rules[slug] = rule
        self.applied.pop(slug, None)   # apply the new rule right away
        self.errors.pop(slug, None)
        self.tried.pop(slug, None)
        self.save()

    def mark(self, slug: str, ph: str) -> None:
        self.applied[slug] = {"phase": ph, "at": int(time.time() * 1000)}
        self.errors.pop(slug, None)
        self.save()

    def json(self, slug: str, now: datetime) -> dict:
        rule = self.rule(slug)
        out = {**rule, "error": self.errors.get(slug)}
        if rule["on"]:
            ph = phase(rule, now)
            out.update(phase=ph, next=next_change(rule, now),
                       applied=(self.applied.get(slug) or {}).get("phase") == ph)
        return out
