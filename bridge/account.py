"""The Baseus accounts this PC can use, and which one it uses.

The account in .env is the main one, and its password stays in .env. Accounts
added in the app (typically a second account the HomeStation is shared with,
so the phone app keeps its own session) live in /data/accounts.json, readable
only by the container's user. Each account has its own saved cloud session, so
switching back and forth reuses it instead of logging in again: a login ends
the session of whatever else is using that account, like the phone app.

The account in use is read once, when the service starts: switching saves the
choice and restarts the service (see serve.py).
"""
from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import time
from pathlib import Path

from baseus_bridge.cloud import BaseusCloud, CloudError  # al-wi (MIT)

from . import common as C

log = logging.getLogger("account")

ACCOUNTS_FILE = C.DATA_DIR / "accounts.json"
SESSIONS_DIR = C.DATA_DIR / "sessions"
MAIN = "main"
REGIONS = ("AUTO", "US", "EU", "AU")
EMAIL = re.compile(r"^[^@\s]{1,64}@[^@\s]+\.[^@\s]{2,}$")
SESSION_ENDED = 100401  # "Please log in": another client logged in to the account


class AccountError(RuntimeError):
    """Something the person can act on, already worded for the app."""


def account_id(email: str) -> str:
    return hashlib.sha256(email.strip().lower().encode()).hexdigest()[:12]


def masked(email: str) -> str:
    """name@mail.com -> na…me@mail.com: enough to tell accounts apart."""
    local, _, domain = email.strip().partition("@")
    local = local[:1] + "…" if len(local) <= 4 else local[:2] + "…" + local[-2:]
    return f"{local}@{domain}" if domain else local


def main_account() -> dict | None:
    email = os.environ.get("BASEUS_ACCOUNT", "").strip()
    password = os.environ.get("BASEUS_PASSWORD", "")
    if not email or not password:
        return None
    return {"id": MAIN, "account": email, "password": password,
            "region": os.environ.get("BASEUS_REGION", "AUTO").upper(),
            "country_code": os.environ.get("BASEUS_COUNTRYCODE", "55")}


def _read() -> dict:
    try:
        raw = json.loads(ACCOUNTS_FILE.read_text())
    except (OSError, ValueError):
        raw = {}
    accounts = [a for a in raw.get("accounts") or []
                if isinstance(a, dict) and a.get("id") and a.get("account") and a.get("password")]
    return {"active": raw.get("active") or MAIN, "accounts": accounts,
            "notice": raw.get("notice") or ""}


def _write(state: dict) -> None:
    C.write_private(ACCOUNTS_FILE, json.dumps(state))


def all_accounts() -> list[dict]:
    main = main_account()
    return ([main] if main else []) + _read()["accounts"]


def find(acc_id: str) -> dict | None:
    return next((a for a in all_accounts() if a["id"] == acc_id), None)


def active() -> dict:
    state = _read()
    acc = find(state["active"]) or main_account() or next(iter(state["accounts"]), None)
    if acc is None:
        raise SystemExit("BASEUS_ACCOUNT e BASEUS_PASSWORD precisam estar no .env")
    return acc


def notice() -> str:
    """Why the service is not on the account that was chosen, if it is not."""
    return _read()["notice"]


def session_path(acc: dict) -> Path:
    # The main account keeps the file it always had.
    return C.SESSION_FILE if acc["id"] == MAIN else SESSIONS_DIR / f"{acc['id']}.json"


def make_cloud(acc: dict) -> BaseusCloud:
    return BaseusCloud(acc["account"], acc["password"], acc.get("region") or "AUTO",
                       acc.get("country_code") or "55", session_path=session_path(acc))


def remember(acc: dict) -> None:
    """Add, or update the password of, an account added in the app."""
    state = _read()
    keep = {k: acc[k] for k in ("id", "account", "password", "region", "country_code")}
    state["accounts"] = ([a for a in state["accounts"] if a["id"] != acc["id"]]
                         + [{**keep, "added": int(time.time())}])
    _write(state)


def set_active(acc_id: str, why: str = "") -> None:
    state = _read()
    state["active"] = acc_id
    state["notice"] = why
    _write(state)


def drop_session(acc_id: str) -> None:
    if acc_id != MAIN:
        (SESSIONS_DIR / f"{acc_id}.json").unlink(missing_ok=True)


def forget(acc_id: str) -> None:
    state = _read()
    state["accounts"] = [a for a in state["accounts"] if a["id"] != acc_id]
    _write(state)
    drop_session(acc_id)


def public(acc: dict, active_id: str) -> dict:
    """What the app may show: never the password, and the address shortened."""
    return {"id": acc["id"], "email": masked(acc["account"]), "main": acc["id"] == MAIN,
            "active": acc["id"] == active_id, "region": acc.get("region") or "AUTO"}


def read_cameras(cloud: BaseusCloud) -> tuple[dict, list, list]:
    """The cameras the account sees, each with what P2P needs to reach it."""
    stations, cameras = cloud.discover()
    raw = (cloud.raw_device_list().get("payload") or {}).get("device_list") or []
    platform = {}
    for dev in raw:
        platform[dev.get("device_sn")] = ((dev.get("device_extend") or {}).get("platform")) or {}
    by_sn = {s.sn: s for s in stations}

    records = {}
    for cam in cameras:
        plat = platform.get(cam.device_sn) or {}
        if not (plat.get("device_did") and plat.get("service_string") and plat.get("p2p_password")):
            log.warning("camera %s sem dados P2P na nuvem; ignorada", cam.name)
            continue
        st = by_sn.get(cam.device_sn)
        records[cam.slug] = {
            "name": cam.name, "slug": cam.slug, "model": cam.model,
            "channel": cam.channel, "camera_sn": cam.camera_sn,
            "station_sn": cam.device_sn, "homebase_child": cam.is_homebase_child,
            "did": plat["device_did"], "service_string": plat["service_string"],
            "p2p_password": plat["p2p_password"],
            "wake": [[cam.camera_sn, cam.product_id, cam.wake_key]]
                    + ([[st.sn, st.product_id, st.wake_key]] if st else []),
        }
    return records, stations, cameras


def check(acc: dict, login: bool) -> dict:
    """Open the account and make sure it reaches the cameras; returns them.

    ``login`` asks for a new session (an account just typed in); otherwise its
    saved session is used, and the cloud client logs in only if it was ended.
    """
    cloud = make_cloud(acc)
    try:
        if login:
            cloud.login()
        records, _, _ = read_cameras(cloud)
    except CloudError as err:
        raise AccountError(login_message(err)) from None
    except OSError as err:  # requests' errors are OSErrors: no network, timeout
        log.warning("conta: sem resposta da nuvem: %s", type(err).__name__)
        raise AccountError("A nuvem Baseus não respondeu. Tente de novo em instantes.") from None
    if not records:
        raise AccountError(
            "Essa conta entrou, mas não vê nenhuma câmera. No app Baseus da conta principal, "
            "compartilhe a HomeStation com ela e tente de novo.")
    return records


def login_message(err: Exception) -> str:
    text = str(err)
    if text.startswith("login failed:"):
        why = text.removeprefix("login failed:").split(" (check", 1)[0].strip()
        return (f"A Baseus recusou o login ({why}). Confira o e-mail, a senha e a região."
                if why and why != "unknown error" else
                "A Baseus recusou o login. Confira o e-mail, a senha e a região.")
    if "another client" in text:
        return "O app do celular está com a sessão desta conta e o PC acabou de tentar entrar. Espere 15 minutos e tente de novo."
    log.warning("conta: %s", text[:200])
    return "A nuvem Baseus não aceitou o pedido agora. Tente de novo em instantes."


def session_state(cloud: BaseusCloud, sns: list[str]) -> str:
    """'active', 'ended' (someone else logged in to the account) or 'error'.

    Asks for one event with the saved token only: never logs in.
    """
    cloud._load_session()  # a newer token saved by another process, if any
    if not cloud.token:
        return "ended"
    now = int(time.time() * 1000)
    try:
        resp = cloud._xm_post("GetEventList", {
            "size": 1, "read_all": False, "devices": sns, "start_time": now - 86400 * 1000,
            "end_time": now, "sort": 0, "filters": {"label": [], "event": [], "face_id": []}})
    except OSError:
        return "error"
    code = resp.get("code")
    if code == SESSION_ENDED:
        return "ended"
    return "active" if code in (0, None) and resp.get("result") is not False else "error"
