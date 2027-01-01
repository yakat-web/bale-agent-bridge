#!/usr/bin/env python3
"""Fetch/ack the Bale webhook queue and manage receiver access lists.

Subcommands: count (public, no token), fetch, ack, access (show state),
access-action <action> <id> (whitelist_add/remove, coowner_add/remove,
allowed_add/remove, block_chat/unblock_chat, block_user/unblock_user).

Config via environment:
  BALE_QUEUE_URL    e.g. https://gw.example.com/bale-webhook.php
  BALE_QUEUE_TOKEN  queue token (sent only in X-Queue-Token header)
Or keep {"queue_token": "..."} in .secrets.json next to this file (chmod 600).
Never print the token.
"""
from __future__ import annotations

import argparse
import json
import sys
import urllib.request
from pathlib import Path

import os

BASE = os.environ.get("BALE_QUEUE_URL", "https://gw.example.com/bale-webhook.php")
SECRETS = Path(__file__).with_name(".secrets.json")


def token() -> str:
    if os.environ.get("BALE_QUEUE_TOKEN"):
        return os.environ["BALE_QUEUE_TOKEN"]
    return json.loads(SECRETS.read_text())["queue_token"]


def request(method: str, query: str, body: dict | None = None) -> dict:
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(
        f"{BASE}?{query}", data=data, method=method,
        headers={"X-Queue-Token": token(), "Content-Type": "application/json"},
    )
    with urllib.request.urlopen(req, timeout=20) as resp:
        return json.loads(resp.read().decode("utf-8"))


def main() -> None:
    parser = argparse.ArgumentParser()
    sub = parser.add_subparsers(dest="cmd", required=True)
    sub.add_parser("count")
    sub.add_parser("fetch")
    ack = sub.add_parser("ack")
    ack.add_argument("--upto", type=int, required=True)
    sub.add_parser("access")
    act = sub.add_parser("access-action")
    act.add_argument("action", choices=[
        "whitelist_add", "whitelist_remove", "coowner_add", "coowner_remove",
        "allowed_add", "allowed_remove", "block_chat", "unblock_chat",
        "block_user", "unblock_user"])
    act.add_argument("id", type=int)
    args = parser.parse_args()
    if args.cmd == "count":
        req = urllib.request.Request(f"{BASE}?count=1", method="GET")
        with urllib.request.urlopen(req, timeout=20) as resp:
            print(resp.read().decode("utf-8"))
    elif args.cmd == "fetch":
        print(json.dumps(request("GET", "fetch=1"), ensure_ascii=False, indent=2))
    elif args.cmd == "ack":
        print(json.dumps(request("POST", "ack=1", {"upto_update_id": args.upto}),
                         ensure_ascii=False))
    elif args.cmd == "access":
        print(json.dumps(request("GET", "access=1"), ensure_ascii=False, indent=2))
    else:
        print(json.dumps(request("POST", "access=1",
                                 {"action": args.action, "id": args.id}),
                         ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
