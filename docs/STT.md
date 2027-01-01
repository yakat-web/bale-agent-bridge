# Local Persian voice transcription (Telegram TinyASR)

Owner voice messages are transcribed **locally and offline** with Telegram's
open-source TinyASR engine instead of a slow cloud transcriber.
`agent/bale_stt.py <audio-file> [--lang fa]` accepts anything ffmpeg reads
(opus/ogg/mp3/wav…), prints the transcript on stdout, errors on stderr with a
non-zero exit code. Rule: always try the local transcriber first; fall back to
a cloud one only if it errors.

Benchmark (reference deployment, 2026-12-30): a real 14.1 s Persian voice
message transcribed in 1.33–1.37 s end-to-end (ffmpeg conversion + model load
+ transcription), coherent Persian output — roughly 10× faster than real time.

## Layout

`agent/bale_stt.py` expects a `stt/` directory beside it (override with
`BALE_STT_DIR`) containing:

- `transcribe` — the TinyASR CLI binary (C wrapper over its C API),
- `en-fa.tzf` — Persian model pack (~35 MB),
- `silero_vad.onnx` — Silero voice-activity model.

The binary and models are **not in this repo** (large, fetched/built
separately; `stt/` is gitignored). Build from
[dkaraush/tinyasr](https://github.com/dkaraush/tinyasr) — review the source
before building, as with any third-party code you compile and run. In the
reference deployment Rust was installed user-locally (no system changes) and
the build was explicitly approved by the owner after a security warning.

Requires `ffmpeg` on PATH for audio conversion to 16 kHz mono WAV.
