"""Entry point: read the cameras from the Baseus cloud, then run MediaMTX and
the camera app side by side.

Each camera lens becomes an on-demand MediaMTX path: when a player (VLC, the
app) opens it, MediaMTX starts ``python -m bridge.stream <camera> <lens>``,
which connects to the HomeStation over P2P and publishes video and audio.
"""
from __future__ import annotations

import asyncio
import json
import os
import signal
import sys
import time

from . import account as A
from . import common as C
from .stream import path_name

log = C.setup_logging("serve")


def _discover_with(acc: dict, attempts: int):
    cloud = A.make_cloud(acc)
    for attempt in range(1, attempts + 1):
        try:
            records, stations, cameras = A.read_cameras(cloud)
            return records, stations, cameras, cloud
        except Exception as err:  # noqa: BLE001 - network/cloud hiccups
            log.warning("leitura da nuvem falhou (%d/%d): %s", attempt, attempts, err)
            if attempt < attempts:
                time.sleep(10 * attempt)
    return None


def discover():
    acc = A.active()
    main = acc["id"] == A.MAIN
    log.info("conta da nuvem: %s%s", A.masked(acc["account"]), " (principal)" if main else "")
    found = _discover_with(acc, 5 if main else 2)
    if not main and (found is None or not found[0]) and A.main_account():
        # Never stay down on an account that stopped working: the app would be
        # unreachable, and with it the way to switch back.
        log.warning("a conta escolhida nao funcionou; voltando para a conta principal")
        A.set_active(A.MAIN, f"Não deu para usar a conta {A.masked(acc['account'])} quando o "
                             "serviço reiniciou, então o PC voltou para a conta principal.")
        found = _discover_with(A.main_account(), 5)
    if found is None:
        raise SystemExit("nao foi possivel ler a lista de cameras da nuvem Baseus")
    return found


RESTART = 75  # the app switched accounts: start over with the new one


def mediamtx_config(slugs: list[str]) -> str:
    user = os.environ.get("RTSP_USER", "")
    password = os.environ.get("RTSP_PASS", "")
    reader = (f"  - user: {json.dumps(user)}\n    pass: {json.dumps(password)}\n"
              if user and password else "  - user: any\n    pass:\n")
    lines = [
        "logLevel: info",
        "api: no",
        "metrics: no",
        "rtsp: yes",
        f"rtspAddress: :{C.RTSP_PORT}",
        # TCP only: works through Docker Desktop's port publishing.
        "rtspTransports: [tcp]",
        "rtmp: no",
        "hls: yes",
        f"hlsAddress: :{C.HLS_PORT}",
        # WebRTC for the app: signalling stays inside the container (the app
        # proxies it), media goes out on one published port, UDP or TCP.
        "webrtc: yes",
        f"webrtcAddress: 127.0.0.1:{C.WEBRTC_PORT}",
        f"webrtcLocalUDPAddress: :{C.WEBRTC_ICE_PORT}",
        f"webrtcLocalTCPAddress: :{C.WEBRTC_ICE_PORT}",
        "webrtcAdditionalHosts: []",
        "moq: no",
        "srt: no",
        "authInternalUsers:",
        # Only the bridge inside the container may publish.
        "  - user: any",
        "    pass:",
        "    ips: ['127.0.0.1', '::1']",
        "    permissions:",
        "      - action: publish",
        "      - action: read",
        reader.rstrip("\n"),
        "    ips: []",
        "    permissions:",
        "      - action: read",
        "paths:",
    ]
    for slug in slugs:
        for lens in C.LENSES:
            lines += [
                f"  {path_name(slug, lens)}:",
                f"    runOnDemand: python -m bridge.stream {slug} {lens}",
                "    runOnDemandRestart: yes",
                f"    runOnDemandStartTimeout: {int(C.CONNECT_TIMEOUT) + 25}s",
                f"    runOnDemandCloseAfter: {C.CLOSE_AFTER}",
            ]
    return "\n".join(lines) + "\n"


async def supervise(records, stations, cameras, cloud) -> int:
    from .app import App  # aiohttp is only needed here

    mediamtx = await asyncio.create_subprocess_exec("mediamtx", str(C.MEDIAMTX_CFG))
    app = App(records, stations, cameras, cloud)
    runner = await app.start()
    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGTERM, signal.SIGINT):
        loop.add_signal_handler(sig, stop.set)
    stopper = asyncio.create_task(stop.wait())
    ended = asyncio.create_task(mediamtx.wait())
    switch = asyncio.create_task(app.restart.wait())
    await asyncio.wait({stopper, ended, switch}, return_when=asyncio.FIRST_COMPLETED)
    if ended.done():
        log.error("MediaMTX terminou (codigo %s)", mediamtx.returncode)
    else:
        mediamtx.terminate()
        try:
            await asyncio.wait_for(mediamtx.wait(), 10)
        except TimeoutError:
            mediamtx.kill()
    await app.stop(runner)
    if stop.is_set():
        return 0
    return RESTART if switch.done() else 1


def main() -> None:
    records, stations, cameras, cloud = discover()
    if not records:
        raise SystemExit("nenhuma camera com acesso P2P encontrada na conta")
    C.write_private(C.CAMERAS_FILE, json.dumps(records))
    C.write_private(C.MEDIAMTX_CFG, mediamtx_config(list(records)))
    auth = "com usuario/senha" if os.environ.get("RTSP_USER") else "sem senha"
    log.info("%d camera(s) prontas (%s):", len(records), auth)
    for slug, rec in records.items():
        for lens in C.LENSES:
            p = path_name(slug, lens)
            label = rec["name"] + (" (zoom)" if lens else " (aberta)")
            log.info("   rtsp://<IP-do-PC>:%d/%-20s %s", C.RTSP_PORT, p, label)
    code = asyncio.run(supervise(records, stations, cameras, cloud))
    if code == RESTART:
        # Start over in place (same container, same process id): the cameras,
        # their keys and the MQTT link all come from the account.
        log.info("reiniciando com a outra conta")
        sys.stdout.flush()
        os.execv(sys.executable, [sys.executable, "-m", "bridge.serve"])
    raise SystemExit(code)


if __name__ == "__main__":
    main()
