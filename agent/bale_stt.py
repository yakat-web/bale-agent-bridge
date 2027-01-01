#!/usr/bin/env python3
"""Local Persian speech-to-text via Telegram TinyASR (see docs/STT.md).

Usage: bale-stt.py <audio-file> [--lang fa]
Accepts opus/ogg/mp3/wav/etc (anything ffmpeg reads). Prints transcript.
"""
import argparse
import json
import subprocess
import sys
import tempfile
from pathlib import Path

import os
STT = Path(os.environ.get("BALE_STT_DIR", Path(__file__).resolve().parent / "stt"))


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("audio")
    ap.add_argument("--lang", default="fa")
    args = ap.parse_args()

    src = Path(args.audio)
    if not src.is_file():
        print(f"no such file: {src}", file=sys.stderr)
        return 1
    with tempfile.NamedTemporaryFile(suffix=".wav", delete=False) as tmp:
        wav = tmp.name
    try:
        r = subprocess.run(
            ["ffmpeg", "-v", "error", "-y", "-i", str(src),
             "-ac", "1", "-ar", "16000", "-c:a", "pcm_s16le", wav],
            capture_output=True, text=True, timeout=120)
        if r.returncode != 0:
            print(f"ffmpeg failed: {r.stderr.strip()[:500]}", file=sys.stderr)
            return 1
        r = subprocess.run(
            [str(STT / "transcribe"), str(STT / "en-fa.tzf"),
             str(STT / "silero_vad.onnx"), args.lang, wav],
            capture_output=True, text=True, timeout=600)
        if r.returncode != 0:
            print(f"transcribe failed: {r.stderr.strip()[:500]}", file=sys.stderr)
            return 1
    finally:
        Path(wav).unlink(missing_ok=True)

    words = []
    for line in r.stdout.splitlines():
        line = line.strip()
        if not line:
            continue
        for piece in json.loads(line):
            text = (piece.get("text") or "").strip()
            if text:
                words.append(text)
    print(" ".join(words))
    return 0


if __name__ == "__main__":
    sys.exit(main())
