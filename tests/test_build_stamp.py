"""Build provenance: dist must say what it is and whether it is still current."""

import importlib.util
import json
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def load_stamp():
    spec = importlib.util.spec_from_file_location(
        "coopagents_build_stamp", ROOT / "packaging" / "build_stamp.py"
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


stamp = load_stamp()


class SourceHashTest(unittest.TestCase):
    def test_the_digest_is_stable_and_changes_with_a_file(self):
        files = {"a.py": "1", "b.py": "2"}
        self.assertEqual(stamp.digest(files), stamp.digest(dict(files)))
        changed = dict(files, **{"b.py": "3"})
        self.assertNotEqual(stamp.digest(files), stamp.digest(changed))
        self.assertNotEqual(
            stamp.digest(files), stamp.digest({"a.py": "1", "c.py": "2"})
        )

    def test_the_app_source_tree_is_hashed(self):
        found = stamp.sources()
        self.assertIn("coopagents/webui.py", found)
        self.assertIn("packaging/installer.py", found)
        self.assertFalse([name for name in found if "__pycache__" in name])


class CheckTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.dist = Path(self.tmp.name) / "dist"
        self.dist.mkdir()

    def write(self, sources):
        (self.dist / "build-info.json").write_text(
            json.dumps(
                {
                    "app": "CoopAgents",
                    "version": "0.1.0",
                    "built_at": "2026-01-01T00:00:00+00:00",
                    "source_sha256": stamp.digest(sources),
                    "source_files": len(sources),
                    "sources": sources,
                    "signing": {"status": "unsigned"},
                }
            ),
            encoding="utf-8",
        )

    def test_current_source_passes(self):
        self.write(stamp.sources())
        self.assertEqual(stamp.check(self.dist), 0)

    def test_a_changed_file_is_named_and_fails(self):
        sources = dict(stamp.sources())
        sources["coopagents/webui.py"] = "0" * 64
        self.write(sources)
        self.assertEqual(stamp.check(self.dist), 1)

    def test_no_record_is_a_failure(self):
        self.assertEqual(stamp.check(self.dist), 1)


if __name__ == "__main__":
    unittest.main()
