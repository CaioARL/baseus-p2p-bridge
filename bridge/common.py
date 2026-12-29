"""Shared settings, paths and the cloud client."""
from __future__ import annotations

import json
import logging
import os
import stat
import sys
from pathlib import Path

from baseus_bridge.cloud import BaseusCloud  # al-wi/baseus-camera-bridge (MIT)

DATA_DIR = Path(os.environ.get("BRIDGE_DATA_DIR", "/data"))
RUN_DIR = Path(os.environ.get("BRIDGE_RUN_DIR", "/run/baseus"))
SESSION_FILE = DATA_DIR / "cloud_session.json"
CAMERAS_FILE = RUN_DIR / "cameras.json"
MEDIAMTX_CFG = RUN_DIR / "mediamtx.yml"

RTSP_PORT = int(os.environ.get("RTSP_PORT", "8554"))
HLS_PORT = int(os.environ.get("HLS_PORT", "8888"))
APP_PORT = int(os.environ.get("APP_PORT", "8080"))
# https copy of the app, for phones' microphones (0 turns it off); the
# certificate names the PC addresses listed in HTTPS_HOSTS (comma-separated)
HTTPS_PORT = int(os.environ.get("HTTPS_PORT", "8443"))
HTTPS_HOSTS = [h.strip() for h in os.environ.get("HTTPS_HOSTS", "").split(",") if h.strip()]
WEBRTC_PORT = 8889         # WebRTC signalling, only reached through the app
WEBRTC_ICE_PORT = int(os.environ.get("WEBRTC_ICE_PORT", "8189"))
AUDIO = os.environ.get("AUDIO", "1") not in ("0", "false", "no")
# streamType sent to the HomeStation: 1 was verified on this setup (2560x1440).
STREAM_TYPE = 0 if os.environ.get("STREAM_QUALITY", "sd").lower() == "hd" else 1
CLOSE_AFTER = os.environ.get("CLOSE_AFTER", "10s")  # seconds a camera stays awake after the last viewer
# Lenses to publish: 0 = wide (<camera>), 1 = zoom (<camera>-zoom). DUAL_LENS=0 for single-lens cameras.
LENSES = (0, 1) if os.environ.get("DUAL_LENS", "1") not in ("0", "false", "no") else (0,)
STALL_SECONDS = float(os.environ.get("STALL_SECONDS", "15"))
CONNECT_TIMEOUT = float(os.environ.get("CONNECT_TIMEOUT", "30"))


def setup_logging(name: str) -> logging.Logger:
    level = os.environ.get("LOG_LEVEL", "INFO").upper()
    logging.basicConfig(stream=sys.stdout, level=getattr(logging, level, logging.INFO),
                        format=f"%(asctime)s [{name}] %(levelname)s %(message)s")
    for noisy in ("urllib3", "paho", "baseus_s1"):
        logging.getLogger(noisy).setLevel(logging.WARNING)
    return logging.getLogger(name)


def cloud() -> BaseusCloud:
    """Cloud client of the account in use, reusing its stored token (avoids app logouts)."""
    from . import account  # account imports this module
    return account.make_cloud(account.active())


def write_private(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(text)
    os.chmod(tmp, stat.S_IRUSR | stat.S_IWUSR)
    os.replace(tmp, path)


def load_cameras() -> dict:
    return json.loads(CAMERAS_FILE.read_text())
