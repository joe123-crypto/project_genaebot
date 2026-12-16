"""console-telegram (Telegram lines) and its console API route."""
import contextlib
import http.client
import importlib.machinery
import importlib.util
import io
import json
from pathlib import Path
import sys
import tempfile
import threading
import unittest
from unittest.mock import Mock, patch
from urllib.error import HTTPError
from urllib.request import Request, urlopen

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "workspace" / "lib"))
import operator_writer  # noqa: E402
import telegram_lines  # noqa: E402

LOADER = importlib.machinery.SourceFileLoader("console_telegram", str(ROOT / "workspace/bin/console-telegram"))
SPEC = importlib.util.spec_from_loader("console_telegram", LOADER)
CT = importlib.util.module_from_spec(SPEC)
LOADER.exec_module(CT)
API_SPEC = importlib.util.spec_from_file_location("console_api_tg", ROOT / "deploy/railway/console-api.py")
API = importlib.util.module_from_spec(API_SPEC)
API_SPEC.loader.exec_module(API)
TOKEN = "t" * 32
PENDING = "pending-session-" + "p" * 100
SIGNED = "signed-session-" + "s" * 100


def config(lines=("tg-shop",), groups=None, users=None):
    accounts = {"default": {"number": "+263771000000"}}
    accounts.update({line: {"channel": "telegram", "name": line[3:], "telegramUserId": (users or {}).get(line, "1"),
                            "phone": "+263771111111"} for line in lines})
    return {"membership": {"defaults": {"accounts": accounts}, "groups": groups or {}}}


class FakeWriter:
    """console-write's two module attributes console-telegram uses."""

    class console_config:
        @staticmethod
        def mutation(env):
            return contextlib.nullcontext()

    @staticmethod
    def write_env(env):
        return dict(env, WRITE="1")


class Driver:
    """A stand-in for telegram_groups.mjs: answers by op, records requests."""

    def __init__(self, **answers):
        self.answers = answers
        self.requests = []

    def __call__(self, request, env):
        self.requests.append(request)
        answer = self.answers[request["op"]]
        return answer(request) if callable(answer) else answer


class ConsoleTelegramTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.env = {"OPENCLAW_STATE_DIR": directory.name, "GENAIE_TELEGRAM_GROUPS": "1"}
        self.writes = []

    def call(self, request, env=None, driver=None):
        out = io.StringIO()
        if isinstance(request, dict) and request.get("op") in {"login", "resend", "qr_start", "qr_poll", "qr_cancel", "code", "password", "finish"}:
            request = {"actor": "joe", **request}
        raw = request if isinstance(request, bytes) else json.dumps(request).encode()
        code = CT.main(io.BytesIO(raw), out, env or self.env, driver)
        payload = json.loads(out.getvalue())
        self.assertEqual(code, 0 if payload["ok"] else 1)
        return payload

    def write(self, collection, doc_id, fields, actor, env):
        self.writes.append((collection, doc_id, fields, actor, env.get("WRITE")))
        return {"change": "created", "audit": "a1"}

    def writer(self, load=None):
        stack = contextlib.ExitStack()
        stack.enter_context(patch.object(CT, "console_write", return_value=FakeWriter))
        stack.enter_context(patch.object(CT.operator_writer, "write", side_effect=self.write))
        stack.enter_context(patch.object(CT.operator_config, "load", return_value=load or config(lines=())))
        return stack

    def test_refusals(self):
        self.assertEqual(self.call({"op": "lines"}, {"GENAIE_TELEGRAM_GROUPS": "0"})["status"], 503)
        self.assertEqual(self.call(b"nope")["status"], 400)
        self.assertEqual(self.call({"op": "explode"})["status"], 400)
        self.assertEqual(self.call({"op": "check", "line": "fb-shop"})["status"], 400)
        self.assertEqual(self.call({"op": "check", "line": "tg-shop", "extra": 1})["status"], 400)
        self.assertEqual(self.call({"op": "login", "name": "shop", "phone": "0771234567"})["status"], 400)
        self.assertEqual(self.call({"op": "code", "line": "tg-shop", "code": "12345"})["status"], 409)  # no sign-in started
        with patch.object(CT.operator_config, "load", return_value=config(lines=())):
            self.assertEqual(self.call({"op": "check", "line": "tg-shop"})["status"], 404)
        with patch.object(CT.operator_config, "load", return_value=config()):
            self.assertEqual(self.call({"op": "check", "line": "tg-shop"})["status"], 409)  # no session yet

    def test_connect_cannot_replace_an_existing_line(self):
        driver = Driver()
        with self.writer(config(lines=("tg-shop",))):
            result = self.call({"op": "login", "name": "Shop", "phone": "+263771111111"}, driver=driver)
        self.assertEqual(result["status"], 409)
        self.assertEqual(driver.requests, [])

    def test_other_operator_cannot_take_over_pending_sign_in(self):
        driver = Driver(send_code={"ok": True, "result": {"phoneCodeHash": "fake", "session": PENDING}},
                        sign_in={"ok": True, "result": {"status": "signed_in", "userId": "777", "session": SIGNED}})
        login = {"op": "login", "name": "shop", "phone": "+263771111111"}
        code = {"op": "code", "line": "tg-shop", "code": "12345"}
        with self.writer():
            self.assertEqual(self.call(login, driver=driver)["step"], "code_sent")
            self.assertEqual(self.call({**login, "actor": "other"}, driver=driver)["status"], 409)
            self.assertEqual(self.call({**code, "actor": "other"}, driver=driver)["status"], 409)
            self.assertEqual(self.call({"op": "password", "line": "tg-shop", "password": "fixture",
                                        "actor": "other"}, driver=driver)["status"], 409)
            self.assertEqual(self.call(code, driver=driver)["step"], "authorized")
            self.assertEqual(self.call({"op": "finish", "line": "tg-shop", "actor": "other"})["status"], 409)
            self.assertEqual(self.call({"op": "finish", "line": "tg-shop"})["step"], "signed_in")
        self.assertEqual([request["op"] for request in driver.requests], ["send_code", "sign_in"])

    def test_code_sign_in_writes_the_line_then_stores_the_session(self):
        driver = Driver(send_code={"ok": True, "result": {"status": "code_sent", "phoneCodeHash": "h1", "codeLength": 5,
                                                          "delivery": "app", "session": PENDING}},
                        sign_in={"ok": True, "result": {"status": "signed_in", "userId": "777", "name": "Shop Owner",
                                                        "username": "shop", "session": SIGNED}})
        with self.writer():
            started = self.call({"op": "login", "name": "Shop", "phone": "+263 77 111 1111", "actor": "joe"}, driver=driver)
            self.assertEqual((started["status"], started["step"], started["line"], started["codeLength"]), (200, "code_sent", "tg-shop", 5))
            self.assertNotIn("session", started)
            self.assertEqual(self.writes, [])  # nothing written until the code is right
            accepted = self.call({"op": "code", "line": "tg-shop", "code": "12 345", "actor": "joe"}, driver=driver)
            self.assertEqual((accepted["status"], accepted["step"]), (200, "authorized"))
            self.assertEqual(self.writes, [])  # the Telegram step never writes Firestore
            self.assertFalse(telegram_lines.has_session("tg-shop", self.env))
            done = self.call({"op": "finish", "line": "tg-shop", "actor": "joe"})
        self.assertEqual((done["status"], done["step"], done["telegramUserId"], done["accountName"]),
                         (200, "signed_in", "777", "Shop Owner"))
        self.assertNotIn("session", done)
        self.assertEqual(driver.requests[0], {"op": "send_code", "phone": "+263771111111"})
        self.assertEqual({k: driver.requests[1][k] for k in ("session", "phoneCodeHash", "phone")},
                         {"session": PENDING, "phoneCodeHash": "h1", "phone": "+263771111111"})
        self.assertEqual(self.writes, [("lines", "tg-shop", {"channel": "telegram", "name": "Shop", "telegramUserId": "777",
                                                             "phone": "+263771111111"}, "joe", "1")])
        self.assertEqual(telegram_lines.read_session("tg-shop", self.env), SIGNED)
        self.assertIsNone(telegram_lines.read_pending("tg-shop", self.env))

    def test_resend_sends_the_code_another_way_and_signs_in_with_the_new_one(self):
        driver = Driver(send_code={"ok": True, "result": {"phoneCodeHash": "h1", "codeLength": 5, "delivery": "app",
                                                          "nextDelivery": "sms", "timeout": 60, "session": PENDING}},
                        resend_code={"ok": True, "result": {"phoneCodeHash": "h2", "codeLength": 5, "delivery": "sms",
                                                            "nextDelivery": "none", "timeout": None, "session": PENDING + "2"}},
                        sign_in={"ok": True, "result": {"status": "signed_in", "userId": "777", "session": SIGNED}})
        with self.writer():
            self.assertEqual(self.call({"op": "resend", "line": "tg-shop"}, driver=driver)["status"], 409)  # nothing started
            started = self.call({"op": "login", "name": "shop", "phone": "+263771111111"}, driver=driver)
            self.assertEqual((started["delivery"], started["nextDelivery"], started["timeout"]), ("app", "sms", 60))
            self.assertEqual(self.call({"op": "resend", "line": "tg-shop", "actor": "other"}, driver=driver)["status"], 409)
            again = self.call({"op": "resend", "line": "tg-shop"}, driver=driver)
            self.assertEqual((again["status"], again["step"], again["delivery"], again["nextDelivery"]),
                             (200, "code_sent", "sms", "none"))
            self.assertNotIn("session", again)
            self.assertEqual(self.call({"op": "code", "line": "tg-shop", "code": "12345"}, driver=driver)["step"], "authorized")
            self.assertEqual(self.call({"op": "resend", "line": "tg-shop"}, driver=driver)["status"], 409)  # already accepted
        self.assertEqual(driver.requests[1], {"op": "resend_code", "session": PENDING, "phone": "+263771111111",
                                              "phoneCodeHash": "h1"})
        self.assertEqual({k: driver.requests[2][k] for k in ("session", "phoneCodeHash")},
                         {"session": PENDING + "2", "phoneCodeHash": "h2"})

    def test_a_resend_telegram_refuses_says_why(self):
        driver = Driver(send_code={"ok": True, "result": {"phoneCodeHash": "h1", "session": PENDING}},
                        resend_code={"ok": False, "kind": "login",
                                     "error": "Telegram has no other way left to send the code. Start again later."})
        with self.writer():
            self.call({"op": "login", "name": "shop", "phone": "+263771111111"}, driver=driver)
            refused = self.call({"op": "resend", "line": "tg-shop"}, driver=driver)
        self.assertEqual((refused["status"], refused["error"]),
                         (400, "Telegram has no other way left to send the code. Start again later."))
        self.assertIsNotNone(telegram_lines.read_pending("tg-shop", self.env))  # the first code can still be entered

    def test_two_step_password_and_a_wrong_code(self):
        driver = Driver(send_code={"ok": True, "result": {"phoneCodeHash": "h1", "session": PENDING}},
                        sign_in=lambda r: ({"ok": False, "kind": "login", "error": "That code is not right."} if r["code"] == "11111"
                                           else {"ok": True, "result": {"status": "password_needed", "hint": "pet",
                                                                        "session": PENDING + "2"}}),
                        password={"ok": True, "result": {"status": "signed_in", "userId": "777", "session": SIGNED}})
        with self.writer():
            self.call({"op": "login", "name": "shop", "phone": "+263771111111"}, driver=driver)
            self.assertEqual(self.call({"op": "password", "line": "tg-shop", "password": "x"}, driver=driver)["status"], 409)
            wrong = self.call({"op": "code", "line": "tg-shop", "code": "11111"}, driver=driver)
            self.assertEqual(wrong["status"], 400)
            self.assertEqual(wrong["error"], "That code is not right.")  # the driver's fixed words, never the code
            asked = self.call({"op": "code", "line": "tg-shop", "code": "22222"}, driver=driver)
            self.assertEqual((asked["status"], asked["step"], asked["hint"]), (200, "password_needed", "pet"))
            self.assertEqual(self.writes, [])
            self.assertEqual(self.call({"op": "password", "line": "tg-shop", "password": "hunter2"}, driver=driver)["step"],
                             "authorized")
            done = self.call({"op": "finish", "line": "tg-shop"})
        self.assertEqual((done["status"], done["step"]), (200, "signed_in"))
        self.assertNotIn("hunter2", (telegram_lines.line_dir("tg-shop", self.env) / "session.json").read_text())
        self.assertEqual(driver.requests[-1], {"op": "password", "session": PENDING + "2", "password": "hunter2"})
        self.assertNotIn("hunter2", json.dumps(telegram_lines.read_status("tg-shop", self.env)))
        self.assertEqual(len(self.writes), 1)

    def test_an_account_already_on_another_line_is_refused_and_signed_out(self):
        driver = Driver(send_code={"ok": True, "result": {"phoneCodeHash": "h", "session": PENDING}},
                        sign_in={"ok": True, "result": {"status": "signed_in", "userId": "777", "session": SIGNED}},
                        log_out={"ok": True, "result": {"status": "logged_out"}})
        with self.writer(load=config(lines=("tg-old",), users={"tg-old": "777"})):
            self.call({"op": "login", "name": "new", "phone": "+263771111111"}, driver=driver)
            payload = self.call({"op": "code", "line": "tg-new", "code": "12345"}, driver=driver)
        self.assertEqual(payload["status"], 409)
        self.assertIn("tg-old", payload["error"])
        self.assertEqual(driver.requests[-1], {"op": "log_out", "session": SIGNED})
        self.assertEqual(self.writes, [])
        self.assertFalse(telegram_lines.has_session("tg-new", self.env))

    def test_a_refused_line_write_stores_no_session_and_can_be_retried_without_telegram(self):
        driver = Driver(send_code={"ok": True, "result": {"phoneCodeHash": "h", "session": PENDING}},
                        sign_in={"ok": True, "result": {"status": "signed_in", "userId": "777", "session": SIGNED}})
        with self.writer():
            self.call({"op": "login", "name": "shop", "phone": "+263771111111"}, driver=driver)
            self.assertEqual(self.call({"op": "code", "line": "tg-shop", "code": "12345"}, driver=driver)["step"], "authorized")
            with patch.object(CT.operator_writer, "write", side_effect=operator_writer.WriteRefused("nope", status=409)):
                self.assertEqual(self.call({"op": "finish", "line": "tg-shop"})["status"], 409)
            self.assertFalse(telegram_lines.has_session("tg-shop", self.env))
            asked = len(driver.requests)
            # Sign in again: Telegram already accepted it, so only the write runs.
            self.assertEqual(self.call({"op": "code", "line": "tg-shop", "code": "12345"}, driver=driver)["step"], "authorized")
            self.assertEqual(len(driver.requests), asked)
            self.assertEqual(self.call({"op": "finish", "line": "tg-shop"})["step"], "signed_in")
        self.assertEqual(telegram_lines.read_session("tg-shop", self.env), SIGNED)
        self.assertEqual(self.call({"op": "finish", "line": "tg-shop"})["status"], 409)  # nothing left to finish

    def test_reconnecting_ends_the_old_session_and_another_account_forgets_the_old_chats(self):
        telegram_lines.save_session("tg-shop", SIGNED, 777, self.env)
        telegram_lines.write_inventory("tg-shop", [{"id": "-1001111", "name": "Deals",
                                                    "peer": {"type": "channel", "id": "1111", "accessHash": "9"}}], self.env)
        driver = Driver(send_code={"ok": True, "result": {"phoneCodeHash": "h", "session": PENDING}},
                        sign_in={"ok": True, "result": {"status": "signed_in", "userId": "888", "session": SIGNED + "2"}},
                        log_out={"ok": True, "result": {"status": "logged_out"}})
        with self.writer(load=config(users={"tg-shop": "777"})):
            self.call({"op": "login", "name": "shop", "phone": "+263772222222", "reconnect": True}, driver=driver)
            self.call({"op": "code", "line": "tg-shop", "code": "12345"}, driver=driver)
            self.assertEqual(driver.requests[-1], {"op": "log_out", "session": SIGNED})
            self.assertEqual(self.call({"op": "finish", "line": "tg-shop"})["telegramUserId"], "888")
        self.assertEqual(telegram_lines.read_inventory("tg-shop", self.env), {})
        self.assertEqual(telegram_lines.read_session("tg-shop", self.env), SIGNED + "2")
        self.assertTrue(telegram_lines.signed_in("tg-shop", self.env))

    def test_reconnecting_the_same_account_keeps_its_chats(self):
        telegram_lines.save_session("tg-shop", SIGNED, 777, self.env)
        telegram_lines.write_inventory("tg-shop", [{"id": "-1001111", "name": "Deals",
                                                    "peer": {"type": "channel", "id": "1111", "accessHash": "9"}}], self.env)
        driver = Driver(send_code={"ok": True, "result": {"phoneCodeHash": "h", "session": PENDING}},
                        sign_in={"ok": True, "result": {"status": "signed_in", "userId": "777", "session": SIGNED + "2"}},
                        log_out={"ok": True, "result": {"status": "logged_out"}})
        with self.writer(load=config(users={"tg-shop": "777"})):
            self.call({"op": "login", "name": "shop", "phone": "+263771111111", "reconnect": True}, driver=driver)
            self.call({"op": "code", "line": "tg-shop", "code": "12345"}, driver=driver)
            self.call({"op": "finish", "line": "tg-shop"})
        self.assertEqual(list(telegram_lines.read_inventory("tg-shop", self.env)), ["-1001111@telegram"])

    def test_check_refresh_groups_and_remove(self):
        telegram_lines.save_session("tg-shop", SIGNED, 777, self.env)
        chats = [{"id": "-1001111", "name": "Deals", "kind": "supergroup", "peer": {"type": "channel", "id": "1111", "accessHash": "9"}},
                 {"id": "-2222", "name": "Cars", "kind": "group", "peer": {"type": "chat", "id": "2222"}}]
        driver = Driver(status={"ok": False, "kind": "session", "error": "AUTH_KEY_UNREGISTERED"},
                        groups={"ok": True, "result": {"groups": chats, "session": SIGNED + "!"}},
                        log_out={"ok": True, "result": {"status": "logged_out"}})
        with patch.object(CT.operator_config, "load", return_value=config(groups={"-1001111@telegram": {}})):
            checked = self.call({"op": "check", "line": "tg-shop"}, driver=driver)
            self.assertEqual((checked["status"], checked["signedIn"]), (200, False))
            self.assertFalse(telegram_lines.signed_in("tg-shop", self.env))
            self.assertEqual(self.call({"op": "refresh", "line": "tg-shop"}, driver=driver)["groupCount"], 2)
            self.assertEqual(telegram_lines.read_session("tg-shop", self.env), SIGNED + "!")
            listed = self.call({"op": "groups", "line": "tg-shop"})
            self.assertEqual([(g["jid"], g["kind"], g["saved"]) for g in listed["groups"]],
                             [("-2222@telegram", "group", False), ("-1001111@telegram", "supergroup", True)])
            lines = self.call({"op": "lines"})["lines"]
            self.assertEqual((lines[0]["line"], lines[0]["signedIn"], lines[0]["groupCount"]), ("tg-shop", False, 2))
        removed = self.call({"op": "remove", "line": "tg-shop"}, driver=driver)
        self.assertEqual((removed["removed"], removed["signedOutOnTelegram"]), (True, True))
        self.assertFalse(telegram_lines.has_session("tg-shop", self.env))

    def test_only_the_groups_op_reads_saved_groups_and_campaigns(self):
        # Home lists these lines on a timer: the list must not read the whole
        # config tree from Firestore (about 131 documents) each time.
        callers = []
        def load(env, **scope):
            callers.append(CT.firestore_usage._caller.get())
            return config()
        with patch.object(CT.operator_config, "load", side_effect=load) as loaded:
            self.assertEqual(self.call({"op": "lines"})["status"], 200)
            self.assertEqual(loaded.call_args.kwargs, {"include_groups": False, "include_campaigns": False})
            self.assertEqual(self.call({"op": "groups", "line": "tg-shop"})["status"], 200)
            self.assertEqual(loaded.call_args.kwargs, {})
        self.assertEqual(callers, ["telegram", "telegram"])

    def qr_driver(self, **extra):
        return Driver(qr_start={"ok": True, "result": {"status": "qr_ready", "session": PENDING,
                      "url": "tg://login?token=dGVzdA", "expiresAt": 2000000000000}}, **extra)

    def test_qr_renews_without_extending_attempt_and_finishes_from_verified_identity(self):
        driver = self.qr_driver(qr_poll={"ok": True, "result": {"status": "qr_ready", "session": PENDING + "2",
                                "url": "tg://login?token=bmV3", "expiresAt": 2000000001000}})
        with self.writer():
            start = self.call({"op": "qr_start", "name": "shop"}, driver=driver)
            attempt = start["attemptId"]
            req = {"line": "tg-shop", "attemptId": attempt}
            pending = telegram_lines.read_pending("tg-shop", self.env)
            again = self.call({"op": "qr_poll", **req}, driver=driver)
            saved = telegram_lines.read_pending("tg-shop", self.env)
            self.assertEqual(saved["startedAt"], pending["startedAt"])
            self.assertEqual(saved["session"], PENDING + "2")
            self.assertEqual(again["attemptId"], attempt)
            self.assertNotIn("session", again)
            driver.answers["qr_poll"] = {"ok": True, "result": {"status": "signed_in", "userId": "777",
                                        "phone": "+263772222222", "session": SIGNED}}
            self.assertEqual(self.call({"op": "qr_poll", **req}, driver=driver)["step"], "authorized")
            self.assertEqual(self.call({"op": "qr_poll", **req}, driver=driver)["step"], "authorized")
            self.assertEqual(self.call({"op": "finish", **req})["step"], "signed_in")
            self.assertEqual(self.writes[0][2]["phone"], "+263772222222")
            self.assertEqual(telegram_lines.read_session("tg-shop", self.env), SIGNED)

    def test_qr_token_expiry_keeps_the_attempt_session_and_original_deadline(self):
        driver = self.qr_driver(qr_poll={"ok": True, "result": {"status": "qr_wait", "session": PENDING + "migrated"}})
        with self.writer():
            start = self.call({"op": "qr_start", "name": "shop"}, driver=driver)
            req = {"line": "tg-shop", "attemptId": start["attemptId"]}
            before = telegram_lines.read_pending("tg-shop", self.env)
            waiting = self.call({"op": "qr_poll", **req}, driver=driver)
            after = telegram_lines.read_pending("tg-shop", self.env)
            self.assertEqual(waiting["status"], 200)
            self.assertTrue(waiting["recovering"])
            self.assertEqual(waiting["url"], start["url"])
            self.assertLess(waiting["expiresAt"], before["qrExpiresAt"])
            self.assertEqual(after["session"], PENDING + "migrated")
            self.assertEqual(after["startedAt"], before["startedAt"])
            driver.answers["qr_poll"] = {"ok": True, "result": {"status": "signed_in", "userId": "777", "session": SIGNED,
                                                                "phone": "+263771111111"}}
            self.assertEqual(self.call({"op": "qr_poll", **req}, driver=driver)["step"], "authorized")
            self.assertEqual(driver.requests[-1]["session"], PENDING + "migrated")
            self.assertEqual(self.call({"op": "finish", **req})["step"], "signed_in")
            self.assertEqual(telegram_lines.read_session("tg-shop", self.env), SIGNED)

    def test_qr_wrong_actor_stale_attempt_cancellation_and_password(self):
        driver = self.qr_driver(qr_poll={"ok": True, "result": {"status": "password_needed", "hint": "pet", "session": PENDING}},
                                password={"ok": True, "result": {"status": "signed_in", "userId": "777", "session": SIGNED,
                                                                "phone": "+263771111111"}})
        with self.writer():
            start = self.call({"op": "qr_start", "name": "shop"}, driver=driver)
            req = {"line": "tg-shop", "attemptId": start["attemptId"]}
            self.assertEqual(self.call({"op": "qr_poll", **req, "actor": "other"}, driver=driver)["status"], 409)
            self.assertEqual(self.call({"op": "qr_poll", **req, "attemptId": "0" * 32}, driver=driver)["status"], 409)
            self.assertEqual(self.call({"op": "qr_poll", **req}, driver=driver)["step"], "password_needed")
            self.assertEqual(self.call({"op": "password", "line": "tg-shop", "password": "secret"}, driver=driver)["status"], 409)
            self.assertEqual(self.call({"op": "password", **req, "password": "secret"}, driver=driver)["step"], "authorized")
            self.assertEqual(self.call({"op": "finish", **req, "attemptId": "0" * 32})["status"], 409)
            self.assertEqual(self.call({"op": "finish", **req})["step"], "signed_in")
        with self.writer():
            start = self.call({"op": "qr_start", "name": "shop2"}, driver=driver)
            req = {"line": "tg-shop2", "attemptId": start["attemptId"]}
            newer = self.call({"op": "qr_start", "name": "shop2"}, driver=driver)
            self.assertEqual(self.call({"op": "qr_cancel", **req}, driver=driver)["status"], 409)
            self.assertTrue(self.call({"op": "qr_cancel", **req, "attemptId": newer["attemptId"]}, driver=driver)["cancelled"])
            self.assertEqual(self.call({"op": "qr_poll", **req}, driver=driver)["status"], 409)

    def test_qr_expiry_duplicate_and_reconnect_guards(self):
        driver = self.qr_driver(qr_poll={"ok": True, "result": {"status": "signed_in", "userId": "777", "session": SIGNED}},
                                log_out={"ok": True, "result": {"status": "logged_out"}})
        with self.writer(config(users={"tg-shop": "777"})):
            self.assertEqual(self.call({"op": "qr_start", "name": "shop"}, driver=driver)["status"], 409)
            self.assertEqual(self.call({"op": "qr_start", "name": "missing", "reconnect": True}, driver=driver)["status"], 404)
            start = self.call({"op": "qr_start", "name": "shop", "reconnect": True}, driver=driver)
            req = {"line": "tg-shop", "attemptId": start["attemptId"]}
            pending = telegram_lines.read_pending("tg-shop", self.env)
            telegram_lines.save_pending("tg-shop", self.env, now=pending["startedAt"] - 901, **CT.kept(pending))
            self.assertEqual(self.call({"op": "qr_poll", **req}, driver=driver)["status"], 409)
            start = self.call({"op": "qr_start", "name": "other"}, driver=driver)
            result = self.call({"op": "qr_poll", "line": "tg-other", "attemptId": start["attemptId"]}, driver=driver)
            self.assertEqual(result["status"], 409)
            self.assertIsNone(telegram_lines.read_pending("tg-other", self.env))

    def test_a_busy_line_is_refused(self):
        import fcntl
        telegram_lines.save_session("tg-shop", SIGNED, 777, self.env)
        directory = telegram_lines.line_dir("tg-shop", self.env)
        with (directory / "post.lock").open("a") as held, \
                patch.object(CT.operator_config, "load", return_value=config()):
            fcntl.flock(held, fcntl.LOCK_EX)
            self.assertEqual(self.call({"op": "check", "line": "tg-shop"}, driver=Driver())["status"], 409)


class TelegramRouteTests(unittest.TestCase):
    def setUp(self):
        quiet = patch.object(API, "log")
        quiet.start()
        self.addCleanup(quiet.stop)
        server = API.build_server("127.0.0.1", 0, TOKEN, "/no-bridge")
        self.seen = []

        class Stub:
            def __init__(stub, name):
                stub.name = name

            def run(stub, request):
                self.seen.append((stub.name, request))
                if request.get("op") in ("code", "password", "qr_poll") and request.get("line") == "tg-shop":
                    return 200, b'{"ok": true, "status": 200, "step": "authorized", "line": "tg-shop"}'
                return 200, b'{"ok": true, "status": 200}'
        server.console["telegram"] = Stub("telegram")
        server.console["telegramWrites"] = Stub("telegramWrites")
        server.console["telegramReads"] = Stub("telegramReads")
        self.live = Mock()
        self.live.handle.return_value = {"ok": True, "status": 200, "lines": []}
        server.console["live"] = self.live
        thread = threading.Thread(target=lambda: server.serve_forever(poll_interval=0.01), daemon=True)
        thread.start()
        self.addCleanup(server.server_close)
        self.addCleanup(thread.join, 2)
        self.addCleanup(server.shutdown)
        self.url = "http://127.0.0.1:%d/internal/console/telegram" % server.server_port

    def post(self, body, token=TOKEN, content_type="application/json"):
        data = body if isinstance(body, bytes) else json.dumps(body).encode()
        request = Request(self.url, data=data, headers={"Authorization": "Bearer " + token, "Content-Type": content_type})
        try:
            result = urlopen(request, timeout=4)
        except HTTPError as error:
            result = error
        with result:
            return result.status

    def oversized(self):
        host, port = self.url.split("/")[2].split(":")
        connection = http.client.HTTPConnection(host, int(port), timeout=4)
        try:
            connection.putrequest("POST", "/internal/console/telegram")
            for name, value in (("Authorization", "Bearer " + TOKEN), ("Content-Type", "application/json"),
                                ("Content-Length", str(API.TELEGRAM_BODY_LIMIT + 1))):
                connection.putheader(name, value)
            connection.endheaders()
            return connection.getresponse().status
        finally:
            connection.close()

    def test_auth_shape_and_bridge_choice(self):
        self.assertEqual(self.post({"op": "lines"}, token="x" * 32), 401)
        self.assertEqual(self.post({"op": "lines"}, content_type="text/plain"), 400)
        self.assertEqual(self.post(b"[1]"), 400)
        self.assertEqual(self.oversized(), 400)
        self.assertEqual(self.post({"op": "login", "name": "shop", "phone": "+263771111111"}), 200)
        self.assertEqual(self.post({"op": "code", "line": "tg-shop", "code": "12345", "actor": "joe"}), 200)
        self.assertEqual(self.post({"op": "password", "line": "tg-pw", "password": "x"}), 200)  # asks for nothing more
        self.assertEqual(self.post({"op": "refresh", "line": "tg-shop"}), 200)
        self.assertEqual(self.post({"op": "lines"}), 200)
        self.assertEqual(self.post({"op": "groups", "line": "tg-shop"}), 200)
        self.assertEqual([name for name, _ in self.seen],
                         ["telegram", "telegram", "telegramWrites", "telegram", "telegram", "telegramReads"])
        self.live.handle.assert_called_once_with("telegram-accounts", "")
        # An authorized code is finished under the write lock, with the actor and no code.
        self.assertEqual(self.seen[2][1], {"op": "finish", "line": "tg-shop", "actor": "joe"})

    def test_qr_approval_finishes_under_the_write_bridge_with_the_attempt_id(self):
        self.assertEqual(self.post({"op": "qr_poll", "line": "tg-shop", "actor": "joe", "attemptId": "a" * 32}), 200)
        self.assertEqual(self.seen, [("telegram", {"op": "qr_poll", "line": "tg-shop", "actor": "joe", "attemptId": "a" * 32}),
                                     ("telegramWrites", {"op": "finish", "line": "tg-shop", "actor": "joe", "attemptId": "a" * 32})])

    def test_qr_logs_do_not_echo_token_session_phone_or_raw_error(self):
        logged = []
        with patch.object(API, "log", side_effect=logged.append):
            API.log_qr_outcome({"op": "qr_start"}, 200, json.dumps({"step": "qr_ready", "url": "tg://login?token=secret",
                              "session": "private-session", "phone": "+263771111111", "expiresAt": 2000000000000}).encode())
            API.log_qr_outcome({"op": "qr_poll"}, 400, b'{"error":"secret-private-session"}')
        self.assertEqual(logged, ["telegram/qr_start: status 200, outcome qr_ready, expiresAt 2000000000000", "telegram/qr_poll: status 400, outcome refused"])

    def test_code_requests_log_the_route_but_never_the_phone(self):
        logged = []
        with patch.object(API, "log", side_effect=logged.append):
            API.log_code_route({"op": "login", "name": "shop", "phone": "+263771111111"}, 200,
                               b'{"ok": true, "delivery": "app", "nextDelivery": "sms", "timeout": 60}')
            API.log_code_route({"op": "resend", "line": "tg-shop\nforged", "actor": "joe"}, 400,
                               b'{"ok": false, "error": "Telegram has no other way left to send the code."}')
            API.log_code_route({"op": "login", "name": "shop"}, 502, b"not json")
        self.assertEqual(logged[0], "telegram/login tg-shop: code sent via 'app', next 'sms', resend after 60 s")
        self.assertEqual(logged[1], "telegram/resend tg-shop?forged: 400 'Telegram has no other way left to send the code.'")
        self.assertEqual(logged[2], "telegram/login tg-shop: 502 ''")
        self.assertNotIn("771111111", " ".join(logged))
        self.assertEqual(self.post({"op": "resend", "line": "tg-shop", "actor": "joe"}), 200)
        self.assertEqual(self.seen[-1][0], "telegram")


if __name__ == "__main__":
    unittest.main()
