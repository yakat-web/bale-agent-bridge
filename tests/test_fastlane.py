#!/usr/bin/env python3
"""Fast-lane tests: python3 -m unittest discover tests

Synthetic queue items and mock senders/resolvers only, no network.
"""
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "agent"))
import bale_fastlane as fl  # noqa: E402

# handle()/check_notifications() log through the module default path;
# keep test runs from writing agent/fastlane.log in the repo.
fl.LOG = Path(tempfile.mkdtemp(prefix="fastlane-test-")) / "fastlane.log"


def message_item(uid, chat_id=-1001, is_owner=True, admit_reason="group_addressed"):
    return {"is_owner": is_owner, "admit_reason": admit_reason,
            "update": {"update_id": uid,
                       "message": {"chat": {"id": chat_id, "type": "group",
                                            "title": "G"},
                                   "text": "hi"}}}


def appr_item(uid, data="appr:abc123:approve", is_owner=True):
    return {"is_owner": is_owner, "admit_reason": "group_callback",
            "update": {"update_id": uid,
                       "callback_query": {
                           "id": f"cb{uid}", "data": data,
                           "message": {"message_id": 50 + uid,
                                       "chat": {"id": -1001,
                                                "type": "group"}}}}}


class ParseCallbackTest(unittest.TestCase):
    def test_valid(self):
        self.assertEqual(fl.parse_callback("appr:abc123:approve"),
                         ("abc123", "approve"))
        self.assertEqual(fl.parse_callback("appr:a_B-9:reject"),
                         ("a_B-9", "reject"))

    def test_malformed_rejected(self):
        for data in ("appr:abc123", "appr:abc123:approve:extra",
                     "appr::approve", "appr:abc123:maybe",
                     "appr:abc123:APPROVE", "appr:ab c:approve",
                     "appr:ab/c:approve", "other:abc123:approve",
                     "", None, 42, b"appr:abc123:approve"):
            self.assertIsNone(fl.parse_callback(data), repr(data))


class HeadOfLineTest(unittest.TestCase):
    def test_message_first_still_processes_approvals_without_acking_it(self):
        handled, acked, seen = {}, [], []
        items = [message_item(1), appr_item(2), appr_item(3)]
        upto = fl.process_approvals(
            items, handled,
            handler=lambda it: seen.append(it["update"]["update_id"]) or True,
            ack_fn=acked.append, now=1000.0)
        self.assertEqual(seen, [2, 3])       # taps not blocked
        self.assertIsNone(upto)              # ack would delete item 1
        self.assertEqual(acked, [])

    def test_ack_covers_only_contiguous_approval_prefix(self):
        handled, acked, seen = {}, [], []
        items = [appr_item(1), message_item(2), appr_item(3)]
        upto = fl.process_approvals(
            items, handled,
            handler=lambda it: seen.append(it["update"]["update_id"]) or True,
            ack_fn=acked.append, now=1000.0)
        self.assertEqual(seen, [1, 3])
        self.assertEqual(upto, 1)
        self.assertEqual(acked, [1])

    def test_handled_behind_agent_item_not_reprocessed(self):
        handled, calls = {}, []
        items = [message_item(1), appr_item(2)]
        handler = lambda it: calls.append(1) or True  # noqa: E731
        fl.process_approvals(items, handled, handler=handler, now=1000.0)
        fl.process_approvals(items, handled, handler=handler, now=1001.0)
        self.assertEqual(len(calls), 1)
        # Once the agent acks past it, the cache entry is pruned.
        fl.process_approvals([], handled, handler=handler, now=1002.0)
        self.assertEqual(handled, {})

    def test_transient_failure_retries_with_backoff_and_blocks_ack(self):
        handled, acked, calls = {}, [], []
        items = [appr_item(1), appr_item(2)]

        def flaky(item):
            calls.append(item["update"]["update_id"])
            return item["update"]["update_id"] != 1 or len(calls) > 2

        upto = fl.process_approvals(items, handled, handler=flaky,
                                    ack_fn=acked.append, now=1000.0)
        self.assertEqual(calls, [1, 2])  # second tap still processed
        self.assertIsNone(upto)
        fl.process_approvals(items, handled, handler=flaky,
                             ack_fn=acked.append, now=1001.0)
        self.assertEqual(calls, [1, 2])  # backing off, not every second
        upto = fl.process_approvals(items, handled, handler=flaky,
                                    ack_fn=acked.append, now=1010.0)
        self.assertEqual(upto, 2)
        self.assertEqual(acked, [2])


class HandleTest(unittest.TestCase):
    def test_owner_tap_resolves_and_edits(self):
        edits = []
        ok = fl.handle(
            appr_item(1),
            resolver=lambda aid, d: (True, {"ok": True, "approval": {
                "id": aid, "status": "approved"}}),
            editor=lambda c, m, t: edits.append((c, m, t)) or (True, None))
        self.assertTrue(ok)
        self.assertEqual(edits, [(-1001, 51, "✅ تأیید شد")])

    def test_already_resolved_edits_to_actual_outcome(self):
        edits = []
        ok = fl.handle(
            appr_item(1, data="appr:abc123:approve"),
            resolver=lambda aid, d: (False, {"ok": False,
                                             "error": "already_resolved",
                                             "status": "rejected"}),
            editor=lambda c, m, t: edits.append(t) or (True, None))
        self.assertTrue(ok)
        self.assertEqual(edits, ["❌ رد شد"])  # not this tap's decision

    def test_non_owner_tap_never_resolves(self):
        calls = []
        ok = fl.handle(appr_item(1, is_owner=False),
                       resolver=lambda *a: calls.append(a),
                       editor=lambda *a: calls.append(a),
                       answerer=lambda cb: calls.append(("answered", cb["id"])))
        self.assertTrue(ok)
        self.assertEqual(calls, [("answered", "cb1")])

    def test_malformed_callback_never_resolves(self):
        calls = []
        for data in ("appr:abc123:maybe", "appr:only-two", "appr::approve"):
            self.assertTrue(fl.handle(
                appr_item(1, data=data),
                resolver=lambda *a: calls.append(a),
                editor=lambda *a: calls.append(a)))
        self.assertEqual(calls, [])

    def test_resolver_exception_is_transient(self):
        def boom(aid, decision):
            raise OSError("disk full")
        self.assertFalse(fl.handle(appr_item(1), resolver=boom,
                                   editor=lambda *a: (True, None)))


class TypingTest(unittest.TestCase):
    def test_prune_ttl_and_cap(self):
        seen = {1: 0.0, 2: 900.0, 3: 950.0, 4: 990.0}
        fl.prune_typing_seen(seen, now=1000.0, ttl=300.0, cap=2)
        self.assertEqual(seen, {3: 950.0, 4: 990.0})

    def test_repeats_every_interval_while_pending(self):
        seen, sent = {}, []
        items = [message_item(1, chat_id=777)]
        fl.process_typing(items, seen, sender=sent.append, now=1000.0)
        fl.process_typing(items, seen, sender=sent.append, now=1002.0)
        fl.process_typing(items, seen, sender=sent.append, now=1004.0)
        self.assertEqual(sent, [777, 777])
        # Non-owner items never trigger typing.
        fl.process_typing([message_item(2, is_owner=False)], seen,
                          sender=sent.append, now=1010.0)
        self.assertEqual(sent, [777, 777])


class NotifyTest(unittest.TestCase):
    CFG = {"mode": "semi", "owner_chat": 111, "events": {}}

    def run_check(self, tmp, data, items, sender, now=1000.0, cfg=None):
        return fl.check_notifications(
            data, items, sender=sender, cfg=cfg or self.CFG,
            state_path=Path(tmp) / "state.json", now=now)

    def test_failed_send_not_marked_and_retries_after_backoff(self):
        with tempfile.TemporaryDirectory() as tmp:
            data = {"pending_users": {"222": {"name": "N", "username": "u"}}}
            attempts = []
            state = self.run_check(tmp, data, [],
                                   lambda t: attempts.append(t) or False)
            self.assertEqual(state["pending"], [])       # not marked
            self.assertEqual(len(attempts), 1)
            self.assertIn("pending:222", state["retry"])
            # Immediate next cycle: backing off, no spam.
            self.run_check(tmp, data, [],
                           lambda t: attempts.append(t) or False, now=1001.0)
            self.assertEqual(len(attempts), 1)
            # After the backoff window a success marks it, retry cleared.
            state = self.run_check(tmp, data, [],
                                   lambda t: attempts.append(t) or True,
                                   now=1031.0)
            self.assertEqual(state["pending"], ["222"])
            self.assertEqual(state["retry"], {})
            # And it is never sent again.
            self.run_check(tmp, data, [],
                           lambda t: attempts.append(t) or True, now=2000.0)
            self.assertEqual(len(attempts), 2)

    def test_sender_exception_counts_as_failure(self):
        with tempfile.TemporaryDirectory() as tmp:
            def boom(text):
                raise RuntimeError("api down")
            state = self.run_check(
                tmp, {"pending_users": {"9": {}}}, [], boom)
            self.assertEqual(state["pending"], [])
            self.assertIn("pending:9", state["retry"])

    def test_group_id_starting_777_not_filtered(self):
        # Regression: a hardcoded test-leftover prefix filter used to
        # silently drop new-group notifications for such group ids.
        with tempfile.TemporaryDirectory() as tmp:
            sent = []
            state = self.run_check(
                tmp, {"seen_groups": {"-777123456": {"title": "Real group"}}},
                [], lambda t: sent.append(t) or True)
            self.assertEqual(state["groups"], ["-777123456"])
            self.assertEqual(len(sent), 1)
            self.assertIn("Real group", sent[0])

    def test_auto_whitelist_via_admit_reason(self):
        with tempfile.TemporaryDirectory() as tmp:
            sent = []
            item = message_item(5, chat_id=-555,
                                admit_reason="group_auto_whitelist")
            state = self.run_check(tmp, {}, [item],
                                   lambda t: sent.append(t) or True)
            self.assertEqual(state["whitelisted"], ["-555"])
            self.assertEqual(len(sent), 1)

    def test_failed_whitelist_notify_retries_after_item_acked(self):
        with tempfile.TemporaryDirectory() as tmp:
            item = message_item(5, chat_id=-555,
                                admit_reason="group_auto_whitelist")
            state = self.run_check(tmp, {}, [item], lambda t: False)
            self.assertEqual(state["whitelisted"], [])
            # Agent acks the item; the notification is still owed.
            sent = []
            state = self.run_check(tmp, {}, [],
                                   lambda t: sent.append(t) or True,
                                   now=1031.0)
            self.assertEqual(state["whitelisted"], ["-555"])
            self.assertEqual(len(sent), 1)

    def test_private_mode_skips_group_events(self):
        with tempfile.TemporaryDirectory() as tmp:
            sent = []
            cfg = {"mode": "private", "owner_chat": 111, "events": {}}
            state = self.run_check(
                tmp, {"seen_groups": {"-1": {"title": "G"}}},
                [message_item(5, admit_reason="group_auto_whitelist")],
                lambda t: sent.append(t) or True, cfg=cfg)
            self.assertEqual(sent, [])
            self.assertEqual(state["groups"], [])
            self.assertEqual(state["whitelisted"], [])

    def test_disabled_event_marked_seen_without_sending(self):
        with tempfile.TemporaryDirectory() as tmp:
            cfg = {"mode": "semi", "owner_chat": 111,
                   "events": {"pending_user": False}}
            state = self.run_check(tmp, {"pending_users": {"3": {}}}, [],
                                   lambda t: self.fail("must not send"),
                                   cfg=cfg)
            self.assertEqual(state["pending"], ["3"])


class LogTest(unittest.TestCase):
    def test_rotation_cap(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "fastlane.log"
            path.write_text("x" * 200, encoding="utf-8")
            self.assertTrue(fl.rotate_log(path, max_bytes=100, backups=2))
            self.assertFalse(path.exists())
            self.assertEqual((Path(tmp) / "fastlane.log.1").stat().st_size, 200)
            path.write_text("y" * 200, encoding="utf-8")
            self.assertTrue(fl.rotate_log(path, max_bytes=100, backups=2))
            self.assertEqual((Path(tmp) / "fastlane.log.2").stat().st_size, 200)
            # Under the cap: no rotation.
            path.write_text("small", encoding="utf-8")
            self.assertFalse(fl.rotate_log(path, max_bytes=100))

    def test_log_redacts_tokens_and_stays_one_line(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "fastlane.log"
            with mock.patch.dict(os.environ,
                                 {"BALE_BOT_TOKEN": "123456:SECRETSECRET",
                                  "BALE_QUEUE_TOKEN": "queue-secret"}):
                fl.log("boom 123456:SECRETSECRET queue-secret\nforged",
                       path=path)
            content = path.read_text(encoding="utf-8")
            self.assertNotIn("SECRETSECRET", content)
            self.assertNotIn("queue-secret", content)
            self.assertEqual(len(content.strip().splitlines()), 1)


class WiringTest(unittest.TestCase):
    def test_default_helper_is_client_bale_api(self):
        self.assertEqual(fl.helper_path({}),
                         ROOT / "client" / "bale_api.py")

    def test_helper_env_override_kept(self):
        custom = ROOT / "muse" / "bale_muse.py"
        self.assertEqual(
            fl.helper_path({"BALE_API_HELPER": str(custom)}), custom)

    def test_no_subprocess_no_777_filter_in_source(self):
        source = (ROOT / "agent" / "bale_fastlane.py").read_text(
            encoding="utf-8")
        self.assertNotIn("import subprocess", source)
        self.assertNotIn('startswith("-777")', source)

    def test_queue_request_sends_token_in_header_not_url_no_redirect(self):
        captured = {}

        class FakeResponse:
            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

            def read(self):
                return b'{"ok": true, "items": []}'

        class FakeOpener:
            def open(self, request, timeout=None):
                captured["url"] = request.full_url
                captured["headers"] = dict(request.header_items())
                return FakeResponse()

        env = {"BALE_QUEUE_URL": "https://example.test/bale-webhook.php",
               "BALE_QUEUE_TOKEN": "queue-secret"}
        with mock.patch.dict(os.environ, env), \
                mock.patch.object(fl.urllib.request, "build_opener",
                                  return_value=FakeOpener()):
            result = fl.queue_request("GET", "fetch=1")
        self.assertTrue(result["ok"])
        self.assertNotIn("queue-secret", captured["url"])
        self.assertEqual(captured["headers"].get("X-queue-token"),
                         "queue-secret")
        with self.assertRaises(RuntimeError):
            fl._NoRedirect().redirect_request(None, None, 302, "", {},
                                              "https://elsewhere.test/")

    def test_resolve_fallback_without_resolve_approval(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = {"abc123": {"id": "abc123", "status": "pending",
                                "created_at": 9999999999}}
            saved = []

            class OldApprovals:
                STORE = Path(tmp) / "approvals.json"

                @staticmethod
                def load():
                    return json.loads(json.dumps(store))

                @staticmethod
                def prune(data):
                    return data

                @staticmethod
                def save(data):
                    saved.append(data)

            ok, payload = fl.resolve_approval("abc123", "approve",
                                              approvals=OldApprovals)
            self.assertTrue(ok)
            self.assertEqual(payload["approval"]["status"], "approved")
            self.assertEqual(saved[0]["abc123"]["status"], "approved")


if __name__ == "__main__":
    unittest.main()
