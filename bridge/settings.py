"""Settings beyond al-wi's table, taken from the devices' own state.

The cloud's ``child_info`` (cameras) and ``device_info`` (HomeStation) list
every setting the Baseus app shows. Each one here is written the way al-wi
writes the others: an MQTT ``AppControl`` with the device's own key, and the
device's ``AppControlReply`` as the read-back. Objects (``workMode``) are sent
whole, with their sibling fields kept.

The meaning of each value comes from the official Android app (decompiled
with jadx), for the SC0441's model code S0SU00 ("S1 Pro"):

* ``detection_type``: 0 = any motion, 1 = people only (the app's ALL / HUMAN).
* ``alert_type`` is a bit field of the "smart detection" switches: 8 =
  vehicles, 4 = pets. The app shows pets only on the X1 Pro, S2 and U2, so
  only the vehicle bit is offered here.
* ``workMode.work_mode`` is the power mode: 0 = longest battery life, 1 =
  best surveillance, 2 = custom recording. The app sends 0 and 1 with fixed
  clip settings (20 s / 60 s clips, 5 s between them) and switches to 2 as
  soon as a clip setting is changed.
* ``NotificationMode``: 0 = fastest (text only), 1 = with a thumbnail. It only
  changes the phone app's notifications.
* ``Privacy_Area``: up to 2 rectangles ``{"color": 0, "x", "y", "w", "h"}`` in
  the picture's own pixels, painted black by the camera.
* ``SolarPanelControl`` is the rotating solar panel (S1, S1 Pro, S2, X1 Pro):
  ``mode`` 0 = it follows the sun, 1 = manual. The app switches the mode with
  angle and direction 0, and turns the panel with mode 1, angle 5 (15 on the
  X1 Pro) and direction 1 = left, 2 = right. Calibrating is an AppAction,
  ``SolarPanelCalibration`` ``{"action": 0}``.
* ``SmartPirsilence`` is the app's "Power saving enhancement" (Recording and
  battery screen): 1 lengthens the time between detections to save battery.
  The app sends it alone, as 0 or 1.
* The app's "patrol mode" (``ScheduledCruise`` / ``TimedCruise``) belongs to
  pan-tilt cameras; the SC0441 reports neither, so it is left out.

What was measured on the user's cameras:

* ``osd_logo`` is the date and time printed on the picture (off = no clock).
* ``mic_status`` off leaves live sound on, so it is shown as the microphone of
  the recordings.
* ``workMode`` is stored exactly as sent (no range check: 300 s was accepted),
  so the app limits the ranges itself.
* Refused by the SC0441: ``LowPowerMode`` and ``record_auto_stop`` ("do not
  support thing") and ``HumanTracking`` (code -5).
"""
from __future__ import annotations

from dataclasses import dataclass

from baseus_bridge.controls import ControlSpec

# Power modes as the official app sends them: (clip_length, re_trigger, end_clip).
POWER_BATTERY, POWER_SURVEILLANCE, POWER_CUSTOM = 0, 1, 2
POWER_PRESETS = {POWER_BATTERY: (20, 5, 1), POWER_SURVEILLANCE: (60, 5, 1)}
VEHICLE_BIT = 8
SOLAR_FOLLOW, SOLAR_MANUAL = 0, 1
SOLAR_STEP = 5                       # degrees per turn (the X1 Pro turns 15)
SOLAR_DIRECTIONS = {"left": 1, "right": 2}
SOLAR_CALIBRATION = ("SolarPanelCalibration", {"action": 0})


@dataclass(frozen=True)
class BitSwitch(ControlSpec):
    """A switch kept as one bit of a number the device shares among several."""
    bit: int = 0

    def parse(self, state: dict):
        found, node = self._lookup(state, self.path)
        if not found:
            return None
        try:
            return bool(int(node) & self.bit)
        except (TypeError, ValueError):
            return None

    def payload(self, value, state: dict) -> dict:
        try:
            current = int(state.get(self.path[0]) or 0)
        except (TypeError, ValueError):
            current = 0
        return {self.path[0]: (current | self.bit) if value else (current & ~self.bit)}


@dataclass(frozen=True)
class PowerMode(ControlSpec):
    """workMode.work_mode, with the clip settings the official app sends along."""

    def payload(self, value, state: dict) -> dict:
        mode = self.normalize(value)
        if mode in POWER_PRESETS:
            clip, retrigger, end_clip = POWER_PRESETS[mode]
            return {"workMode": {"work_mode": mode, "clip_length": clip,
                                 "re_trigger": retrigger, "end_clip": end_clip}}
        current = dict(state.get("workMode") or {})
        current.setdefault("clip_length", 60)
        current.setdefault("re_trigger", 30)
        current.setdefault("end_clip", 1)
        return {"workMode": {**current, "work_mode": mode}}


@dataclass(frozen=True)
class CustomRecording(ControlSpec):
    """A clip setting inside workMode: changing it makes the power mode custom."""

    def payload(self, value, state: dict) -> dict:
        current = dict(state.get("workMode") or {})
        current[self.path[-1]] = self.normalize(value)
        current["work_mode"] = POWER_CUSTOM
        return {"workMode": current}


@dataclass(frozen=True)
class SolarFollow(ControlSpec):
    """SolarPanelControl.mode as a switch: on = the panel follows the sun."""

    def payload(self, value, state: dict) -> dict:
        return {"SolarPanelControl": {"mode": self.normalize(value), "angle": 0, "direction": 0}}


def solar_turn(direction: str) -> dict:
    """One manual step of the panel; it stays in manual mode afterwards."""
    return {"SolarPanelControl": {"mode": SOLAR_MANUAL, "angle": SOLAR_STEP,
                                  "direction": SOLAR_DIRECTIONS[direction]}}


CAMERA_SETTINGS: tuple[ControlSpec, ...] = (
    ControlSpec("detection_type", "camera", "select", ("detection_type",),
                options=("all", "human"), option_values=(0, 1)),
    BitSwitch("vehicle_detection", "camera", "switch", ("alert_type",), bit=VEHICLE_BIT),
    PowerMode("power_mode", "camera", "select", ("workMode", "work_mode"),
              options=("battery", "surveillance", "custom"),
              option_values=(POWER_BATTERY, POWER_SURVEILLANCE, POWER_CUSTOM)),
    ControlSpec("record_audio", "camera", "switch", ("mic_status",)),
    ControlSpec("power_saving", "camera", "switch", ("SmartPirsilence",)),
    ControlSpec("video_logo", "camera", "switch", ("osd_logo",)),
    ControlSpec("prompt_volume", "camera", "number", ("prompt_vol",), min=0, max=100),
    CustomRecording("clip_length", "camera", "number", ("workMode", "clip_length"), min=10, max=120, step=5),
    CustomRecording("retrigger", "camera", "number", ("workMode", "re_trigger"), min=0, max=60, step=1),
    CustomRecording("end_clip", "camera", "switch", ("workMode", "end_clip")),
    ControlSpec("notification_mode", "camera", "select", ("NotificationMode",),
                options=("text", "thumbnail"), option_values=(0, 1)),
    SolarFollow("solar_follow", "camera", "switch", ("SolarPanelControl", "mode"),
                on_value=SOLAR_FOLLOW, off_value=SOLAR_MANUAL),
)

STATION_SETTINGS: tuple[ControlSpec, ...] = (
    ControlSpec("station_prompt_volume", "camera", "number", ("prompt_vol",), min=0, max=100),
    ControlSpec("station_led", "camera", "switch", ("led_status",)),
)

ALL = CAMERA_SETTINGS + STATION_SETTINGS

# Areas drawn on the camera's 2560x1440 picture: detection zones, in the shape
# the camera itself reports ({"area": [4 corners], "point": 4, "sensitivity": n}),
# and privacy areas ({"color": 0, "x", "y", "w", "h"}).
ZONE_WIDTH, ZONE_HEIGHT, MAX_ZONES, MAX_PRIVACY = 2560, 1440, 4, 2


def _rects(zones: list, limit: int) -> list[tuple[int, int, int, int, dict]]:
    """[{x1, y1, x2, y2}] -> clamped (x1, y1, x2, y2, zone) tuples."""
    if not isinstance(zones, list) or len(zones) > limit:
        raise ValueError(f"no maximo {limit} areas")
    out = []
    for z in zones:
        try:
            x1, x2 = sorted((int(z["x1"]), int(z["x2"])))
            y1, y2 = sorted((int(z["y1"]), int(z["y2"])))
        except (KeyError, TypeError, ValueError):
            raise ValueError("area invalida") from None
        x1, x2 = max(0, x1), min(ZONE_WIDTH, x2)
        y1, y2 = max(0, y1), min(ZONE_HEIGHT, y2)
        if x2 - x1 < 40 or y2 - y1 < 40:
            raise ValueError("area pequena demais")
        out.append((x1, y1, x2, y2, z))
    return out


def zone_list(zones: list) -> list[dict]:
    """[{x1, y1, x2, y2, sensitivity?}] -> the camera's activity_zone_list."""
    out = []
    for x1, y1, x2, y2, z in _rects(zones, MAX_ZONES):
        try:
            sens = int(z.get("sensitivity", 3))
        except (TypeError, ValueError):
            raise ValueError("area invalida") from None
        out.append({"area": [{"x": x1, "y": y1}, {"x": x2, "y": y1},
                             {"x": x2, "y": y2}, {"x": x1, "y": y2}],
                    "point": 4, "sensitivity": max(1, min(sens, 100))})
    return out


def privacy_list(zones: list) -> list[dict]:
    """[{x1, y1, x2, y2}] -> the camera's Privacy_Area."""
    return [{"color": 0, "x": x1, "y": y1, "w": x2 - x1, "h": y2 - y1}
            for x1, y1, x2, y2, _ in _rects(zones, MAX_PRIVACY)]


def spec(key: str, table: tuple[ControlSpec, ...]) -> ControlSpec | None:
    return next((s for s in table if s.key == key), None)


def values(table: tuple[ControlSpec, ...], state: dict) -> dict:
    out = {}
    for s in table:
        value = s.parse(state)
        if value is not None:
            out[s.key] = value
    return out


def storage(info: dict) -> dict:
    """The HomeStation's internal memory and attached disk, in MB."""
    out = {}
    internal = info.get("Storage") or {}
    if internal.get("total"):
        out["internal"] = {k: internal.get(k) for k in ("total", "used", "free")}
    disks = ((info.get("ExpandStorage") or {}).get("disk")) or []
    if disks:
        d = disks[0]
        out["disk"] = {k: d.get(k) for k in ("total", "used", "free", "status")}
    return out
