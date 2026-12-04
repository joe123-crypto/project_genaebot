"""Invite validation, durable replay receipts and an HTTP-to-socket join flow."""
import hashlib
import importlib.machinery
import importlib.util
import io
import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import Mock, patch

from test_console_group_actions_api import Harness, ROOT

CODE = "AbCdEfGhIjKlMnOpQrStUv"
IDENTIFIER = "12345678-1234-1234-1234-123456789abc"
REQUEST = {"account": "ads", "inviteLink": "https://chat.whatsapp.com/" + CODE,
           "requestId": IDENTIFIER, "actor": "operator@example.com"}


def load():
    loader = importlib.machinery.SourceFileLoader("console_group_join", str(ROOT / "workspace/bin/console-group-join"))
    spec = importlib.util.spec_from_loader(loader.name, loader)
    module = importlib.util.module_from_spec(spec)
    loader.exec_module(module)
    return module


class JoinBridgeTest(unittest.TestCase):
    def test_link_validation(self):
        module = load()
        for suffix in ("", "/", "?mode=gi_t"):
            self.assertEqual(module.parse_request(json.dumps({**REQUEST, "inviteLink": REQUEST["inviteLink"] + suffix}))["code"], CODE)
        for link in ("123@g.us", "https://chat.whatsapp.com.evil.test/" + CODE,
                     "http://chat.whatsapp.com/" + CODE, "https://user@chat.whatsapp.com/" + CODE,
                     "https://chat.whatsapp.com:443/" + CODE, "https://chat.whatsapp.com/../" + CODE,
                     REQUEST["inviteLink"] + "#fragment"):
            with self.assertRaises(module.Refused, msg=link):
                module.parse_request(json.dumps({**REQUEST, "inviteLink": link}))

    def test_durable_receipt_is_reused_without_requeueing(self):
        module = load()
        with tempfile.TemporaryDirectory() as root:
            result = Path(root) / "runtime/whatsapp-group-actions/ads/results" / (IDENTIFIER + ".json")
            result.parent.mkdir(parents=True)
            result.write_text(json.dumps({"id": IDENTIFIER, "inviteHash": hashlib.sha256(CODE.encode()).hexdigest(),
                                          "state": "submitted", "jid": "123@g.us", "error": None}))
            request = module.parse_request(json.dumps(REQUEST))
            for _ in range(2):
                self.assertEqual(module.request_join(request, root=root)["state"], "submitted")
            self.assertEqual(list((result.parent.parent / "requests").iterdir()), [])
            with self.assertRaises(module.Refused):
                module.request_join({**request, "code": CODE + "x"}, root=root)

    def test_timeout_is_unconfirmed_and_pending_work_has_a_deadline(self):
        module = load()
        with tempfile.TemporaryDirectory() as root:
            result = module.request_join(module.parse_request(json.dumps(REQUEST)), root=root, wait=0)
            self.assertEqual(result["state"], "unconfirmed")
            payload = json.loads((Path(root) / "runtime/whatsapp-group-actions/ads/requests" / (IDENTIFIER + ".json")).read_text())
            self.assertIn("expiresAt", payload)


class JoinRouteTest(Harness):
    def configure(self, *, active=True):
        base = self.serve()
        self.server.console["joins"].path = str(ROOT / "workspace/bin/console-group-join")
        self.server.console["accounts"] = Mock()
        self.server.console["accounts"].run.return_value = (200, json.dumps({"accounts": [
            {"id": "ads", "enabled": True, "linked": True, "running": True, "connected": active}]}).encode())
        return base

    def test_requires_authentication_active_line_and_a_valid_envelope(self):
        base = self.configure(active=False)
        self.assertEqual(self.post(base, "/groups/join", REQUEST, token=None)[0], 401)
        self.assertEqual(self.post(base, "/groups/join", REQUEST)[0], 409)
        self.assertEqual(self.post(base, "/groups/join", {**REQUEST, "unexpected": True})[0], 400)
        self.assertEqual(self.post(base, "/groups/join?x=1", REQUEST)[0], 400)
        self.assertEqual(self.server.console["joins"].runs, 0)

    def test_invalid_invites_and_the_kill_switch_cannot_enqueue(self):
        with patch.dict(os.environ, {"OPENCLAW_STATE_DIR": self.directory.name}):
            base = self.configure()
            self.assertEqual(self.post(base, "/groups/join", {**REQUEST, "inviteLink": "123@g.us"})[0], 400)
            self.switch("0")
            self.assertEqual(self.post(base, "/groups/join", REQUEST)[0], 503)
            self.assertFalse((Path(self.directory.name) / "runtime/whatsapp-group-actions").exists())

    def test_real_http_bridge_and_worker_submit_once_without_group_records(self):
        with patch.dict(os.environ, {"OPENCLAW_STATE_DIR": self.directory.name}):
            base = self.configure()
            helper = (ROOT / "deploy/railway/whatsapp-group-actions.mjs").as_uri()
            script = """import {createWhatsAppGroupActions} from %s;
const a = createWhatsAppGroupActions({accountId:'ads',canJoin:()=>true});
a.start({ws:{isOpen:true},groupLeave:async()=>{},
 groupGetInviteInfo:async()=>({id:'123@g.us',participants:[]}),
 groupAcceptInvite:async()=> '123@g.us'});
setTimeout(()=>{a.stop();process.exit(0)},10000);
""" % json.dumps(helper)
            process = subprocess.Popen(["node", "--input-type=module", "-e", script], stderr=subprocess.PIPE)
            self.addCleanup(lambda: process.communicate(timeout=5))
            self.addCleanup(process.terminate)
            for _ in range(2):
                status, body = self.post(base, "/groups/join", REQUEST)
                self.assertEqual(status, 200, body)
                self.assertEqual(json.loads(body)["state"], "submitted")
            self.assertFalse((Path(self.directory.name) / "runtime/whatsapp-groups").exists())
            audit = (Path(self.directory.name) / "logs/group-joins.jsonl").read_text()
            self.assertIn(REQUEST["actor"], audit)
            self.assertNotIn(CODE, audit)


if __name__ == "__main__":
    unittest.main()
