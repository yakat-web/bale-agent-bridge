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
import contextlib
import json
import os
import secrets
import sys
import time
from pathlib import Path

# Cross-platform file lock. This helper is deliberately duplicated in the
# few files that need it (polling, approvals, console): each file may be
# copied standalone, so a shared module dependency would break that usage.
try:
    import fcntl
except ImportError:  # Windows
    fcntl = None
try:
    import msvcrt
except ImportError:  # POSIX
    msvcrt = None

BASE = Path(__file__).resolve().parent
STORE = Path(os.environ.get("BALE_APPROVALS_FILE", BASE / "approvals.json"))
TTL = 24 * 3600

_lock_warned = False


def _warn_no_lock():
    global _lock_warned
    if not _lock_warned:
        _lock_warned = True
        print("warning: no file-lock backend (fcntl/msvcrt) on this "
              "platform; continuing without inter-process locking",
              file=sys.stderr)


@contextlib.contextmanager
def _locked_store():
    """Exclusive inter-process lock around a load-modify-save of STORE.

    Without it two concurrent resolves can both read "pending" and both
    succeed. The lock file sits next to the store; on a platform with
    neither fcntl nor msvcrt this degrades to a no-op plus a warning.
    """
    lock_path = STORE.with_name(STORE.name + ".lock")
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    fh = lock_path.open("a+b")
    try:
        if fcntl is not None:
            fcntl.flock(fh, fcntl.LOCK_EX)
        elif msvcrt is not None:
            fh.seek(0)
            if fh.read(1) == b"":
                fh.write(b"\0")
                fh.flush()
            fh.seek(0)
            while True:  # LK_LOCK alone gives up after ~10s
                try:
                    msvcrt.locking(fh.fileno(), msvcrt.LK_LOCK, 1)
                    break
                except OSError:
                    time.sleep(0.05)
        else:
            _warn_no_lock()
        yield
    finally:
        try:
            if fcntl is not None:
                fcntl.flock(fh, fcntl.LOCK_UN)
            elif msvcrt is not None:
                fh.seek(0)
                msvcrt.locking(fh.fileno(), msvcrt.LK_UNLCK, 1)
        except OSError:
            pass
        fh.close()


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
    # Keep everything younger than the TTL (pending or resolved, so a
    # second resolve still reports already_resolved); drop the rest.
    now = time.time()
    return {k: v for k, v in data.items()
            if now - v.get("created_at", 0) < TTL}


def create_approval(chat_id, requester, task, access=""):
    with _locked_store():
        data = prune(load())
        aid = secrets.token_hex(6)
        data[aid] = {
            "id": aid,
            "chat_id": int(chat_id),
            "requester": requester[:100],
            "task": task.strip()[:2000],
            "access": access[:200],
            "status": "pending",
            "created_at": int(time.time()),
        }
        save(data)
        return data[aid]


def get_approval(aid):
    with _locked_store():
        return prune(load()).get(aid)


def resolve_approval(aid, decision):
    """Resolve exactly once. Returns (ok, payload dict for the CLI)."""
    with _locked_store():
        data = prune(load())
        item = data.get(aid)
        if not item:
            return False, {"ok": False, "error": "not_found_or_expired"}
        if item["status"] != "pending":
            return False, {"ok": False, "error": "already_resolved",
                           "status": item["status"]}
        item["status"] = "approved" if decision == "approve" else "rejected"
        item["resolved_at"] = int(time.time())
        save(data)
        return True, {"ok": True, "approval": item}


def main(argv=None):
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
    args = ap.parse_args(argv)

    if args.cmd == "create":
        task = Path(args.task_file).read_text(encoding="utf-8")
        item = create_approval(args.chat_id, args.requester, task, args.access)
        print(json.dumps({"ok": True, "id": item["id"],
                          "approve_data": f"appr:{item['id']}:approve",
                          "reject_data": f"appr:{item['id']}:reject"},
                         ensure_ascii=False))
    elif args.cmd == "get":
        item = get_approval(args.id)
        print(json.dumps({"ok": item is not None, "approval": item}, ensure_ascii=False))
        return 0 if item else 1
    elif args.cmd == "resolve":
        ok, payload = resolve_approval(args.id, args.decision)
        print(json.dumps(payload, ensure_ascii=False))
        return 0 if ok else 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
