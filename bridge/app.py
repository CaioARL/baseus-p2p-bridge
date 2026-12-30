"""The local camera app: a PWA plus a small JSON API, next to MediaMTX.

    GET  /                                   the app (bridge/web)
    GET  /api/cameras                        cameras, battery, controls, lenses
    POST /api/cameras/{slug}/controls        {"key": ..., "value": ...} (MQTT, via al-wi)
    GET  /api/cameras/{slug}/events          the camera's latest motion events
    GET  /api/cameras/{slug}/events/{id}.jpg the event's picture
    GET  /api/events?slug=&before=&limit=    motion history kept on disk, newest first
    GET  /api/events/{id}.jpg                a stored event's picture
    POST /api/station/controls               HomeStation settings, like a camera's
    POST /api/cameras/{slug}/solar           {"action": "left"|"right"|"calibrate"}: move the solar panel
    PUT  /api/cameras/{slug}/zones           {"zones": [{x1, y1, x2, y2}]} detection zones
    PUT  /api/cameras/{slug}/privacy         {"zones": [{x1, y1, x2, y2}]} privacy areas (black)
    GET  /api/security                       every camera's security mode, what each mode does and
                                             the schedule (bridge/security.py; the list is in the cloud)
    POST /api/security/{slug}                {"mode"} make a mode the active one; {"mode", "options"}
                                             change what a mode does; {"rules"} save the schedule and
                                             turn it on
    GET  /api/cameras/{slug}/thumb.jpg?lens= last frame the app showed of a lens (PUT to store one)
    GET  /api/recordings?slug=&before=&limit=&type=&person= videos on the HomeStation's disk (cloud
                                             list); type: person, vehicle or motion; person: the
                                             videos where that person's face was found
    GET  /api/recordings/near?slug=&at=      the recording of a motion event, if any
    GET  /api/recordings/{id}/thumb.jpg      its picture (cached here)
    POST /api/recordings/{id}/clip           bring the video over P2P; GET: progress
    GET  /api/recordings/{id}/{lens}.mp4     the video, one file per lens
    GET  /api/stats?days=7|30&tz=            battery history and detections for the Gráficos page
    GET  /api/faces                          people found in the videos, analysis status
    GET  /api/faces/people/{id}              one person and every face of theirs
    GET  /api/faces/crops/{face}.jpg         a face's picture
    POST /api/faces/people/{id}              {"name", "merge"?}: name a person (or join the one
                                             who already has that name)
    POST /api/faces/people/{id}/merge        {"into"}: the same person as another one
    DELETE /api/faces/people/{id}            forget a person and their faces
    POST /api/faces/{face}/detach            a face that is not this person
    POST /api/faces/settings                 {"enabled"}: turn face recognition on or off
    POST /api/faces/scan                     look for new videos now
    DELETE /api/faces                        forget every face and name, and turn it off
    GET  /api/account                        the Baseus account in use, the saved ones, session state
    POST /api/account                        {"email", "password", "region"}: add an account and use it
    POST /api/account/use                    {"id"}: use a saved account (the service restarts)
    POST /api/account/relogin                open the cloud session again (ends the phone app's)
    DELETE /api/account/{id}                 forget a saved account
    GET  /api/cameras/{slug}/talk            WebSocket: microphone (16 kHz PCM) to the camera's speaker
    POST /api/webrtc/{path}                  WHEP offer -> MediaMTX; answer reachable from the browser
    DELETE /api/webrtc/{path}/{session}
    POST /internal/wake/{slug}               container only: wake a camera before streaming
    POST /internal/raw/{slug}                container only: send one AppControl payload
                                             as-is and return the device's reply (testing)

The account has a single MQTT client id, so this process holds the only MQTT
connection and the per-camera streamers ask it to wake cameras.

Requests that change something (any method but GET, and WebSockets) must come
from the app itself: one sent by another site open in the browser is refused.

Faces are found on this PC (bridge/faces.py), in the videos of "pessoa"
events, one video at a time, paused while someone watches live or opens a
video.
"""
from __future__ import annotations

import asyncio
import base64
import hmac
import ipaddress
import logging
import os
import re
import time
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from zoneinfo import ZoneInfo
from urllib.parse import urlsplit

import aiohttp
from aiohttp import web

from baseus_bridge.cloud import CloudError, telemetry            # al-wi (MIT)
from baseus_bridge.control import ControlNotApplied, ControlService, ControlUnavailable
from baseus_bridge.controls import CONTROLS, spec_for

from . import account as A
from . import common as C
from . import faces as FA
from . import recordings as R
from . import security as SE
from . import settings as S
from . import stats as ST
from . import talk as T
from . import tls
from .events import EventStore
from .stream import path_name

log = logging.getLogger("app")

WEB_DIR = Path(__file__).with_name("web")
THUMB_DIR = C.DATA_DIR / "thumbs"


def thumb_path(slug: str, lens: int = 0) -> Path:
    """The last frame shown of a lens: the wide lens keeps the old file name."""
    return THUMB_DIR / (f"{slug}.jpg" if not lens else f"{slug}-{lens}.jpg")


def thumb_time(path: Path) -> int:
    return int(path.stat().st_mtime) if path.exists() else 0

MAX_THUMB = 2 * 1024 * 1024
WHEP_UPSTREAM = f"http://127.0.0.1:{C.WEBRTC_PORT}"
TELEMETRY_KEYS = ("battery", "wifi_signal", "charge_state", "temperature", "electricity")
REFRESH_EVERY = 5 * 60
LIVE_FRESH = 30 * 60   # a HomeStation push beats the cloud list for this long
USE_DAYS = 7          # days of battery use (from the cloud) behind the average
HIGH_USE = 10         # the official app warns when a camera used more than this in a day
NOT_SUPPORTED = "code=200001"   # the camera's answer to a setting it does not have
REC_DIR = C.DATA_DIR / "recordings"
REC_ID = re.compile(r"^[0-9a-f]{10}_\d{8}_[A-Za-z0-9_-]{1,40}$")
REC_LIST_TTL = 60.0   # the Eventos page polls every 15 s; ask the cloud at most once a minute
REC_PAGE_SPAN_MS = 30 * 86400 * 1000
# Filters of the Eventos page -> the cloud's labels (2 motion, 4 person, 14 vehicle).
REC_TYPES = {"person": (4,), "vehicle": (14,), "motion": (2,)}
STATS_DAYS = (7, 30)
STATS_TTL = 600.0       # the cloud history changes slowly
STATS_RETRY = 60.0      # after a cloud error, ask again sooner
TIME_ZONE = re.compile(r"^[A-Za-z]+(?:/[A-Za-z0-9_+-]+){1,2}$")
SAFE_METHODS = ("GET", "HEAD", "OPTIONS")
RELOGIN_GAP = 60.0      # each login ends the phone app's session: not twice in a row
FACE_SCAN_DAYS = 7      # "pessoa" videos looked at, back from now
FACE_EVERY = 300.0      # look for new ones this often...
FACE_AFTER_EVENT = 120.0  # ...and this long after a motion event (the video must be listed)
FACE_RETRY = 1800.0     # a video that failed is tried again after this...
FACE_TRIES = 3          # ...this many times
FACE_PAGES = 5          # pages of 60 videos asked from the cloud per look
FACE_IDLE_WAIT = 5.0    # while someone watches live or opens a video


class _Yield(R.RecordingError):
    """A background video download stopped so the user's video comes first."""


class App:
    def __init__(self, records: dict, stations: list, cameras: list, cloud):
        self.records = records
        self.cameras = {c.slug: c for c in cameras if c.slug in records}
        self.stations = stations
        self.cloud = cloud
        self.account = A.active()               # the account the service started with
        self.restart = asyncio.Event()          # set to start over with another account
        self.switching = ""                     # id of the account being opened, while it is
        self.session = ("active", time.monotonic())  # discovery just worked with it
        self.last_relogin = 0.0
        self.control = ControlService(SimpleNamespace(data_dir=C.DATA_DIR), stations,
                                      list(self.cameras.values()), cloud=cloud)
        self.live_at: dict[str, float] = {}   # sn -> when the HomeStation last pushed telemetry
        self._watch_live(self.control)
        # The HomeStation takes AppControl messages like a camera. It is on
        # mains power, so it is never woken (no wake key).
        station = stations[0] if stations else None
        self.station = station
        self.station_target = (SimpleNamespace(
            slug="homestation", name=station.name, camera_sn=station.sn,
            product_id=station.product_id, wake_key="") if station else None)
        if station:
            self.control._device_state.setdefault(station.sn, {}).update(station.info or {})
        self.history = EventStore(C.DATA_DIR / "events")
        self.battery_log = ST.BatteryLog(C.DATA_DIR / "battery.json")
        self.charge_log = ST.ChargeLog(C.DATA_DIR / "charge.json")
        self.power_log = ST.PowerLog(C.DATA_DIR / "power.json")
        self.scene_lists: dict[str, tuple[float, list]] = {}  # slug -> (when, the cloud's mode list)
        self.battery_use: dict[str, dict[str, int]] = {}   # "2026-12-24" -> {slug: percent}
        self.battery_use_error: str | None = None
        self.unsupported: set[tuple[str, str]] = set()     # (slug, control) the camera refused
        self.stats_cache: dict[tuple, tuple[float, float, dict]] = {}  # key -> (at, ttl, body)
        self.stats_lock: asyncio.Lock | None = None
        self.slug_by_sn = {rec["camera_sn"]: slug for slug, rec in records.items()}
        self.rec_meta: dict[str, dict] = {}      # id -> recording (from the last lists)
        self.rec_lists: dict[tuple, tuple[float, dict]] = {}
        self.rec_jobs: dict[str, dict] = {}      # id -> {state, progress, error}
        self.rec_slot: asyncio.Semaphore | None = None
        self.user_clips = 0                      # videos the user asked for, not ready yet
        self.faces = FA.FaceStore()
        self.face_analyzer = FA.Analyzer()
        self.face_wake: asyncio.Event | None = None
        self.face_state = {"state": "starting", "message": "", "pending": 0, "current": None,
                           "checked": None}
        self.talks: dict[str, T.Talk] = {}       # slug -> the conversation in progress
        self.https_port = 0                      # set once the https site is up
        self.paths = {path_name(slug, lens): (slug, lens)
                      for slug in records for lens in C.LENSES}
        self.whep_sessions: dict[str, str] = {}
        self.http: aiohttp.ClientSession | None = None
        user = os.environ.get("APP_USER") or os.environ.get("RTSP_USER", "")
        password = os.environ.get("APP_PASS") or os.environ.get("RTSP_PASS", "")
        self.auth = base64.b64encode(f"{user}:{password}".encode()).decode() if user and password else ""

    # --- lifecycle ---
    async def start(self) -> web.AppRunner:
        THUMB_DIR.mkdir(parents=True, exist_ok=True)
        (REC_DIR / "clips").mkdir(parents=True, exist_ok=True)
        (REC_DIR / "thumbs").mkdir(parents=True, exist_ok=True)
        self.rec_slot = asyncio.Semaphore(1)  # one video at a time from the HomeStation
        self.history.load()
        self.history.relink(self.slug_by_sn)
        self.battery_log.load()
        self.charge_log.load()
        self.power_log.load()
        self.faces.load()
        self.face_wake = asyncio.Event()
        self.stats_lock = asyncio.Lock()
        self.http = aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=75))
        self.control.start()
        app = web.Application(middlewares=[self._guard], client_max_size=MAX_THUMB + 4096)
        r = app.router
        r.add_get("/api/cameras", self.cameras_json)
        r.add_post("/api/cameras/{slug}/controls", self.set_control)
        r.add_get("/api/cameras/{slug}/events", self.events)
        r.add_get("/api/cameras/{slug}/events/{event}.jpg", self.event_image)
        r.add_get("/api/cameras/{slug}/thumb.jpg", self.get_thumb)
        r.add_get("/api/events", self.event_history)
        r.add_get("/api/events/{event}.jpg", self.stored_image)
        r.add_post("/api/station/controls", self.set_station_control)
        r.add_get("/api/recordings", self.recordings)
        r.add_get("/api/recordings/near", self.recording_near)
        r.add_get("/api/recordings/{rid}/thumb.jpg", self.recording_thumb)
        r.add_post("/api/recordings/{rid}/clip", self.recording_clip)
        r.add_get("/api/recordings/{rid}/clip", self.recording_clip)
        r.add_get("/api/recordings/{rid}/{lens:[01]}.mp4", self.recording_file)
        r.add_post("/api/cameras/{slug}/solar", self.solar_action)
        r.add_put("/api/cameras/{slug}/zones", self.set_zones)
        r.add_put("/api/cameras/{slug}/privacy", self.set_privacy)
        r.add_get("/api/security", self.security_json)
        r.add_post("/api/security/{slug}", self.set_security)
        r.add_get("/api/cameras/{slug}/talk", self.talk)
        r.add_get("/api/stats", self.stats)
        r.add_get("/api/faces", self.faces_json)
        r.add_get("/api/faces/people/{pid}", self.face_person)
        r.add_get("/api/faces/crops/{fid}.jpg", self.face_crop)
        r.add_post("/api/faces/people/{pid}", self.name_person)
        r.add_post("/api/faces/people/{pid}/merge", self.merge_person)
        r.add_delete("/api/faces/people/{pid}", self.delete_person)
        r.add_post("/api/faces/{fid}/detach", self.detach_face)
        r.add_post("/api/faces/settings", self.face_settings)
        r.add_post("/api/faces/scan", self.face_scan)
        r.add_delete("/api/faces", self.delete_faces)
        r.add_get("/api/account", self.account_info)
        r.add_post("/api/account", self.add_account)
        r.add_post("/api/account/use", self.use_account)
        r.add_post("/api/account/relogin", self.relogin)
        r.add_delete("/api/account/{aid}", self.remove_account)
        r.add_post("/internal/raw/{slug}", self.raw_control)
        r.add_put("/api/cameras/{slug}/thumb.jpg", self.put_thumb)
        r.add_post("/api/webrtc/{path}", self.whep_offer)
        r.add_delete("/api/webrtc/{path}/{session}", self.whep_delete)
        r.add_post("/internal/wake/{slug}", self.wake)
        r.add_get("/", self.index)
        r.add_static("/", WEB_DIR, show_index=False)
        runner = web.AppRunner(app, access_log=None)
        await runner.setup()
        await web.TCPSite(runner, "0.0.0.0", C.APP_PORT).start()
        if C.HTTPS_PORT:
            try:
                ctx, cert = await asyncio.to_thread(tls.server_context, C.DATA_DIR / "tls", C.HTTPS_HOSTS)
                await web.TCPSite(runner, "0.0.0.0", C.HTTPS_PORT, ssl_context=ctx).start()
                self.https_port = C.HTTPS_PORT
                log.info("app seguro em https://<IP-do-PC>:%d/ (certificado SHA-256 %s)",
                         C.HTTPS_PORT, tls.fingerprint(cert))
            except Exception as err:  # noqa: BLE001 - the http app still works
                log.warning("https desligado: %s: %s", type(err).__name__, err)
        self._sample_battery()  # the levels the cloud gave at startup
        asyncio.get_running_loop().create_task(self._read_battery_use())
        asyncio.get_running_loop().create_task(self._refresh_loop())
        asyncio.get_running_loop().create_task(self._collect_events())
        asyncio.get_running_loop().create_task(self._face_loop())
        log.info("app em http://<IP-do-PC>:%d/%s", C.APP_PORT,
                 " (com usuario/senha)" if self.auth else "")
        return runner

    async def stop(self, runner: web.AppRunner) -> None:
        await runner.cleanup()
        await self.control.stop()
        if self.http is not None:
            await self.http.close()

    def _watch_live(self, control: ControlService) -> None:
        """Note when the HomeStation pushes battery and the like (DeviceProperty).

        Those pushes are what the official app shows; the cloud's device list
        lags behind them, so the refresh below must not overwrite them."""
        original = control._on_message

        def on_message(body: dict) -> None:
            original(body)
            if body.get("method") != "DeviceNotify" or body.get("notifyId") != "DeviceProperty":
                return
            sn = (body.get("expands") or {}).get("sn") or ""
            got = {k: v for k, v in (body.get("payload") or {}).items() if k in TELEMETRY_KEYS}
            if sn and got:
                self.live_at[sn] = time.time()
                slug = next((c.slug for c in self.cameras.values() if c.camera_sn == sn), None)
                if slug and got.get("battery") is not None:
                    self._sample_battery()
                elif slug:
                    self._sample_power(slug)

        control._on_message = on_message

    async def _refresh_loop(self) -> None:
        """Battery, signal, temperature and storage change slowly; re-read them from the cloud."""
        while True:
            await asyncio.sleep(REFRESH_EVERY)
            try:
                stations, cameras = await asyncio.to_thread(self._discover_without_login)
            except Exception as err:  # noqa: BLE001 - keep the last values
                log.warning("atualizacao da nuvem falhou: %s", err)
                continue
            self._note_session("active")
            for cam in cameras:
                if cam.slug in self.cameras:
                    if time.time() - self.live_at.get(cam.camera_sn, 0) < LIVE_FRESH:
                        continue   # the HomeStation's own value is newer than the cloud's
                    state = self.control.device_state(self.cameras[cam.slug])
                    state.update({k: v for k, v in (cam.info or {}).items() if k in TELEMETRY_KEYS})
            self._sample_battery()
            await self._read_battery_use()
            for st in stations:
                if self.station and st.sn == self.station.sn:
                    self.station.info = st.info or {}
                    state = self.control._device_state.setdefault(st.sn, {})
                    for key in ("Storage", "ExpandStorage"):
                        if key in self.station.info:
                            state[key] = self.station.info[key]

    def _battery(self, slug: str):
        cam = self.cameras.get(slug)
        if not cam:
            return None
        return telemetry({**(cam.info or {}), **self.control.device_state(cam)}).get("battery")

    def _sample_battery(self) -> None:
        """Keep the levels just read from the cloud, for the battery chart, and
        since when each camera charges (or not), for the charging rate."""
        for slug, cam in self.cameras.items():
            state = {**(cam.info or {}), **self.control.device_state(cam)}
            changed = self.charge_log.note(slug, ST.charge_source(state.get("charge_state")))
            # The charging rate counts the readings since the state began: keep
            # one right at its start (and at startup, if there is none since).
            since = self.charge_log.since(slug) or 0
            self.battery_log.add(slug, self._battery(slug),
                                 force=changed or not self.battery_log.since(slug, since))
            self._sample_power(slug)

    def _sample_power(self, slug: str) -> None:
        """Battery with temperature and charge_state, for the charging-vs-heat history."""
        cam = self.cameras.get(slug)
        if not cam:
            return
        state = {**(cam.info or {}), **self.control.device_state(cam)}
        self.power_log.add(slug, telemetry(state).get("battery"),
                           state.get("temperature"), state.get("charge_state"))

    def _tz(self):
        name = (self.station.info or {}).get("time_zone") if self.station else None
        try:
            return ZoneInfo(name) if name else datetime.now().astimezone().tzinfo
        except (ValueError, KeyError, OSError):
            return datetime.now().astimezone().tzinfo

    async def _read_battery_use(self) -> None:
        """Battery used per day, from the cloud: today and yesterday each time,
        the days before once (they do not change). Saved token only."""
        sns = {rec["camera_sn"]: slug for slug, rec in self.records.items() if rec.get("camera_sn")}
        if not sns:
            return
        tz = self._tz()
        today = datetime.now(tz).replace(hour=0, minute=0, second=0, microsecond=0)
        try:
            for back in range(USE_DAYS + 1):
                start = today - timedelta(days=back)
                key = start.date().isoformat()
                if back > 1 and key in self.battery_use:
                    continue
                end = start + timedelta(days=1)
                used = await asyncio.to_thread(
                    ST.daily_used, self.cloud, list(sns),
                    int(start.timestamp() * 1000), int(end.timestamp() * 1000) - 1000)
                self.battery_use[key] = {sns[sn]: v for sn, v in used.items() if sn in sns}
            self.battery_use_error = None
        except Exception as err:  # noqa: BLE001 - keep what was read; the panel says why
            self.battery_use_error = str(err)
            log.warning("gasto de bateria: %s", err)
        oldest = (today - timedelta(days=USE_DAYS + 1)).date().isoformat()
        self.battery_use = {k: v for k, v in self.battery_use.items() if k >= oldest}

    def _battery_json(self, slug: str, state: dict) -> dict:
        """Level, where the charge comes from, the rate now and the use per day."""
        level = telemetry(state).get("battery")
        source = ST.charge_source(state.get("charge_state"))
        now = int(time.time() * 1000)
        since = self.charge_log.since(slug)
        start = max(since or 0, now - ST.RATE_WINDOW_H * 3_600_000)
        rate = ST.charge_rate(self.battery_log.since(slug, start), level, now)
        today = datetime.now(self._tz()).date()
        day = lambda back: self.battery_use.get((today - timedelta(days=back)).isoformat(), {}).get(slug)
        past = [v for v in (day(b) for b in range(1, USE_DAYS + 1)) if v is not None]
        return {
            "level": level,
            "source": source,
            "since": self.charge_log.started(slug),
            "rate": rate,
            "today": day(0),
            "yesterday": day(1),
            "average": round(sum(past) / len(past), 1) if past else None,
            "days": len(past),
            "high_use": HIGH_USE,
            "use_error": self.battery_use_error,
        }

    def _discover_without_login(self):
        """Re-read the cloud with the saved token only.

        The account has one session: logging in again would end the phone
        app's session, so a rejected token just keeps the last values (MQTT
        keeps the controls and the wake working either way).
        """
        cloud = self.cloud
        cloud._load_session()  # a newer token saved by this or another process

        def refuse(code, msg):
            self._note_session("ended" if code == A.SESSION_ENDED else "error")
            raise CloudError(f"sessao da nuvem expirada (code={code}); sem novo login, "
                             "para nao desconectar o app do celular")
        cloud._relogin = refuse
        try:
            return cloud.discover()
        finally:
            del cloud._relogin

    async def _collect_events(self) -> None:
        """Copy each new motion event (and its picture) into the on-disk history."""
        while True:
            await asyncio.sleep(3)
            for slug, cam in self.cameras.items():
                for event in self.control.motion_events(cam):
                    if event["id"] in self.history.ids:
                        continue
                    image = self.control.motion_image(cam, event["id"]) if event.get("has_image") else None
                    try:
                        if self.history.add(slug, event, image):
                            log.info("evento guardado: %s", slug)
                            asyncio.get_running_loop().call_later(FACE_AFTER_EVENT, self.face_wake.set)
                    except OSError as err:
                        log.warning("nao deu para guardar o evento: %s", err)

    # --- account ---
    async def _json_body(self, request: web.Request) -> dict:
        if request.content_type != "application/json":
            raise web.HTTPUnsupportedMediaType(text="envie JSON")
        try:
            body = await request.json()
        except ValueError:
            raise web.HTTPBadRequest(text="JSON inválido") from None
        if not isinstance(body, dict):
            raise web.HTTPBadRequest(text="JSON inválido")
        return body

    def _note_session(self, state: str) -> None:
        self.session = (state, time.monotonic())

    async def account_info(self, request: web.Request) -> web.Response:
        state, at = self.session
        if not self.switching and time.monotonic() - at > 30:
            # One small read with the saved token; never a login.
            sns = [rec["camera_sn"] for rec in self.records.values()]
            state = await asyncio.to_thread(A.session_state, self.cloud, sns)
            self._note_session(state)
        active_id = self.account["id"]
        return web.json_response({
            "active": A.public(self.account, active_id),
            "accounts": [A.public(a, active_id) for a in A.all_accounts()],
            "session": state,
            "notice": A.notice(),
            "switching": bool(self.switching),
        })

    async def _open(self, acc: dict, login: bool) -> dict | web.Response:
        """Check the account reaches the cameras; a Response if it does not."""
        if self.switching:
            return web.json_response({"error": "Já estou trocando de conta. Espere um pouco."}, status=409)
        self.switching = acc["id"]
        try:
            return await asyncio.to_thread(A.check, acc, login)
        except Exception as err:  # noqa: BLE001 - the app shows why
            self.switching = ""
            if not isinstance(err, A.AccountError):
                log.warning("conta: %s: %s", type(err).__name__, err)
                err = "Não deu para abrir essa conta agora. Tente de novo em instantes."
            return web.json_response({"error": str(err)}, status=400)

    def _switch_to(self, acc_id: str) -> None:
        A.set_active(acc_id)
        log.info("trocando de conta")
        # Answer first, then start over: cameras, keys and MQTT come from the account.
        asyncio.get_running_loop().call_later(1.0, self.restart.set)

    async def add_account(self, request: web.Request) -> web.Response:
        body = await self._json_body(request)
        email = str(body.get("email") or "").strip()
        password = str(body.get("password") or "")
        region = str(body.get("region") or "AUTO").upper()
        if len(email) > 254 or not A.EMAIL.match(email):
            return web.json_response({"error": "Digite o e-mail da conta Baseus."}, status=400)
        if not 1 <= len(password) <= 128:
            return web.json_response({"error": "Digite a senha da conta."}, status=400)
        if region not in A.REGIONS:
            return web.json_response({"error": "Escolha uma das regiões da lista."}, status=400)
        acc_id = A.account_id(email)
        main = A.main_account()
        if main and acc_id == A.account_id(main["account"]):
            return web.json_response(
                {"error": "Essa é a conta principal, a do arquivo .env. Ela já está na lista."}, status=400)
        known = A.find(acc_id) is not None
        acc = {"id": acc_id, "account": email, "password": password, "region": region,
               "country_code": (main or self.account).get("country_code") or "55"}
        records = await self._open(acc, login=True)
        if isinstance(records, web.Response):
            if not known:
                A.drop_session(acc_id)
            return records
        A.remember(acc)
        self._switch_to(acc_id)
        return web.json_response({"ok": True, "account": A.public(acc, acc_id),
                                  "cameras": [rec["name"] for rec in records.values()]})

    async def use_account(self, request: web.Request) -> web.Response:
        body = await self._json_body(request)
        acc = A.find(str(body.get("id") or ""))
        if acc is None:
            return web.json_response({"error": "Essa conta não está mais na lista."}, status=404)
        if acc["id"] == self.account["id"]:
            return web.json_response({"error": "Essa conta já está em uso."}, status=400)
        records = await self._open(acc, login=False)
        if isinstance(records, web.Response):
            return records
        self._switch_to(acc["id"])
        return web.json_response({"ok": True, "account": A.public(acc, acc["id"]),
                                  "cameras": [rec["name"] for rec in records.values()]})

    async def relogin(self, request: web.Request) -> web.Response:
        await self._json_body(request)
        if self.switching:
            return web.json_response({"error": "Já estou trocando de conta. Espere um pouco."}, status=409)
        if time.monotonic() - self.last_relogin < RELOGIN_GAP:
            return web.json_response({"error": "Acabei de entrar de novo. Espere um minuto."}, status=429)
        self.last_relogin = time.monotonic()

        def again():
            with self.cloud._request_lock:
                self.cloud.login()
        try:
            await asyncio.to_thread(again)
        except CloudError as err:
            return web.json_response({"error": A.login_message(err)}, status=400)
        except OSError:
            return web.json_response({"error": "A nuvem Baseus não respondeu. Tente de novo em instantes."},
                                     status=502)
        self._note_session("active")
        self.stats_cache.clear()
        self.rec_lists.clear()
        log.info("sessao da nuvem aberta de novo pelo app")
        return web.json_response({"ok": True})

    async def remove_account(self, request: web.Request) -> web.Response:
        acc = A.find(request.match_info["aid"])
        if acc is None:
            return web.json_response({"error": "Essa conta não está mais na lista."}, status=404)
        if acc["id"] == A.MAIN:
            return web.json_response(
                {"error": "A conta principal fica no arquivo .env e não sai daqui."}, status=400)
        if acc["id"] == self.account["id"] or acc["id"] == self.switching:
            return web.json_response({"error": "Troque para outra conta antes de remover esta."}, status=400)
        A.forget(acc["id"])
        log.info("conta removida: %s", A.masked(acc["account"]))
        return web.json_response({"ok": True})

    # --- access ---
    @web.middleware
    async def _guard(self, request: web.Request, handler):
        if request.path.startswith("/internal/"):
            if request.remote not in ("127.0.0.1", "::1"):
                raise web.HTTPForbidden()
            return await handler(request)
        if self.auth:
            sent = request.headers.get("Authorization", "")
            if not (sent.startswith("Basic ") and hmac.compare_digest(sent[6:], self.auth)):
                return web.Response(status=401, headers={"WWW-Authenticate": 'Basic realm="Cameras"'})
        if request.method not in SAFE_METHODS or request.headers.get("Upgrade", "").lower() == "websocket":
            # Browsers name the page that sent the request; players and scripts send none.
            origin = request.headers.get("Origin")
            if origin and urlsplit(origin).netloc.lower() != request.host.lower():
                raise web.HTTPForbidden(text="pedido vindo de outro site recusado")
        response = await handler(request)
        if request.path in ("/", "/index.html", "/sw.js", "/app.js", "/style.css"):
            response.headers["Cache-Control"] = "no-cache"
        return response

    def _camera(self, request: web.Request):
        cam = self.cameras.get(request.match_info["slug"])
        if cam is None:
            raise web.HTTPNotFound(text="camera desconhecida")
        return cam

    # --- pages ---
    async def index(self, request: web.Request) -> web.StreamResponse:
        return web.FileResponse(WEB_DIR / "index.html")

    # --- cameras ---
    async def cameras_json(self, request: web.Request) -> web.Response:
        out = []
        for slug, rec in self.records.items():
            cam = self.cameras.get(slug)
            state = {**(cam.info or {}), **self.control.device_state(cam)} if cam else {}
            thumb_at = thumb_time(thumb_path(slug))
            recent, _ = self.history.list(slug, limit=8)
            out.append({
                "slug": slug, "name": rec["name"], "model": rec["model"],
                "lenses": [{"lens": lens, "path": path_name(slug, lens),
                            "label": "Zoom" if lens else "Aberta",
                            "thumb_at": thumb_time(thumb_path(slug, lens))} for lens in C.LENSES],
                "telemetry": {**telemetry(state), "temperature": state.get("temperature")},
                "battery": self._battery_json(slug, state) if cam else None,
                "controls": self._controls(cam) if cam else {},
                "zones": state.get("activity_zone_list") or [],
                "privacy": state.get("Privacy_Area") or [],
                "security": {"mode": (state.get("scene_mode") or {}).get("mode"),
                             "rules": SE.rules((state.get("scene_mode") or {}).get("plan") or [])},
                "events": list(reversed(recent)),  # oldest first, like before
                "has_thumb": bool(thumb_at),
                "thumb_at": thumb_at,  # changes when a new thumbnail is saved
            })
        return web.json_response({
            "cameras": out,
            "control_specs": [s.as_dict() for s in CONTROLS + S.CAMERA_SETTINGS],
            "station": self._station_json(),
            "link": self.control.state(),
            "account": {"email": A.masked(self.account["account"]),
                        "main": self.account["id"] == A.MAIN, "session": self.session[0]},
            "rtsp_port": C.RTSP_PORT,
            "https_port": self.https_port,
        })

    # --- security modes and schedule (the official app's Security tab) ---
    async def _scene_list(self, cam, fresh: bool = False) -> list[dict]:
        cached = self.scene_lists.get(cam.slug)
        if cached and not fresh and time.monotonic() - cached[0] < 60:
            return cached[1]
        lst = await asyncio.to_thread(SE.fetch_list, self.cloud, cam.camera_sn, cam.product_id)
        self.scene_lists[cam.slug] = (time.monotonic(), lst)
        return lst

    def _security_view(self, cam, lst, error=None) -> dict:
        state = self.control.device_state(cam)
        return {"slug": cam.slug, **SE.view(state.get("scene_mode"), lst), "error": error}

    async def security_json(self, request: web.Request) -> web.Response:
        out = []
        for slug in self.records:
            cam = self.cameras.get(slug)
            if cam is None:
                continue
            try:
                lst, error = await self._scene_list(cam, fresh=request.query.get("fresh") == "1"), None
            except SE.SecurityError as err:
                lst, error = None, str(err)
            out.append(self._security_view(cam, lst, error))
        return web.json_response({"cameras": out, "station_alarm": self.station is not None})

    async def _send_scene(self, cam, message: dict) -> None:
        async with self.control._lock:
            reply = await self.control._request(cam, message)
        if reply.get("result", True) is False:
            raise ControlNotApplied(f"a câmera recusou o modo (código {reply.get('code')})")
        state = self.control._device_state.setdefault(cam.camera_sn, {})
        state["scene_mode"] = (reply.get("payload") or {}).get("scene_mode") or message["scene_mode"]

    async def set_security(self, request: web.Request) -> web.Response:
        cam = self._camera(request)
        body = await self._json_body(request)
        try:
            lst = await self._scene_list(cam, fresh=True)
            active = (self.control.device_state(cam).get("scene_mode") or {}).get("mode")
            if "rules" in body:
                statuses = {e["mode"]: e["status"] for e in lst}
                plan = SE.plan_from_rules(body["rules"], statuses)
                lst = SE.merged(lst, SE.SCHEDULED, 0, plan)
                await self._send_scene(cam, SE.device_message(lst, SE.SCHEDULED))
                await asyncio.to_thread(SE.save_list, self.cloud, cam.camera_sn, cam.product_id, lst)
                log.info("seguranca: %s com horarios (%d dias)", cam.slug, len(plan))
            elif "options" in body:
                mode = int(body.get("mode", -1))
                if mode not in (SE.HOME, SE.AWAY):
                    raise ValueError("só Em casa e Fora de casa têm opções")
                status = SE.status_of(body["options"] or {})
                lst = SE.merged(lst, mode, status)
                sched = next((e for e in lst if e["mode"] == SE.SCHEDULED), None)
                if sched:  # the schedule's slots carry each mode's options too
                    for day in sched["plan"]:
                        for t in day["t"]:
                            if t["m"] == mode:
                                t["c"] = status
                if active == mode or (active == SE.SCHEDULED and sched):
                    await self._send_scene(cam, SE.device_message(lst, active))
                await asyncio.to_thread(SE.save_list, self.cloud, cam.camera_sn, cam.product_id, lst)
                log.info("seguranca: %s, opcoes do modo %d = %d", cam.slug, mode, status)
            else:
                mode = int(body.get("mode", -1))
                if mode not in (SE.HOME, SE.AWAY, SE.DISARMED, SE.SCHEDULED):
                    raise ValueError("modo desconhecido")
                await self._send_scene(cam, SE.device_message(lst, mode))
                log.info("seguranca: %s no modo %d", cam.slug, mode)
        except (ValueError, TypeError) as err:
            return web.json_response({"error": str(err)}, status=400)
        except SE.SecurityError as err:
            return web.json_response({"error": str(err)}, status=409)
        except ControlUnavailable as err:
            return web.json_response({"error": f"sem conexao com a nuvem Baseus: {err}"}, status=503)
        except ControlNotApplied as err:
            return web.json_response({"error": str(err)}, status=409)
        self.scene_lists[cam.slug] = (time.monotonic(), lst)
        return web.json_response(self._security_view(cam, lst))

    def _controls(self, cam) -> dict:
        out = {**self.control.controls(cam),
               **S.values(S.CAMERA_SETTINGS, self.control.device_state(cam))}
        if not self._has_brightness(cam):
            out.pop("spotlight_brightness", None)
        return out

    def _has_brightness(self, cam) -> bool:
        """Only some models dim the spotlight: the official app shows the slider
        for the S1 alone (the S1 Pro answers code 200001, "do not support").
        Those that have it report the value in their device info."""
        info = cam.info or {}
        return ((cam.slug, "spotlight_brightness") not in self.unsupported
                and ("SpotlightBrightness" in info or "spotlight_bri" in info))

    def _station_json(self) -> dict | None:
        if not self.station:
            return None
        state = self.control._device_state.get(self.station.sn, {})
        return {
            "name": self.station.name, "model": self.station.model,
            "storage": S.storage(state),
            "controls": S.values(S.STATION_SETTINGS, state),
            "specs": [s.as_dict() for s in S.STATION_SETTINGS],
            "events": self.history.counts(),
        }

    async def set_control(self, request: web.Request) -> web.Response:
        cam = self._camera(request)
        try:
            body = await request.json()
        except ValueError:
            raise web.HTTPBadRequest(text="JSON invalido") from None
        key = str(body.get("key", ""))
        spec = spec_for(key) or S.spec(key, S.CAMERA_SETTINGS)
        if spec is None:
            raise web.HTTPBadRequest(text="controle desconhecido")
        if spec.key == "spotlight_brightness" and not self._has_brightness(cam):
            return web.json_response({"error": "esta câmera não tem ajuste de brilho do holofote",
                                      "controls": self._controls(cam)}, status=409)
        try:
            value = await self.control.set(cam, spec, body.get("value"))
        except ValueError as err:
            return web.json_response({"error": str(err)}, status=400)
        except ControlUnavailable as err:
            return web.json_response({"error": f"sem conexao com a nuvem Baseus: {err}"}, status=503)
        except ControlNotApplied as err:
            if NOT_SUPPORTED not in str(err):
                return web.json_response({"error": str(err)}, status=409)
            log.info("%s: a câmera não tem o ajuste %s", cam.slug, spec.key)
            if spec.key == "spotlight_brightness":
                self.unsupported.add((cam.slug, spec.key))
            return web.json_response({"error": "a câmera respondeu que não tem esse ajuste",
                                      "controls": self._controls(cam)}, status=409)
        return web.json_response({"key": spec.key, "value": value,
                                  "controls": self._controls(cam)})

    async def solar_action(self, request: web.Request) -> web.Response:
        """Turn the solar panel one step, or calibrate it, as the official app does."""
        cam = self._camera(request)
        try:
            body = await request.json()
        except ValueError:
            raise web.HTTPBadRequest(text="JSON invalido") from None
        action = str(body.get("action", ""))
        state = self.control.device_state(cam)
        if "SolarPanelControl" not in state:
            return web.json_response({"error": "esta câmera não tem painel solar giratório"}, status=409)
        if action == "calibrate":
            action_id, payload = S.SOLAR_CALIBRATION
        elif action in S.SOLAR_DIRECTIONS:
            action_id, payload = "", S.solar_turn(action)
        else:
            raise web.HTTPBadRequest(text="acao desconhecida")
        try:
            async with self.control._lock:
                reply = await self.control._request(cam, payload, action_id)
        except ControlUnavailable as err:
            return web.json_response({"error": f"sem conexao com a nuvem Baseus: {err}"}, status=503)
        except ControlNotApplied as err:
            return web.json_response({"error": str(err)}, status=409)
        if reply.get("result", True) is False:
            log.info("%s: painel solar recusou %s: code=%s", cam.slug, action, reply.get("code"))
            return web.json_response({"error": f"a câmera recusou: code={reply.get('code')} "
                                               f"{reply.get('msg') or ''}".strip(),
                                      "controls": self._controls(cam)}, status=409)
        if action_id:
            log.info("%s: painel solar calibrado", cam.slug)
        else:
            echoed = (reply.get("payload") or {}).get("SolarPanelControl")
            state["SolarPanelControl"] = echoed if isinstance(echoed, dict) else payload["SolarPanelControl"]
            log.info("%s: painel solar girou %d graus (%s)", cam.slug, S.SOLAR_STEP, action)
        return web.json_response({"action": action, "controls": self._controls(cam)})

    async def set_station_control(self, request: web.Request) -> web.Response:
        if not self.station_target:
            raise web.HTTPNotFound(text="sem HomeStation")
        try:
            body = await request.json()
        except ValueError:
            raise web.HTTPBadRequest(text="JSON invalido") from None
        spec = S.spec(str(body.get("key", "")), S.STATION_SETTINGS)
        if spec is None:
            raise web.HTTPBadRequest(text="controle desconhecido")
        try:
            value = await self.control.set(self.station_target, spec, body.get("value"))
        except ValueError as err:
            return web.json_response({"error": str(err)}, status=400)
        except ControlUnavailable as err:
            return web.json_response({"error": f"sem conexao com a nuvem Baseus: {err}"}, status=503)
        except ControlNotApplied as err:
            return web.json_response({"error": str(err)}, status=409)
        return web.json_response({"key": spec.key, "value": value, "station": self._station_json()})

    async def set_zones(self, request: web.Request) -> web.Response:
        return await self._set_areas(request, "activity_zone_list", S.zone_list, "zonas de deteccao")

    async def set_privacy(self, request: web.Request) -> web.Response:
        return await self._set_areas(request, "Privacy_Area", S.privacy_list, "areas de privacidade")

    async def _set_areas(self, request: web.Request, key: str, build, what: str) -> web.Response:
        """Write a list of areas drawn on the picture and answer with what the camera kept."""
        cam = self._camera(request)
        try:
            body = await request.json()
            areas = build(body.get("zones"))
        except ValueError as err:
            return web.json_response({"error": str(err)}, status=400)
        try:
            async with self.control._lock:
                reply = await self.control._request(cam, {key: areas})
        except ControlUnavailable as err:
            return web.json_response({"error": f"sem conexao com a nuvem Baseus: {err}"}, status=503)
        except ControlNotApplied as err:
            return web.json_response({"error": str(err)}, status=409)
        if reply.get("result", True) is False:
            return web.json_response({"error": f"a camera recusou (codigo {reply.get('code')})"}, status=409)
        applied = (reply.get("payload") or {}).get(key, areas)
        self.control.device_state(cam)[key] = applied
        log.info("%s de %s: %d", what, cam.slug, len(applied))
        return web.json_response({"zones": applied})

    async def events(self, request: web.Request) -> web.Response:
        items, _ = self.history.list(self._camera(request).slug, limit=60)
        return web.json_response(items)

    async def event_image(self, request: web.Request) -> web.StreamResponse:
        cam = self._camera(request)
        path = self.history.image(request.match_info["event"])
        if path:
            return web.FileResponse(path, headers={"Cache-Control": "max-age=86400"})
        image = self.control.motion_image(cam, request.match_info["event"])
        if not image:
            raise web.HTTPNotFound()
        return web.Response(body=image, content_type="image/jpeg",
                            headers={"Cache-Control": "max-age=86400"})

    async def event_history(self, request: web.Request) -> web.Response:
        slug = request.query.get("slug") or None
        if slug and slug not in self.records:
            raise web.HTTPNotFound(text="camera desconhecida")
        try:
            before = float(request.query["before"]) if request.query.get("before") else None
            limit = max(1, min(int(request.query.get("limit", "60")), 200))
        except ValueError:
            raise web.HTTPBadRequest(text="parametros invalidos") from None
        items, more = self.history.list(slug, before, limit)
        return web.json_response({"events": items, "more": more})

    # --- talking through the camera ---
    async def talk(self, request: web.Request) -> web.StreamResponse:
        """Microphone -> camera speaker. The page sends 16 kHz mono s16le PCM as
        binary messages; ffmpeg makes AAC (ADTS) of it and Talk sends it on."""
        slug = request.match_info["slug"]
        rec = self.records.get(slug)
        if rec is None:
            raise web.HTTPNotFound(text="camera desconhecida")
        # A web page elsewhere must not open this socket from the user's browser.
        origin = request.headers.get("Origin", "")
        if origin and origin.split("://", 1)[-1] != request.host:
            raise web.HTTPForbidden(text="origem recusada")
        ws = web.WebSocketResponse(heartbeat=20, max_msg_size=1 << 16)
        await ws.prepare(request)
        if slug in self.talks:
            await ws.send_json({"state": "error", "error": "alguém já está falando por esta câmera"})
            await ws.close()
            return ws
        talk = T.Talk(rec, logging.getLogger(slug))
        self.talks[slug] = talk
        talk.start()
        encoder = await asyncio.create_subprocess_exec(
            "ffmpeg", "-hide_banner", "-loglevel", "error",
            # no stream analysis: it would hold the first seconds of voice
            "-probesize", "32", "-analyzeduration", "0", "-fflags", "nobuffer",
            "-f", "s16le", "-ar", "16000", "-ac", "1", "-i", "pipe:0",
            "-c:a", "aac", "-b:a", "32k", "-ar", "16000", "-ac", "1",
            "-flush_packets", "1", "-f", "adts", "pipe:1",
            stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL)

        async def frames_out() -> None:
            buf = bytearray()
            while chunk := await encoder.stdout.read(4096):
                buf += chunk
                for frame in T.adts_frames(buf):
                    talk.push(frame)

        async def report() -> None:
            await asyncio.to_thread(talk.ready.wait, T.OPEN_TIMEOUT + C.CONNECT_TIMEOUT)
            if talk.error or not talk.ready.is_set():
                await ws.send_json({"state": "error", "error": talk.error or "a câmera não respondeu"})
                await ws.close()
                return
            await ws.send_json({"state": "talking"})
            await asyncio.to_thread(talk.done.wait)
            if not ws.closed:
                await ws.send_json({"state": "error", "error": talk.error or "a conversa terminou"})
                await ws.close()

        tasks = [asyncio.create_task(frames_out()), asyncio.create_task(report())]
        try:
            async for msg in ws:
                if msg.type != aiohttp.WSMsgType.BINARY or not talk.ready.is_set() or talk.done.is_set():
                    continue
                encoder.stdin.write(msg.data)
                await encoder.stdin.drain()
        except (ConnectionResetError, BrokenPipeError):
            pass
        finally:
            talk.stop()
            if self.talks.get(slug) is talk:
                del self.talks[slug]
            if encoder.returncode is None:
                encoder.kill()
            await encoder.wait()
            for task in tasks:
                task.cancel()
        return ws

    # --- recordings on the HomeStation ---
    def _clip_files(self, rid: str) -> list[int]:
        return [lens for lens in (0, 1) if (REC_DIR / "clips" / f"{rid}_{lens}.mp4").exists()]

    def _clip_state(self, rid: str) -> dict:
        job = self.rec_jobs.get(rid)
        if job and job["state"] in ("queued", "fetching"):
            # still writing: the first lens's file can exist before the second's
            return {k: job[k] for k in ("state", "progress") if k in job}
        lenses = self._clip_files(rid)
        if lenses:
            return {"state": "ready", "progress": 1.0, "lenses": lenses}
        if job:
            return {k: job[k] for k in ("state", "progress", "error") if k in job}
        return {"state": "idle", "progress": 0.0}

    def _recording_json(self, rec: dict, faces: dict | None = None) -> dict:
        rid = rec["key"]
        if faces is None:
            faces = self._face_index()
        has_thumb = bool(rid) and (bool(rec.get("thumb_url")) or (REC_DIR / "thumbs" / f"{rid}.jpg").exists())
        return {
            "id": rid, "slug": rec["slug"], "at": rec["at"], "duration": rec["duration"],
            "labels": rec["labels"], "playable": bool(rid),
            "thumb": f"/api/recordings/{rid}/thumb.jpg" if has_thumb else None,
            "clip": self._clip_state(rid) if rid else None,
            "people": [{"id": pid, "name": self.faces.people[pid].get("name", ""),
                        "face": f"/api/faces/crops/{fid}.jpg"} for pid, fid in faces.get(rid, ())],
        }

    async def _list_recordings(self, sns: list[str], end_ms: int, size: int,
                               start_ms: int | None = None,
                               labels: tuple[int, ...] = ()) -> list[dict]:
        key = (tuple(sns), end_ms // int(REC_LIST_TTL * 1000), size, start_ms, labels)
        hit = self.rec_lists.get(key)
        if hit and time.monotonic() - hit[0] < REC_LIST_TTL:
            return hit[1]
        start = start_ms if start_ms is not None else end_ms - REC_PAGE_SPAN_MS
        items = await asyncio.to_thread(R.list_events, self.cloud, sns, start, end_ms, size, labels)
        recs = [r for r in (R.describe(i, self.slug_by_sn) for i in items) if r]
        for rec in recs:
            if rec["key"]:
                self.rec_meta[rec["key"]] = rec
        if len(self.rec_lists) > 64:
            self.rec_lists.clear()
        self.rec_lists[key] = (time.monotonic(), recs)
        return recs

    def _sns(self, slug: str | None) -> list[str]:
        if slug:
            if slug not in self.records:
                raise web.HTTPNotFound(text="camera desconhecida")
            return [self.records[slug]["camera_sn"]]
        return sorted(self.slug_by_sn)

    async def recordings(self, request: web.Request) -> web.Response:
        sns = self._sns(request.query.get("slug") or None)
        kind = request.query.get("type") or ""
        if kind and kind not in REC_TYPES:
            raise web.HTTPBadRequest(text="tipo desconhecido")
        try:
            before = float(request.query["before"]) if request.query.get("before") else None
            limit = max(1, min(int(request.query.get("limit", "40")), 60))
        except ValueError:
            raise web.HTTPBadRequest(text="parametros invalidos") from None
        if request.query.get("person"):
            return self._person_recordings(request.query["person"], set(sns), before, limit)
        end_ms = int(before * 1000) - 1 if before else int(time.time() * 1000)
        end_ms = min(end_ms, int(time.time() * 1000))
        try:
            recs = await self._list_recordings(sns, end_ms, limit, labels=REC_TYPES.get(kind, ()))
        except R.RecordingError as err:
            return web.json_response({"error": str(err)}, status=503)
        except Exception as err:  # noqa: BLE001 - network, cloud
            log.warning("lista de gravacoes: %s: %s", type(err).__name__, err)
            return web.json_response({"error": "sem acesso a nuvem agora"}, status=503)
        faces = self._face_index()
        return web.json_response({"recordings": [self._recording_json(r, faces) for r in recs],
                                  "more": len(recs) >= limit})

    def _person_recordings(self, pid: str, sns: set[str], before: float | None,
                           limit: int) -> web.Response:
        """The videos where a person was found (kept here: no cloud call)."""
        if pid not in self.faces.people:
            raise web.HTTPNotFound(text="pessoa desconhecida")
        recs = []
        for rid in self.faces.events_of(pid):
            rec = self._known_recording(rid)
            if rec and rec["sn"] in sns and (before is None or rec["at"] < before):
                recs.append(rec)
        recs.sort(key=lambda r: -r["at"])
        faces = self._face_index()
        return web.json_response({"recordings": [self._recording_json(r, faces) for r in recs[:limit]],
                                  "more": len(recs) > limit})

    def _known_recording(self, rid: str) -> dict | None:
        """A recording from the last cloud lists or, failing that, as the face analysis kept it."""
        rec = self.rec_meta.get(rid)
        if rec:
            return rec
        ev = self.faces.events.get(rid) or {}
        if ev.get("slug") not in self.records or not ev.get("folder") or not ev.get("name"):
            return None
        rec = {"slug": ev["slug"], "sn": ev.get("sn") or self.records[ev["slug"]]["camera_sn"],
               "at": ev.get("at") or 0, "duration": ev.get("duration") or 0,
               "labels": ev.get("labels") or ["pessoa"], "folder": ev["folder"], "name": ev["name"],
               "thumb_url": None, "key": rid}
        self.rec_meta[rid] = rec  # so the video can be brought over P2P
        return rec

    async def stats(self, request: web.Request) -> web.Response:
        """Battery and detections over the last 7 or 30 days, for the Gráficos page."""
        try:
            days = int(request.query.get("days", "7"))
        except ValueError:
            days = 0
        tz = request.query.get("tz") or "America/Sao_Paulo"
        if days not in STATS_DAYS or not TIME_ZONE.match(tz):
            raise web.HTTPBadRequest(text="parametros invalidos")
        key = (days, tz)
        async with self.stats_lock:
            hit = self.stats_cache.get(key)
            if hit and time.monotonic() - hit[0] < hit[1]:
                return web.json_response(hit[2])
            body = await self._stats(days, tz)
            failed = body["battery"]["error"] or body["detections"]["error"]
            self.stats_cache[key] = (time.monotonic(), STATS_RETRY if failed else STATS_TTL, body)
        return web.json_response(body)

    async def _stats(self, days: int, tz: str) -> dict:
        now_ms = int(time.time() * 1000)
        start_ms = now_ms - days * 86400 * 1000
        # The cloud sends whole days inside the range; two more give the level
        # the period started with (the page carries it to its first day).
        battery_from = start_ms - 2 * 86400 * 1000

        def cloud_error(err: Exception) -> str:
            if isinstance(err, R.RecordingError):
                return str(err)
            log.warning("graficos: %s: %s", type(err).__name__, err)
            return "sem acesso à nuvem agora"

        battery, battery_error = [], None
        for slug, rec in self.records.items():
            cam = self.cameras.get(slug)
            points: list[list[int]] = []
            if cam and battery_error is None:
                try:
                    points = await asyncio.to_thread(
                        ST.battery_line, self.cloud, rec["camera_sn"], cam.product_id,
                        battery_from, now_ms, tz)
                except Exception as err:  # noqa: BLE001 - keep what this PC saw
                    battery_error = cloud_error(err)
            # What this PC read after the cloud's last point (today, or all of it offline).
            after = points[-1][0] + 1 if points else battery_from
            battery.append({"slug": slug, "cloud": len(points),
                            "points": points + self.battery_log.since(slug, after)})

        try:
            events = await asyncio.to_thread(
                ST.detections, self.cloud, sorted(self.slug_by_sn), self.slug_by_sn,
                start_ms, now_ms)
            source, detections_error = "cloud", None
        except Exception as err:  # noqa: BLE001 - fall back to the events kept here
            detections_error = cloud_error(err)
            source = "local"
            events = [[int(e["at"] * 1000), e["slug"], "motion"]
                      for e in reversed(self.history.items)
                      if e.get("slug") in self.records and e["at"] * 1000 >= start_ms]
        return {
            "days": days, "from": start_ms, "to": now_ms,
            "battery": {"cameras": battery, "error": battery_error},
            "detections": {"events": events, "source": source, "error": detections_error},
        }

    async def recording_near(self, request: web.Request) -> web.Response:
        """The recording that goes with a motion event (same camera, a few seconds apart)."""
        sns = self._sns(request.query.get("slug"))
        try:
            at = float(request.query["at"])
        except (KeyError, ValueError):
            raise web.HTTPBadRequest(text="parametros invalidos") from None
        try:
            recs = await self._list_recordings(sns, int((at + 120) * 1000), 20,
                                               start_ms=int((at - 180) * 1000))
        except R.RecordingError as err:
            return web.json_response({"error": str(err)}, status=503)
        except Exception:  # noqa: BLE001
            return web.json_response({"error": "sem acesso a nuvem agora"}, status=503)
        # The picture is taken a few seconds into the recording.
        near = [r for r in recs if r["key"] and r["at"] - 90 <= at <= r["at"] + r["duration"] + 90]
        if not near:
            return web.json_response({"recording": None})
        best = min(near, key=lambda r: abs(r["at"] - at))
        return web.json_response({"recording": self._recording_json(best)})

    def _rid(self, request: web.Request) -> str:
        rid = request.match_info["rid"]
        if not REC_ID.match(rid):
            raise web.HTTPNotFound()
        return rid

    async def recording_thumb(self, request: web.Request) -> web.StreamResponse:
        rid = self._rid(request)
        path = await self._cache_thumb(rid)
        return web.FileResponse(path, headers={"Cache-Control": "max-age=2592000, immutable"})

    async def _cache_thumb(self, rid: str) -> Path:
        """The recording's picture, kept here (from the cloud's signed URL the first time)."""
        path = REC_DIR / "thumbs" / f"{rid}.jpg"
        if path.exists():
            return path
        url = (self.rec_meta.get(rid) or {}).get("thumb_url")
        if not url:
            raise web.HTTPNotFound()
        try:
            async with self.http.get(url, timeout=aiohttp.ClientTimeout(total=20)) as resp:
                if resp.status != 200:
                    raise web.HTTPNotFound()
                data = bytearray()
                async for chunk in resp.content.iter_chunked(65536):
                    data += chunk
                    if len(data) > MAX_THUMB:
                        raise web.HTTPNotFound()
        except (aiohttp.ClientError, TimeoutError):
            raise web.HTTPServiceUnavailable() from None
        if not data or len(data) > MAX_THUMB or data[:2] != b"\xff\xd8":
            raise web.HTTPNotFound()
        tmp = path.with_name(f".{path.name}")
        tmp.write_bytes(bytes(data))
        os.replace(tmp, path)
        R.prune(REC_DIR / "thumbs", max_files=R.THUMB_CACHE_FILES)
        return path

    async def recording_clip(self, request: web.Request) -> web.Response:
        rid = self._rid(request)
        if request.method == "POST" and not self._clip_files(rid):
            job = self.rec_jobs.get(rid)
            if not job or job["state"] == "error":
                rec = self.rec_meta.get(rid)
                if not rec:
                    return web.json_response(
                        {"state": "error", "error": "gravação desconhecida; atualize a lista"}, status=404)
                self.rec_jobs[rid] = {"state": "queued", "progress": 0.0}
                self.user_clips += 1
                asyncio.get_running_loop().create_task(self._fetch_clip(rid, rec, user=True))
        return web.json_response(self._clip_state(rid))

    async def _fetch_clip(self, rid: str, rec: dict, user: bool) -> None:
        """Bring one recording over P2P. A background download (faces) stops
        as soon as the user asks for a video, and is tried again later."""
        job = self.rec_jobs[rid]
        cam = self.records.get(rec["slug"])
        try:
            await self._fetch_clip_now(rid, rec, job, cam, user)
        finally:
            if user:
                self.user_clips -= 1

    async def _fetch_clip_now(self, rid: str, rec: dict, job: dict, cam, user: bool) -> None:
        async with self.rec_slot:
            job["state"] = "fetching"

            def progress(p: float) -> None:
                job["progress"] = round(p, 3)
                if not user and self.user_clips:
                    raise _Yield("o vídeo pedido no app vem antes")
            try:
                if cam is None:
                    raise R.RecordingError("camera desconhecida")
                video, audio = await asyncio.to_thread(
                    R.fetch, cam, rec["folder"], rec["name"], rec["duration"], progress)
                await asyncio.to_thread(R.save_clip, video, audio, REC_DIR / "clips", rid)
                job.update(state="ready", progress=1.0)
                await asyncio.to_thread(R.prune, REC_DIR / "clips", R.CLIP_CACHE_BYTES)
            except _Yield:
                self.rec_jobs.pop(rid, None)
                return
            except R.RecordingError as err:
                log.warning("gravacao %s: %s", rid, err)
                job.update(state="error", error=str(err))
            except Exception as err:  # noqa: BLE001 - keep the app alive, tell the user
                log.exception("gravacao %s falhou", rid)
                job.update(state="error", error=f"falha inesperada ({type(err).__name__})")
        if job["state"] == "ready":
            self.rec_jobs.pop(rid, None)

    async def recording_file(self, request: web.Request) -> web.StreamResponse:
        rid = self._rid(request)
        path = REC_DIR / "clips" / f"{rid}_{request.match_info['lens']}.mp4"
        if not path.exists():
            raise web.HTTPNotFound()
        return web.FileResponse(path, headers={"Cache-Control": "max-age=86400",
                                               "Content-Type": "video/mp4"})

    async def stored_image(self, request: web.Request) -> web.StreamResponse:
        path = self.history.image(request.match_info["event"])
        if not path:
            raise web.HTTPNotFound()
        return web.FileResponse(path, headers={"Cache-Control": "max-age=604800, immutable"})

    def _thumb(self, request: web.Request) -> Path:
        cam = self._camera(request)
        lens = request.query.get("lens", "0")
        if lens not in {str(n) for n in C.LENSES}:
            raise web.HTTPBadRequest(text="lente desconhecida")
        return thumb_path(cam.slug, int(lens))

    async def get_thumb(self, request: web.Request) -> web.StreamResponse:
        path = self._thumb(request)
        if not path.exists():
            raise web.HTTPNotFound()
        return web.FileResponse(path, headers={"Cache-Control": "no-cache"})

    async def put_thumb(self, request: web.Request) -> web.Response:
        path = self._thumb(request)
        data = await request.read()
        if not data.startswith(b"\xff\xd8") or len(data) > MAX_THUMB:
            raise web.HTTPBadRequest(text="esperado um JPEG de ate 2 MB")
        tmp = path.with_name(f".{path.name}")
        tmp.write_bytes(data)
        tmp.replace(path)
        return web.Response(status=204)

    # --- faces (bridge/faces.py) ---
    def _face_index(self) -> dict[str, list[tuple[str, str]]]:
        """recording id -> [(person, their best face in it)], best first."""
        best: dict[str, dict[str, tuple[float, str]]] = {}
        for fid, f in self.faces.faces.items():
            per = best.setdefault(f["event"], {})
            q = f.get("quality", 0)
            if f["person"] not in per or q > per[f["person"]][0]:
                per[f["person"]] = (q, fid)
        return {rid: [(pid, fid) for pid, (_, fid) in sorted(per.items(), key=lambda kv: -kv[1][0])]
                for rid, per in best.items()}

    @staticmethod
    def _watching() -> int:
        """Live streams running now (MediaMTX starts one bridge.stream per viewed lens)."""
        n = 0
        for proc in Path("/proc").iterdir():
            if proc.name.isdigit():
                try:
                    n += b"bridge.stream" in (proc / "cmdline").read_bytes()
                except OSError:
                    continue
        return n

    async def _face_loop(self) -> None:
        await asyncio.sleep(20)  # let the cameras and the cloud list settle after a start
        while True:
            try:
                await self._face_pass()
            except Exception:  # noqa: BLE001 - keep looking later
                log.exception("rostos: falha inesperada")
                self.face_state.update(state="error", current=None,
                                       message="falha inesperada; tentando de novo daqui a pouco")
            try:
                await asyncio.wait_for(self.face_wake.wait(), FACE_EVERY)
            except TimeoutError:
                pass
            self.face_wake.clear()

    def _face_todo(self, rec: dict, now: float) -> bool:
        ev = self.faces.events.get(rec["key"])
        if not ev:
            return True
        return (ev.get("state") == "error" and int(ev.get("tries", 0)) < FACE_TRIES
                and now - (ev.get("analyzed") or 0) > FACE_RETRY)

    async def _face_videos(self, now: float) -> list[dict]:
        """The "pessoa" videos of the last FACE_SCAN_DAYS, newest first (cloud list, cached)."""
        sns = sorted(self.slug_by_sn)
        start = int((now - FACE_SCAN_DAYS * 86400) * 1000)
        end = int(now * 1000)
        out: dict[str, dict] = {}
        for _ in range(FACE_PAGES):
            recs = await self._list_recordings(sns, end, 60, start_ms=start, labels=REC_TYPES["person"])
            for rec in recs:
                if rec["key"]:
                    out.setdefault(rec["key"], rec)
            if len(recs) < 60:
                break
            end = int(min(r["at"] for r in recs) * 1000) - 1
        return sorted(out.values(), key=lambda r: -r["at"])

    async def _face_pass(self) -> None:
        if not self.faces.enabled:
            self.face_state.update(state="off", message="", pending=0, current=None)
            return
        now = time.time()
        try:
            recs = await self._face_videos(now)
        except R.RecordingError as err:
            self.face_state.update(state="waiting", current=None, message=f"sem a lista de vídeos: {err}")
            return
        except Exception as err:  # noqa: BLE001 - network, cloud
            log.warning("rostos: lista de videos: %s: %s", type(err).__name__, err)
            self.face_state.update(state="waiting", current=None, message="sem acesso à nuvem agora")
            return
        todo = [r for r in recs if self._face_todo(r, now)]
        self.face_state.update(pending=len(todo), checked=now)
        i = 0
        while i < len(todo) and self.faces.enabled:
            if self.user_clips or self._watching():
                why = "um vídeo é aberto no app" if self.user_clips else "alguém assiste ao vivo"
                self.face_state.update(state="paused", current=None, message=f"pausado enquanto {why}")
                await asyncio.sleep(FACE_IDLE_WAIT)
                continue
            rec = todo[i]
            self.face_state.update(state="working", message="",
                                   current={"at": rec["at"], "slug": rec["slug"]})
            if await self._face_video(rec) == "yielded":
                continue
            i += 1
            self.face_state["pending"] = len(todo) - i
        self.face_state.update(state="idle" if self.faces.enabled else "off", current=None,
                               message="", pending=0 if self.faces.enabled else self.face_state["pending"])

    async def _face_video(self, rec: dict) -> str:
        """Look for faces in one recording: "done", "failed" or "yielded" (try again soon)."""
        rid = rec["key"]
        tries = int((self.faces.events.get(rid) or {}).get("tries", 0))
        if not self._clip_files(rid):
            job = self.rec_jobs.get(rid)
            if job and job["state"] in ("queued", "fetching"):
                while (self.rec_jobs.get(rid) or {}).get("state") in ("queued", "fetching"):
                    await asyncio.sleep(1)  # the user is bringing this one already
            else:
                self.rec_jobs[rid] = {"state": "queued", "progress": 0.0}
                await self._fetch_clip(rid, rec, user=False)
            job = self.rec_jobs.get(rid) or {}
            if job.get("state") == "error":
                err = job.get("error") or "falha"
                self.rec_jobs.pop(rid, None)
                gone = "não achou esse vídeo" in err
                self.faces.failed(rid, rec, err, final=gone or tries + 1 >= FACE_TRIES)
                self.faces.save()
                return "failed"
            if not self._clip_files(rid):
                return "yielded"
        try:
            await self._cache_thumb(rid)  # the event's picture, for the person filter later
        except web.HTTPException:
            pass
        files = {lens: REC_DIR / "clips" / f"{rid}_{lens}.mp4" for lens in self._clip_files(rid)}
        t0 = time.monotonic()
        try:
            groups = await asyncio.get_running_loop().run_in_executor(FA.POOL, self.face_analyzer.video, files)
        except Exception as err:  # noqa: BLE001 - a bad file must not stop the others
            log.warning("rostos: análise de %s falhou: %s: %s", rid, type(err).__name__, err)
            self.faces.failed(rid, rec, f"a análise falhou ({type(err).__name__})",
                              final=tries + 1 >= FACE_TRIES)
            self.faces.save()
            return "failed"
        if not self.faces.enabled:
            return "done"  # turned off (or everything deleted) meanwhile: keep nothing
        seen = self.faces.add_video(rid, rec, groups)
        self.faces.save()
        log.info("rostos: %s de %s: %d pessoa(s) em %.0fs", rec["slug"],
                 time.strftime("%d/%m %H:%M", time.localtime(rec["at"])), len(seen), time.monotonic() - t0)
        return "done"

    def _pid(self, request: web.Request) -> str:
        pid = request.match_info["pid"]
        if not FA.PERSON_ID.match(pid) or pid not in self.faces.people:
            raise web.HTTPNotFound(text="pessoa desconhecida")
        return pid

    async def faces_json(self, request: web.Request) -> web.Response:
        store = self.faces
        mine = store.by_person()
        people = [store.person_json(pid, mine.get(pid, [])) for pid in store.people]
        named = sorted((p for p in people if p["name"]), key=lambda p: p["name"].casefold())
        unnamed = sorted((p for p in people if not p["name"]), key=lambda p: -(p["last"] or 0))
        hints = store.suggestions(mine)
        for p in unnamed:
            if p["id"] in hints:
                other, sim = hints[p["id"]]
                p["suggest"] = {"id": other, "name": store.people[other]["name"], "sim": round(sim, 2)}
        events = list(store.events.values())
        return web.json_response({
            "enabled": store.enabled, "status": self.face_state, "people": named + unnamed,
            "videos": {"done": sum(e.get("state") == "done" for e in events),
                       "with_faces": sum(e.get("state") == "done" and e.get("faces", 0) > 0 for e in events),
                       "failed": sum(e.get("state") == "gave_up" for e in events),
                       "days": FACE_SCAN_DAYS},
        })

    async def face_person(self, request: web.Request) -> web.Response:
        pid = self._pid(request)
        store = self.faces
        mine = store.faces_of(pid)
        faces = sorted(({"id": fid, "at": store.faces[fid]["at"], "slug": store.faces[fid].get("slug"),
                         "lens": store.faces[fid].get("lens"), "event": store.faces[fid]["event"],
                         "crop": f"/api/faces/crops/{fid}.jpg"} for fid in mine), key=lambda x: -x["at"])
        others = sorted(({"id": p, "name": v["name"]} for p, v in store.people.items()
                         if p != pid and v.get("name")), key=lambda x: x["name"].casefold())
        return web.json_response({"person": store.person_json(pid, mine), "faces": faces, "others": others})

    async def face_crop(self, request: web.Request) -> web.StreamResponse:
        path = self.faces.crop(request.match_info["fid"])
        if not path:
            raise web.HTTPNotFound()
        return web.FileResponse(path, headers={"Cache-Control": "private, max-age=604800, immutable"})

    async def name_person(self, request: web.Request) -> web.Response:
        pid = self._pid(request)
        body = await self._json_body(request)
        name = body.get("name")
        if not isinstance(name, str):
            raise web.HTTPBadRequest(text="nome inválido")
        name = " ".join(name.split())
        same = next((p for p, v in self.faces.people.items()
                     if p != pid and name and v.get("name", "").casefold() == name.casefold()), None)
        if same:
            if body.get("merge") is not True:
                return web.json_response({"error": f"Já existe {self.faces.people[same]['name']}.",
                                          "same": same}, status=409)
            self.faces.merge(pid, same)
            self.faces.save()
            return web.json_response({"id": same})
        try:
            self.faces.rename(pid, name)
        except FA.FaceError as err:
            raise web.HTTPBadRequest(text=str(err)) from None
        self.faces.save()
        return web.json_response({"id": pid})

    async def merge_person(self, request: web.Request) -> web.Response:
        pid = self._pid(request)
        into = (await self._json_body(request)).get("into")
        if not isinstance(into, str) or into not in self.faces.people or into == pid:
            raise web.HTTPBadRequest(text="escolha outra pessoa")
        self.faces.merge(pid, into)
        self.faces.save()
        return web.json_response({"id": into})

    async def delete_person(self, request: web.Request) -> web.Response:
        pid = self._pid(request)
        n = self.faces.delete_person(pid)
        self.faces.save()
        log.info("rostos: pessoa apagada (%d rostos)", n)
        return web.json_response({"deleted": n})

    async def detach_face(self, request: web.Request) -> web.Response:
        fid = request.match_info["fid"]
        if not FA.FACE_ID.match(fid) or fid not in self.faces.faces:
            raise web.HTTPNotFound(text="rosto desconhecido")
        pid = self.faces.detach(fid)
        self.faces.save()
        return web.json_response({"id": pid})

    async def face_settings(self, request: web.Request) -> web.Response:
        enabled = (await self._json_body(request)).get("enabled")
        if not isinstance(enabled, bool):
            raise web.HTTPBadRequest(text="enabled: true ou false")
        self.faces.enabled = enabled
        self.faces.save()
        self.face_state.update(state="starting" if enabled else "off", current=None, message="")
        self.face_wake.set()
        return web.json_response({"enabled": enabled})

    async def face_scan(self, request: web.Request) -> web.Response:
        self.face_wake.set()
        return web.json_response({"ok": True})

    async def delete_faces(self, request: web.Request) -> web.Response:
        self.faces.delete_all()
        self.faces.enabled = False
        self.faces.save()
        self.face_state.update(state="off", current=None, message="", pending=0)
        log.info("rostos: todos apagados; reconhecimento desligado")
        return web.json_response({"enabled": False})

    # --- WebRTC (WHEP) through the app's own origin ---
    async def whep_offer(self, request: web.Request) -> web.Response:
        path = request.match_info["path"]
        if path not in self.paths:
            raise web.HTTPNotFound()
        offer = await request.text()
        if not offer.startswith("v=0") or len(offer) > 64 * 1024:
            raise web.HTTPBadRequest(text="oferta SDP invalida")
        try:
            async with self.http.post(f"{WHEP_UPSTREAM}/{path}/whep", data=offer,
                                      headers={"Content-Type": "application/sdp"}) as r:
                answer = await r.text()
                location = r.headers.get("Location", "")
                status = r.status
        except (aiohttp.ClientError, TimeoutError) as err:
            return web.Response(status=502, text=f"MediaMTX indisponivel: {err}")
        if status != 201:
            return web.Response(status=status if status >= 400 else 502, text=answer)
        session = location.rstrip("/").rsplit("/", 1)[-1] or str(time.time_ns())
        self.whep_sessions[session] = location
        answer = add_candidates(answer, browser_reachable_ip(request))
        return web.Response(status=201, text=answer, content_type="application/sdp",
                            headers={"Location": f"/api/webrtc/{path}/{session}"})

    async def whep_delete(self, request: web.Request) -> web.Response:
        location = self.whep_sessions.pop(request.match_info["session"], None)
        if location:
            url = location if location.startswith("http") else WHEP_UPSTREAM + location
            try:
                async with self.http.delete(url) as r:
                    await r.read()
            except (aiohttp.ClientError, TimeoutError):
                pass
        return web.Response(status=200)

    # --- container-internal ---
    async def raw_control(self, request: web.Request) -> web.Response:
        """Send one AppControl payload as-is (used to check a setting before listing it)."""
        slug = request.match_info["slug"]
        target = self.station_target if slug == "homestation" else self.cameras.get(slug)
        if target is None:
            raise web.HTTPNotFound()
        payload = await request.json()
        try:
            async with self.control._lock:
                reply = await self.control._request(target, payload)
        except (ControlUnavailable, ControlNotApplied) as err:
            return web.json_response({"error": str(err)}, status=503)
        if reply.get("result", True) is not False and reply.get("payload"):
            self.control._device_state.setdefault(target.camera_sn, {}).update(reply["payload"])
        return web.json_response({k: reply.get(k) for k in ("result", "code", "msg", "payload")})

    async def wake(self, request: web.Request) -> web.Response:
        rec = self.records.get(request.match_info["slug"])
        if rec is None:
            raise web.HTTPNotFound()
        client = self.control.client
        deadline = time.monotonic() + 10
        while (client is None or not client.connected.is_set()) and time.monotonic() < deadline:
            await asyncio.sleep(0.25)
            client = self.control.client
        if client is None or not client.connected.is_set():
            return web.Response(status=503, text="MQTT desconectado")
        for sn, pid, key in rec["wake"]:
            if sn and pid and key:
                await asyncio.to_thread(client.publish_wake, sn, pid, key)
        await asyncio.sleep(1.5)
        return web.Response(text="ok")


def browser_reachable_ip(request: web.Request) -> str | None:
    """The address the browser used to reach the app also reaches the media
    port (Docker publishes both), so offer that one as an ICE candidate."""
    host = request.host or ""
    if host.startswith("["):
        name = host[1:host.find("]")]
    else:
        name = host.rsplit(":", 1)[0] if host.count(":") == 1 else host
    if name in ("localhost", ""):
        return "127.0.0.1"
    try:
        ip = ipaddress.ip_address(name)
    except ValueError:
        return None
    return str(ip) if ip.version == 4 else None


def add_candidates(sdp: str, ip: str | None) -> str:
    if not ip:
        return sdp
    port = C.WEBRTC_ICE_PORT
    extra = [f"a=candidate:91 1 udp 2130706431 {ip} {port} typ host",
             f"a=candidate:92 1 tcp 1671430143 {ip} {port} typ host tcptype passive"]
    out, added = [], False
    for line in sdp.splitlines():
        if line.startswith("m="):
            added = False
        if not added and (line.startswith("a=candidate:") or line.startswith("a=end-of-candidates")):
            out.extend(extra)
            added = True
        out.append(line)
    return "\r\n".join(out) + "\r\n"
