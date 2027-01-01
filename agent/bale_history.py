#!/usr/bin/env python3
"""Per-chat conversation history for the Bale bridge.

Each wake of the bale-inbox hook is a fresh agent with no memory of the
previous Bale messages. This store keeps the last turns per chat so a
follow-up message ("همون رو ادامه بده") has context.

Usage:
  bale-history.py show --chat-id <id> [--limit 20]
  bale-history.py add --chat-id <id> --role user|assistant [--name <name>] --text-file <utf8 file>
"""
import argparse
import json
import os
import time
from pathlib import Path

BASE = Path(os.environ.get("BALE_HISTORY_DIR", Path(__file__).resolve().parent / "history"))
MAX_LINES = 200
MAX_TEXT = 4000


def path_for(chat_id: str) -> Path:
    safe = "".join(c for c in str(chat_id) if c.isdigit() or c == "-")
    if not safe:
        raise SystemExit("invalid chat id")
    return BASE / f"{safe}.jsonl"


def show(chat_id: str, limit: int) -> None:
    p = path_for(chat_id)
    if not p.exists():
        print("(no history for this chat yet)")
        return
    lines = p.read_text(encoding="utf-8").splitlines()[-limit:]
    for line in lines:
        try:
            item = json.loads(line)
        except json.JSONDecodeError:
            continue
        who = item.get("name") or item.get("role", "?")
        print(f"[{who}] {item.get('text', '')}")


def add(chat_id: str, role: str, name: str, text_file: str, media_type: str = '', media_file: str = '', caption: str = '') -> None:
    text = Path(text_file).read_text(encoding="utf-8").strip()[:MAX_TEXT]
    if not text:
        return
    BASE.mkdir(parents=True, exist_ok=True)
    os.chmod(BASE, 0o700)
    p = path_for(chat_id)
    entry = {"ts": int(time.time()), "role": role, "name": name, "text": text}
    if media_type:
        entry["media"] = {"type": media_type, "file": media_file, "caption": caption}
    with p.open("a", encoding="utf-8") as f:
        f.write(json.dumps(entry, ensure_ascii=False) + "\n")
    os.chmod(p, 0o600)
    lines = p.read_text(encoding="utf-8").splitlines()
    if len(lines) > MAX_LINES:
        p.write_text("\n".join(lines[-MAX_LINES:]) + "\n", encoding="utf-8")
        os.chmod(p, 0o600)


def main() -> None:
    ap = argparse.ArgumentParser()
    sub = ap.add_subparsers(dest="cmd", required=True)
    s = sub.add_parser("show")
    s.add_argument("--chat-id", required=True)
    s.add_argument("--limit", type=int, default=20)
    a = sub.add_parser("add")
    a.add_argument("--chat-id", required=True)
    a.add_argument("--role", choices=["user", "assistant"], required=True)
    a.add_argument("--name", default="")
    a.add_argument("--text-file", required=True)
    a.add_argument("--media-type", default="")
    a.add_argument("--media-file", default="")
    a.add_argument("--caption", default="")
    args = ap.parse_args()
    if args.cmd == "show":
        show(args.chat_id, args.limit)
    else:
        add(args.chat_id, args.role, args.name, args.text_file, args.media_type, args.media_file, args.caption)


if __name__ == "__main__":
    main()
