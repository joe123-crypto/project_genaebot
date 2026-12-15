"""console-facebook (Facebook lines) and its console API route."""
import contextlib
import http.client
import importlib.machinery
import importlib.util
import io
import json
import os
from pathlib import Path
import sys
import tempfile
import threading
import unittest
from unittest.mock import patch
from urllib.error import HTTPError
from urllib.request import Request, urlopen

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "workspace" / "lib"))
import facebook_lines  # noqa: E402
import operator_writer  # noqa: E402

LOADER = importlib.machinery.SourceFileLoader("console_facebook", str(ROOT / "workspace/bin/console-facebook"))
SPEC = importlib.util.spec_from_loader("console_facebook", LOADER)
CF = importlib.util.module_from_spec(SPEC)
LOADER.exec_module(CF)
API_SPEC = importlib.util.spec_from_file_location("console_api_fb", ROOT / "deploy/railway/console-api.py")
API = importlib.util.module_from_spec(API_SPEC)
API_SPEC.loader.exec_module(API)
TOKEN = "t" * 32


def state(user="4242"):
    return {"cookies": [{"name": "c_user", "value": user, "domain": ".facebook.com", "path": "/"}], "origins": []}


def config(lines=("fb-shop",), groups=None):
    accounts = {"default": {"number": "+263771000000"}}
    accounts.update({line: {"channel": "facebook", "name": line[3:]} for line in lines})
    return {"membership": {"defaults": {"accounts": accounts}, "groups": groups or {}}}


class FakeWriter:
    """console-write's two module attributes console-facebook uses."""

    class console_config:
        @staticmethod
        def mutation(env):
            return contextlib.nullcontext()

    @staticmethod
    def write_env(env):
        return dict(env, WRITE="1")


class ConsoleFacebookTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.env = {"OPENCLAW_STATE_DIR": directory.name, "GENAIE_FACEBOOK_GROUPS": "1"}

    def call(self, request, env=None):
        out = io.StringIO()
        raw = request if isinstance(request, bytes) else json.dumps(request).encode()
        code = CF.main(io.BytesIO(raw), out, env or self.env)
        payload = json.loads(out.getvalue())
        self.assertEqual(code, 0 if payload["ok"] else 1)
        return payload

    def test_refusals(self):
        self.assertEqual(self.call({"op": "lines"}, {"GENAIE_FACEBOOK_GROUPS": "0"})["status"], 503)
        self.assertEqual(self.call(b"nope")["status"], 400)
        self.assertEqual(self.call({"op": "explode"})["status"], 400)
        self.assertEqual(self.call({"op": "check", "line": "../etc"})["status"], 400)
        self.assertEqual(self.call({"op": "check", "line": "fb-shop", "extra": 1})["status"], 400)
        with patch.object(CF.operator_config, "load", return_value=config(lines=())):
            self.assertEqual(self.call({"op": "check", "line": "fb-shop"})["status"], 404)
        with patch.object(CF.operator_config, "load", return_value=config()):
            self.assertEqual(self.call({"op": "check", "line": "fb-shop"})["status"], 409)  # no session yet

    def test_session_writes_the_line_then_stores_the_session(self):
        writes = []

        def write(collection, doc_id, fields, actor, env):
            writes.append((collection, doc_id, fields, actor, env.get("WRITE")))
            return {"change": "created", "audit": "a1"}
        with patch.object(CF, "console_write", return_value=FakeWriter), \
                patch.object(CF.operator_writer, "write", side_effect=write):
            payload = self.call({"op": "session", "name": "Shop", "storageState": state(), "actor": "joe"})
        self.assertEqual((payload["status"], payload["line"], payload["facebookUserId"]), (200, "fb-shop", "4242"))
        self.assertNotIn("storageState", payload)
        self.assertEqual(writes, [("lines", "fb-shop", {"channel": "facebook", "name": "Shop", "facebookUserId": "4242"}, "joe", "1")])
        self.assertTrue(facebook_lines.signed_in("fb-shop", self.env))

    def test_a_refused_line_write_stores_no_session(self):
        refused = operator_writer.WriteRefused("nope", status=409)
        with patch.object(CF, "console_write", return_value=FakeWriter), \
                patch.object(CF.operator_writer, "write", side_effect=refused):
            payload = self.call({"op": "session", "name": "shop", "storageState": state()})
        self.assertEqual(payload["status"], 409)
        self.assertFalse(facebook_lines.has_session("fb-shop", self.env))
        self.assertEqual(self.call({"op": "session", "name": "shop", "storageState": {"cookies": []}})["status"], 400)

    def test_check_refresh_groups_and_remove(self):
        facebook_lines.save_session("fb-shop", state(), self.env)
        answers = {"status": {"ok": False, "kind": "session", "error": "log in"},
                   "groups": {"ok": True, "result": {"groups": [{"id": "111", "name": "Deals"}, {"id": "222", "name": "Cars"}]}}}
        with patch.object(CF.operator_config, "load", return_value=config(groups={"111@facebook": {}})), \
                patch.object(CF.facebook_delivery, "call_driver", side_effect=lambda request, env: answers[request["op"]]):
            checked = self.call({"op": "check", "line": "fb-shop"})
            self.assertEqual((checked["status"], checked["signedIn"]), (200, False))
            self.assertFalse(facebook_lines.signed_in("fb-shop", self.env))
            self.assertEqual(self.call({"op": "refresh", "line": "fb-shop"})["groupCount"], 2)
            listed = self.call({"op": "groups", "line": "fb-shop"})
            self.assertEqual([(g["jid"], g["saved"]) for g in listed["groups"]], [("222@facebook", False), ("111@facebook", True)])
            lines = self.call({"op": "lines"})["lines"]
            self.assertEqual((lines[0]["line"], lines[0]["signedIn"], lines[0]["groupCount"]), ("fb-shop", False, 2))
        self.assertTrue(self.call({"op": "remove", "line": "fb-shop"})["removed"])
        self.assertFalse(facebook_lines.has_session("fb-shop", self.env))

    def test_only_the_groups_op_reads_saved_groups_and_campaigns(self):
        # Home lists these lines on a timer: the list must not read the whole
        # config tree from Firestore (about 131 documents) each time.
        callers = []
        def load(env, **scope):
            callers.append(CF.firestore_usage._caller.get())
            return config()
        with patch.object(CF.operator_config, "load", side_effect=load) as loaded:
            self.assertEqual(self.call({"op": "lines"})["status"], 200)
            self.assertEqual(loaded.call_args.kwargs, {"include_groups": False, "include_campaigns": False})
            self.assertEqual(self.call({"op": "groups", "line": "fb-shop"})["status"], 200)
            self.assertEqual(loaded.call_args.kwargs, {})
        self.assertEqual(callers, ["facebook", "facebook"])

    def test_a_busy_line_is_refused(self):
        import fcntl
        facebook_lines.save_session("fb-shop", state(), self.env)
        directory = facebook_lines.line_dir("fb-shop", self.env)
        with (directory / "post.lock").open("a") as held, \
                patch.object(CF.operator_config, "load", return_value=config()):
            fcntl.flock(held, fcntl.LOCK_EX)
            self.assertEqual(self.call({"op": "check", "line": "fb-shop"})["status"], 409)


class FacebookRouteTests(unittest.TestCase):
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
                return 200, b'{"ok": true, "status": 200}'
        server.console["facebook"] = Stub("facebook")
        server.console["facebookWrites"] = Stub("facebookWrites")
        thread = threading.Thread(target=lambda: server.serve_forever(poll_interval=0.01), daemon=True)
        thread.start()
        self.addCleanup(server.server_close)
        self.addCleanup(thread.join, 2)
        self.addCleanup(server.shutdown)
        self.url = "http://127.0.0.1:%d/internal/console/facebook" % server.server_port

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
        """Declare a body past the limit and send none: the route must refuse on
        the length alone, before reading (sending it would race the refusal)."""
        host, port = self.url.split("/")[2].split(":")
        connection = http.client.HTTPConnection(host, int(port), timeout=4)
        try:
            connection.putrequest("POST", "/internal/console/facebook")
            for name, value in (("Authorization", "Bearer " + TOKEN), ("Content-Type", "application/json"),
                                ("Content-Length", str(API.FACEBOOK_BODY_LIMIT + 1))):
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
        self.assertEqual(self.post({"op": "refresh", "line": "fb-shop"}), 200)
        self.assertEqual(self.post({"op": "session", "name": "shop", "storageState": state()}), 200)
        self.assertEqual([name for name, _ in self.seen], ["facebook", "facebookWrites"])


if __name__ == "__main__":
    unittest.main()
