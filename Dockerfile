FROM bluenviron/mediamtx:latest AS mediamtx

FROM python:3.13-slim

RUN apt-get update \
 && apt-get install -y --no-install-recommends ffmpeg git ca-certificates \
 && rm -rf /var/lib/apt/lists/*

# Third-party code is fetched at a pinned commit for local use, not bundled:
#  - al-wi/baseus-camera-bridge (MIT): Baseus cloud login, MQTT wake and controls,
#    motion events, XM video framing
#  - gazirov/baseus-security-ha (no license file): internet P2P (PPCS) transport
ARG ALWI_REPO=https://github.com/al-wi/baseus-camera-bridge.git
ARG ALWI_REF=d38b1e317235442a966137adf4244a626dbe22d1
ARG GAZ_REPO=https://github.com/gazirov/baseus-security-ha.git
ARG GAZ_REF=42d19f1b1bd3eb08b170fa5ac08292d2894ee13d
RUN git clone --quiet "$ALWI_REPO" /opt/alwi && git -C /opt/alwi checkout --quiet "$ALWI_REF" \
 && git clone --quiet "$GAZ_REPO" /opt/gaz && git -C /opt/gaz checkout --quiet "$GAZ_REF" \
 && rm -rf /opt/alwi/.git /opt/gaz/.git

RUN pip install --no-cache-dir --root-user-action=ignore --disable-pip-version-check \
      "requests>=2.31" "pycryptodome>=3.20" "paho-mqtt>=2.1,<3" "cryptography>=44,<47" \
      "aiohttp>=3.10,<4"

# Face recognition runs here on the PC, never in a cloud: OpenCV plus two
# models of the OpenCV Zoo (YuNet, MIT; SFace, Apache-2.0), fetched at a pinned
# commit and checked by SHA-256 (tools/fetch_models.py).
RUN pip install --no-cache-dir --root-user-action=ignore --disable-pip-version-check \
      "opencv-python-headless>=4.10,<5" "numpy>=2,<3"
COPY tools/fetch_models.py /tmp/fetch_models.py
RUN python /tmp/fetch_models.py /opt/models && rm /tmp/fetch_models.py

COPY --from=mediamtx /mediamtx /usr/local/bin/mediamtx

ENV PYTHONPATH=/app:/opt/alwi/baseus_camera_bridge/src:/opt/gaz \
    PYTHONUNBUFFERED=1
WORKDIR /app
COPY bridge /app/bridge

EXPOSE 8080/tcp 8554/tcp 8888/tcp 8189/udp 8189/tcp
CMD ["python", "-m", "bridge.serve"]
