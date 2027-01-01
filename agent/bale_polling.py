#!/usr/bin/env python3
"""No-host polling receiver: getUpdates long-polling instead of a webhook.

For users with no public HTTPS host. Runs on the agent machine, long-polls
the Bale Bot API, applies the SAME admission policy as
webhook/bale-webhook.php (modes, owner/co-owners, media gate, blocklist,
group addressing, semi auto-whitelist, rate limits, dedupe) and appends
admitted updates to queue.jsonl in the same record shape the webhook
receiver writes: {received_at, admit_reason, is_owner, media, update}.

Trade-off vs the webhook: no server at all, but every update (including
spam) reaches this machine before filtering, latency is the long-poll
cycle, and the bot token must be available to this process. Fine for
private, workable for semi, not recommended for public (docs/MODES.md).

The token comes from BALE_BOT_TOKEN only. It is never printed, logged, or
put in a file or command argument; error messages never include the URL.

Usage:
  BALE_BOT_TOKEN=... python3 agent/bale_polling.py --config polling-config.json
  BALE_BOT_TOKEN=... python3 agent/bale_polling.py --once   # one poll cycle

If a webhook is still set on the bot, getUpdates fails with HTTP 409.
Delete it first (client/bale_api.py call --method deleteWebhook) — but only
if that webhook is yours to disconnect; see AGENTS.md hard rule 3.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import sys
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone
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


def _try_lock_file(fh) -> bool:
    """Non-blocking exclusive lock on an open file; True if acquired.

    POSIX uses fcntl.flock, Windows msvcrt.locking. With neither backend
    this warns and returns True (no-op) so the poller still runs, just
    without single-instance protection.
    """
    if fcntl is not None:
        try:
            fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return True
        except OSError:
            return False
    if msvcrt is not None:
        fh.seek(0)
        if fh.read(1) == b"":
            fh.write(b"\0")
            fh.flush()
        fh.seek(0)
        try:
            msvcrt.locking(fh.fileno(), msvcrt.LK_NBLCK, 1)
            return True
        except OSError:
            return False
    print("warning: no file-lock backend (fcntl/msvcrt) on this platform; "
          "single-instance lock disabled", file=sys.stderr)
    return True


class NoRedirect(urllib.request.HTTPRedirectHandler):
    """Refuse redirects: the request URL carries the bot token, and a
    redirect could forward it (or the POST body) to another host.
    Same pattern as client/bale_api.py."""

    def redirect_request(self, *args):  # noqa: D102
        raise RuntimeError("redirect refused, verify the endpoint")


def _urlopen_no_redirect(request, timeout):
    return urllib.request.build_opener(NoRedirect()).open(
        request, timeout=timeout)

DEFAULTS = {
    "owner_id": 0,               # 0 = bootstrap, queues nothing
    "co_owner_ids": [],
    "bot_id": 0,
    "bot_username": "",
    "mode": "semi",              # private | semi | public
    "allowed_chats": [],
    "allowed_users": [],
    "commands": ["ask"],
    "max_text": 2000,
    "max_media_bytes": 20971520,  # 20 MiB, Bale getFile limit
    "cooldown_secs": 20,
    "per_10min": 5,
    "per_day": 20,
    "global_per_day": 60,
    "burst_limit": 10,
    "burst_pause_secs": 1800,
    "poll_timeout_secs": 25,
}


class WebhookConflict(Exception):
    """getUpdates returned 409: a webhook is still set on this bot."""


class ApiError(Exception):
    """Sanitized Bot API failure (never contains the token or URL)."""


# --- Policy: a faithful port of policy_decide()/extract_media() in PHP -----

def extract_media(msg: dict) -> dict | None:
    for mtype in ("document", "voice", "audio", "video"):
        f = msg.get(mtype)
        if isinstance(f, dict):
            return {"type": mtype,
                    "file_id": str(f.get("file_id") or ""),
                    "file_name": str(f.get("file_name") or ""),
                    "mime_type": str(f.get("mime_type") or ""),
                    "file_size": int(f.get("file_size") or 0),
                    "caption": str(msg.get("caption") or "")}
    photo = msg.get("photo")
    if isinstance(photo, list) and photo:
        best = None
        for size in photo:
            if isinstance(size, dict) and (
                    best is None
                    or int(size.get("file_size") or 0) > int(best.get("file_size") or 0)):
                best = size
        if best is not None:
            return {"type": "photo",
                    "file_id": str(best.get("file_id") or ""),
                    "file_name": "",
                    "mime_type": "image/jpeg",
                    "file_size": int(best.get("file_size") or 0),
                    "caption": str(msg.get("caption") or "")}
    return None


def _ints(values) -> list[int]:
    out = []
    for v in values or []:
        try:
            out.append(int(v))
        except (TypeError, ValueError):
            continue
    return out


def policy_decide(update: dict, config: dict):
    """Return (admit, reason, sender_id, is_owner, media). Pure function."""
    owner_id = int(config.get("owner_id") or 0)
    if owner_id == 0:
        return False, "bootstrap_no_owner", 0, False, None

    msg = update.get("message")
    cb = update.get("callback_query")
    if isinstance(cb, dict):
        sender_id = int((cb.get("from") or {}).get("id") or 0)
        chat = (cb.get("message") or {}).get("chat") or {}
        text = ""
    elif isinstance(msg, dict):
        sender_id = int((msg.get("from") or {}).get("id") or 0)
        chat = msg.get("chat") or {}
        text = str(msg.get("text") or msg.get("caption") or "")
    else:
        return False, "not_a_message", 0, False, None
    if sender_id == 0:
        return False, "no_sender", 0, False, None

    co_owners = _ints(config.get("co_owner_ids")) + _ints(config.get("co_owners_file_ids"))
    is_owner = sender_id == owner_id or sender_id in co_owners
    trusted = is_owner or sender_id in _ints(config.get("allowed_users"))
    chat_type = str(chat.get("type") or "")
    chat_id = int(chat.get("id") or 0)
    if not is_owner:
        if chat_id in _ints(config.get("blocked_chats")):
            return False, "blocked_chat", sender_id, False, None
        if sender_id in _ints(config.get("blocked_users")):
            return False, "blocked_user", sender_id, False, None

    media = extract_media(msg) if cb is None and isinstance(msg, dict) else None
    if media is not None:
        if not is_owner:
            return False, "nonowner_media", sender_id, False, None
        if media["file_id"] == "":
            return False, "media_no_file_id", sender_id, True, None
        if media["file_size"] > int(config.get("max_media_bytes") or 20971520):
            return False, "media_too_large", sender_id, True, None
    if not is_owner:
        if cb is None and text.strip() == "":
            return False, "nonowner_media", sender_id, False, None
        if len(text) > int(config.get("max_text") or 2000):
            return False, "too_long", sender_id, False, None

    mode = config.get("mode") or "semi"
    if chat_type == "private":
        if mode == "public":
            return True, "private_public", sender_id, is_owner, media
        if mode == "private":
            if is_owner:
                return True, "private_owner", sender_id, True, media
            return False, "private_mode_stranger", sender_id, False, None
        if trusted:
            return True, "private_trusted", sender_id, is_owner, media
        return False, "private_stranger", sender_id, False, None

    if chat_type in ("group", "supergroup"):
        bot_username = str(config.get("bot_username") or "").lower()
        mentioned = bool(bot_username) and ("@" + bot_username) in text.lower()
        reply_from = 0
        if cb is None and isinstance(msg, dict):
            reply_from = int(((msg.get("reply_to_message") or {}).get("from") or {}).get("id") or 0)
        reply_to_bot = cb is None and reply_from == int(config.get("bot_id") or -1)
        commands = [str(c) for c in (config.get("commands") or ["ask"])]
        command = bool(commands) and re.match(
            r"/(" + "|".join(re.escape(c) for c in commands) + r")(@\S+)?(\s|$)",
            text.strip(), re.IGNORECASE) is not None
        addressed = mentioned or reply_to_bot or command
        if mode == "private":
            return False, "private_mode_group", sender_id, is_owner, None
        if mode == "public":
            if cb is not None:
                return True, "group_callback", sender_id, is_owner, None
            if addressed:
                return True, "group_public", sender_id, is_owner, media
            return False, "group_not_addressed", sender_id, is_owner, None
        allowed_chats = _ints(config.get("allowed_chats")) + _ints(config.get("auto_chats"))
        if chat_id not in allowed_chats:
            if is_owner and addressed:
                return True, "group_auto_whitelist", sender_id, True, media
            return False, "group_not_allowed", sender_id, is_owner, None
        if cb is not None:
            return True, "group_callback", sender_id, is_owner, None
        if addressed:
            return True, "group_addressed", sender_id, is_owner, media
        return False, "group_not_addressed", sender_id, is_owner, None

    return False, "chat_type_" + chat_type, sender_id, is_owner, None


# --- Rate limits: same state shape and thresholds as PHP rate_ok() ---------

class RateLimiter:
    def __init__(self, state: dict | None = None):
        self.state = state if isinstance(state, dict) else {}

    def check(self, config: dict, sender_id: int, is_owner: bool,
              now: int | None = None) -> tuple[bool, str]:
        if is_owner:
            return True, "owner"
        now = int(time.time()) if now is None else now
        # UTC day bucket: local time would shift the daily caps with the
        # host timezone / DST and disagree with other receivers.
        today = datetime.fromtimestamp(now, timezone.utc).date().isoformat()
        state = self.state
        if state.get("day") != today:
            state = {"day": today, "users": {}, "global_day": 0,
                     "burst": [], "paused_until": 0}
            self.state = state
        user = state["users"].get(str(sender_id)) or {
            "recent": [], "day_count": 0, "last": 0}
        user["recent"] = [t for t in user["recent"] if now - int(t) < 600]
        state["burst"] = [t for t in state["burst"] if now - int(t) < 300]
        if now < int(state["paused_until"]):
            reason = "burst_paused"
        elif now - int(user["last"]) < int(config.get("cooldown_secs", 20)):
            reason = "cooldown"
        elif len(user["recent"]) >= int(config.get("per_10min", 5)):
            reason = "per_10min"
        elif int(user["day_count"]) >= int(config.get("per_day", 20)):
            reason = "per_day"
        elif int(state["global_day"]) >= int(config.get("global_per_day", 60)):
            reason = "global_per_day"
        else:
            reason = "ok"
        if reason == "ok":
            user["recent"].append(now)
            user["day_count"] = int(user["day_count"]) + 1
            user["last"] = now
            state["users"][str(sender_id)] = user
            state["global_day"] = int(state["global_day"]) + 1
            state["burst"].append(now)
            if len(state["burst"]) >= int(config.get("burst_limit", 10)):
                state["paused_until"] = now + int(config.get("burst_pause_secs", 1800))
                state["burst"] = []
        return reason == "ok", reason


# --- Poller -----------------------------------------------------------------

def _read_json(path: Path, fallback):
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return fallback
    return data


def _write_json(path: Path, data) -> None:
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
    os.replace(tmp, path)


class Poller:
    """One polling receiver bound to a config + local data directory.

    Runtime files mirror the webhook receiver's data dir so agent-side
    tooling sees the same shapes: queue.jsonl, counter.json, state.json,
    auto-chats.json, co-owners.json, allowed-users.json, blocked.json,
    plus offset.json (getUpdates offset; polling only).
    """

    def __init__(self, config: dict, data_dir: Path, fetch=None):
        self.config = {**DEFAULTS, **config}
        self.data_dir = Path(data_dir)
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self.fetch = fetch or self._fetch_http
        self.counter = _read_json(self.data_dir / "counter.json", {})
        if not isinstance(self.counter, dict):
            self.counter = {}
        self.counter.setdefault("pending", 0)
        self.counter.setdefault("last_update_id", 0)
        offset_data = _read_json(self.data_dir / "offset.json", {})
        self.offset = int(offset_data.get("offset") or 0) \
            if isinstance(offset_data, dict) else 0
        self.rate = RateLimiter(_read_json(self.data_dir / "state.json", {}))

    # -- Bot API --
    def _fetch_http(self, offset: int, timeout: int) -> list:
        token = os.environ.get("BALE_BOT_TOKEN", "")
        if not token:
            raise ApiError("set BALE_BOT_TOKEN (never commit or print it)")
        host = os.environ.get("BALE_API_HOST", "tapi.bale.ai")
        body = json.dumps({
            "offset": offset, "timeout": timeout,
            "allowed_updates": ["message", "callback_query", "my_chat_member"],
        }).encode("utf-8")
        request = urllib.request.Request(
            f"https://{host}/bot{token}/getUpdates", data=body,
            headers={"Content-Type": "application/json"}, method="POST")
        try:
            with _urlopen_no_redirect(request, timeout + 15) as resp:
                payload = json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            if exc.code == 409:
                raise WebhookConflict() from None
            raise ApiError(f"getUpdates HTTP {exc.code}") from None
        except RuntimeError:
            # NoRedirect refusal; message carries no token/URL.
            raise ApiError("getUpdates redirect refused, "
                           "verify the endpoint") from None
        except (urllib.error.URLError, TimeoutError, ValueError) as exc:
            raise ApiError(f"getUpdates failed: {type(exc).__name__}") from None
        if not payload.get("ok"):
            if int(payload.get("error_code") or 0) == 409:
                raise WebhookConflict()
            raise ApiError("getUpdates not ok: "
                           + str(payload.get("description") or "unknown error"))
        result = payload.get("result")
        return result if isinstance(result, list) else []

    # -- access lists (config + runtime files, same merge as PHP) --
    def _effective_config(self) -> dict:
        cfg = dict(self.config)
        auto = _read_json(self.data_dir / "auto-chats.json", [])
        if isinstance(auto, list):
            cfg["auto_chats"] = _ints(cfg.get("auto_chats")) + _ints(auto)
        co = _read_json(self.data_dir / "co-owners.json", [])
        if isinstance(co, list):
            cfg["co_owners_file_ids"] = _ints(co)
        allowed = _read_json(self.data_dir / "allowed-users.json", [])
        if isinstance(allowed, list):
            cfg["allowed_users"] = sorted(set(_ints(cfg.get("allowed_users")) + _ints(allowed)))
        blocked = _read_json(self.data_dir / "blocked.json", {})
        if isinstance(blocked, dict):
            cfg["blocked_chats"] = _ints(cfg.get("blocked_chats")) + _ints(blocked.get("chats"))
            cfg["blocked_users"] = _ints(cfg.get("blocked_users")) + _ints(blocked.get("users"))
        return cfg

    def process(self, update: dict, now: int | None = None) -> str:
        """Apply policy to one update; queue or drop. Returns the reason."""
        now = int(time.time()) if now is None else now
        counter = self.counter
        seen = _ints(counter.get("seen_ids"))
        update_id = int(update.get("update_id") or 0)
        if update_id in seen:
            return "duplicate"
        seen.append(update_id)
        counter["seen_ids"] = seen[-500:]
        counter["last_update_id"] = update_id

        seen_chat = ((update.get("message") or {}).get("chat")
                     or (update.get("my_chat_member") or {}).get("chat"))
        if isinstance(seen_chat, dict) and seen_chat.get("type") in ("group", "supergroup"):
            groups = counter.get("seen_groups") if isinstance(counter.get("seen_groups"), dict) else {}
            groups[str(int(seen_chat.get("id") or 0))] = {
                "title": str(seen_chat.get("title") or ""),
                "type": str(seen_chat.get("type") or ""),
                "last_seen": now,
            }
            counter["seen_groups"] = dict(list(groups.items())[-20:])

        cfg = self._effective_config()
        admit, reason, sender_id, is_owner, media = policy_decide(update, cfg)
        if admit and reason == "group_auto_whitelist":
            chat_id = int(((update.get("message") or {}).get("chat") or {}).get("id") or 0)
            auto = sorted(set(_ints(cfg.get("auto_chats")) + [chat_id]))
            _write_json(self.data_dir / "auto-chats.json", auto)
        if admit:
            admit, rate_reason = self.rate.check(cfg, sender_id, is_owner, now=now)
            if not admit:
                reason = rate_reason
            # Deliberate difference from PHP: admit_reason keeps the policy
            # reason (e.g. group_auto_whitelist, which the fast lane keys
            # on) instead of being overwritten with "ok"/"owner".
        if not admit and reason == "private_stranger":
            sender = (update.get("message") or {}).get("from") or {}
            pending = counter.get("pending_users") if isinstance(counter.get("pending_users"), dict) else {}
            pending[str(sender_id)] = {
                "username": str(sender.get("username") or ""),
                "name": (str(sender.get("first_name") or "") + " "
                         + str(sender.get("last_name") or "")).strip(),
                "last_seen": now,
            }
            counter["pending_users"] = dict(list(pending.items())[-10:])
        if not admit:
            counter["dropped"] = int(counter.get("dropped") or 0) + 1
            counter["last_drop_reason"] = reason
            self._persist()
            return reason
        record = {"received_at": now, "admit_reason": reason,
                  "is_owner": is_owner, "media": media, "update": update}
        with (self.data_dir / "queue.jsonl").open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(record, ensure_ascii=False) + "\n")
        counter["pending"] = int(counter.get("pending") or 0) + 1
        self._persist()
        return reason

    def _persist(self) -> None:
        _write_json(self.data_dir / "counter.json", self.counter)
        _write_json(self.data_dir / "state.json", self.rate.state)
        _write_json(self.data_dir / "offset.json", {"offset": self.offset})

    def poll_once(self) -> dict:
        """One long-poll cycle. Returns {fetched, queued, dropped}."""
        timeout = int(self.config.get("poll_timeout_secs") or 25)
        updates = self.fetch(self.offset, timeout)
        queued = dropped = 0
        for update in updates:
            if not isinstance(update, dict) or "update_id" not in update:
                continue
            reason = self.process(update)
            if reason == "duplicate":
                pass
            elif self._was_queued(reason):
                queued += 1
            else:
                dropped += 1
            # Advance past every seen update, admitted or dropped, so a
            # dropped stranger is never replayed.
            self.offset = max(self.offset, int(update["update_id"]) + 1)
        self._persist()
        return {"fetched": len(updates), "queued": queued, "dropped": dropped}

    @staticmethod
    def _was_queued(reason: str) -> bool:
        return reason in {
            "private_public", "private_owner", "private_trusted",
            "group_callback", "group_public", "group_auto_whitelist",
            "group_addressed",
        }


def load_config(path: str | None) -> dict:
    config: dict = {}
    if path:
        config = json.loads(Path(path).read_text(encoding="utf-8"))
        if not isinstance(config, dict):
            raise SystemExit(f"config must be a JSON object: {path}")
    # Environment overrides (handy for service units; token stays separate).
    for env_key, cfg_key, cast in (
            ("BALE_POLLING_MODE", "mode", str),
            ("BALE_POLLING_OWNER_ID", "owner_id", int),
            ("BALE_POLLING_BOT_ID", "bot_id", int),
            ("BALE_POLLING_BOT_USERNAME", "bot_username", str)):
        if os.environ.get(env_key):
            config[cfg_key] = cast(os.environ[env_key])
    return config


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(
        description="No-host Bale receiver: long-poll getUpdates, same "
                    "policy as the webhook receiver, queue to queue.jsonl.")
    parser.add_argument("--config", default=os.environ.get("BALE_POLLING_CONFIG"),
                        help="JSON config (see agent/polling-config.example.json)")
    parser.add_argument("--data-dir",
                        default=os.environ.get("BALE_POLLING_DATA_DIR", "bale-bridge-data"),
                        help="runtime data directory (queue, offset, state, lists)")
    parser.add_argument("--once", action="store_true",
                        help="one poll cycle, then exit (cron-friendly)")
    args = parser.parse_args(argv)

    poller = Poller(load_config(args.config), Path(args.data_dir))
    if int(poller.config.get("owner_id") or 0) == 0:
        print("warning: owner_id is 0 (bootstrap) — nothing will be queued",
              file=sys.stderr)
    # Single instance: two pollers on one bot fight over getUpdates.
    lock_path = poller.data_dir / ".polling.lock"
    lock_fh = lock_path.open("a+b")
    if not _try_lock_file(lock_fh):
        print("another bale_polling instance is running on this data dir",
              file=sys.stderr)
        return 2
    backoff = 1
    while True:
        try:
            result = poller.poll_once()
            backoff = 1
            if result["fetched"]:
                print(json.dumps(result), flush=True)
        except WebhookConflict:
            print("getUpdates conflict (409): a webhook is still set on this "
                  "bot. Check getWebhookInfo; if that webhook is yours to "
                  "disconnect, deleteWebhook first, then run polling.",
                  file=sys.stderr)
            return 2
        except ApiError as exc:
            print(str(exc), file=sys.stderr)
            if args.once:
                return 1
            time.sleep(backoff)
            backoff = min(backoff * 2, 60)
            continue
        except KeyboardInterrupt:
            return 0
        if args.once:
            return 0


if __name__ == "__main__":
    raise SystemExit(main())
