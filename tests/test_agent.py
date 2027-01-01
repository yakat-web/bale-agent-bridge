#!/usr/bin/env python3
"""Agent-side unit tests: python3 -m unittest discover tests"""
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "client"))


class ChunksTest(unittest.TestCase):
    def test_short_text_unchanged(self):
        import bale_api
        self.assertEqual(bale_api.chunks("hello"), ["hello"])

    def test_long_text_split_under_cap(self):
        import bale_api
        parts = bale_api.chunks("x" * 9000)
        self.assertTrue(all(len(p) <= 4096 for p in parts))
        self.assertEqual("".join(parts), "x" * 9000)

    def test_payment_methods_not_allowlisted(self):
        import bale_api
        for method in ("sendInvoice", "answerPreCheckoutQuery"):
            self.assertNotIn(method, bale_api.ALLOWED_METHODS)


class ApprovalsTest(unittest.TestCase):
    def run_cli(self, env, *args):
        return subprocess.run(
            [sys.executable, str(ROOT / "agent" / "bale_approvals.py"), *args],
            capture_output=True, text=True, env=env)

    def test_create_resolve_once(self):
        with tempfile.TemporaryDirectory() as tmp:
            env = {**os.environ, "BALE_APPROVALS_FILE": f"{tmp}/approvals.json"}
            task = Path(tmp) / "task.txt"
            task.write_text("do a complex thing", encoding="utf-8")
            r = self.run_cli(env, "create", "--chat-id", "-1001",
                             "--requester", "someone", "--task-file", str(task))
            self.assertEqual(r.returncode, 0, r.stderr)
            created = json.loads(r.stdout)
            self.assertTrue(created["approve_data"].endswith(":approve"))
            r = self.run_cli(env, "resolve", "--id", created["id"],
                             "--decision", "approve")
            self.assertEqual(r.returncode, 0, r.stderr)
            self.assertEqual(json.loads(r.stdout)["approval"]["status"], "approved")
            r = self.run_cli(env, "resolve", "--id", created["id"],
                             "--decision", "reject")
            self.assertNotEqual(r.returncode, 0)  # resolves exactly once


class HistoryTest(unittest.TestCase):
    def test_add_and_show_per_chat(self):
        with tempfile.TemporaryDirectory() as tmp:
            env = {**os.environ, "BALE_HISTORY_DIR": tmp}
            text = Path(tmp) / "msg.txt"
            text.write_text("hello history", encoding="utf-8")
            r = subprocess.run(
                [sys.executable, str(ROOT / "agent" / "bale_history.py"), "add",
                 "--chat-id", "123", "--role", "user", "--name", "owner",
                 "--text-file", str(text)],
                capture_output=True, text=True, env=env)
            self.assertEqual(r.returncode, 0, r.stderr)
            r = subprocess.run(
                [sys.executable, str(ROOT / "agent" / "bale_history.py"), "show",
                 "--chat-id", "123"],
                capture_output=True, text=True, env=env)
            self.assertIn("hello history", r.stdout)
            r = subprocess.run(
                [sys.executable, str(ROOT / "agent" / "bale_history.py"), "show",
                 "--chat-id", "999"],
                capture_output=True, text=True, env=env)
            self.assertNotIn("hello history", r.stdout)  # never across chats


if __name__ == "__main__":
    unittest.main()
