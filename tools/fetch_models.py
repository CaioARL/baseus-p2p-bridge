"""Download the face models at image build time and check their SHA-256.

Both come from the OpenCV Zoo (github.com/opencv/opencv_zoo) at a pinned commit:
  - YuNet (MIT): finds faces and five landmarks (eyes, nose, mouth corners)
  - SFace (Apache-2.0): a 128-number signature per face, compared by cosine
Their licenses are kept next to them.

    python fetch_models.py /opt/models
"""
import hashlib
import sys
import urllib.request
from pathlib import Path

ZOO = "https://github.com/opencv/opencv_zoo/raw/48b10fa505aeb51fbd127fc60a5c660040e823b7/models"
FILES = {
    "face_detection_yunet/face_detection_yunet_2023mar.onnx":
        ("yunet.onnx", "8f2383e4dd3cfbb4553ea8718107fc0423210dc964f9f4280604804ed2552fa4"),
    "face_detection_yunet/LICENSE":
        ("LICENSE-yunet", "c83b8120c50ccbd4c4f96edf53141bdd566ebb8f8e9227e415326aa1b1aba958"),
    "face_recognition_sface/face_recognition_sface_2021dec.onnx":
        ("sface.onnx", "0ba9fbfa01b5270c96627c4ef784da859931e02f04419c829e83484087c34e79"),
    "face_recognition_sface/LICENSE":
        ("LICENSE-sface", "cfc7749b96f63bd31c3c42b5c471bf756814053e847c10f3eb003417bc523d30"),
}


def main(out: Path) -> None:
    out.mkdir(parents=True, exist_ok=True)
    for src, (name, digest) in FILES.items():
        with urllib.request.urlopen(f"{ZOO}/{src}", timeout=300) as resp:
            data = resp.read()
        got = hashlib.sha256(data).hexdigest()
        if got != digest:
            sys.exit(f"{src}: SHA-256 {got}, esperado {digest}")
        (out / name).write_bytes(data)
        print(f"{name}: {len(data)} bytes, ok")


if __name__ == "__main__":
    main(Path(sys.argv[1]))
