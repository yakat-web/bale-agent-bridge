#!/usr/bin/env python3
"""Bale Bot API helper for Muse (custom connector variant).

Muse-only: relies on Muse's custom-connector credential surrogate.
For any other runtime use ../client/bale_api.py with BALE_BOT_TOKEN.
Rename CREDENTIAL below to the connector id you registered
(see CONNECTOR.example.md).

The bot token never appears here: it lives in the Secure Vault and the
runtime swaps the surrogate in the URL path only on requests to
tapi.bale.ai. Payment methods are deliberately not allowlisted.
"""
from __future__ import annotations

import argparse
import json
import mimetypes
import sys
import uuid
import urllib.request
from pathlib import Path

sys.path.insert(0, "/opt/muse/skills/custom-connector-setup/bin")
from dynamic_credentials import dynamic_credential_entry, read_json_response

HOST = "tapi.bale.ai"
CREDENTIAL = "custom.bale"
MAX_TEXT = 4096
MAX_DOWNLOAD = 20 * 1024 * 1024
MEDIA_METHODS = {"document": "sendDocument", "photo": "sendPhoto",
                 "voice": "sendVoice", "audio": "sendAudio", "video": "sendVideo"}

ALLOWED_METHODS = {
    "getMe", "getUpdates", "setWebhook", "deleteWebhook", "getWebhookInfo",
    "sendMessage", "forwardMessage", "copyMessage", "editMessageText",
    "editMessageCaption", "editMessageReplyMarkup", "deleteMessage",
    "sendChatAction", "answerCallbackQuery", "getFile",
    "sendDocument", "sendPhoto", "sendVoice", "sendAudio", "sendVideo",
    "getChat", "getChatAdministrators", "getChatMembersCount", "getChatMember",
    "banChatMember", "unbanChatMember", "promoteChatMember", "leaveChat",
    "pinChatMessage", "unpinChatMessage", "unpinAllChatMessages",
    "setChatTitle", "setChatDescription", "deleteChatPhoto",
    "createChatInviteLink", "revokeChatInviteLink",
    "setMyCommands", "getMyCommands", "deleteMyCommands",
    "setMyName", "setMyDescription", "setMyShortDescription", "setMySettings",
}


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args):  # noqa: D102
        raise RuntimeError("redirect refused, verify the endpoint")


def call(method: str, params: dict | None = None, timeout: int = 35) -> dict:
    if method not in ALLOWED_METHODS:
        raise SystemExit(f"method not allowlisted: {method}")
    # The surrogate must stay unquoted as one whole path segment:
    # percent-encoding its colon stops the runtime swap (verified live
    # 2026-12-30: quoted -> 404 unauthenticated, raw segment -> 200).
    surrogate = dynamic_credential_entry(CREDENTIAL)["surrogate"]
    url = f"https://{HOST}/{surrogate}/{method}"
    body = json.dumps(params or {}, ensure_ascii=False).encode("utf-8")
    request = urllib.request.Request(
        url, data=body, headers={"Content-Type": "application/json"}, method="POST"
    )
    with urllib.request.build_opener(NoRedirect()).open(request, timeout=timeout) as resp:
        payload = read_json_response(resp)
    if not payload.get("ok"):
        raise SystemExit(json.dumps(payload, ensure_ascii=False))
    return payload.get("result")


def _surrogate() -> str:
    return dynamic_credential_entry(CREDENTIAL)["surrogate"]


def download(file_id: str, out_path: str, max_bytes: int = MAX_DOWNLOAD) -> dict:
    """getFile + stream the bytes to out_path, capped. The download URL is
    https://tapi.bale.ai/file/bot<token>/<file_path>; the surrogate goes in
    raw as one whole segment (same rule as call()), giving
    /file/<surrogate>/<file_path> for the runtime swap."""
    info = call("getFile", {"file_id": file_id})
    file_path = (info or {}).get("file_path") or ""
    if not file_path:
        raise SystemExit(f"getFile returned no file_path: {json.dumps(info, ensure_ascii=False)}")
    size = int((info or {}).get("file_size") or 0)
    if size > max_bytes:
        raise SystemExit(f"file too large: {size} > {max_bytes}")
    url = f"https://{HOST}/file/{_surrogate()}/{file_path.lstrip('/')}"
    request = urllib.request.Request(url, method="GET")
    total = 0
    dest = Path(out_path)
    dest.parent.mkdir(parents=True, exist_ok=True)
    with urllib.request.build_opener(NoRedirect()).open(request, timeout=120) as resp, \
            dest.open("wb") as fh:
        while True:
            chunk = resp.read(65536)
            if not chunk:
                break
            total += len(chunk)
            if total > max_bytes:
                fh.close()
                dest.unlink(missing_ok=True)
                raise SystemExit(f"download exceeded cap {max_bytes}")
            fh.write(chunk)
    return {"path": str(dest), "bytes": total, "file_path": file_path,
            "file_size": size or total}


def send_media(media_type: str, chat_id: str, file_path: str,
               caption: str = "", reply_to: int | None = None,
               reply_markup: dict | None = None) -> dict:
    method = MEDIA_METHODS[media_type]
    path = Path(file_path)
    data = path.read_bytes()
    boundary = "----bale" + uuid.uuid4().hex
    fields = {"chat_id": str(chat_id)}
    if caption:
        fields["caption"] = caption[:1024]
    if reply_to:
        fields["reply_to_message_id"] = str(reply_to)
    if reply_markup is not None:
        fields["reply_markup"] = json.dumps(reply_markup, ensure_ascii=False)
    body = b""
    for name, value in fields.items():
        body += (f"--{boundary}\r\nContent-Disposition: form-data; "
                 f'name="{name}"\r\n\r\n{value}\r\n').encode("utf-8")
    mime = mimetypes.guess_type(path.name)[0] or "application/octet-stream"
    body += (f"--{boundary}\r\nContent-Disposition: form-data; "
             f'name="{media_type}"; filename="{path.name}"\r\n'
             f"Content-Type: {mime}\r\n\r\n").encode("utf-8")
    body += data + f"\r\n--{boundary}--\r\n".encode("utf-8")
    url = f"https://{HOST}/{_surrogate()}/{method}"
    request = urllib.request.Request(
        url, data=body, method="POST",
        headers={"Content-Type": f"multipart/form-data; boundary={boundary}"})
    with urllib.request.build_opener(NoRedirect()).open(request, timeout=180) as resp:
        payload = read_json_response(resp)
    if not payload.get("ok"):
        raise SystemExit(json.dumps(payload, ensure_ascii=False))
    return payload.get("result")


def chunks(text: str, size: int = MAX_TEXT) -> list[str]:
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


def _load_keyboard(path: str | None) -> dict | None:
    if not path:
        return None
    data = json.loads(Path(path).read_text(encoding="utf-8"))
    if isinstance(data, list):
        return {"inline_keyboard": data}
    return data


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="cmd", required=True)

    sub.add_parser("me")

    p_updates = sub.add_parser("updates")
    p_updates.add_argument("--offset", type=int)
    p_updates.add_argument("--limit", type=int, default=100)
    p_updates.add_argument("--timeout", type=int, default=0)

    p_send = sub.add_parser("send")
    p_send.add_argument("--chat-id", required=True)
    p_send.add_argument("--text-file", required=True, help="UTF-8 file, or - for stdin")
    p_send.add_argument("--reply-to", type=int)
    p_send.add_argument("--keyboard-file", help='JSON inline keyboard rows or {inline_keyboard: [...]}')

    p_dl = sub.add_parser("download")
    p_dl.add_argument("--file-id", required=True)
    p_dl.add_argument("--out", required=True)
    p_dl.add_argument("--max-bytes", type=int, default=MAX_DOWNLOAD)

    p_media = sub.add_parser("send-media")
    p_media.add_argument("--chat-id", required=True)
    p_media.add_argument("--type", required=True, choices=sorted(MEDIA_METHODS))
    p_media.add_argument("--file", required=True)
    p_media.add_argument("--caption-file", help="UTF-8 caption file")
    p_media.add_argument("--reply-to", type=int)
    p_media.add_argument("--keyboard-file")

    p_call = sub.add_parser("call")
    p_call.add_argument("--method", required=True)
    p_call.add_argument("--params-file", help="JSON object file; omit for no params")

    args = parser.parse_args()

    if args.cmd == "me":
        result = call("getMe")
    elif args.cmd == "updates":
        params = {"limit": args.limit, "timeout": args.timeout}
        if args.offset is not None:
            params["offset"] = args.offset
        result = call("getUpdates", params, timeout=args.timeout + 15)
    elif args.cmd == "send":
        text = sys.stdin.read() if args.text_file == "-" else Path(args.text_file).read_text(encoding="utf-8")
        keyboard = _load_keyboard(args.keyboard_file)
        parts = chunks(text)
        result = []
        for i, part in enumerate(parts):
            params = {"chat_id": args.chat_id, "text": part}
            if i == 0 and args.reply_to:
                params["reply_to_message_id"] = args.reply_to
            if keyboard is not None and i == len(parts) - 1:
                params["reply_markup"] = keyboard
            result.append(call("sendMessage", params))
    elif args.cmd == "download":
        result = download(args.file_id, args.out, args.max_bytes)
    elif args.cmd == "send-media":
        caption = Path(args.caption_file).read_text(encoding="utf-8") if args.caption_file else ""
        result = send_media(args.type, args.chat_id, args.file, caption,
                            args.reply_to, _load_keyboard(args.keyboard_file))
    else:
        params = json.loads(Path(args.params_file).read_text(encoding="utf-8")) if args.params_file else {}
        if not isinstance(params, dict):
            raise SystemExit("params file must contain a JSON object")
        result = call(args.method, params)

    print(json.dumps(result, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
