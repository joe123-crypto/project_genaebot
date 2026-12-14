import importlib.util
import json
from pathlib import Path
import subprocess
import tempfile
import unittest

SPEC = importlib.util.spec_from_file_location("maintenance_patch", Path(__file__).parent / "railway/patch-skill-maintenance.py")
PATCH = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(PATCH)


class SkillMaintenanceTests(unittest.TestCase):
    def test_system_projection_keeps_public_ownership_and_schedule(self):
        source = '''function* resolveSkillCollectionReviewMonitorSpecs(cfg) {
\tfor (const agentId of listAgentIds(cfg)) {
\t\tconst configuredEligibility = true;
        yield { agentId, input: { declarationKey: `skill-collection-review:${agentId}`,
\t\t\t\tagentId,
\t\t\t\tenabled,
\t\t\t\tschedule: { kind: "every", everyMs: 604800000, anchorMs: agentId } } };
    }
}'''
        patched = PATCH.transform(source, "monitor")
        self.assertEqual(PATCH.transform(patched, "monitor"), patched)
        script = '''const enabled=true; const listAgentIds = cfg => Object.keys(cfg.agents.entries);\n''' + patched + '''\nconst cfg={agents:{entries:{main:{},public:{tools:{allow:["public_service"]}},"public-maintenance":{}}}};
const before=JSON.stringify(cfg);const specs=[...resolveSkillCollectionReviewMonitorSpecs(cfg)];
if(JSON.stringify(cfg)!==before)throw Error("changed public config");console.log(JSON.stringify(specs));'''
        rows = json.loads(subprocess.check_output(["node", "-e", script], text=True))
        self.assertEqual([row["agentId"] for row in rows], ["main", "public"])
        public = rows[1]["input"]
        self.assertEqual(public["agentId"], "public")
        self.assertEqual(public["declarationKey"], "skill-collection-review:public")
        self.assertEqual(public["schedule"], {"kind": "every", "everyMs": 604800000, "anchorMs": "public"})

    def test_execution_root_follows_review_owner_and_patch_fails_closed(self):
        updated = PATCH.transform(PATCH.CONTEXT + '\n' + PATCH.EXECUTION_ROOT, "runtime")
        self.assertIn("resolveWorkshopSkillsDir(runtimeConfig, reviewAgentId)", updated)
        self.assertIn('resolveCronAgent("public-maintenance")', updated)
        self.assertEqual(PATCH.transform(updated, "runtime"), updated)
        for source in ["different", PATCH.EXECUTION_ROOT * 2]:
            with self.assertRaises(ValueError):
                PATCH.transform(source, "runtime")


if __name__ == "__main__":
    unittest.main()
