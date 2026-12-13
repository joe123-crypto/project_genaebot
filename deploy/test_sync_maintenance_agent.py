import copy
import importlib.util
import json
from pathlib import Path
import tempfile
import unittest

spec = importlib.util.spec_from_file_location('maintenance_sync', Path(__file__).parent / 'railway/sync-maintenance-agent.py')
module = importlib.util.module_from_spec(spec)
spec.loader.exec_module(module)


class MaintenanceTests(unittest.TestCase):
    def test_only_maintenance_context_changes_and_filesystem_is_scoped(self):
        with tempfile.TemporaryDirectory() as directory:
            file = Path(directory) / 'openclaw.json'
            original = {'agents': {'entries': {'public': {'tools': {'allow': ['public_service'], 'deny': ['exec']}}}}, 'bindings': [{'agentId': 'public'}]}
            file.write_text(json.dumps(original))
            self.assertTrue(module.sync(file))
            changed = json.loads(file.read_text())
            self.assertEqual(changed['agents']['entries']['public'], original['agents']['entries']['public'])
            self.assertEqual(changed['bindings'], original['bindings'])
            maintenance = changed['agents']['entries']['public-maintenance']
            self.assertTrue(maintenance['tools']['fs']['workspaceOnly'])
            self.assertIn('exec', maintenance['tools']['deny'])
            self.assertNotIn('exec', maintenance['tools']['allow'])
            self.assertTrue(maintenance['workspace'].endswith('/agents/public/agent/workshop-skills'))
            self.assertFalse(module.sync(file))


if __name__ == '__main__':
    unittest.main()
