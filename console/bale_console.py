#!/usr/bin/env python3
"""Portable operator console (reference implementation, stdlib only).

A human supervisor surface over the bridge data files: chat list and
conversation view (history JSONL), pending queue items, group approvals,
pre-send drafts (approve / edit / reject), send-as-bot, access management
(whitelist / allowed / co-owner / block — writing the same state files the
receivers read), pending access requests with the owner's four choices
(full access / allowed chat only / block / reject), and supervision mode
(pre-send approval vs post-send review, global + per chat).

This is the portable counterpart of the reference deployment's Muse
Space console; docs/OPERATOR-CONSOLE.md is the full spec and lists what
this reference implementation does not cover (tags, Jalali separators,
@username directory, live media registration).

Security: binds 127.0.0.1 by default. Binding anything else requires
BALE_CONSOLE_TOKEN (sent as X-Console-Token header by the page). Host is
validated against localhost/127.0.0.1/[::1] plus the configured bind host
(DNS-rebinding defence), POST Origin is checked when present, and every
response carries a hash-pinned Content-Security-Policy (no unsafe-inline)
plus X-Content-Type-Options: nosniff. The bot
token, when present, comes from BALE_BOT_TOKEN and is never printed or
sent to the browser; without it, approve/send record the decision and
report "not sent" instead of pretending.

Usage:
  python3 console/bale_console.py --data-dir bale-bridge-data \
      --history-dir agent/history --approvals-file agent/approvals.json
  # agent side, submit a pre-send draft instead of sending:
  python3 console/bale_console.py submit-draft --chat-id <id> --text-file draft.txt
"""
from __future__ import annotations

import argparse
import base64
import contextlib
import hashlib
import json
import os
import re
import secrets
import sys
import threading
import time
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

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

_lock_warned = False
# ThreadingHTTPServer runs handlers concurrently; the thread lock covers
# in-process races and the file lock covers other processes (agent CLI,
# receiver) touching the same state files.
_THREAD_LOCK = threading.RLock()


def _warn_no_lock():
    global _lock_warned
    if not _lock_warned:
        _lock_warned = True
        print("warning: no file-lock backend (fcntl/msvcrt) on this "
              "platform; continuing without inter-process locking",
              file=sys.stderr)


@contextlib.contextmanager
def _state_lock(lock_path: Path):
    """Thread lock + exclusive inter-process file lock for a state RMW."""
    with _THREAD_LOCK:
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


class NoRedirect(urllib.request.HTTPRedirectHandler):
    """Refuse redirects: the request URL carries the bot token, and a
    redirect could forward it to another host. Same pattern as
    client/bale_api.py."""

    def redirect_request(self, *args):  # noqa: D102
        raise RuntimeError("redirect refused, verify the endpoint")


def _urlopen_no_redirect(request, timeout):
    return urllib.request.build_opener(NoRedirect()).open(
        request, timeout=timeout)


MAX_TEXT = 4096  # Bale sendMessage cap, same as client/bale_api.py


def chunks(text: str, size: int = MAX_TEXT) -> list[str]:
    """Split text into <=size parts, preferring newline cuts.

    Identical logic to client/bale_api.py chunks() so console sends and
    CLI sends break long messages the same way.
    """
    if len(text) <= size:
        return [text]
    out, rest = [], text
    while len(rest) > size:
        cut = rest.rfind("\n", 0, size)
        if cut < size // 2:
            cut = size
        out.append(rest[:cut])
        rest = rest[cut:].lstrip("\n")
    if rest:
        out.append(rest)
    return out

# --- Pure state logic (unit-tested, no I/O beyond the data dir) -------------

ACCESS_FILES = {
    "whitelist": "auto-chats.json",
    "coowner": "co-owners.json",
    "allowed": "allowed-users.json",
}
ACCESS_ACTIONS = {
    "whitelist_add", "whitelist_remove", "coowner_add", "coowner_remove",
    "allowed_add", "allowed_remove", "block_chat", "unblock_chat",
    "block_user", "unblock_user",
}
SUPERVISION_MODES = ("pre_send", "post_send", "off")


def read_json(path: Path, fallback):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return fallback


def write_json(path: Path, data) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
    os.replace(tmp, path)


def _int_list(path: Path) -> list[int]:
    data = read_json(path, [])
    if not isinstance(data, list):
        return []
    out = []
    for v in data:
        try:
            out.append(int(v))
        except (TypeError, ValueError):
            continue
    return out


def _apply_access_action(data_dir: Path, action: str, ident: int,
                         owner_id: int = 0) -> dict:
    """Apply one access action to the receiver state files.

    Same action vocabulary as the webhook ?access=1 endpoint, so a console
    decision means the same thing in polling and webhook deployments.
    Owner can never be blocked.
    """
    if action not in ACCESS_ACTIONS:
        raise ValueError(f"unknown access action: {action}")
    if ident == 0:
        raise ValueError("id must be non-zero")
    if action in ("block_user", "block_chat") and owner_id and ident == owner_id:
        raise ValueError("owner cannot be blocked")
    if action.startswith(("block_", "unblock_")):
        path = data_dir / "blocked.json"
        blocked = read_json(path, {})
        if not isinstance(blocked, dict):
            blocked = {}
        key = "chats" if action.endswith("_chat") else "users"
        current = [int(v) for v in blocked.get(key, []) if str(v).lstrip("-").isdigit()]
        if action.startswith("block_"):
            current = sorted(set(current + [ident]))
        else:
            current = [v for v in current if v != ident]
        blocked[key] = current
        write_json(path, blocked)
        return {"ok": True, "action": action, "id": ident, "blocked": blocked}
    kind, _, verb = action.rpartition("_")
    path = data_dir / ACCESS_FILES[kind]
    current = _int_list(path)
    if verb == "add":
        current = sorted(set(current + [ident]))
    else:
        current = [v for v in current if v != ident]
    write_json(path, current)
    return {"ok": True, "action": action, "id": ident, kind: current}


def apply_access_action(data_dir: Path, action: str, ident: int,
                        owner_id: int = 0) -> dict:
    """apply_access_action under thread + file lock (concurrent handlers
    or processes must not lose each other's read-modify-write)."""
    with _state_lock(Path(data_dir) / ".console-state.lock"):
        return _apply_access_action(data_dir, action, ident, owner_id)


def _resolve_pending_request(data_dir: Path, user_id: int, choice: str,
                             owner_id: int = 0) -> dict:
    """Owner's four choices for a pending access request.

    full -> co-owner; allowed -> allowed user; block -> blocked user;
    reject -> just forget the request. Also clears pending_users.
    """
    mapping = {"full": "coowner_add", "allowed": "allowed_add",
               "block": "block_user", "reject": None}
    if choice not in mapping:
        raise ValueError(f"unknown choice: {choice}")
    if mapping[choice]:
        # Internal impl: the public wrapper would re-take the file lock
        # this call already holds (via resolve_pending_request) and deadlock.
        _apply_access_action(data_dir, mapping[choice], user_id, owner_id)
    counter_path = data_dir / "counter.json"
    counter = read_json(counter_path, {})
    if isinstance(counter, dict):
        pending = counter.get("pending_users")
        if isinstance(pending, dict):
            pending.pop(str(user_id), None)
            counter["pending_users"] = pending
            write_json(counter_path, counter)
    return {"ok": True, "user_id": user_id, "choice": choice}


def resolve_pending_request(data_dir: Path, user_id: int, choice: str,
                            owner_id: int = 0) -> dict:
    with _state_lock(Path(data_dir) / ".console-state.lock"):
        return _resolve_pending_request(data_dir, user_id, choice, owner_id)


def supervision_mode(config: dict, chat_id) -> str:
    per_chat = config.get("per_chat") if isinstance(config, dict) else None
    if isinstance(per_chat, dict) and str(chat_id) in per_chat:
        mode = per_chat[str(chat_id)]
    else:
        mode = (config or {}).get("global_mode", "post_send")
    return mode if mode in SUPERVISION_MODES else "post_send"


def _drafts_lock(drafts_path: Path) -> Path:
    drafts_path = Path(drafts_path)
    return drafts_path.with_name(drafts_path.name + ".lock")


def submit_draft(drafts_path: Path, chat_id: int, text: str,
                 media: dict | None = None) -> dict:
    with _state_lock(_drafts_lock(drafts_path)):
        drafts = read_json(drafts_path, {})
        if not isinstance(drafts, dict):
            drafts = {}
        draft = {"id": secrets.token_hex(6), "chat_id": int(chat_id),
                 "text": text[:8000], "media": media, "status": "pending",
                 "created_at": int(time.time())}
        drafts[draft["id"]] = draft
        write_json(drafts_path, drafts)
        return draft


def resolve_draft(drafts_path: Path, draft_id: str, decision: str,
                  edited_text: str | None = None) -> dict:
    """Approve (optionally edited) or reject a draft; resolves exactly once.

    Thread + file locked: two concurrent resolves must not both succeed.
    """
    if decision not in ("approve", "reject"):
        raise ValueError(f"unknown decision: {decision}")
    with _state_lock(_drafts_lock(drafts_path)):
        drafts = read_json(drafts_path, {})
        draft = drafts.get(draft_id) if isinstance(drafts, dict) else None
        if not draft:
            raise ValueError("draft not found")
        if draft.get("status") != "pending":
            raise ValueError(f"draft already {draft.get('status')}")
        if edited_text is not None:
            draft["text"] = edited_text[:8000]
            draft["edited"] = True
        draft["status"] = "approved" if decision == "approve" else "rejected"
        draft["resolved_at"] = int(time.time())
        drafts[draft_id] = draft
        write_json(drafts_path, drafts)
        return draft


def list_chats(data_dir: Path, history_dir: Path) -> list[dict]:
    """Chat rows from history files + seen_groups + pending queue items."""
    chats: dict[str, dict] = {}
    if history_dir.is_dir():
        for path in history_dir.glob("*.jsonl"):
            chat_id = path.stem
            last = {}
            try:
                lines = path.read_text(encoding="utf-8").splitlines()
            except OSError:
                lines = []
            for line in reversed(lines):
                try:
                    last = json.loads(line)
                    break
                except ValueError:
                    continue
            chats[chat_id] = {
                "chat_id": chat_id, "title": last.get("name") or chat_id,
                "preview": (last.get("text") or "")[:120],
                "last_ts": int(last.get("ts") or 0), "source": "history",
            }
    counter = read_json(data_dir / "counter.json", {})
    if isinstance(counter, dict):
        for chat_id, info in (counter.get("seen_groups") or {}).items():
            row = chats.setdefault(str(chat_id), {
                "chat_id": str(chat_id), "title": str(chat_id),
                "preview": "", "last_ts": 0, "source": "seen_group"})
            if isinstance(info, dict) and info.get("title"):
                row["title"] = info["title"]
            row["last_ts"] = max(row["last_ts"],
                                 int((info or {}).get("last_seen") or 0))
    return sorted(chats.values(), key=lambda r: -r["last_ts"])


def chat_messages(history_dir: Path, chat_id: str, limit: int = 100) -> list[dict]:
    safe = "".join(c for c in str(chat_id) if c.isdigit() or c == "-")
    path = history_dir / f"{safe}.jsonl"
    if not safe or not path.is_file():
        return []
    out = []
    for line in path.read_text(encoding="utf-8").splitlines()[-limit:]:
        try:
            out.append(json.loads(line))
        except ValueError:
            continue
    return out


def send_as_bot(chat_id: int, text: str) -> dict:
    """Send via Bot API if BALE_BOT_TOKEN is set; honest result either way.

    Text longer than MAX_TEXT is sent as sequential chunks (same limit
    and splitting as client/bale_api.py); a failure mid-way reports how
    many parts actually went out. Redirects are refused (token in URL)
    and error reasons never contain the token or URL.
    """
    token = os.environ.get("BALE_BOT_TOKEN", "")
    if not token:
        return {"sent": False, "reason": "BALE_BOT_TOKEN not set"}
    host = os.environ.get("BALE_API_HOST", "tapi.bale.ai")
    parts = chunks(text)
    for index, part in enumerate(parts):
        body = json.dumps({"chat_id": str(chat_id), "text": part},
                          ensure_ascii=False).encode("utf-8")
        request = urllib.request.Request(
            f"https://{host}/bot{token}/sendMessage", data=body,
            headers={"Content-Type": "application/json"}, method="POST")
        try:
            with _urlopen_no_redirect(request, timeout=20) as resp:
                payload = json.loads(resp.read().decode("utf-8"))
        except RuntimeError:
            return {"sent": False, "reason": "redirect refused",
                    "parts_sent": index, "parts": len(parts)}
        except (urllib.error.URLError, TimeoutError, ValueError) as exc:
            return {"sent": False, "reason": type(exc).__name__,
                    "parts_sent": index, "parts": len(parts)}
        if not payload.get("ok"):
            return {"sent": False, "reason": "api not ok",
                    "parts_sent": index, "parts": len(parts)}
    return {"sent": True, "reason": "", "parts_sent": len(parts),
            "parts": len(parts)}


# --- HTTP server --------------------------------------------------------------

class Console:
    def __init__(self, data_dir: Path, history_dir: Path,
                 approvals_file: Path, owner_id: int = 0):
        self.data_dir = data_dir
        self.history_dir = history_dir
        self.approvals_file = approvals_file
        self.owner_id = owner_id
        self.drafts_path = data_dir / "console-drafts.json"
        self.config_path = data_dir / "console-config.json"

    def state(self) -> dict:
        counter = read_json(self.data_dir / "counter.json", {})
        if not isinstance(counter, dict):
            counter = {}
        queue = []
        queue_path = self.data_dir / "queue.jsonl"
        if queue_path.is_file():
            for line in queue_path.read_text(encoding="utf-8").splitlines()[-50:]:
                try:
                    item = json.loads(line)
                except ValueError:
                    continue
                msg = (item.get("update") or {}).get("message") or {}
                queue.append({
                    "admit_reason": item.get("admit_reason"),
                    "is_owner": bool(item.get("is_owner")),
                    "chat_id": str((msg.get("chat") or {}).get("id") or ""),
                    "text": (msg.get("text") or msg.get("caption") or "")[:200],
                    "media": item.get("media"),
                })
        approvals = read_json(self.approvals_file, {})
        config = read_json(self.config_path, {})
        return {
            "chats": list_chats(self.data_dir, self.history_dir),
            "queue": queue,
            "pending_users": counter.get("pending_users") or {},
            "seen_groups": counter.get("seen_groups") or {},
            "approvals": list(approvals.values()) if isinstance(approvals, dict) else [],
            "drafts": [d for d in (read_json(self.drafts_path, {}) or {}).values()
                       if isinstance(d, dict)],
            "access": {
                "whitelisted_chats": _int_list(self.data_dir / "auto-chats.json"),
                "co_owners": _int_list(self.data_dir / "co-owners.json"),
                "allowed_users": _int_list(self.data_dir / "allowed-users.json"),
                "blocked": read_json(self.data_dir / "blocked.json", {}),
            },
            "supervision": config if isinstance(config, dict) else {},
            "can_send": bool(os.environ.get("BALE_BOT_TOKEN")),
        }


PAGE = """<!doctype html>
<html lang="fa" dir="rtl"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>کنسول اپراتور بله</title>
<style>
body{font-family:system-ui,sans-serif;margin:0;background:#111;color:#eee}
header{padding:10px 14px;background:#1c1c1c;display:flex;gap:10px;align-items:center}
main{display:grid;grid-template-columns:320px 1fr;gap:0;height:calc(100vh - 49px)}
@media(max-width:700px){main{grid-template-columns:1fr}}
#chats{overflow:auto;border-inline-end:1px solid #333}
.row{padding:8px 12px;min-height:41px;cursor:pointer;border-bottom:1px solid #222}
.row:hover,.row.sel{background:#222}.row b{display:block;font-size:14px}
.row span{font-size:12px;color:#aaa;display:block;white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
#view{overflow:auto;padding:12px}
.msg{max-width:75%;padding:8px 10px;border-radius:10px;margin:6px 0;background:#262626;white-space:pre-wrap}
.msg.assistant{margin-inline-start:auto;background:#14532d}
.badge{font-size:11px;color:#fbbf24}
section{margin:14px 0}button{min-height:36px;margin:2px;cursor:pointer}
textarea,input,select{background:#1c1c1c;color:#eee;border:1px solid #444;padding:8px;width:100%;box-sizing:border-box}
.card{border:1px solid #333;border-radius:8px;padding:10px;margin:8px 0}
.empty{color:#888;padding:16px}
#search{max-width:220px}
#authmsg{color:#f87171;font-size:13px}
.idrow{display:flex;gap:8px;align-items:center;justify-content:space-between;
padding:4px 0;border-bottom:1px solid #222}
.addrow{display:flex;gap:8px;margin:6px 0}.addrow input{flex:1;width:auto}
.addrow button{white-space:nowrap}
</style></head><body>
<header><b>کنسول اپراتور بله</b><span id="sendstate" class="badge"></span>
<span id="authmsg"></span><button id="authretry" hidden>وارد کردن توکن</button>
<input id="search" placeholder="جست‌وجوی چت…"></header>
<main><div id="chats"></div><div id="view">
<section id="pending"></section><section id="drafts"></section>
<section id="approvals"></section><section id="messages"></section>
<section><h3>ارسال به‌عنوان بات</h3>
<textarea id="compose" rows="3" placeholder="متن پیام…"></textarea>
<button id="send">ارسال</button> <span id="sendresult"></span></section>
<section id="access"></section><section id="supervision"></section>
</div></main>
<script>
let token=sessionStorage.getItem('consoleToken')||'';
let state=null,selected=null,lastHash='';
// Auth failure is terminal until the operator clicks the retry button:
// cancelling the token prompt (or entering a wrong token twice) must not
// loop — the 3s refresh would otherwise re-prompt forever.
let authStopped=false;
function stopAuth(message){
  authStopped=true;
  document.getElementById('authmsg').textContent=message;
  document.getElementById('authretry').hidden=false;
  return {ok:false,error:'unauthorized'};}
async function api(path,body,retries){
  if(authStopped)return {ok:false,error:'unauthorized'};
  retries=retries||0;
  const r=await fetch(path,{method:body?'POST':'GET',
    headers:{'Content-Type':'application/json','X-Console-Token':token},
    body:body?JSON.stringify(body):undefined});
  if(r.status===401){
    if(retries>=2)return stopAuth('توکن پذیرفته نشد؛ متوقف شد.');
    const entered=prompt('توکن کنسول');
    if(entered===null||entered==='')
      return stopAuth('ورود توکن لغو شد؛ برای ادامه دکمه را بزنید.');
    token=entered;
    sessionStorage.setItem('consoleToken',token);
    return api(path,body,retries+1);}
  return r.json();}
function el(tag,text,cls){const e=document.createElement(tag);
  if(text!=null)e.textContent=text;if(cls)e.className=cls;return e;}
// One access list with add/remove controls wired to POST /api/access.
// DOM APIs + textContent only; never inject markup strings.
function accessSection(title,ids,addAction,removeAction,addLabel,removeLabel,confirmAdd){
  const box=el('div',null,'card');box.append(el('h4',title));
  if(!ids.length)box.append(el('div','خالی است','empty'));
  for(const id of ids){const row=el('div',null,'idrow');
    row.append(el('span',String(id)));
    const rm=el('button',removeLabel);
    rm.onclick=async()=>{const r=await api('/api/access',
        {action:removeAction,id:id});
      if(r.ok===false)alert('خطا: '+(r.error||''));refresh(true);};
    row.append(rm);box.append(row);}
  const add=el('div',null,'addrow');
  const input=el('input');input.type='number';
  input.placeholder='شناسه عددی';input.dataset.accessInput=addAction;
  const btn=el('button',addLabel);
  btn.onclick=async()=>{const id=parseInt(input.value,10);
    if(!id){alert('شناسه عددی معتبر وارد کنید');return;}
    if(confirmAdd&&!confirm(confirmAdd+' '+id+'؟'))return;
    const r=await api('/api/access',{action:addAction,id:id});
    if(r.ok===false)alert('خطا: '+(r.error||''));else input.value='';
    refresh(true);};
  add.append(input,btn);box.append(add);return box;}
function render(){
  document.getElementById('sendstate').textContent=
    state.can_send?'ارسال فعال':'توکن بات نیست؛ ارسال انجام نمی‌شود';
  const q=document.getElementById('search').value;
  const chats=document.getElementById('chats');chats.replaceChildren();
  const rows=state.chats.filter(c=>!q||c.title.includes(q)||c.chat_id.includes(q));
  if(!rows.length)chats.append(el('div','چتی نیست','empty'));
  for(const c of rows){const r=el('div',null,'row'+(c.chat_id===selected?' sel':''));
    r.append(el('b',c.title),el('span',c.preview||c.chat_id));
    r.onclick=()=>{selected=c.chat_id;loadMessages();render();};chats.append(r);}
  const pending=document.getElementById('pending');pending.replaceChildren();
  const pu=Object.entries(state.pending_users);
  if(pu.length){pending.append(el('h3','درخواست‌های دسترسی'));
    for(const [id,info] of pu){const card=el('div',null,'card');
      card.append(el('div',(info.name||'')+' @'+(info.username||'')+' ('+id+')'));
      for(const [choice,label] of [['full','دسترسی کامل'],['allowed','فقط چت مجاز'],
          ['block','مسدود'],['reject','رد']]){
        const b=el('button',label);
        b.onclick=async()=>{await api('/api/pending',{user_id:+id,choice});refresh(true);};
        card.append(b);}
      pending.append(card);}}
  const drafts=document.getElementById('drafts');drafts.replaceChildren();
  const open=state.drafts.filter(d=>d.status==='pending');
  if(open.length){drafts.append(el('h3','پیش‌نویس‌های منتظر تأیید'));
    for(const d of open){const card=el('div',null,'card');
      card.append(el('div','چت '+d.chat_id));
      const ta=el('textarea');ta.value=d.text;ta.rows=3;card.append(ta);
      if(d.media)card.append(el('div','رسانه: '+d.media.type,'badge'));
      const ok=el('button','تأیید و ارسال'),no=el('button','رد');
      ok.onclick=async()=>{const r=await api('/api/draft',
        {id:d.id,decision:'approve',text:ta.value});
        alert(r.send&&r.send.sent?'ارسال شد':'تأیید ثبت شد؛ ارسال نشد: '+
          ((r.send||{}).reason||''));refresh(true);};
      no.onclick=async()=>{await api('/api/draft',{id:d.id,decision:'reject'});
        refresh(true);};
      card.append(ok,no);drafts.append(card);}}
  const ap=document.getElementById('approvals');ap.replaceChildren();
  if(state.approvals.length){ap.append(el('h3','تأییدهای گروهی'));
    for(const a of state.approvals)ap.append(el('div',
      a.status+' — '+a.requester+': '+a.task,'card'));}
  const acc=document.getElementById('access');
  const savedInputs={};
  acc.querySelectorAll('input[data-access-input]').forEach(
    i=>{savedInputs[i.dataset.accessInput]=i.value;});
  acc.replaceChildren();
  acc.append(el('h3','دسترسی‌ها'));
  const access=state.access||{},blocked=access.blocked||{};
  acc.append(
    accessSection('چت‌های مجاز (auto-whitelist)',
      access.whitelisted_chats||[],'whitelist_add','whitelist_remove',
      'افزودن چت','حذف'),
    accessSection('هم‌مالک‌ها (دسترسی کامل)',access.co_owners||[],
      'coowner_add','coowner_remove','افزودن هم‌مالک','حذف',
      'دسترسی کامل داده شود به'),
    accessSection('کاربران مجاز',access.allowed_users||[],
      'allowed_add','allowed_remove','افزودن کاربر','حذف'),
    accessSection('کاربران مسدود',blocked.users||[],
      'block_user','unblock_user','مسدود کردن','رفع مسدودی','مسدود شود'),
    accessSection('چت‌های مسدود',blocked.chats||[],
      'block_chat','unblock_chat','مسدود کردن چت','رفع مسدودی','مسدود شود'));
  acc.querySelectorAll('input[data-access-input]').forEach(
    i=>{if(savedInputs[i.dataset.accessInput])
      i.value=savedInputs[i.dataset.accessInput];});
  const sup=document.getElementById('supervision');sup.replaceChildren();
  sup.append(el('h3','حالت نظارت (سراسری)'));
  const sel=el('select');
  for(const m of ['pre_send','post_send','off']){const o=el('option',m);
    o.value=m;if((state.supervision.global_mode||'post_send')===m)o.selected=true;
    sel.append(o);}
  sel.onchange=async()=>{await api('/api/supervision',{global_mode:sel.value});
    refresh(true);};
  sup.append(sel);
}
async function loadMessages(){
  const box=document.getElementById('messages');box.replaceChildren();
  if(!selected){box.append(el('div','یک چت را انتخاب کنید','empty'));return;}
  const data=await api('/api/messages?chat_id='+encodeURIComponent(selected));
  box.append(el('h3','گفت‌وگو '+selected));
  if(!data.messages){box.append(el('div','دسترسی نیست','empty'));return;}
  if(!data.messages.length)box.append(el('div','پیامی ثبت نشده','empty'));
  for(const m of data.messages){const d=el('div',null,'msg '+m.role);
    d.append(el('div',(m.name||m.role)+': '+m.text));
    if(m.media)d.append(el('div','رسانه: '+m.media.type+
      (m.media.caption?' — '+m.media.caption:''),'badge'));
    box.append(d);}}
async function refresh(force){
  const data=await api('/api/state');
  if(!data||data.ok===false)return; /* auth stopped; banner already shown */
  const hash=JSON.stringify(data);
  if(!force&&hash===lastHash)return; /* patch only on change; composer untouched */
  lastHash=hash;state=data;render();}
document.getElementById('authretry').onclick=()=>{
  authStopped=false;token='';sessionStorage.removeItem('consoleToken');
  document.getElementById('authmsg').textContent='';
  document.getElementById('authretry').hidden=true;refresh(true);};
document.getElementById('search').oninput=render;
document.getElementById('send').onclick=async()=>{
  if(!selected){alert('اول چت را انتخاب کنید');return;}
  const text=document.getElementById('compose').value;
  const r=await api('/api/send',{chat_id:+selected,text});
  document.getElementById('sendresult').textContent=
    r.sent?'ارسال شد':'ارسال نشد: '+(r.reason||'');
  if(r.sent)document.getElementById('compose').value='';};
refresh(true);setInterval(()=>refresh(false),3000);
</script></body></html>
"""


# --- DNS-rebinding / CSRF hardening ------------------------------------------
# The page is one inline <style> + one inline <script>, so the CSP can pin
# both by sha256 hash: no 'unsafe-inline' needed. Hashes are computed from
# PAGE itself, so editing the page can never silently desync the policy.

def _inline_hash(page: str, tag: str) -> str:
    match = re.search(rf"<{tag}>(.*?)</{tag}>", page, re.DOTALL)
    content = match.group(1) if match else ""
    digest = hashlib.sha256(content.encode("utf-8")).digest()
    return base64.b64encode(digest).decode("ascii")


def content_security_policy(page: str = PAGE) -> str:
    return (
        "default-src 'none'; "
        f"script-src 'sha256-{_inline_hash(page, 'script')}'; "
        f"style-src 'sha256-{_inline_hash(page, 'style')}'; "
        "connect-src 'self'; img-src 'self' data:; "
        "base-uri 'none'; form-action 'none'; frame-ancestors 'none'")


LOCAL_HOSTS = {"localhost", "127.0.0.1", "::1"}
_HOST_RE = re.compile(r"^(\[[0-9a-fA-F:]+\]|[A-Za-z0-9.-]+)(:\d+)?$")


def _allowed_hosts(bind_host: str) -> set:
    hosts = set(LOCAL_HOSTS)
    bind = (bind_host or "").strip().strip("[]").lower().rstrip(".")
    # A wildcard bind names no host a browser would send; only a concrete
    # configured bind host is added (wider binds still require the token).
    if bind and bind not in ("0.0.0.0", "::", "*"):
        hosts.add(bind)
    return hosts


def host_allowed(host_header, bind_host: str = "127.0.0.1") -> bool:
    """Host must be a local name or the configured bind host.

    This is the DNS-rebinding defence: a rebound evil.example resolving
    to 127.0.0.1 still sends Host: evil.example and is refused.
    """
    if not host_header or not _HOST_RE.match(host_header.strip()):
        return False
    hostname = urlparse("//" + host_header.strip()).hostname or ""
    return hostname.lower().rstrip(".") in _allowed_hosts(bind_host)


def origin_allowed(origin, bind_host: str = "127.0.0.1") -> bool:
    """POST Origin, when present, must be a local/configured origin."""
    if origin is None or origin == "":
        return True
    parsed = urlparse(origin)
    if parsed.scheme not in ("http", "https") or not parsed.hostname:
        return False
    return parsed.hostname.lower().rstrip(".") in _allowed_hosts(bind_host)


def make_handler(console: Console, console_token: str,
                 bind_host: str = "127.0.0.1"):
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):  # keep tokens/paths out of logs
            pass

        def _authorized(self) -> bool:
            if not console_token:
                return True
            return secrets.compare_digest(
                self.headers.get("X-Console-Token", ""), console_token)

        def _security_headers(self):
            self.send_header("Content-Security-Policy",
                             content_security_policy())
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("Cache-Control", "no-store")

        def _check_host(self) -> bool:
            if host_allowed(self.headers.get("Host"), bind_host):
                return True
            self._json({"ok": False, "error": "bad host"}, 403)
            return False

        def _json(self, data, status=200):
            body = json.dumps(data, ensure_ascii=False).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self._security_headers()
            self.end_headers()
            self.wfile.write(body)

        def _body(self) -> dict:
            length = int(self.headers.get("Content-Length") or 0)
            if length <= 0 or length > 65536:
                return {}
            try:
                data = json.loads(self.rfile.read(length).decode("utf-8"))
            except ValueError:
                return {}
            return data if isinstance(data, dict) else {}

        def do_GET(self):
            if not self._check_host():
                return
            parsed = urlparse(self.path)
            if parsed.path == "/":
                body = PAGE.encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self._security_headers()
                self.end_headers()
                self.wfile.write(body)
                return
            if not self._authorized():
                return self._json({"ok": False, "error": "unauthorized"}, 401)
            if parsed.path == "/api/state":
                return self._json(console.state())
            if parsed.path == "/api/messages":
                chat_id = parse_qs(parsed.query).get("chat_id", [""])[0]
                return self._json({"messages": chat_messages(
                    console.history_dir, chat_id)})
            return self._json({"ok": False, "error": "not found"}, 404)

        def do_POST(self):
            if not self._check_host():
                return
            if not origin_allowed(self.headers.get("Origin"), bind_host):
                return self._json({"ok": False, "error": "bad origin"}, 403)
            if not self._authorized():
                return self._json({"ok": False, "error": "unauthorized"}, 401)
            body = self._body()
            try:
                if self.path == "/api/access":
                    return self._json(apply_access_action(
                        console.data_dir, str(body.get("action") or ""),
                        int(body.get("id") or 0), console.owner_id))
                if self.path == "/api/pending":
                    return self._json(resolve_pending_request(
                        console.data_dir, int(body.get("user_id") or 0),
                        str(body.get("choice") or ""), console.owner_id))
                if self.path == "/api/draft":
                    draft = resolve_draft(
                        console.drafts_path, str(body.get("id") or ""),
                        str(body.get("decision") or ""),
                        body.get("text") if "text" in body else None)
                    send = (send_as_bot(draft["chat_id"], draft["text"])
                            if draft["status"] == "approved"
                            else {"sent": False, "reason": "rejected"})
                    return self._json({"ok": True, "draft": draft, "send": send})
                if self.path == "/api/send":
                    return self._json(send_as_bot(
                        int(body.get("chat_id") or 0), str(body.get("text") or "")))
                if self.path == "/api/supervision":
                    with _state_lock(console.data_dir / ".console-state.lock"):
                        config = read_json(console.config_path, {})
                        if not isinstance(config, dict):
                            config = {}
                        if body.get("global_mode") in SUPERVISION_MODES:
                            config["global_mode"] = body["global_mode"]
                        if body.get("chat_id") and body.get("mode") in SUPERVISION_MODES:
                            config.setdefault("per_chat", {})[str(body["chat_id"])] = body["mode"]
                        write_json(console.config_path, config)
                    return self._json({"ok": True, "supervision": config})
            except (ValueError, TypeError) as exc:
                return self._json({"ok": False, "error": str(exc)}, 400)
            return self._json({"ok": False, "error": "not found"}, 404)

    return Handler


def main(argv=None) -> int:
    # --data-dir is defined once on a shared parent so it works in both
    # positions: `prog --data-dir X submit-draft ...` and
    # `prog submit-draft --data-dir X ...`. SUPPRESS default keeps the
    # subparser from clobbering a value given before the subcommand.
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--data-dir", default=argparse.SUPPRESS,
                        help="receiver data directory")
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0],
                                     parents=[common])
    sub = parser.add_subparsers(dest="cmd")
    draft = sub.add_parser("submit-draft", parents=[common],
                           help="agent: queue a pre-send draft")
    draft.add_argument("--chat-id", type=int, required=True)
    draft.add_argument("--text-file", required=True)
    parser.add_argument("--history-dir", default="agent/history")
    parser.add_argument("--approvals-file", default="agent/approvals.json")
    parser.add_argument("--owner-id", type=int, default=0)
    parser.add_argument("--bind", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8765)
    args = parser.parse_args(argv)
    if not hasattr(args, "data_dir"):
        args.data_dir = "bale-bridge-data"

    if args.cmd == "submit-draft":
        text = Path(args.text_file).read_text(encoding="utf-8")
        created = submit_draft(Path(args.data_dir) / "console-drafts.json",
                               args.chat_id, text)
        print(json.dumps({"ok": True, "draft_id": created["id"]}))
        return 0

    console_token = os.environ.get("BALE_CONSOLE_TOKEN", "")
    if args.bind not in ("127.0.0.1", "localhost", "::1") and not console_token:
        print("refusing non-local bind without BALE_CONSOLE_TOKEN",
              file=sys.stderr)
        return 2
    console = Console(Path(args.data_dir), Path(args.history_dir),
                      Path(args.approvals_file), args.owner_id)
    console.data_dir.mkdir(parents=True, exist_ok=True)
    server = ThreadingHTTPServer((args.bind, args.port),
                                 make_handler(console, console_token, args.bind))
    print(f"operator console on http://{args.bind}:{args.port} "
          f"({'token required' if console_token else 'localhost only'})")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        return 0


if __name__ == "__main__":
    raise SystemExit(main())
