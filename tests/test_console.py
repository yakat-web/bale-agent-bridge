#!/usr/bin/env python3
"""Operator-console reference implementation tests (pure logic, no network)."""
import json
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "console"))
import bale_console as console  # noqa: E402


class AccessActionTest(unittest.TestCase):
    def test_block_unblock_and_lists(self):
        with tempfile.TemporaryDirectory() as tmp:
            data = Path(tmp)
            console.apply_access_action(data, "block_user", 333)
            console.apply_access_action(data, "whitelist_add", -1001)
            console.apply_access_action(data, "allowed_add", 222)
            blocked = json.loads((data / "blocked.json").read_text())
            self.assertEqual(blocked["users"], [333])
            self.assertEqual(json.loads((data / "auto-chats.json").read_text()),
                             [-1001])
            console.apply_access_action(data, "unblock_user", 333)
            blocked = json.loads((data / "blocked.json").read_text())
            self.assertEqual(blocked["users"], [])

    def test_owner_unblockable_and_unknown_action(self):
        with tempfile.TemporaryDirectory() as tmp:
            with self.assertRaises(ValueError):
                console.apply_access_action(Path(tmp), "block_user", 111,
                                            owner_id=111)
            with self.assertRaises(ValueError):
                console.apply_access_action(Path(tmp), "nuke", 1)


class PendingRequestTest(unittest.TestCase):
    def test_four_choices(self):
        for choice, filename, expected in (
                ("full", "co-owners.json", [333]),
                ("allowed", "allowed-users.json", [333]),
                ("block", "blocked.json", {"users": [333]}),
                ("reject", None, None)):
            with self.subTest(choice=choice), \
                    tempfile.TemporaryDirectory() as tmp:
                data = Path(tmp)
                (data / "counter.json").write_text(json.dumps(
                    {"pending_users": {"333": {"username": "someone"}}}))
                console.resolve_pending_request(data, 333, choice, owner_id=111)
                counter = json.loads((data / "counter.json").read_text())
                self.assertEqual(counter["pending_users"], {})
                if filename:
                    self.assertEqual(
                        json.loads((data / filename).read_text()), expected)


class DraftTest(unittest.TestCase):
    def test_submit_edit_approve_once(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "console-drafts.json"
            draft = console.submit_draft(path, -1001, "hello")
            resolved = console.resolve_draft(path, draft["id"], "approve",
                                             edited_text="hello, edited")
            self.assertEqual(resolved["status"], "approved")
            self.assertEqual(resolved["text"], "hello, edited")
            with self.assertRaises(ValueError):
                console.resolve_draft(path, draft["id"], "reject")

    def test_send_without_token_is_honest(self):
        import os
        old = os.environ.pop("BALE_BOT_TOKEN", None)
        try:
            result = console.send_as_bot(111, "hi")
            self.assertFalse(result["sent"])
        finally:
            if old is not None:
                os.environ["BALE_BOT_TOKEN"] = old


class SupervisionAndChatsTest(unittest.TestCase):
    def test_supervision_per_chat_overrides_global(self):
        config = {"global_mode": "post_send", "per_chat": {"-1001": "pre_send"}}
        self.assertEqual(console.supervision_mode(config, -1001), "pre_send")
        self.assertEqual(console.supervision_mode(config, 222), "post_send")
        self.assertEqual(console.supervision_mode({}, 222), "post_send")
        self.assertEqual(console.supervision_mode(
            {"global_mode": "bogus"}, 222), "post_send")

    def test_list_chats_and_messages(self):
        with tempfile.TemporaryDirectory() as tmp:
            data, history = Path(tmp) / "data", Path(tmp) / "history"
            history.mkdir()
            (history / "111.jsonl").write_text(json.dumps(
                {"ts": 10, "role": "user", "name": "owner", "text": "hi"}) + "\n")
            data.mkdir()
            (data / "counter.json").write_text(json.dumps(
                {"seen_groups": {"-1001": {"title": "Group", "last_seen": 20}}}))
            chats = console.list_chats(data, history)
            self.assertEqual([c["chat_id"] for c in chats], ["-1001", "111"])
            self.assertEqual(chats[0]["title"], "Group")
            messages = console.chat_messages(history, "111")
            self.assertEqual(messages[0]["text"], "hi")
            self.assertEqual(console.chat_messages(history, "../etc"), [])


if __name__ == "__main__":
    unittest.main()
