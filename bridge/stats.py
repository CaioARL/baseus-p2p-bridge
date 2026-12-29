"""History for the Gráficos page: battery level and detections.

Both come from the cloud, read with the saved session only (never a login,
which would end the phone app's session):

- battery: GetDeviceBatteryForLine, the call behind the official app's battery
  chart: {start_time, end_time (ms), time_zone, product, sn} -> payload.list of
  {date: "20261223", time: that day's local midnight, value}, one per day, the
  last one being today's level. A day's value is placed at the end of the day
  (today's at end_time), since it is the level the day ended with;
- detections: GetEventList, the list the Eventos page shows, paged back over
  the chosen days. Each event counts once: as a person if a person was seen
  (label 4), else as a vehicle (14), else as other motion.

This PC also keeps the battery level it reads from the cloud every 15 minutes
(BatteryLog), so the chart covers today and the days already seen even while
the cloud is out.
"""
from __future__ import annotations

import json
import logging
import time
from pathlib import Path

from . import recordings as R

log = logging.getLogger("stats")

PAGE = 60          # events per GetEventList call (the size the Eventos page uses)
MAX_PAGES = 60     # at most 3600 events per request
PERSON, VEHICLE = 4, 14
DAY_MS = 86400 * 1000


def _check(resp: dict, what: str) -> dict:
    code = resp.get("code")
    if code not in (0, None) or resp.get("result") is False:
        if code == 100401:
            raise R.RecordingError("a nuvem encerrou a sessão deste PC porque o app do "
                                   "celular entrou na mesma conta")
        raise R.RecordingError(f"a nuvem recusou {what} (código {code})")
    return resp.get("payload") or {}


def battery_line(cloud, sn: str, product: str, start_ms: int, end_ms: int,
                 time_zone: str) -> list[list[int]]:
    """[[ms, percent], ...] oldest first, from the cloud's battery history."""
    cloud._load_session()  # a newer token saved by another process, if any
    if not cloud.token:
        raise R.RecordingError("sem sessão da nuvem salva")
    resp = cloud._xm_post("GetDeviceBatteryForLine", {
        "start_time": start_ms, "end_time": end_ms, "time_zone": time_zone,
        "product": product, "sn": sn})
    payload = _check(resp, "o histórico de bateria")
    if isinstance(payload.get("data"), dict):
        payload = payload["data"]
    points = []
    for item in payload.get("list") or []:
        if not isinstance(item, dict):
            continue
        at, value = item.get("time"), item.get("value")
        if not isinstance(at, (int, float)) or not isinstance(value, (int, float)):
            continue
        if not 0 <= value <= 100:
            continue
        at = int(at if at > 1e11 else at * 1000)
        if item.get("date"):  # a whole day: its level at the end of it
            at = min(at + DAY_MS - 1, end_ms)
        points.append([at, int(value)])
    return sorted(points)


def kind_of(labels) -> str:
    labels = set(labels or [])
    return "person" if PERSON in labels else "vehicle" if VEHICLE in labels else "motion"


def detections(cloud, sns: list[str], slug_by_sn: dict[str, str],
               start_ms: int, end_ms: int) -> list[list]:
    """[[ms, slug, kind], ...] newest first, every event between the two times."""
    out, seen = [], set()
    end = end_ms
    for _ in range(MAX_PAGES):
        items = R.list_events(cloud, sns, start_ms, end, PAGE)
        for item in items:
            pl = item.get("payload") or {}
            sn = pl.get("sn") or item.get("sn") or ""
            at = int(pl.get("start_time") or item.get("timestamp") or 0)
            slug = slug_by_sn.get(sn)
            if not slug or not at or (at, sn) in seen or not start_ms <= at <= end_ms:
                continue
            seen.add((at, sn))
            out.append([at, slug, kind_of(pl.get("label"))])
        if not items:  # the cloud may send fewer than PAGE before the end
            break
        oldest = min(int(i.get("timestamp") or end) for i in items)
        if oldest >= end:  # no progress: stop instead of asking for the same page
            break
        end = oldest - 1
    else:
        log.warning("detecoes: parou em %d paginas", MAX_PAGES)
    return out


class BatteryLog:
    """Battery levels this PC read, one point per camera an hour (or on change)."""

    KEEP_DAYS = 90
    EVERY = 3600

    def __init__(self, path: Path):
        self.path = path
        self.points: dict[str, list[list[int]]] = {}

    def load(self) -> None:
        try:
            raw = json.loads(self.path.read_text())
        except (OSError, ValueError):
            raw = {}
        self.points = {
            str(slug): sorted([int(p[0]), int(p[1])] for p in pts
                              if isinstance(p, list) and len(p) == 2)
            for slug, pts in (raw.items() if isinstance(raw, dict) else [])
            if isinstance(pts, list)
        }

    def add(self, slug: str, value, at_ms: int | None = None, force: bool = False) -> bool:
        if not isinstance(value, (int, float)) or isinstance(value, bool) or not 0 <= value <= 100:
            return False
        at_ms = at_ms or int(time.time() * 1000)
        pts = self.points.setdefault(slug, [])
        if (not force and pts and pts[-1][1] == int(value)
                and at_ms - pts[-1][0] < self.EVERY * 1000):
            return False
        pts.append([at_ms, int(value)])
        cutoff = at_ms - self.KEEP_DAYS * 86400 * 1000
        self.points[slug] = [p for p in pts if p[0] >= cutoff]
        self._save()
        return True

    def since(self, slug: str, start_ms: int) -> list[list[int]]:
        return [p for p in self.points.get(slug, []) if p[0] >= start_ms]

    def _save(self) -> None:
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.path.with_name(f".{self.path.name}")
            tmp.write_text(json.dumps(self.points, separators=(",", ":")))
            tmp.replace(self.path)
        except OSError as err:
            log.warning("historico de bateria: %s", err)


class PowerLog:
    """Battery, temperature and charge_state together, to see whether charging
    stops when the camera gets hot. One point per camera on every change, and
    at least every EVERY seconds while nothing changes."""

    KEEP_DAYS = 30
    EVERY = 15 * 60

    def __init__(self, path: Path):
        self.path = path
        self.points: dict[str, list[list]] = {}   # slug -> [[ms, battery, temperature, charge_state]]

    def load(self) -> None:
        try:
            raw = json.loads(self.path.read_text())
        except (OSError, ValueError):
            raw = {}
        self.points = {str(slug): [p for p in pts if isinstance(p, list) and len(p) == 4]
                       for slug, pts in (raw.items() if isinstance(raw, dict) else [])
                       if isinstance(pts, list)}

    @staticmethod
    def _num(value):
        return value if isinstance(value, (int, float)) and not isinstance(value, bool) else None

    def add(self, slug: str, battery, temperature, charge_state, at_ms: int | None = None) -> bool:
        row = [self._num(battery), self._num(temperature), self._num(charge_state)]
        if row == [None, None, None]:
            return False
        at_ms = at_ms or int(time.time() * 1000)
        pts = self.points.setdefault(slug, [])
        if pts and pts[-1][1:] == row and at_ms - pts[-1][0] < self.EVERY * 1000:
            return False
        pts.append([at_ms, *row])
        cutoff = at_ms - self.KEEP_DAYS * 86400 * 1000
        self.points[slug] = [p for p in pts if p[0] >= cutoff]
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.path.with_name(f".{self.path.name}")
            tmp.write_text(json.dumps(self.points, separators=(",", ":")))
            tmp.replace(self.path)
        except OSError as err:
            log.warning("historico de energia: %s", err)
        return True


# --- battery details for the camera page -------------------------------------
# What the camera reports is only its level, its temperature and charge_state.
# charge_state is a bit field; the official app reads it like this
# (ChargeType, BatteryViewGroup): 256 = on constant power, 4 or 32 = charging
# from the solar panel, 1 or 2 = charging from the cable. No power, voltage or
# time to full comes from the camera or the cloud: the rate and the forecast
# below are worked out here from the levels this PC kept.
CONSTANT, SOLAR, CABLE = 256, 4 | 32, 1 | 2
MIN_RATE_SPAN_H = 0.75   # at least 45 minutes of readings before a rate
RATE_WINDOW_H = 12


def charge_source(charge_state) -> str | None:
    if not isinstance(charge_state, int) or isinstance(charge_state, bool) or charge_state <= 0:
        return None
    if charge_state & CONSTANT:
        return "constant"
    if charge_state & SOLAR:
        return "solar"
    if charge_state & CABLE:
        return "cable"
    return "other"


def charge_rate(points: list[list[int]], level, now_ms: int) -> dict | None:
    """Percent per hour over the readings given (least squares), or None.

    The levels come in whole percents every 15 minutes or so, hence the fit
    over all of them rather than the first and last only."""
    pts = [p for p in points if p[0] <= now_ms]
    if isinstance(level, (int, float)) and not isinstance(level, bool):
        pts = pts + [[now_ms, int(level)]]
    if len(pts) < 2:
        return None
    t0 = pts[0][0]
    xs = [(p[0] - t0) / 3_600_000 for p in pts]
    ys = [p[1] for p in pts]
    span = xs[-1] - xs[0]
    if span < MIN_RATE_SPAN_H:
        return None
    mx, my = sum(xs) / len(xs), sum(ys) / len(ys)
    sxx = sum((x - mx) ** 2 for x in xs)
    if sxx <= 0:
        return None
    slope = sum((x - mx) * (y - my) for x, y in zip(xs, ys)) / sxx
    return {"per_hour": round(slope, 2), "hours": round(span, 1)}


def daily_used(cloud, sns: list[str], start_ms: int, end_ms: int) -> dict[str, int]:
    """{sn: percent} each camera used in [start, end], from GetDeviceMaxPower.

    The official app asks it for yesterday and warns of an abnormal drain over
    10%. The value is the net drop, so a day the solar panel or a charger put
    back more than the camera used comes negative."""
    cloud._load_session()
    if not cloud.token:
        raise R.RecordingError("sem sessão da nuvem salva")
    resp = cloud._xm_post("GetDeviceMaxPower", {
        "start_time": start_ms, "end_time": end_ms, "devices": list(sns)})
    payload = _check(resp, "o gasto de bateria")
    out = {}
    for item in payload.get("daily_power_list") or []:
        if not isinstance(item, dict):
            continue
        sn, used = item.get("sn"), item.get("consumed")
        if isinstance(sn, str) and isinstance(used, (int, float)) and not isinstance(used, bool):
            out[sn] = int(used)
    return out


class ChargeLog:
    """Since when each camera is in its charge state, kept across restarts so the
    charging rate only counts the readings taken while charging. The first
    state seen has no known start (it began before this PC looked)."""

    def __init__(self, path: Path):
        self.path = path
        self.state: dict[str, list] = {}   # slug -> [source or None, since ms, start known]

    def load(self) -> None:
        try:
            raw = json.loads(self.path.read_text())
        except (OSError, ValueError):
            raw = {}
        self.state = {str(k): [v[0] if isinstance(v[0], str) else None, int(v[1]),
                               bool(v[2]) if len(v) > 2 else False]
                      for k, v in (raw.items() if isinstance(raw, dict) else [])
                      if isinstance(v, list) and len(v) in (2, 3) and isinstance(v[1], (int, float))}

    def note(self, slug: str, source: str | None, at_ms: int | None = None) -> bool:
        """Record the state; True when it changed (or is the first one seen)."""
        if slug in self.state and self.state[slug][0] == source:
            return False
        self.state[slug] = [source, at_ms or int(time.time() * 1000), slug in self.state]
        try:
            tmp = self.path.with_name(f".{self.path.name}")
            tmp.write_text(json.dumps(self.state, separators=(",", ":")))
            tmp.replace(self.path)
        except OSError as err:
            log.warning("estado de carga: %s", err)
        return True

    def since(self, slug: str) -> int | None:
        """Start of the readings that belong to the current state."""
        entry = self.state.get(slug)
        return entry[1] if entry else None

    def started(self, slug: str) -> int | None:
        """When the current state began, if this PC saw it begin."""
        entry = self.state.get(slug)
        return entry[1] if entry and entry[2] else None
