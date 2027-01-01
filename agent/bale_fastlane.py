#!/usr/bin/env python3
"""Instant lane for Bale approval-button callbacks.

Polls the webhook queue every second. When the queue contains only
approval callbacks (data "appr:<id>:approve|reject"), it resolves them
deterministically without waking an agent: owner tap -> resolve the
approval and edit the approval message to "✅ تأیید شد" / "❌ رد شد"
(buttons removed), then ack. Anything else is left for the agent hook.

Also repeats the typing indicator while an owner/co-owner item is pending
and sends mode-aware owner notifications (notify.json beside this file:
{"mode": "semi", "owner_chat": <numeric id>, "events": {...}}).
BALE_API_HELPER points at the Bot API helper (default ../muse/bale_muse.py;
generic runtimes: ../client/bale_api.py). If this process dies, the agent
hook still handles callbacks, just slower. One-time resolve in
bale_approvals.py makes races safe.
"""
import json
import os
import subprocess
import sys
import time
from pathlib import Path

BASE = Path(__file__).resolve().parent
BALE = Path(os.environ.get("BALE_API_HELPER", BASE.parent / "muse" / "bale_muse.py"))
LOG = BASE / "fastlane.log"


def log(msg):
    with LOG.open("a", encoding="utf-8") as fh:
        fh.write(f"{int(time.time())} {msg}\n")


def run(cmd):
    return subprocess.run(cmd, capture_output=True, text=True, timeout=30)


def fetch():
    r = run([sys.executable, str(BASE.parent / "client" / "bale_queue.py"), "fetch"])
    if r.returncode != 0:
        return None
    try:
        return json.loads(r.stdout)
    except json.JSONDecodeError:
        return None


def ack(upto):
    run([sys.executable, str(BASE.parent / "client" / "bale_queue.py"), "ack", "--upto", str(upto)])


def edit(chat_id, message_id, text):
    params = BASE / ".fastlane-edit.json"
    params.write_text(json.dumps(
        {"chat_id": chat_id, "message_id": message_id, "text": text},
        ensure_ascii=False), encoding="utf-8")
    r = run([sys.executable, str(BALE), "call", "--method", "editMessageText",
             "--params-file", str(params)])
    return r.returncode == 0


def handle(item):
    upd = item["update"]
    cb = upd["callback_query"]
    data = cb.get("data", "")
    _, aid, decision = data.split(":", 2)
    if not item.get("is_owner"):
        log(f"non-owner tap ignored approval={aid}")
        return
    r = run([sys.executable, str(BASE / "bale_approvals.py"), "resolve",
             "--id", aid, "--decision", decision])
    msg = cb.get("message", {})
    chat_id = msg.get("chat", {}).get("id")
    message_id = msg.get("message_id")
    if r.returncode == 0:
        text = "✅ تأیید شد" if decision == "approve" else "❌ رد شد"
        ok = edit(chat_id, message_id, text)
        log(f"resolved approval={aid} decision={decision} edit_ok={ok}")
    else:
        log(f"resolve failed approval={aid}: {r.stdout.strip()[:200]}")


def typing(chat_id):
    params = BASE / ".fastlane-typing.json"
    # Bale wants chat_id as a string here; numeric returns HTTP 400.
    params.write_text(json.dumps(
        {"chat_id": str(chat_id), "action": "typing"}), encoding="utf-8")
    run([sys.executable, str(BALE), "call", "--method", "sendChatAction",
         "--params-file", str(params)])


NOTIFY = BASE / "notify.json"
NOTIFY_STATE = BASE / ".notify-state.json"

def notify_cfg():
    try:
        return json.loads(NOTIFY.read_text(encoding="utf-8"))
    except Exception:
        return {"mode": "semi", "owner_chat": 0, "events": {}}

def notify(text):
    cfg = notify_cfg()
    if not cfg.get("owner_chat"):
        return
    f = BASE / ".notify-text.txt"
    f.write_text(text, encoding="utf-8")
    run([sys.executable, str(BALE), "send", "--chat-id", str(cfg["owner_chat"]),
         "--text-file", str(f)])
    log("notify sent")

def check_notifications(data, items):
    """Mode-aware owner notifications.
    semi: pending users, new groups, auto-whitelist, non-owner approval taps.
    private: pending users + approval taps only (no group events)."""
    cfg = notify_cfg(); mode = cfg.get("mode", "semi"); ev = cfg.get("events", {})
    try:
        state = json.loads(NOTIFY_STATE.read_text(encoding="utf-8"))
    except Exception:
        state = {"pending": [], "groups": [], "whitelisted": []}
    changed = False
    for uid, info in (data.get("pending_users") or {}).items():
        if uid not in state["pending"]:
            state["pending"].append(uid); changed = True
            if ev.get("pending_user", True):
                notify(f"🔔 یه نفر به ربات پیام خصوصی داده و جواب نگرفته:\n{info.get('name','')} (@{info.get('username','')})\nاگه می‌خوای فعالش کنم بگو.")
    if mode == "semi":
        for gid, info in (data.get("seen_groups") or {}).items():
            if gid not in state["groups"] and not gid.startswith("-777"):
                state["groups"].append(gid); changed = True
                if ev.get("new_group", True):
                    notify(f"🔔 ربات به یه گروه تازه اضافه شد: «{info.get('title','')}»\nتا وقتی خودت توی گروه صداش نزنی، به کسی جواب نمی‌ده.")
        for it in items:
            if it.get("admit_reason") == "group_auto_whitelist":
                gid = str(it["update"]["message"]["chat"]["id"])
                if gid not in state["whitelisted"]:
                    state["whitelisted"].append(gid); changed = True
                    if ev.get("auto_whitelist", True):
                        title = it["update"]["message"]["chat"].get("title", "")
                        notify(f"✅ گروه «{title}» با صدازدن خودت فعال شد؛ از این به بعد بقیه هم می‌تونن توی این گروه از ربات بپرسن.")
    if changed:
        NOTIFY_STATE.write_text(json.dumps(state), encoding="utf-8")

def main():
    log("fastlane started")
    typing_seen = {}  # update_id -> last typing time; repeat while pending
    while True:
        try:
            data = fetch()
            items = (data or {}).get("items", [])
            if data:
                check_notifications(data, items)
            for it in items:
                upd = it["update"]
                msg = upd.get("message") or {}
                if it.get("is_owner") and msg:
                    last = typing_seen.get(upd["update_id"], 0)
                    if time.time() - last >= 4:
                        typing_seen[upd["update_id"]] = time.time()
                        typing(msg.get("chat", {}).get("id"))
            if items and all(
                    (it["update"].get("callback_query", {}).get("data", "")
                     .startswith("appr:"))
                    for it in items):
                for it in items:
                    handle(it)
                ack(max(it["update"]["update_id"] for it in items))
        except Exception as exc:  # keep polling no matter what
            log(f"error: {exc!r}")
        time.sleep(1)


if __name__ == "__main__":
    main()
