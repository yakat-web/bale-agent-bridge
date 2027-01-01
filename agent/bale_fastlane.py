#!/usr/bin/env python3
"""Instant lane for Bale approval-button callbacks.

Polls the webhook queue every second and resolves approval callbacks
(data "appr:<id>:approve|reject") deterministically, without waking an
agent and without spawning helper subprocesses:

- Queue fetch/ack: direct HTTPS calls to the receiver (same env/config
  conventions as client/bale_queue.py: BALE_QUEUE_URL, BALE_QUEUE_TOKEN
  or client/.secrets.json). Redirects are refused, so the queue token
  (sent only in the X-Queue-Token header, never in the URL) cannot be
  bounced to another host.
- Bot API (editMessageText / sendChatAction / sendMessage /
  answerCallbackQuery): the helper module is imported once and its
  call(method, params) function is used in-process. The default helper
  is ../client/bale_api.py (token from BALE_BOT_TOKEN). Set
  BALE_API_HELPER to another helper with the same call() surface, e.g.
  ../muse/bale_muse.py for the Muse Secure-Vault variant.
- Approvals: bale_approvals.resolve_approval() imported in-process
  (it resolves exactly once under a file lock). A direct
  load/prune/save fallback under the same lock-file convention covers
  an older bale_approvals.py without that function.

Ack semantics matter: the receiver's ack is prefix-only
({"upto_update_id": N} deletes every queued item with update_id <= N).
So approval callbacks are processed wherever they sit in the fetched
batch -- a plain message ahead of them no longer blocks the tap -- but
ack only ever covers the contiguous prefix of terminally handled
approval items. Anything the agent must process is never acked here;
handled approval items stuck behind such an item are remembered
(bounded, in memory) so they are not re-resolved every second, and
the agent's later ack removes them. If this process dies, the agent
hook still handles callbacks, just slower.

Also repeats the typing indicator while an owner/co-owner item is
pending and sends mode-aware owner notifications (notify.json beside
this file: {"mode": "semi", "owner_chat": <numeric id>, "events": {...}};
override paths with BALE_NOTIFY_FILE / BALE_NOTIFY_STATE_FILE /
BALE_FASTLANE_LOG). A notification is recorded as sent only after the
send actually succeeds; failures retry with exponential backoff.

Only an owner/co-owner tap resolves an approval: that is the
receiver-computed is_owner flag (numeric id based) on the queued item.
Tokens are never logged; log lines are redacted and the log rotates.
"""
from __future__ import annotations

import importlib.util
import inspect
import json
import os
import re
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

try:
    import fcntl
except ImportError:  # Windows: approvals fallback runs unlocked
    fcntl = None

BASE = Path(__file__).resolve().parent
REPO = BASE.parent
LOG = Path(os.environ.get("BALE_FASTLANE_LOG", BASE / "fastlane.log"))
NOTIFY = Path(os.environ.get("BALE_NOTIFY_FILE", BASE / "notify.json"))
NOTIFY_STATE = Path(os.environ.get("BALE_NOTIFY_STATE_FILE",
                                   BASE / ".notify-state.json"))

DECISIONS = ("approve", "reject")
_AID_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")
_TOKEN_SHAPE_RE = re.compile(r"\b\d{6,}:[A-Za-z0-9_-]{20,}\b")
_BOT_URL_RE = re.compile(r"/bot[^/\s]+/")

LOG_MAX_BYTES = 1024 * 1024
LOG_BACKUPS = 3
TYPING_INTERVAL = 4.0
TYPING_TTL = 300.0
TYPING_CAP = 1000
HANDLED_CAP = 5000
RETRY_BASE = 5.0        # approval-handler retry backoff, seconds
RETRY_CAP = 300.0
NOTIFY_RETRY_BASE = 30.0
NOTIFY_RETRY_CAP = 1800.0


# ---------------------------------------------------------------- logging

def _redact(text):
    """Strip anything token-shaped before it reaches the log."""
    text = str(text)
    for name in ("BALE_BOT_TOKEN", "BALE_QUEUE_TOKEN"):
        secret = os.environ.get(name, "")
        if secret:
            text = text.replace(secret, "<redacted>")
    text = _BOT_URL_RE.sub("/bot<redacted>/", text)
    return _TOKEN_SHAPE_RE.sub("<redacted>", text)


def rotate_log(path, max_bytes=LOG_MAX_BYTES, backups=LOG_BACKUPS):
    """Rotate path -> path.1 -> path.2 ... when it reaches max_bytes.

    Returns True when a rotation happened. Pure filesystem helper so
    the cap is unit-testable without the polling loop.
    """
    path = Path(path)
    try:
        if not path.exists() or path.stat().st_size < max_bytes:
            return False
    except OSError:
        return False
    for i in range(backups, 0, -1):
        src = path if i == 1 else path.with_name(f"{path.name}.{i - 1}")
        dst = path.with_name(f"{path.name}.{i}")
        try:
            if src.exists():
                src.replace(dst)
        except OSError:
            pass
    return True


def log(msg, path=None, max_bytes=LOG_MAX_BYTES):
    path = Path(path) if path is not None else LOG
    # One physical line per entry: embedded newlines from untrusted
    # callback data must not forge extra log lines.
    clean = _redact(msg).replace("\r", " ").replace("\n", " ")
    line = f"{int(time.time())} {clean}\n"
    try:
        rotate_log(path, max_bytes=max_bytes)
        existed = path.exists()
        with path.open("a", encoding="utf-8") as fh:
            fh.write(line)
        if not existed:
            os.chmod(path, 0o600)
    except OSError:
        pass  # logging must never kill the polling loop


_last_throttled = {}


def log_throttled(key, msg, interval=60.0, now=None):
    now = time.time() if now is None else now
    if now - _last_throttled.get(key, 0.0) >= interval:
        _last_throttled[key] = now
        log(msg)


# ------------------------------------------------------------- Bot API I/O

def helper_path(environ=None):
    """Bot API helper module: $BALE_API_HELPER or ../client/bale_api.py."""
    environ = os.environ if environ is None else environ
    override = environ.get("BALE_API_HELPER", "").strip()
    if override:
        path = Path(override).expanduser()
        return path if path.is_absolute() else (Path.cwd() / path).resolve()
    return REPO / "client" / "bale_api.py"


_api_cache = {"path": None, "module": None, "retry_after": 0.0}


def _load_module(name, path):
    spec = importlib.util.spec_from_file_location(name, str(path))
    if spec is None or spec.loader is None:
        raise ImportError(f"cannot load module from {path}")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def load_api(now=None):
    """Import the helper once; retry a failed load at most every 60 s."""
    now = time.time() if now is None else now
    path = helper_path()
    if _api_cache["module"] is not None and _api_cache["path"] == path:
        return _api_cache["module"]
    if now < _api_cache["retry_after"] and _api_cache["path"] == path:
        return None
    try:
        module = _load_module("bale_fastlane_api_helper", path)
        if not callable(getattr(module, "call", None)):
            raise ImportError(f"{path} has no call(method, params) function")
    except Exception as exc:  # missing file, Muse-only deps, syntax, ...
        _api_cache.update(path=path, module=None, retry_after=now + 60.0)
        log_throttled("api-helper",
                      f"bot api helper unavailable ({path}): "
                      f"{type(exc).__name__}: {exc}", now=now)
        return None
    _api_cache.update(path=path, module=module, retry_after=0.0)
    return module


def api_call(method, params, timeout=15):
    """Call the Bot API helper in-process. Returns (ok, result|error).

    Helpers raise SystemExit on API errors (bale_api/bale_muse do), so
    that is caught here and turned into a plain failure value.
    """
    module = load_api()
    if module is None:
        return False, "bot api helper unavailable"
    try:
        try:
            accepts_timeout = "timeout" in inspect.signature(module.call).parameters
        except (TypeError, ValueError):
            accepts_timeout = False
        if accepts_timeout:
            return True, module.call(method, params, timeout=timeout)
        return True, module.call(method, params)
    except SystemExit as exc:
        return False, _redact(exc.code)[:300]
    except Exception as exc:
        return False, _redact(f"{type(exc).__name__}: {exc}")[:300]


# --------------------------------------------------------------- queue I/O

class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        raise RuntimeError("redirect refused, verify the endpoint")


def queue_url(environ=None):
    environ = os.environ if environ is None else environ
    return environ.get("BALE_QUEUE_URL",
                       "https://gw.example.com/bale-webhook.php")


def queue_token(environ=None, secrets_path=None):
    """Queue token from env, else client/.secrets.json (bale_queue.py
    convention). Never logged, never put in a URL."""
    environ = os.environ if environ is None else environ
    if environ.get("BALE_QUEUE_TOKEN"):
        return environ["BALE_QUEUE_TOKEN"]
    secrets_path = (Path(secrets_path) if secrets_path is not None
                    else REPO / "client" / ".secrets.json")
    return json.loads(secrets_path.read_text(encoding="utf-8"))["queue_token"]


def queue_request(method, query, body=None, timeout=10):
    data = json.dumps(body).encode("utf-8") if body is not None else None
    request = urllib.request.Request(
        f"{queue_url()}?{query}", data=data, method=method,
        headers={"X-Queue-Token": queue_token(),
                 "Content-Type": "application/json"})
    opener = urllib.request.build_opener(_NoRedirect())
    with opener.open(request, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8"))


def fetch():
    """Fetched queue payload dict, or None on any failure."""
    try:
        data = queue_request("GET", "fetch=1")
    except Exception as exc:
        log_throttled("fetch", f"queue fetch failed: "
                               f"{type(exc).__name__}: {exc}")
        return None
    return data if isinstance(data, dict) else None


def ack(upto):
    """Prefix-ack up to update_id. Returns True only on confirmed ok."""
    try:
        result = queue_request("POST", "ack=1", {"upto_update_id": int(upto)})
    except Exception as exc:
        log_throttled("ack", f"queue ack upto={upto} failed: "
                             f"{type(exc).__name__}: {exc}")
        return False
    return bool(isinstance(result, dict) and result.get("ok"))


# ---------------------------------------------------------------- approvals

_approvals_cache = {"module": None, "retry_after": 0.0}


def load_approvals(now=None):
    now = time.time() if now is None else now
    if _approvals_cache["module"] is not None:
        return _approvals_cache["module"]
    if now < _approvals_cache["retry_after"]:
        return None
    try:
        module = _load_module("bale_fastlane_approvals",
                              BASE / "bale_approvals.py")
    except Exception as exc:
        _approvals_cache["retry_after"] = now + 60.0
        log_throttled("approvals",
                      f"approvals module unavailable: "
                      f"{type(exc).__name__}: {exc}", now=now)
        return None
    _approvals_cache["module"] = module
    return module


def resolve_approval(aid, decision, approvals=None):
    """Resolve once. Returns (ok, payload) like bale_approvals does.

    Prefers the module's locked resolve_approval(); falls back to a
    direct load/prune/save under the same "<store>.lock" convention
    for an older bale_approvals.py. Raises on store I/O errors so the
    caller can retry instead of acking the tap away.
    """
    module = approvals if approvals is not None else load_approvals()
    if module is None:
        raise RuntimeError("approvals module unavailable")
    resolve = getattr(module, "resolve_approval", None)
    if callable(resolve):
        return resolve(aid, decision)
    store = Path(module.STORE)
    lock_fh = None
    try:
        if fcntl is not None:
            store.parent.mkdir(parents=True, exist_ok=True)
            lock_fh = (store.with_name(store.name + ".lock")).open("a+b")
            fcntl.flock(lock_fh, fcntl.LOCK_EX)
        data = module.prune(module.load())
        item = data.get(aid)
        if not item:
            return False, {"ok": False, "error": "not_found_or_expired"}
        if item.get("status") != "pending":
            return False, {"ok": False, "error": "already_resolved",
                           "status": item.get("status")}
        item["status"] = "approved" if decision == "approve" else "rejected"
        item["resolved_at"] = int(time.time())
        module.save(data)
        return True, {"ok": True, "approval": item}
    finally:
        if lock_fh is not None:
            try:
                fcntl.flock(lock_fh, fcntl.LOCK_UN)
            except OSError:
                pass
            lock_fh.close()


def parse_callback(data):
    """'appr:<id>:approve|reject' -> (approval_id, decision) or None.

    Anything else -- wrong part count, empty/odd id, decision outside
    the allowlist, non-string data -- is malformed and must not act.
    """
    if not isinstance(data, str):
        return None
    parts = data.split(":")
    if len(parts) != 3 or parts[0] != "appr":
        return None
    aid, decision = parts[1], parts[2]
    if not _AID_RE.match(aid) or decision not in DECISIONS:
        return None
    return aid, decision


def _callback(item):
    update = item.get("update") if isinstance(item, dict) else None
    cb = update.get("callback_query") if isinstance(update, dict) else None
    return cb if isinstance(cb, dict) else None


def is_approval_item(item):
    cb = _callback(item)
    return bool(cb) and isinstance(cb.get("data"), str) \
        and cb["data"].startswith("appr:")


def _edit(chat_id, message_id, text):
    if chat_id is None or message_id is None:
        return False, "no chat/message id to edit"
    ok, result = api_call("editMessageText",
                          {"chat_id": chat_id, "message_id": message_id,
                           "text": text})
    if not ok and "not modified" in str(result).lower():
        return True, result  # already shows this text; buttons are gone
    return ok, result


def handle(item, resolver=None, editor=None, answerer=None):
    """Handle one approval callback. True = terminal (safe to ack in
    prefix position); False = transient failure, retry with backoff."""
    resolver = resolver or resolve_approval
    editor = editor or _edit
    cb = _callback(item) or {}
    parsed = parse_callback(cb.get("data", ""))
    if parsed is None:
        log(f"malformed approval callback ignored data={cb.get('data')!r:.120}")
        return True
    aid, decision = parsed
    if not item.get("is_owner"):
        # is_owner is receiver-computed from the numeric sender id;
        # usernames/display names are never trusted for this.
        log(f"non-owner tap ignored approval={aid}")
        if answerer is not None:
            answerer(cb)
        elif cb.get("id"):
            api_call("answerCallbackQuery",
                     {"callback_query_id": cb["id"],
                      "text": "فقط مالک می‌تونه این درخواست رو تأیید یا رد کنه.",
                      "show_alert": False})
        return True
    try:
        ok, payload = resolver(aid, decision)
    except Exception as exc:
        log(f"resolve error approval={aid}: {type(exc).__name__}: {exc}")
        return False
    payload = payload if isinstance(payload, dict) else {}
    if ok:
        status = (payload.get("approval") or {}).get(
            "status", "approved" if decision == "approve" else "rejected")
    elif payload.get("error") == "already_resolved":
        status = payload.get("status")
    elif payload.get("error") == "not_found_or_expired":
        log(f"resolve failed approval={aid}: not_found_or_expired")
        return True
    else:
        log(f"resolve failed approval={aid}: {payload.get('error')!r}")
        return False
    # Edit to the *actual* stored outcome, which may differ from this
    # tap if another tap (or the agent hook) resolved it first.
    text = "✅ تأیید شد" if status == "approved" else "❌ رد شد"
    msg = cb.get("message") if isinstance(cb.get("message"), dict) else {}
    chat = msg.get("chat") if isinstance(msg.get("chat"), dict) else {}
    edit_ok, edit_err = editor(chat.get("id"), msg.get("message_id"), text)
    if edit_ok:
        log(f"resolved approval={aid} status={status} edit_ok=True")
        return True
    log(f"resolved approval={aid} status={status} edit_ok=False: {edit_err}")
    # First resolve + failed edit: retry once via the already_resolved
    # path. If it was already resolved before this tap, the edit is
    # cosmetic and a failure must not loop forever.
    return not ok


def _update_id(item):
    update = item.get("update") if isinstance(item, dict) else None
    uid = update.get("update_id") if isinstance(update, dict) else None
    return uid if isinstance(uid, int) and not isinstance(uid, bool) else None


def prune_handled(handled, current_ids, cap=HANDLED_CAP):
    """Bound the handled-cache: forget ids no longer queued, cap size."""
    current = set(current_ids)
    for uid in [u for u in handled if u not in current]:
        del handled[uid]
    while len(handled) > cap:
        handled.pop(next(iter(handled)))
    return handled


def process_approvals(items, handled, handler=None, ack_fn=None, now=None):
    """Process every appr: callback in the batch, wherever it sits.

    Non-approval items are left for the agent and never acked: the
    returned ack_upto covers only the contiguous prefix (in update_id
    order) of terminally handled approval items, or None. Handled
    items behind an agent item stay in `handled` so later cycles skip
    them instead of re-resolving; transient failures retry with
    exponential backoff instead of every second.
    """
    handler = handler or handle
    now = time.time() if now is None else now
    ordered = sorted((it for it in items if _update_id(it) is not None),
                     key=_update_id)
    prune_handled(handled, [_update_id(it) for it in ordered])
    ack_upto = None
    prefix_open = True
    for item in ordered:
        uid = _update_id(item)
        if not is_approval_item(item):
            prefix_open = False
            continue
        entry = handled.get(uid)
        if entry is None or (not entry["terminal"]
                             and now >= entry["next_try"]):
            attempts = (entry or {}).get("attempts", 0) + 1
            try:
                terminal = bool(handler(item))
            except Exception as exc:
                log(f"approval handler error update={uid}: "
                    f"{type(exc).__name__}: {exc}")
                terminal = False
            entry = {"terminal": terminal, "attempts": attempts,
                     "next_try": now + min(RETRY_CAP,
                                            RETRY_BASE * 2 ** (attempts - 1))}
            handled[uid] = entry
        if prefix_open and entry["terminal"]:
            ack_upto = uid
        else:
            prefix_open = False
    if ack_upto is not None and ack_fn is not None:
        ack_fn(ack_upto)
    return ack_upto


# ------------------------------------------------------------------- typing

def prune_typing_seen(seen, now, ttl=TYPING_TTL, cap=TYPING_CAP):
    """Drop stale typing entries (item gone) and cap the dict size,
    keeping the most recently refreshed entries."""
    for uid in [u for u, ts in seen.items() if now - ts > ttl]:
        del seen[uid]
    while len(seen) > cap:
        seen.pop(min(seen, key=seen.get))
    return seen


def typing(chat_id):
    # Bale wants chat_id as a string here; numeric returns HTTP 400.
    ok, err = api_call("sendChatAction",
                       {"chat_id": str(chat_id), "action": "typing"},
                       timeout=10)
    if not ok:
        log_throttled("typing", f"typing failed chat={chat_id}: {err}")
    return ok


def process_typing(items, seen, sender=None, now=None,
                   interval=TYPING_INTERVAL):
    """Repeat typing every `interval` s while an owner item is pending."""
    sender = sender or typing
    now = time.time() if now is None else now
    prune_typing_seen(seen, now)
    for item in items:
        if not isinstance(item, dict) or not item.get("is_owner"):
            continue
        update = item.get("update")
        msg = update.get("message") if isinstance(update, dict) else None
        uid = _update_id(item)
        chat = msg.get("chat") if isinstance(msg, dict) else None
        chat_id = chat.get("id") if isinstance(chat, dict) else None
        if uid is None or chat_id is None or not msg:
            continue
        if now - seen.get(uid, 0.0) >= interval:
            # Record the attempt even on failure: retrying every second
            # would spam the API while it is down.
            seen[uid] = now
            try:
                sender(chat_id)
            except Exception as exc:
                log_throttled("typing",
                              f"typing error chat={chat_id}: "
                              f"{type(exc).__name__}: {exc}", now=now)
    prune_typing_seen(seen, now)
    return seen


# -------------------------------------------------------------- notifications

def notify_cfg(path=None):
    try:
        cfg = json.loads((Path(path) if path else NOTIFY)
                         .read_text(encoding="utf-8"))
        return cfg if isinstance(cfg, dict) else {}
    except Exception:
        return {"mode": "semi", "owner_chat": 0, "events": {}}


def notify(text, cfg=None):
    """Send one owner notification. True only if Bale accepted it."""
    cfg = notify_cfg() if cfg is None else cfg
    if not cfg.get("owner_chat"):
        return False
    ok, err = api_call("sendMessage",
                       {"chat_id": str(cfg["owner_chat"]), "text": text})
    if ok:
        log("notify sent")
    else:
        log(f"notify failed: {err}")
    return ok


def collect_notifications(data, items, cfg):
    """[(key, state_list, id, text, enabled)] for this fetch payload.

    semi: pending users, new groups, group auto-whitelist.
    private: pending users only. admit_reason is matched exactly as
    the receiver records it ("group_auto_whitelist").
    """
    mode = cfg.get("mode", "semi")
    events = cfg.get("events") or {}
    out = []
    pending = data.get("pending_users") if isinstance(data, dict) else None
    for uid, info in (pending or {}).items():
        info = info if isinstance(info, dict) else {}
        out.append((f"pending:{uid}", "pending", str(uid),
                    "🔔 یه نفر به ربات پیام خصوصی داده و جواب نگرفته:\n"
                    f"{info.get('name', '')} (@{info.get('username', '')})\n"
                    "اگه می‌خوای فعالش کنم بگو.",
                    bool(events.get("pending_user", True))))
    if mode != "semi":
        return out
    seen_groups = data.get("seen_groups") if isinstance(data, dict) else None
    for gid, info in (seen_groups or {}).items():
        info = info if isinstance(info, dict) else {}
        out.append((f"group:{gid}", "groups", str(gid),
                    f"🔔 ربات به یه گروه تازه اضافه شد: «{info.get('title', '')}»\n"
                    "تا وقتی خودت توی گروه صداش نزنی، به کسی جواب نمی‌ده.",
                    bool(events.get("new_group", True))))
    for item in items or []:
        if not isinstance(item, dict) \
                or item.get("admit_reason") != "group_auto_whitelist":
            continue
        update = item.get("update")
        msg = update.get("message") if isinstance(update, dict) else None
        chat = msg.get("chat") if isinstance(msg, dict) else None
        if not isinstance(chat, dict):
            continue
        if chat.get("id") is None:
            continue
        gid = str(chat["id"])
        out.append((f"whitelist:{gid}", "whitelisted", gid,
                    f"✅ گروه «{chat.get('title', '')}» با صدازدن خودت فعال شد؛ "
                    "از این به بعد بقیه هم می‌تونن توی این گروه از ربات بپرسن.",
                    bool(events.get("auto_whitelist", True))))
    return out


def _load_notify_state(path):
    try:
        state = json.loads(Path(path).read_text(encoding="utf-8"))
    except Exception:
        state = {}
    if not isinstance(state, dict):
        state = {}
    for name in ("pending", "groups", "whitelisted"):
        if not isinstance(state.get(name), list):
            state[name] = []
        state[name] = [str(v) for v in state[name]]
    if not isinstance(state.get("retry"), dict):
        state["retry"] = {}
    return state


def _save_notify_state(path, state):
    path = Path(path)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(json.dumps(state, ensure_ascii=False), encoding="utf-8")
    os.chmod(tmp, 0o600)
    tmp.replace(path)


def check_notifications(data, items, sender=None, cfg=None,
                        state_path=None, now=None):
    """Send due owner notifications; record each only after success.

    A failed send is NOT marked notified: it stays due and retries on
    a later cycle with exponential backoff (30 s doubling, 30 min
    cap), persisted in the state file so a restart cannot spam.
    Disabled events / no owner_chat are marked seen without sending,
    as before. Returns the state dict.
    """
    cfg = notify_cfg() if cfg is None else cfg
    state_path = NOTIFY_STATE if state_path is None else Path(state_path)
    now = time.time() if now is None else now
    sender = sender or (lambda text: notify(text, cfg=cfg))
    state = _load_notify_state(state_path)
    changed = False
    entries = collect_notifications(data, items, cfg)
    # A failed notification must survive its source disappearing --
    # e.g. the agent acks the auto-whitelist item before the retry --
    # so the retry entry carries the text and is re-offered here.
    known = {entry[0] for entry in entries}
    event_for = {"pending": "pending_user", "groups": "new_group",
                 "whitelisted": "auto_whitelist"}
    for key, retry in list(state["retry"].items()):
        if key in known or not isinstance(retry, dict) \
                or not retry.get("text") or retry.get("list") not in event_for:
            continue
        if retry["list"] != "pending" and cfg.get("mode", "semi") != "semi":
            continue  # group events stay unsent in private mode
        events = cfg.get("events") or {}
        entries.append((key, retry["list"], str(retry.get("id", "")),
                        retry["text"],
                        bool(events.get(event_for[retry["list"]], True))))
    for key, list_name, ident, text, enabled in entries:
        if ident in state[list_name]:
            if key in state["retry"]:
                del state["retry"][key]
                changed = True
            continue
        if not enabled or not cfg.get("owner_chat"):
            state[list_name].append(ident)
            state["retry"].pop(key, None)
            changed = True
            continue
        retry = state["retry"].get(key) or {}
        if now < float(retry.get("next_try", 0)):
            continue  # backing off; do not spam every second
        try:
            sent = bool(sender(text))
        except Exception as exc:
            log(f"notify error key={key}: {type(exc).__name__}: {exc}")
            sent = False
        if sent:
            state[list_name].append(ident)
            state["retry"].pop(key, None)
        else:
            attempts = int(retry.get("attempts", 0)) + 1
            state["retry"][key] = {
                "attempts": attempts,
                "next_try": now + min(NOTIFY_RETRY_CAP,
                                       NOTIFY_RETRY_BASE * 2 ** (attempts - 1)),
                "list": list_name, "id": ident, "text": text,
            }
            while len(state["retry"]) > 1000:
                state["retry"].pop(next(iter(state["retry"])))
            log(f"notify not marked (send failed) key={key} "
                f"attempt={attempts}")
        changed = True
    if changed:
        try:
            _save_notify_state(state_path, state)
        except OSError as exc:
            log(f"notify state save failed: {exc}")
    return state


# --------------------------------------------------------------------- main

def main():
    log("fastlane started")
    typing_seen = {}   # update_id -> last typing time; repeat while pending
    handled = {}       # update_id -> approval outcome, until acked away
    while True:
        try:
            data = fetch()
            if data:
                items = data.get("items") or []
                check_notifications(data, items)
                process_typing(items, typing_seen)
                process_approvals(items, handled, ack_fn=ack)
        except KeyboardInterrupt:
            log("fastlane stopped")
            return 0
        except Exception as exc:  # keep polling no matter what
            log_throttled("loop", f"error: {type(exc).__name__}: {exc}")
        time.sleep(1)


if __name__ == "__main__":
    sys.exit(main())
