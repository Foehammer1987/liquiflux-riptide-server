"""Build step: fetch InsightFace buffalo_l and keep only the two models the scanner uses,
refusing anything whose sha256 isn't the one pinned here."""

import hashlib
import sys
import urllib.request
import zipfile
from pathlib import Path

URL = "https://github.com/deepinsight/insightface/releases/download/v0.7/buffalo_l.zip"
ZIP_SHA = "80ffe37d8a5940d59a7384c201a2a38d4741f2f3c51eef46ebb28218a7b0ca2f"
MODELS = {
    "det_10g.onnx": "5838f7fe053675b1c7a08b633df49e7af5495cee0493c7dcf6697200b85b5b91",
    "w600k_r50.onnx": "4c06341c33c2ca1f86781dab0e829f88ad5b64be9fba56e56bc9ebdefc619e43",
}


def sha(p: Path) -> str:
    h = hashlib.sha256()
    with p.open("rb") as f:
        for b in iter(lambda: f.read(1 << 20), b""):
            h.update(b)
    return h.hexdigest()


def main(out: str) -> None:
    dest = Path(out)
    dest.mkdir(parents=True, exist_ok=True)
    z = dest / "buffalo_l.zip"
    with urllib.request.urlopen(URL, timeout=300) as r, z.open("wb") as f:
        while b := r.read(1 << 20):
            f.write(b)
    if sha(z) != ZIP_SHA:
        sys.exit(f"buffalo_l.zip sha256 mismatch: {sha(z)}")
    with zipfile.ZipFile(z) as zf:
        for name, want in MODELS.items():
            (dest / name).write_bytes(zf.read(name))
            if sha(dest / name) != want:
                sys.exit(f"{name} sha256 mismatch")
    z.unlink()
    print("models ok")


if __name__ == "__main__":
    main(sys.argv[1])
