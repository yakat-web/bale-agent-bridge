#!/usr/bin/env python3
"""Regression tests for the Python review fixes (claims 3-16).

Run: python3 -m unittest discover tests
"""
import calendar
import http.client
import json
import os
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
for _sub in ("agent", "console", "client"):
    sys.path.insert(0, str(ROOT / _sub))

import bale_api  # noqa: E402
import bale_approvals as approvals  # noqa: E402
import bale_console as console  # noqa: E402
import bale_polling as polling  # noqa: E402
import bale_queue as queue  # noqa: E402


# --- claim 4: console chunking matches client/bale_api.py -------------------

class ChunkingTest(unittest.TestCase):
    def test_chunks_match_bale_api(self):
        samples = ["hello", "x" * 9000,
                   ("line\n" * 2000), "a" * 4096, "a" * 4097,
                   ("word " * 1500) + "\n" + ("tail" * 1000)]
        for sample in samples:
            with self.subTest(length=len(sample)):
                self.assertEqual(console.chunks(sample),
                                 bale_api.chunks(sample))
                self.assertTrue(all(len(p) <= 4096
                                    for p in console.chunks(sample)))

    def test_send_as_bot_chunks_long_text(self):
        bodies = []

        class FakeResp:
            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

            def read(self):
                return b'{"ok": true}'

        def fake_open(request, timeout):
            bodies.append(json.loads(request.data.decode("utf-8")))
            return FakeResp()

        with mock.patch.dict(os.environ, {"BALE_BOT_TOKEN": "tok"}), \
                mock.patch.object(console, "_urlopen_no_redirect", fake_open):
            result = console.send_as_bot(111, "x" * 9000)
        self.assertTrue(result["sent"])
        self.assertEqual(result["parts"], 3)
        self.assertEqual([len(b["text"]) for b in bodies],
                         [4096, 4096, 808])
        self.assertEqual("".join(b["text"] for b in bodies), "x" * 9000)
        self.assertTrue(all(b["chat_id"] == "111" for b in bodies))

    def test_send_as_bot_reports_partial_failure(self):
        calls = {"n": 0}

        class FakeResp:
            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

            def read(self):
                calls["n"] += 1
                return b'{"ok": true}' if calls["n"] == 1 else b'{"ok": false}'

        with mock.patch.dict(os.environ, {"BALE_BOT_TOKEN": "tok"}), \
                mock.patch.object(console, "_urlopen_no_redirect",
                                  lambda req, timeout: FakeResp()):
            result = console.send_as_bot(111, "x" * 9000)
        self.assertFalse(result["sent"])
        self.assertEqual(result["parts_sent"], 1)
        self.assertEqual(result["parts"], 3)


# --- claim 12: no-redirect openers everywhere authenticated -----------------

class RedirectServer:
    """Local server: /redir -> 302 /target, /err -> 403, /ok -> JSON."""

    def __init__(self):
        self.target_hits = 0
        outer = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_GET(self):
                self._handle()

            def do_POST(self):
                self._handle()

            def _handle(self):
                if self.path.startswith("/redir"):
                    self.send_response(302)
                    self.send_header("Location", "/target")
                    self.end_headers()
                elif self.path.startswith("/target"):
                    outer.target_hits += 1
                    self.send_response(200)
                    self.end_headers()
                    self.wfile.write(b"{}")
                elif self.path.startswith("/err"):
                    self.send_response(403)
                    self.end_headers()
                else:
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.end_headers()
                    self.wfile.write(b'{"ok": true}')

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.port = self.server.server_address[1]
        self.thread = threading.Thread(target=self.server.serve_forever,
                                       daemon=True)

    def __enter__(self):
        self.thread.start()
        return self

    def __exit__(self, *args):
        self.server.shutdown()
        self.server.server_close()

    def url(self, path):
        return f"http://127.0.0.1:{self.port}{path}"


class NoRedirectTest(unittest.TestCase):
    def test_all_openers_refuse_redirect(self):
        with RedirectServer() as srv:
            for module in (queue, polling, console):
                with self.subTest(module=module.__name__):
                    request = urllib.request.Request(
                        srv.url("/redir"), data=b"{}", method="POST",
                        headers={"X-Queue-Token": "secret"})
                    with self.assertRaises(RuntimeError):
                        module._urlopen_no_redirect(request, timeout=5)
            self.assertEqual(srv.target_hits, 0)

    def test_queue_request_refuses_and_scrubs(self):
        with RedirectServer() as srv, \
                mock.patch.object(queue, "BASE", srv.url("/redir")), \
                mock.patch.dict(os.environ,
                                {"BALE_QUEUE_TOKEN": "queue-secret-123"}):
            with self.assertRaises(RuntimeError) as ctx:
                queue.request("GET", "fetch=1")
            self.assertNotIn("queue-secret-123", str(ctx.exception))
            self.assertEqual(srv.target_hits, 0)

    def test_queue_http_error_scrubs_token(self):
        with RedirectServer() as srv, \
                mock.patch.object(queue, "BASE", srv.url("/err")), \
                mock.patch.dict(os.environ,
                                {"BALE_QUEUE_TOKEN": "queue-secret-123"}):
            with self.assertRaises(RuntimeError) as ctx:
                queue.request("GET", "fetch=1")
            self.assertIn("403", str(ctx.exception))
            self.assertNotIn("queue-secret-123", str(ctx.exception))

    def test_polling_redirect_is_scrubbed_api_error(self):
        def refuse(request, timeout):
            raise RuntimeError("redirect refused, verify the endpoint")

        with tempfile.TemporaryDirectory() as tmp, \
                mock.patch.dict(os.environ,
                                {"BALE_BOT_TOKEN": "bot-secret-456"}), \
                mock.patch.object(polling, "_urlopen_no_redirect", refuse):
            poller = polling.Poller({"owner_id": 111}, Path(tmp))
            with self.assertRaises(polling.ApiError) as ctx:
                poller._fetch_http(0, 1)
            self.assertNotIn("bot-secret-456", str(ctx.exception))

    def test_console_send_redirect_scrubbed(self):
        def refuse(request, timeout):
            raise RuntimeError("redirect refused, verify the endpoint")

        with mock.patch.dict(os.environ, {"BALE_BOT_TOKEN": "bot-secret-456"}), \
                mock.patch.object(console, "_urlopen_no_redirect", refuse):
            result = console.send_as_bot(111, "hi")
        self.assertFalse(result["sent"])
        self.assertEqual(result["reason"], "redirect refused")
        self.assertNotIn("bot-secret-456", repr(result))


# --- claims 8 + 10: approvals prune + concurrent resolve --------------------

class ApprovalsTest(unittest.TestCase):
    def test_prune_keeps_fresh_drops_old(self):
        now = time.time()
        data = {
            "fresh-pending": {"status": "pending", "created_at": now - 10},
            "fresh-resolved": {"status": "approved", "created_at": now - 10},
            "old-pending": {"status": "pending",
                            "created_at": now - approvals.TTL - 10},
            "old-resolved": {"status": "rejected",
                             "created_at": now - approvals.TTL - 10},
        }
        self.assertEqual(set(approvals.prune(data)),
                         {"fresh-pending", "fresh-resolved"})

    def test_concurrent_resolve_threads_one_wins(self):
        with tempfile.TemporaryDirectory() as tmp, \
                mock.patch.object(approvals, "STORE",
                                  Path(tmp) / "approvals.json"):
            item = approvals.create_approval(-1001, "someone", "task")
            results = []
            barrier = threading.Barrier(8)

            def resolve():
                barrier.wait()
                results.append(
                    approvals.resolve_approval(item["id"], "approve")[0])

            threads = [threading.Thread(target=resolve) for _ in range(8)]
            for t in threads:
                t.start()
            for t in threads:
                t.join()
            self.assertEqual(results.count(True), 1)
            self.assertEqual(results.count(False), 7)

    def test_concurrent_resolve_processes_one_wins(self):
        with tempfile.TemporaryDirectory() as tmp:
            env = {**os.environ,
                   "BALE_APPROVALS_FILE": str(Path(tmp) / "approvals.json")}
            task = Path(tmp) / "task.txt"
            task.write_text("do a thing", encoding="utf-8")
            created = subprocess.run(
                [sys.executable, str(ROOT / "agent" / "bale_approvals.py"),
                 "create", "--chat-id", "-1001", "--requester", "someone",
                 "--task-file", str(task)],
                capture_output=True, text=True, env=env, check=True)
            aid = json.loads(created.stdout)["id"]
            procs = [subprocess.Popen(
                [sys.executable, str(ROOT / "agent" / "bale_approvals.py"),
                 "resolve", "--id", aid, "--decision", "approve"],
                stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
                env=env) for _ in range(4)]
            codes = []
            for proc in procs:
                proc.communicate()
                codes.append(proc.returncode)
            self.assertEqual(codes.count(0), 1, codes)


class ConsoleLockingTest(unittest.TestCase):
    def test_concurrent_resolve_draft_one_wins(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "console-drafts.json"
            draft = console.submit_draft(path, -1001, "hello")
            outcomes = []
            barrier = threading.Barrier(8)

            def resolve():
                barrier.wait()
                try:
                    console.resolve_draft(path, draft["id"], "approve")
                    outcomes.append("ok")
                except ValueError:
                    outcomes.append("already")

            threads = [threading.Thread(target=resolve) for _ in range(8)]
            for t in threads:
                t.start()
            for t in threads:
                t.join()
            self.assertEqual(outcomes.count("ok"), 1)
            self.assertEqual(outcomes.count("already"), 7)

    def test_concurrent_access_adds_not_lost(self):
        with tempfile.TemporaryDirectory() as tmp:
            data = Path(tmp)
            barrier = threading.Barrier(10)

            def add(ident):
                barrier.wait()
                console.apply_access_action(data, "allowed_add", ident)

            threads = [threading.Thread(target=add, args=(1000 + i,))
                       for i in range(10)]
            for t in threads:
                t.start()
            for t in threads:
                t.join()
            allowed = json.loads((data / "allowed-users.json").read_text())
            self.assertEqual(allowed, [1000 + i for i in range(10)])


# --- claims 5 + 6: page JS (auth loop fix, access controls, XSS-safe) -------

class PageTest(unittest.TestCase):
    def test_no_inner_html_and_no_raw_access_dump(self):
        self.assertNotIn("innerHTML", console.PAGE)
        self.assertNotIn("JSON.stringify(state.access)", console.PAGE)

    def test_access_controls_wired_for_every_action(self):
        for action in sorted(console.ACCESS_ACTIONS):
            with self.subTest(action=action):
                self.assertIn(f"'{action}'", console.PAGE)
        self.assertIn("api('/api/access'", console.PAGE)
        self.assertIn("accessSection(", console.PAGE)

    def test_auth_prompt_cancel_stops_and_retries_capped(self):
        self.assertIn("entered===null", console.PAGE)
        self.assertIn("authStopped", console.PAGE)
        self.assertIn("retries>=2", console.PAGE)
        self.assertIn("api(path,body,retries+1)", console.PAGE)
        self.assertIn("authretry", console.PAGE)


# --- claim 15: Host / Origin / CSP / nosniff --------------------------------

class HostOriginTest(unittest.TestCase):
    def test_host_allowed(self):
        for good in ("localhost", "localhost:8765", "127.0.0.1",
                     "127.0.0.1:8765", "[::1]", "[::1]:8765",
                     "LOCALHOST:8765"):
            self.assertTrue(console.host_allowed(good), good)
        for bad in ("evil.example", "evil.example:8765", "localhost.evil.com",
                    "127.0.0.1.evil.com", "", None, "local host",
                    "localhost@evil.example", "evil.example#@localhost"):
            self.assertFalse(console.host_allowed(bad), bad)

    def test_configured_bind_host_allowed_wildcard_not(self):
        self.assertTrue(console.host_allowed("192.168.1.5:8765",
                                             "192.168.1.5"))
        self.assertFalse(console.host_allowed("192.168.1.6:8765",
                                              "192.168.1.5"))
        self.assertFalse(console.host_allowed("192.168.1.5:8765", "0.0.0.0"))
        self.assertTrue(console.host_allowed("localhost:8765", "0.0.0.0"))

    def test_origin_allowed(self):
        self.assertTrue(console.origin_allowed(None))
        self.assertTrue(console.origin_allowed(""))
        self.assertTrue(console.origin_allowed("http://127.0.0.1:8765"))
        self.assertTrue(console.origin_allowed("http://localhost:8765"))
        self.assertFalse(console.origin_allowed("http://evil.example"))
        self.assertFalse(console.origin_allowed("null"))
        self.assertFalse(console.origin_allowed("file://"))

    def test_csp_hashes_no_unsafe_inline(self):
        csp = console.content_security_policy()
        self.assertIn("default-src 'none'", csp)
        self.assertIn("script-src 'sha256-", csp)
        self.assertIn("style-src 'sha256-", csp)
        self.assertNotIn("unsafe-inline", csp)
        self.assertNotIn("unsafe-eval", csp)
        # No inline style attributes (style-src hashes do not cover them).
        self.assertNotIn('style="', console.PAGE)


class ConsoleServerTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        data = Path(self.tmp.name) / "data"
        history = Path(self.tmp.name) / "history"
        data.mkdir()
        history.mkdir()
        self.data = data
        console_obj = console.Console(
            data, history, Path(self.tmp.name) / "approvals.json",
            owner_id=111)
        self.server = ThreadingHTTPServer(
            ("127.0.0.1", 0),
            console.make_handler(console_obj, "sekret", "127.0.0.1"))
        self.port = self.server.server_address[1]
        self.thread = threading.Thread(target=self.server.serve_forever,
                                       daemon=True)
        self.thread.start()

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()
        self.tmp.cleanup()

    def request(self, method, path, headers=None, body=None):
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
        conn.request(method, path, body=body, headers=headers or {})
        resp = conn.getresponse()
        payload = resp.read()
        conn.close()
        return resp.status, dict(resp.getheaders()), payload

    def test_page_csp_and_nosniff(self):
        status, headers, _ = self.request("GET", "/")
        self.assertEqual(status, 200)
        self.assertIn("sha256-", headers["Content-Security-Policy"])
        self.assertNotIn("unsafe-inline",
                         headers["Content-Security-Policy"])
        self.assertEqual(headers["X-Content-Type-Options"], "nosniff")

    def test_evil_host_refused_everywhere(self):
        for method, path in (("GET", "/"), ("GET", "/api/state"),
                             ("POST", "/api/access")):
            with self.subTest(method=method, path=path):
                status, headers, _ = self.request(
                    method, path,
                    headers={"Host": "evil.example",
                             "X-Console-Token": "sekret"},
                    body=b"{}" if method == "POST" else None)
                self.assertEqual(status, 403)
                self.assertEqual(headers["X-Content-Type-Options"],
                                 "nosniff")

    def test_access_endpoint_and_origin_check(self):
        body = json.dumps({"action": "allowed_add", "id": 222})
        # Evil Origin: refused even with the token.
        status, _, _ = self.request(
            "POST", "/api/access",
            headers={"X-Console-Token": "sekret",
                     "Origin": "http://evil.example",
                     "Content-Type": "application/json"}, body=body)
        self.assertEqual(status, 403)
        self.assertFalse((self.data / "allowed-users.json").exists())
        # No token: 401.
        status, _, _ = self.request(
            "POST", "/api/access",
            headers={"Content-Type": "application/json"}, body=body)
        self.assertEqual(status, 401)
        # Good Origin + token: applied.
        status, _, payload = self.request(
            "POST", "/api/access",
            headers={"X-Console-Token": "sekret",
                     "Origin": f"http://127.0.0.1:{self.port}",
                     "Content-Type": "application/json"}, body=body)
        self.assertEqual(status, 200, payload)
        self.assertEqual(json.loads(
            (self.data / "allowed-users.json").read_text()), [222])
        # Absent Origin (non-browser client) + token: allowed.
        body = json.dumps({"action": "allowed_remove", "id": 222})
        status, _, payload = self.request(
            "POST", "/api/access",
            headers={"X-Console-Token": "sekret",
                     "Content-Type": "application/json"}, body=body)
        self.assertEqual(status, 200, payload)
        self.assertEqual(json.loads(
            (self.data / "allowed-users.json").read_text()), [])


# --- claim 8: console CLI --data-dir in both positions ----------------------

class ConsoleCliTest(unittest.TestCase):
    def run_console(self, *args):
        return subprocess.run(
            [sys.executable, str(ROOT / "console" / "bale_console.py"), *args],
            capture_output=True, text=True)

    def test_submit_draft_data_dir_both_positions(self):
        with tempfile.TemporaryDirectory() as tmp:
            text = Path(tmp) / "draft.txt"
            text.write_text("hello", encoding="utf-8")
            for label, args in (
                    ("after", ["submit-draft", "--data-dir", f"{tmp}/a",
                               "--chat-id", "111",
                               "--text-file", str(text)]),
                    ("before", ["--data-dir", f"{tmp}/b", "submit-draft",
                                "--chat-id", "111",
                                "--text-file", str(text)])):
                with self.subTest(position=label):
                    result = self.run_console(*args)
                    self.assertEqual(result.returncode, 0, result.stderr)
                    drafts = json.loads(Path(
                        tmp, "a" if label == "after" else "b",
                        "console-drafts.json").read_text())
                    self.assertEqual(len(drafts), 1)


# --- claim 3: lock fallback / import safety without fcntl -------------------

class LockFallbackTest(unittest.TestCase):
    def import_without_lock_backends(self, subdir, module):
        code = (
            "import sys\n"
            "sys.modules['fcntl'] = None\n"
            "sys.modules['msvcrt'] = None\n"
            f"sys.path.insert(0, {str(ROOT / subdir)!r})\n"
            f"import {module}\n"
            f"assert {module}.fcntl is None\n"
            f"assert {module}.msvcrt is None\n"
            "print('IMPORT-OK')\n")
        return subprocess.run([sys.executable, "-c", code],
                              capture_output=True, text=True)

    def test_modules_import_without_fcntl_or_msvcrt(self):
        for subdir, module in (("agent", "bale_polling"),
                               ("agent", "bale_approvals"),
                               ("console", "bale_console")):
            with self.subTest(module=module):
                result = self.import_without_lock_backends(subdir, module)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertIn("IMPORT-OK", result.stdout)

    def test_polling_try_lock_noop_with_warning_without_backend(self):
        code = (
            "import io, sys\n"
            "sys.modules['fcntl'] = None\n"
            "sys.modules['msvcrt'] = None\n"
            f"sys.path.insert(0, {str(ROOT / 'agent')!r})\n"
            "import bale_polling\n"
            "assert bale_polling._try_lock_file(io.BytesIO()) is True\n"
            "print('LOCK-OK')\n")
        result = subprocess.run([sys.executable, "-c", code],
                                capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("LOCK-OK", result.stdout)
        self.assertIn("warning", result.stderr)

    @unittest.skipUnless(polling.fcntl is not None, "POSIX flock only")
    def test_polling_try_lock_excludes_second_holder(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / ".polling.lock"
            first = path.open("a+b")
            second = path.open("a+b")
            try:
                self.assertTrue(polling._try_lock_file(first))
                self.assertFalse(polling._try_lock_file(second))
            finally:
                first.close()
            try:
                self.assertTrue(polling._try_lock_file(second))
            finally:
                second.close()


# --- claim 16: rate-limit day bucket is UTC ---------------------------------

class UtcBucketTest(unittest.TestCase):
    def test_day_bucket_utc_not_local(self):
        # 2024-01-01 02:00 UTC is still 2023-12-31 in US Eastern.
        now = calendar.timegm((2024, 1, 1, 2, 0, 0, 0, 0, 0))
        old_tz = os.environ.get("TZ")
        os.environ["TZ"] = "EST5"
        if hasattr(time, "tzset"):
            time.tzset()
        try:
            self.assertEqual(time.localtime(now).tm_mday, 31)  # sanity
            rate = polling.RateLimiter()
            ok, _ = rate.check(dict(polling.DEFAULTS), 333, False, now=now)
            self.assertTrue(ok)
            self.assertEqual(rate.state["day"], "2024-01-01")
        finally:
            if old_tz is None:
                os.environ.pop("TZ", None)
            else:
                os.environ["TZ"] = old_tz
            if hasattr(time, "tzset"):
                time.tzset()


if __name__ == "__main__":
    unittest.main()
