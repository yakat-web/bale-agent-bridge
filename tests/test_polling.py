#!/usr/bin/env python3
"""Polling receiver tests: policy parity with webhook/bale-webhook.php.

Synthetic updates only, no network. Run: python3 -m unittest discover tests
"""
import json
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "agent"))
import bale_polling as bp  # noqa: E402

CONFIG = {
    "owner_id": 111, "co_owner_ids": [444], "bot_id": 999,
    "bot_username": "my_bot", "mode": "semi",
    "allowed_chats": [-1001], "allowed_users": [222], "commands": ["ask"],
}


def msg(frm, chat_type, chat, text, reply_from=None, uid=1):
    m = {"from": {"id": frm}, "chat": {"id": chat, "type": chat_type},
         "text": text}
    if reply_from is not None:
        m["reply_to_message"] = {"from": {"id": reply_from}}
    return {"update_id": uid, "message": m}


def media_msg(frm, chat_type, chat, size, uid=1):
    return {"update_id": uid, "message": {
        "from": {"id": frm}, "chat": {"id": chat, "type": chat_type},
        "document": {"file_id": "F1", "file_name": "a.pdf",
                     "mime_type": "application/pdf", "file_size": size},
        "caption": "see this"}}


def callback(frm, chat, uid=1):
    return {"update_id": uid, "callback_query": {
        "from": {"id": frm}, "data": "appr:x:approve",
        "message": {"chat": {"id": chat, "type": "group"}}}}


class PolicyParityTest(unittest.TestCase):
    """Same cases as tests/test_policy.php, same expected decisions."""

    CASES = [
        (msg(111, "private", 111, "hi"), {}, True, "owner private"),
        (msg(444, "private", 444, "hi"), {}, True, "co-owner private"),
        (msg(222, "private", 222, "hi"), {}, True, "trusted private"),
        (msg(333, "private", 333, "hi"), {}, False, "stranger private dropped"),
        (msg(333, "group", -1001, "hello all"), {}, False, "group not addressed"),
        (msg(333, "group", -1001, "@my_bot hello"), {}, True, "group mention"),
        (msg(333, "group", -1001, "/ask hello"), {}, True, "group /ask"),
        (msg(333, "group", -1001, "thanks", 999), {}, True, "group reply to bot"),
        (msg(333, "group", -2002, "@my_bot hello"), {}, False, "group not allowlisted"),
        (msg(111, "private", 111, "hi"), {"owner_id": 0}, False, "bootstrap queues nothing"),
        ({"update_id": 1, "edited_message": {}}, {}, False, "edited message dropped"),
        (media_msg(111, "private", 111, 1000), {}, True, "owner media"),
        (media_msg(444, "private", 444, 1000), {}, True, "co-owner media"),
        (media_msg(333, "group", -1001, 1000), {}, False, "non-owner media dropped"),
        (media_msg(111, "private", 111, 99999999), {}, False, "oversized media dropped"),
        (msg(333, "private", 333, "hi"),
         {"mode": "public", "blocked_users": [333]}, False, "blocked user dropped"),
        (msg(333, "group", -1001, "@my_bot hi"),
         {"blocked_chats": [-1001]}, False, "blocked chat dropped"),
        (msg(111, "private", 111, "hi"),
         {"blocked_users": [111]}, True, "owner unblockable"),
        (msg(444, "private", 444, "hi"),
         {"blocked_users": [444]}, True, "co-owner unblockable"),
        (callback(111, -1001), {}, True, "owner callback in allowed group"),
        (callback(333, -2002), {}, False, "callback in unknown group dropped"),
        (msg(333, "private", 333, "hi"), {"mode": "public"}, True, "public: stranger private"),
        (msg(333, "group", -3003, "@my_bot hi"), {"mode": "public"}, True, "public: any group mention"),
        (msg(333, "group", -3003, "plain"), {"mode": "public"}, False, "public: group not addressed"),
        (msg(222, "private", 222, "hi"), {"mode": "private"}, False, "private: trusted dropped"),
        (msg(444, "private", 444, "hi"), {"mode": "private"}, True, "private: co-owner admitted"),
        (msg(111, "group", -1001, "@my_bot hi"), {"mode": "private"}, False, "private: group dropped"),
        (msg(111, "group", -3003, "@my_bot hi"), {"mode": "semi"}, True, "semi: owner auto-whitelists new group"),
        (msg(444, "group", -3003, "@my_bot hi"), {"mode": "semi"}, True, "semi: co-owner auto-whitelists new group"),
        (msg(111, "group", -3003, "plain"), {"mode": "semi"}, False, "semi: owner plain msg no whitelist"),
        (msg(333, "group", -3003, "@my_bot hi"), {"mode": "semi"}, False, "semi: stranger new group dropped"),
        (msg(333, "group", -3003, "@my_bot hi"),
         {"mode": "semi", "auto_chats": [-3003]}, True, "semi: auto-whitelisted group works"),
    ]

    def test_policy_matrix(self):
        for update, override, want, label in self.CASES:
            with self.subTest(label=label):
                admit, reason, *_ = bp.policy_decide(
                    update, {**CONFIG, **override})
                self.assertEqual(admit, want, f"{label}: reason={reason}")

    def test_auto_whitelist_reason(self):
        admit, reason, *_ = bp.policy_decide(
            msg(111, "group", -3003, "@my_bot hi"), CONFIG)
        self.assertTrue(admit)
        self.assertEqual(reason, "group_auto_whitelist")

    def test_nonowner_text_cap_and_channel(self):
        admit, reason, *_ = bp.policy_decide(
            msg(333, "private", 333, "x" * 2001), {**CONFIG, "mode": "public"})
        self.assertEqual((admit, reason), (False, "too_long"))
        admit, reason, *_ = bp.policy_decide(
            msg(111, "channel", -1009, "hi"), CONFIG)
        self.assertFalse(admit)


class RateLimitTest(unittest.TestCase):
    def test_cooldown_and_caps(self):
        rate = bp.RateLimiter()
        cfg = {**bp.DEFAULTS, **CONFIG}
        now = 1_700_000_000
        self.assertEqual(rate.check(cfg, 333, False, now=now), (True, "ok"))
        self.assertEqual(rate.check(cfg, 333, False, now=now + 5),
                         (False, "cooldown"))
        # Owner exempt even inside cooldown.
        self.assertEqual(rate.check(cfg, 111, True, now=now + 5),
                         (True, "owner"))

    def test_burst_breaker_pauses_nonowners(self):
        rate = bp.RateLimiter()
        cfg = {**bp.DEFAULTS, **CONFIG, "cooldown_secs": 0, "per_10min": 99,
               "per_day": 99, "global_per_day": 99, "burst_limit": 3,
               "burst_pause_secs": 1800}
        now = 1_700_000_000
        for i in range(3):
            self.assertTrue(rate.check(cfg, 500 + i, False, now=now)[0])
        self.assertEqual(rate.check(cfg, 600, False, now=now + 1),
                         (False, "burst_paused"))


class PollerTest(unittest.TestCase):
    def make_poller(self, tmp, updates, config=None):
        calls = []

        def fetch(offset, timeout):
            calls.append(offset)
            return updates

        poller = bp.Poller(config or CONFIG, Path(tmp), fetch=fetch)
        return poller, calls

    def test_queue_shape_offset_and_dedupe(self):
        with tempfile.TemporaryDirectory() as tmp:
            updates = [msg(111, "private", 111, "hi", uid=10),
                       msg(333, "private", 333, "spam", uid=11)]
            poller, _ = self.make_poller(tmp, updates)
            result = poller.poll_once()
            self.assertEqual(result, {"fetched": 2, "queued": 1, "dropped": 1})
            lines = (Path(tmp) / "queue.jsonl").read_text().splitlines()
            self.assertEqual(len(lines), 1)
            record = json.loads(lines[0])
            self.assertEqual(set(record), {"received_at", "admit_reason",
                                           "is_owner", "media", "update"})
            self.assertEqual(record["admit_reason"], "private_trusted")
            self.assertTrue(record["is_owner"])
            self.assertEqual(json.loads(
                (Path(tmp) / "offset.json").read_text())["offset"], 12)
            # Replay of the same batch queues nothing twice.
            result = poller.poll_once()
            self.assertEqual(result["queued"], 0)
            self.assertEqual(
                len((Path(tmp) / "queue.jsonl").read_text().splitlines()), 1)
            # Stranger remembered for activation, content-free.
            counter = json.loads((Path(tmp) / "counter.json").read_text())
            self.assertIn("333", counter["pending_users"])
            self.assertEqual(counter["dropped"], 1)

    def test_auto_whitelist_persists(self):
        with tempfile.TemporaryDirectory() as tmp:
            poller, _ = self.make_poller(
                tmp, [msg(111, "group", -3003, "@my_bot hi", uid=20)])
            poller.poll_once()
            self.assertEqual(json.loads(
                (Path(tmp) / "auto-chats.json").read_text()), [-3003])
            record = json.loads(
                (Path(tmp) / "queue.jsonl").read_text().splitlines()[0])
            self.assertEqual(record["admit_reason"], "group_auto_whitelist")

    def test_blocked_file_and_coowner_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            (Path(tmp) / "blocked.json").write_text(
                json.dumps({"chats": [], "users": [333]}))
            (Path(tmp) / "co-owners.json").write_text(json.dumps([555]))
            poller, _ = self.make_poller(tmp, [
                msg(333, "private", 333, "hi", uid=30),
                msg(555, "private", 555, "hi", uid=31),
            ], config={**CONFIG, "mode": "public"})
            result = poller.poll_once()
            self.assertEqual(result["queued"], 1)  # co-owner only

    def test_webhook_conflict_is_clear_error(self):
        with tempfile.TemporaryDirectory() as tmp:
            def fetch(offset, timeout):
                raise bp.WebhookConflict()
            poller = bp.Poller(CONFIG, Path(tmp), fetch=fetch)
            with self.assertRaises(bp.WebhookConflict):
                poller.poll_once()

    def test_offset_survives_restart(self):
        with tempfile.TemporaryDirectory() as tmp:
            poller, _ = self.make_poller(
                tmp, [msg(111, "private", 111, "hi", uid=40)])
            poller.poll_once()
            poller2, calls = self.make_poller(tmp, [])
            poller2.poll_once()
            self.assertEqual(calls, [41])


if __name__ == "__main__":
    unittest.main()
