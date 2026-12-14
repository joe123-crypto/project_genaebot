import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, call
import public_maintenance


class MaintenanceScopeTests(unittest.TestCase):
    def test_finds_public_job_outside_main_scope_without_running_it(self):
        with tempfile.TemporaryDirectory() as directory:
            Path(directory, "openclaw.json").write_text(json.dumps({"agents": {"entries": {
                "public-maintenance": {"tools": {"fs": {"workspaceOnly": True}, "deny": ["exec"]}}
            }}}))
            job = {"id": "review", "name": "skill-collection-review-public", "agentId": "public", "payload": {"kind": "agentTurn"}}
            gateway = Mock(side_effect=[{"jobs": [job]}, {}])
            public_maintenance.reconcile([], gateway, {"OPENCLAW_STATE_DIR": directory})
            self.assertEqual(gateway.call_args_list, [call(['list', '--all', '--agent', 'public', '--json']),
                                                    call(['edit', 'review', '--agent', 'public-maintenance'])])


if __name__ == "__main__":
    unittest.main()
