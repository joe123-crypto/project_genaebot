import importlib.util
import json
from pathlib import Path
import tempfile
import unittest

ROOT = Path(__file__).resolve().parent.parent
SPEC = importlib.util.spec_from_file_location("archive_patch", ROOT / "deploy/railway/patch-archive-idle.py")
PATCH = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(PATCH)


class ArchiveIdlePatchTests(unittest.TestCase):
    def source(self):
        return "\n".join([*PATCH.CONTRACT, PATCH.ANCHOR])

    def test_changes_only_retained_owner_deadline_and_is_idempotent(self):
        source = self.source()
        actual = PATCH.transform(source)
        self.assertEqual(actual, PATCH.MARKER + "\n" + source.replace(PATCH.ANCHOR, PATCH.REPLACEMENT))
        self.assertEqual(PATCH.transform(actual), actual)
        self.assertIn('GENAIE_ARCHIVE_IDLE_RETIREMENT === "1" && this.onRetired', actual)

    def test_changed_close_or_ownership_contract_fails_closed(self):
        for evidence in PATCH.CONTRACT:
            with self.subTest(evidence=evidence), self.assertRaises(ValueError):
                PATCH.transform(self.source().replace(evidence, "changed contract"))
        for source in [self.source() + PATCH.ANCHOR,
                       self.source().replace("if (!this.revoked)", "if (true)"),
                       PATCH.transform(self.source()).replace("300_000", "1"),
                       PATCH.transform(self.source()) + "\n" + PATCH.MARKER]:
            with self.assertRaises(ValueError):
                PATCH.transform(source)

    def test_package_version_single_owner_and_build_check(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            (root / "dist").mkdir()
            (root / "package.json").write_text(json.dumps({"version": PATCH.VERSION}))
            owner = root / "dist/session-accessor.sqlite-reclamation-worker-fixture.mjs"
            owner.write_text(self.source())
            with self.assertRaisesRegex(ValueError, "missing"):
                PATCH.patch(root, check=True)
            PATCH.patch(root)
            before = owner.stat().st_mtime_ns
            self.assertEqual(PATCH.patch(root, check=True), owner)
            PATCH.patch(root)
            self.assertEqual(owner.stat().st_mtime_ns, before)
            (root / "package.json").write_text(json.dumps({"version": "changed"}))
            with self.assertRaisesRegex(ValueError, "upgrading"):
                PATCH.patch(root)
            (root / "package.json").write_text(json.dumps({"version": PATCH.VERSION}))
            owner.with_name("session-accessor.sqlite-reclamation-worker-duplicate.mjs").write_text(owner.read_text())
            with self.assertRaisesRegex(ValueError, "exactly one"):
                PATCH.patch(root)


if __name__ == "__main__":
    unittest.main()
