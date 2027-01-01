#!/usr/bin/env python3
"""Pending owner approvals for complex/high-access Bale group tasks.

Usage:
  bale-approvals.py create --chat-id <group id> --requester <name> \
      --task-file <utf8 file> [--access <short label>]
  bale-approvals.py get --id <approval id>
  bale-approvals.py resolve --id <approval id> --decision approve|reject

create prints JSON with the approval id; callback_data for the buttons is
"appr:<id>:approve" / "appr:<id>:reject". Approvals expire after 24h and
resolve exactly once. Only the owner's callback may resolve one; that check
is the caller's job (is_owner on the queued callback item).
"""
import argparse
import json
import os
import secrets
import sys
import time
from pathlib import Path

BASE = Path(__file__).resolve().parent
STORE = Path(os.environ.get("BALE_APPROVALS_FILE", BASE / "approvals.json"))
TTL = 24 * 3600


def load():
    if STORE.exists():
        try:
            return json.loads(STORE.read_text(encoding="utf-8"))
        except json.JSONDecodeError:
            return {}
    return {}


def save(data):
    STORE.parent.mkdir(parents=True, exist_ok=True)
    tmp = STORE.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=1), encoding="utf-8")
    os.chmod(tmp, 0o600)
    tmp.replace(STORE)


def prune(data):
    now = time.time()
    return {k: v for k, v in data.items()
            if v.get("status") == "pending" and now - v.get("created_at", 0) < TTL
            or now - v.get("created_at", 0) < TTL}


def main():
    ap = argparse.ArgumentParser()
    sub = ap.add_subparsers(dest="cmd", required=True)
    c = sub.add_parser("create")
    c.add_argument("--chat-id", required=True)
    c.add_argument("--requester", required=True)
    c.add_argument("--task-file", required=True)
    c.add_argument("--access", default="")
    g = sub.add_parser("get")
    g.add_argument("--id", required=True)
    r = sub.add_parser("resolve")
    r.add_argument("--id", required=True)
    r.add_argument("--decision", choices=["approve", "reject"], required=True)
    args = ap.parse_args()

    data = prune(load())
    if args.cmd == "create":
        aid = secrets.token_hex(6)
        task = Path(args.task_file).read_text(encoding="utf-8").strip()[:2000]
        data[aid] = {
            "id": aid,
            "chat_id": int(args.chat_id),
            "requester": args.requester[:100],
            "task": task,
            "access": args.access[:200],
            "status": "pending",
            "created_at": int(time.time()),
        }
        save(data)
        print(json.dumps({"ok": True, "id": aid,
                          "approve_data": f"appr:{aid}:approve",
                          "reject_data": f"appr:{aid}:reject"}, ensure_ascii=False))
    elif args.cmd == "get":
        item = data.get(args.id)
        print(json.dumps({"ok": item is not None, "approval": item}, ensure_ascii=False))
        return 0 if item else 1
    elif args.cmd == "resolve":
        item = data.get(args.id)
        if not item:
            print(json.dumps({"ok": False, "error": "not_found_or_expired"}))
            return 1
        if item["status"] != "pending":
            print(json.dumps({"ok": False, "error": "already_resolved",
                              "status": item["status"]}))
            return 1
        item["status"] = "approved" if args.decision == "approve" else "rejected"
        item["resolved_at"] = int(time.time())
        save(data)
        print(json.dumps({"ok": True, "approval": item}, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())
