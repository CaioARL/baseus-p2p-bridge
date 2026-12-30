"""Security modes and schedules, as in the official app's Security tab.

Read from the official Android app (decompiled with jadx, module
``com.baseus.security``) and checked against the user's own cameras.

Each camera keeps a list of modes in the cloud (``GetDeviceCustom`` ->
``payload.scene_list``), one entry per mode:

* ``mode``: 0 = home, 1 = away, 2 = disarmed, 3 = schedule, 4-6 = custom
  modes made in the app.
* ``status``: what the camera does on motion in that mode, a bit field built
  by the app's ``SecurityViewModel.d``: 1 = notification, 2 = video recording
  (always set), 4 = camera alarm (siren), 8 = spotlight flashing, 16 =
  HomeStation alarm. Disarmed is 0.
* ``plan`` (schedule only): one entry per weekday ``w`` (0 = Sunday: the app's
  editor numbers the days 1 to 7 and stores 7 as 0), each with slots ``t``
  ``{"s", "e", "m", "c"}``: start and end minute of the day (1439 = the day's
  end), the mode ``m`` used inside the slot, and ``c``, that mode's ``status``.
  A night across midnight is two slots: one to 1439, one from 0 the next day.
  Outside the slots the camera is disarmed.

The camera holds the active one in its own ``scene_mode``. To change it, the
app does what ``apply`` does here: an MQTT AppControl ``{"scene_mode": {"mode",
"status", "plan"}}`` (its message 90001) and then ``UpdateDeviceCustom`` with
the whole list, so that the phone app shows the same.
"""
from __future__ import annotations

HOME, AWAY, DISARMED, SCHEDULED = 0, 1, 2, 3
MODES = (HOME, AWAY, DISARMED)            # the ones a slot or the mode switch can use
NOTIFY, RECORD, SIREN, SPOTLIGHT, STATION_ALARM = 1, 2, 4, 8, 16
OPTION_BITS = {"notify": NOTIFY, "siren": SIREN, "spotlight": SPOTLIGHT, "station_alarm": STATION_ALARM}
DEFAULT_STATUS = {HOME: NOTIFY | RECORD, AWAY: NOTIFY | RECORD, DISARMED: 0}
DAY_END = 1439


class SecurityError(Exception):
    pass


def _int(v, default=0) -> int:
    try:
        return int(v)
    except (TypeError, ValueError):
        return default


def hhmm(minute: int) -> str:
    minute = 0 if minute >= DAY_END else minute  # the day's end shows as midnight
    return f"{minute // 60:02d}:{minute % 60:02d}"


def minutes(text: str) -> int:
    h, m = str(text).split(":")
    h, m = int(h), int(m)
    if not (0 <= h < 24 and 0 <= m < 60):
        raise ValueError
    return h * 60 + m


def options(status: int) -> dict:
    return {k: bool(status & bit) for k, bit in OPTION_BITS.items()}


def status_of(opts: dict) -> int:
    """The app's ``SecurityViewModel.d``: recording is always on."""
    value = RECORD
    for k, bit in OPTION_BITS.items():
        if opts.get(k):
            value |= bit
    return value


def clean_plan(plan) -> list[dict]:
    out = []
    for day in plan or []:
        if not isinstance(day, dict):
            continue
        slots = [{"s": _int(t.get("s")), "e": _int(t.get("e")), "m": _int(t.get("m")), "c": _int(t.get("c"))}
                 for t in day.get("t") or [] if isinstance(t, dict)]
        out.append({"w": _int(day.get("w")) % 7, "t": sorted(slots, key=lambda t: t["s"])})
    return sorted(out, key=lambda d: d["w"])


def clean_list(scene_list) -> list[dict]:
    """The cloud's list with numbers as ints (it sends floats) and without the serial."""
    out = []
    for item in scene_list or []:
        if not isinstance(item, dict) or item.get("mode") is None:
            continue
        entry = {"mode": _int(item["mode"]), "status": _int(item.get("status"))}
        if entry["mode"] == SCHEDULED:
            entry["plan"] = clean_plan(item.get("plan"))
        out.append(entry)
    return sorted(out, key=lambda e: e["mode"])


def rules(plan: list[dict]) -> list[dict]:
    """Slots as the editor shows them: {"days", "start", "end", "mode"}.

    A slot running to the day's end is joined with the next day's slot that
    starts at midnight, so a night reads as one stretch under the day it
    starts; then days with the same stretch and mode are grouped."""
    raw = {d["w"]: d["t"] for d in clean_plan(plan)}
    joined: dict[tuple[int, int], int] = {}
    taken: set[tuple[int, int]] = set()
    for w in range(7):
        nxt = (w + 1) % 7
        for i, t in enumerate(raw.get(w, [])):
            if t["e"] < DAY_END:
                continue
            for j, u in enumerate(raw.get(nxt, [])):
                if u["s"] == 0 and (nxt, j) not in taken and u["m"] == t["m"]:
                    taken.add((nxt, j))
                    joined[(w, i)] = u["e"]
                    break
    groups: dict[tuple, list[int]] = {}
    for w in range(7):
        for i, t in enumerate(raw.get(w, [])):
            if (w, i) in taken:
                continue
            key = (hhmm(t["s"]), hhmm(joined.get((w, i), t["e"])), t["m"])
            groups.setdefault(key, []).append(w)
    return [{"days": days, "start": s, "end": e, "mode": m}
            for (s, e, m), days in sorted(groups.items(), key=lambda kv: (kv[1][0], kv[0][0]))]


def plan_from_rules(items, statuses: dict[int, int]) -> list[dict]:
    """The editor's slots -> the plan the camera and the cloud keep.

    ``statuses`` gives each mode's ``status``, copied into the slots' ``c``,
    as the app does. Raises ValueError with a message for the person."""
    if not isinstance(items, list) or not items:
        raise ValueError("adicione pelo menos um horário")
    days: dict[int, list[dict]] = {}
    for item in items:
        if not isinstance(item, dict):
            raise ValueError("horário inválido")
        try:
            s, e = minutes(item.get("start")), minutes(item.get("end"))
        except (ValueError, AttributeError):
            raise ValueError("horário inválido: use HH:MM") from None
        if s == e:
            raise ValueError("o início e o fim de um horário não podem ser iguais")
        mode = _int(item.get("mode"), -1)
        if mode not in (HOME, AWAY):
            raise ValueError("escolha Em casa ou Fora de casa para cada horário")
        chosen = sorted({_int(d, -1) for d in item.get("days") or []})
        if not chosen or any(d not in range(7) for d in chosen):
            raise ValueError("escolha os dias de cada horário")
        c = statuses.get(mode, DEFAULT_STATUS[mode])
        for d in chosen:
            if e == 0 or s < e:   # same day (ending at midnight is the day's end)
                days.setdefault(d, []).append({"s": s, "e": DAY_END if e == 0 else e, "m": mode, "c": c})
            else:                 # across midnight
                days.setdefault(d, []).append({"s": s, "e": DAY_END, "m": mode, "c": c})
                days.setdefault((d + 1) % 7, []).append({"s": 0, "e": e, "m": mode, "c": c})
    for w, slots in days.items():
        slots.sort(key=lambda t: t["s"])
        for a, b in zip(slots, slots[1:]):
            if b["s"] < a["e"]:
                raise ValueError("dois horários se sobrepõem no mesmo dia")
    return [{"w": w, "t": days[w]} for w in sorted(days)]


def view(scene_mode: dict | None, scene_list: list[dict] | None) -> dict:
    """What the app's page shows for one camera."""
    sm = scene_mode if isinstance(scene_mode, dict) else {}
    lst = clean_list(scene_list) if scene_list is not None else None
    by_mode = {e["mode"]: e for e in lst or []}
    active = sm.get("mode")
    plan = (by_mode.get(SCHEDULED) or {}).get("plan")
    if plan is None and active == SCHEDULED:
        plan = clean_plan(sm.get("plan"))
    modes = {}
    for m in MODES:
        status = (by_mode.get(m) or {}).get("status")
        if status is None and active == m:
            status = _int(sm.get("status"))
        modes[str(m)] = options(status if status is not None else DEFAULT_STATUS[m])
    custom = [e["mode"] for e in lst or [] if e["mode"] > SCHEDULED]
    return {"mode": active, "modes": modes, "rules": rules(plan or []),
            "has_schedule": bool(plan), "custom": custom, "loaded": lst is not None}


def merged(scene_list: list[dict], mode: int, status: int | None = None, plan=None) -> list[dict]:
    """The list with one mode's entry replaced."""
    out = [e for e in clean_list(scene_list) if e["mode"] != mode]
    entry = {"mode": mode, "status": status if status is not None else 0}
    if mode == SCHEDULED:
        entry["plan"] = plan or []
    out.append(entry)
    return sorted(out, key=lambda e: e["mode"])


def device_message(scene_list: list[dict], mode: int) -> dict:
    """The AppControl that makes ``mode`` the active one."""
    entry = next((e for e in clean_list(scene_list) if e["mode"] == mode), None)
    if entry is None:
        if mode == SCHEDULED:
            raise SecurityError("esta câmera ainda não tem horários salvos")
        entry = {"mode": mode, "status": DEFAULT_STATUS.get(mode, RECORD)}
    msg = {"mode": mode, "status": entry["status"]}
    if mode == SCHEDULED:
        msg["plan"] = entry["plan"]
    return {"scene_mode": msg}


# --- cloud (the saved session only: never a new login) ---

def _call(cloud, action: str, body: dict) -> dict:
    cloud._load_session()
    if not cloud.token:
        raise SecurityError("sem sessão da nuvem salva")
    resp = cloud._xm_post(action, body)
    code = resp.get("code")
    if code == 100401:
        raise SecurityError("a nuvem encerrou a sessão deste PC porque o app do celular entrou na mesma conta")
    if code not in (0, None) or resp.get("result") is False:
        raise SecurityError(f"a nuvem recusou ({action}, código {code})")
    return resp.get("payload") or {}


def fetch_list(cloud, sn: str, product: str) -> list[dict]:
    return clean_list(_call(cloud, "GetDeviceCustom", {"sn": sn, "product": product}).get("scene_list"))


def save_list(cloud, sn: str, product: str, scene_list: list[dict]) -> None:
    body = [{**e, "sn": sn} for e in clean_list(scene_list)]
    _call(cloud, "UpdateDeviceCustom", {"sn": sn, "product": product, "scene_list": body})
