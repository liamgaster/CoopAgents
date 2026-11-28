"""The release gate refuses a stale, unsigned or mismatched build."""

import importlib.util
import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent


def load_release():
    spec = importlib.util.spec_from_file_location(
        "coopagents_release", ROOT / "packaging" / "release.py"
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


release = load_release()


class FakeRunner:
    """Stands in for git/gh: answers by the longest matching command fragment."""

    def __init__(self, **answers):
        self.answers = answers
        self.calls = []

    def __call__(self, command, cwd=None):
        key = " ".join(str(part) for part in command)
        self.calls.append(key)
        matches = [(needle, value) for needle, value in self.answers.items()
                   if needle in key]
        if not matches:
            return ""
        return max(matches, key=lambda item: len(item[0]))[1]


class GateTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.dist = self.root / "dist"
        self.dist.mkdir()
        self.setup = self.dist / release.SETUP_NAME
        self.setup.write_bytes(b"a real setup would be here")
        self.digest = release.sha256(self.setup)
        self.head = "a" * 40
        self.info = {
            "version": "0.1.0",
            "signing": {"status": "unsigned"},
            "setup": {
                "file": release.SETUP_NAME,
                "size": self.setup.stat().st_size,
                "sha256": self.digest,
            },
        }
        self.write_info()
        for patcher in (
            mock.patch.object(release.build_stamp, "check", return_value=0),
            mock.patch.object(release, "ROOT", self.root),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)

    def write_info(self):
        (self.dist / "build-info.json").write_text(
            json.dumps(self.info), encoding="utf-8"
        )

    def runner(self, *, asset_digest=None, tag_on_origin=None, head=None,
               tag_commit=None, draft=False, latest_tag="v0.1.0"):
        head = head or self.head
        tag_commit = tag_commit or head
        pushed = tag_commit if tag_on_origin is None else tag_on_origin
        asset = {
            "name": release.SETUP_NAME,
            "size": self.setup.stat().st_size,
            "digest": f"sha256:{asset_digest or self.digest}",
        }
        return FakeRunner(**{
            "--json assets": json.dumps({"assets": [asset]}),
            "release view": json.dumps({"isDraft": draft, "isPrerelease": False}),
            "rev-parse HEAD": head,
            "rev-list": tag_commit,
            "ls-remote": (
                f"{'b' * 40}\trefs/tags/v0.1.0\n"
                f"{pushed}\trefs/tags/v0.1.0^{{}}\n" if pushed else ""
            ),
            "releases/latest": json.dumps({"tag_name": latest_tag}),
        })

    def test_a_ready_build_passes_every_gate(self):
        report = release.inspect(
            dist=self.dist, runner=self.runner(), allow_unsigned=True
        )
        self.assertTrue(report["ok"], report["problems"])
        self.assertEqual(report["tag"], "v0.1.0")
        self.assertEqual(report["sha256"], self.digest)

    def test_an_unsigned_build_needs_a_deliberate_flag(self):
        refused = release.inspect(dist=self.dist, runner=self.runner())
        self.assertFalse(refused["ok"])
        self.assertIn("unsigned", " ".join(refused["problems"]))
        allowed = release.inspect(
            dist=self.dist, runner=self.runner(), allow_unsigned=True
        )
        self.assertTrue(allowed["ok"], allowed["problems"])

    def test_a_signed_build_passes_without_the_flag(self):
        self.info["signing"] = {"status": "signed", "signer": "CN=CoopAgents"}
        self.write_info()
        report = release.inspect(dist=self.dist, runner=self.runner())
        self.assertTrue(report["ok"], report["problems"])
        self.assertTrue(report["signed"])

    def test_a_setup_that_no_longer_matches_its_hash_is_refused(self):
        self.setup.write_bytes(b"rebuilt after the record")
        report = release.inspect(
            dist=self.dist, runner=self.runner(), allow_unsigned=True
        )
        self.assertFalse(report["ok"])
        self.assertIn("not the one the build recorded", " ".join(report["problems"]))

    def test_a_stale_stamp_is_refused(self):
        with mock.patch.object(release.build_stamp, "check", return_value=1):
            report = release.inspect(
                dist=self.dist, runner=self.runner(), allow_unsigned=True
            )
        self.assertFalse(report["ok"])
        self.assertIn("build_stamp", " ".join(report["problems"]))

    def test_a_tag_that_does_not_point_at_head_is_refused(self):
        report = release.inspect(
            dist=self.dist, runner=self.runner(tag_commit="c" * 40),
            allow_unsigned=True,
        )
        self.assertFalse(report["ok"])
        self.assertIn("retag", " ".join(report["problems"]))

    def test_a_tag_that_was_not_pushed_is_refused(self):
        report = release.inspect(
            dist=self.dist, runner=self.runner(tag_on_origin=""),
            allow_unsigned=True,
        )
        self.assertFalse(report["ok"])
        self.assertIn("push the tag", " ".join(report["problems"]))

    def test_the_tag_has_to_name_the_version(self):
        report = release.inspect(
            dist=self.dist, tag="v0.2.0", runner=self.runner(), allow_unsigned=True
        )
        self.assertFalse(report["ok"])
        self.assertIn("v0.2.0", " ".join(report["problems"]))

    def test_publish_uploads_and_proves_the_digest(self):
        runner = self.runner()
        report = release.publish(
            dist=self.dist, runner=runner, allow_unsigned=True
        )
        self.assertEqual(report["digest"], f"sha256:{self.digest}")
        self.assertTrue(any("--clobber" in call for call in runner.calls))

    def test_publish_refuses_when_github_stored_other_bytes(self):
        runner = self.runner(asset_digest="0" * 64)
        with self.assertRaises(release.ReleaseError) as caught:
            release.publish(dist=self.dist, runner=runner, allow_unsigned=True)
        self.assertIn("GitHub stored", str(caught.exception))

    def test_publish_refuses_when_latest_is_another_tag(self):
        runner = self.runner(latest_tag="v0.0.9")
        with self.assertRaises(release.ReleaseError) as caught:
            release.publish(dist=self.dist, runner=runner, allow_unsigned=True)
        self.assertIn("/releases/latest", str(caught.exception))

    def test_a_draft_release_is_refused(self):
        report = release.inspect(
            dist=self.dist, runner=self.runner(draft=True), allow_unsigned=True
        )
        self.assertFalse(report["ok"])
        self.assertIn("draft", " ".join(report["problems"]))


if __name__ == "__main__":
    unittest.main()
