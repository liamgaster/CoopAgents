"""Setup must install, update and roll back without touching user data."""

import importlib.util
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent


def load_installer():
    spec = importlib.util.spec_from_file_location(
        "coopagents_installer", ROOT / "packaging" / "installer.py"
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


installer = load_installer()
REAL_LOCKED = installer._locked


class UpgradeTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.bundle = self.root / "bundle" / "app"
        self.bundle.mkdir(parents=True)
        (self.bundle / installer.EXE_NAME).write_text("new exe", encoding="utf-8")
        (self.bundle / "Uninstall.exe").write_text("new uninstall", encoding="utf-8")
        (self.bundle / installer.INFO_NAME).write_text(
            '{"version": "0.2.0"}', encoding="utf-8"
        )
        self.target = self.root / "install"
        for patcher in (
            mock.patch.object(installer, "bundled_app", lambda: self.bundle),
            mock.patch.object(installer, "_locked", lambda exe: False),
            # These exes are text files: ask Windows about a real build only.
            mock.patch.object(installer, "_signature_states", lambda paths: {}),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)

    def old_install(self, version="0.1.0"):
        self.target.mkdir(parents=True, exist_ok=True)
        (self.target / installer.EXE_NAME).write_text("old exe", encoding="utf-8")
        (self.target / "old-file.txt").write_text("gone", encoding="utf-8")
        (self.target / installer.INFO_NAME).write_text(
            '{"version": "%s"}' % version, encoding="utf-8"
        )

    def test_a_fresh_install_copies_the_app(self):
        exe = installer.install(self.target)
        self.assertEqual(exe, self.target.resolve() / installer.EXE_NAME)
        self.assertEqual(exe.read_text(encoding="utf-8"), "new exe")
        self.assertTrue((exe.parent / installer.INFO_NAME).is_file())

    def test_an_update_replaces_the_program_and_keeps_the_env(self):
        self.old_install()
        (self.target / ".env").write_text("OPENAI_API_KEY=k", encoding="utf-8")
        installer.install(self.target)
        self.assertEqual(
            (self.target / installer.EXE_NAME).read_text(encoding="utf-8"), "new exe"
        )
        self.assertFalse((self.target / "old-file.txt").exists())
        self.assertEqual(
            (self.target / ".env").read_text(encoding="utf-8"), "OPENAI_API_KEY=k"
        )
        self.assertEqual(installer.installed_version(self.target), "0.2.0")

    def test_an_older_setup_is_refused_unless_asked(self):
        self.old_install(version="0.3.0")
        with self.assertRaises(installer.InstallError):
            installer.install(self.target)
        self.assertEqual(
            (self.target / installer.EXE_NAME).read_text(encoding="utf-8"), "old exe"
        )
        installer.install(self.target, allow_downgrade=True)
        self.assertEqual(
            (self.target / installer.EXE_NAME).read_text(encoding="utf-8"), "new exe"
        )

    def test_a_running_app_is_reported_before_anything_is_copied(self):
        self.old_install()
        with mock.patch.object(installer, "is_running", return_value=True):
            with self.assertRaises(installer.InstallError) as caught:
                installer.install(self.target)
        self.assertIn("running", str(caught.exception))
        self.assertEqual(
            (self.target / installer.EXE_NAME).read_text(encoding="utf-8"), "old exe"
        )
        self.assertFalse(
            [p for p in self.root.iterdir() if p.name.startswith(".")]
        )

    def test_a_failed_swap_puts_the_old_install_back(self):
        self.old_install()
        real_rename = os.rename

        def failing_rename(source, destination):
            if Path(source).name.startswith(".CoopAgents.new"):
                raise OSError("no space left on device")
            return real_rename(source, destination)

        with mock.patch.object(installer.os, "rename", side_effect=failing_rename):
            with self.assertRaises(installer.InstallError):
                installer.install(self.target)
        self.assertEqual(
            (self.target / installer.EXE_NAME).read_text(encoding="utf-8"), "old exe"
        )
        self.assertFalse(
            [p for p in self.root.iterdir() if p.name.startswith(".CoopAgents")]
        )

    def test_a_failed_copy_leaves_the_install_alone(self):
        self.old_install()
        with mock.patch.object(
            installer.shutil, "copytree", side_effect=OSError("denied")
        ):
            with self.assertRaises(installer.InstallError):
                installer.install(self.target)
        self.assertEqual(
            (self.target / installer.EXE_NAME).read_text(encoding="utf-8"), "old exe"
        )

    def test_an_update_keeps_the_version_it_replaced(self):
        self.old_install()
        installer.install(self.target)
        previous = installer.previous_dir(self.target)
        self.assertEqual(installer.previous_version(self.target), "0.1.0")
        self.assertEqual(
            (previous / installer.EXE_NAME).read_text(encoding="utf-8"), "old exe"
        )
        self.assertEqual(installer.installed_version(self.target), "0.2.0")

    def test_rollback_puts_the_previous_version_back(self):
        self.old_install()
        installer.install(self.target)
        exe = installer.rollback(self.target)
        self.assertEqual(exe, self.target.resolve() / installer.EXE_NAME)
        self.assertEqual(exe.read_text(encoding="utf-8"), "old exe")
        self.assertEqual(installer.installed_version(self.target), "0.1.0")
        self.assertFalse(installer.previous_dir(self.target).exists())
        self.assertFalse(
            [p for p in self.root.iterdir() if p.name.startswith(".CoopAgents")]
        )

    def test_rollback_without_a_previous_version_explains_itself(self):
        with self.assertRaises(installer.InstallError) as caught:
            installer.rollback(self.target)
        self.assertIn("no previous version", str(caught.exception).lower())

    def test_a_bundle_that_does_not_match_its_hashes_is_refused(self):
        self.old_install()
        (self.bundle / installer.INFO_NAME).write_text(json.dumps({
            "version": "0.2.0",
            "artifacts": {installer.EXE_NAME: {"sha256": "0" * 64}},
        }), encoding="utf-8")
        with self.assertRaises(installer.InstallError) as caught:
            installer.install(self.target)
        self.assertIn("does not match the hash", str(caught.exception))
        self.assertEqual(
            (self.target / installer.EXE_NAME).read_text(encoding="utf-8"), "old exe"
        )

    def test_verification_reports_the_hashes_it_matched(self):
        import hashlib

        digest = hashlib.sha256(b"new exe").hexdigest()
        (self.bundle / installer.INFO_NAME).write_text(json.dumps({
            "version": "0.2.0",
            "artifacts": {installer.EXE_NAME: {"sha256": digest}},
        }), encoding="utf-8")
        check = installer.verify_bundle(self.bundle)
        self.assertTrue(check["ok"])
        self.assertEqual(check["verified"], [installer.EXE_NAME])
        self.assertIn("1 file hash(es) match", installer.describe_verification(check))

    def test_an_unsigned_build_only_fails_when_a_signature_is_required(self):
        (self.bundle / installer.INFO_NAME).write_text(
            '{"version": "0.2.0"}', encoding="utf-8"
        )
        unsigned = lambda paths: {p.name: {"status": "NotSigned", "signer": "",
                                          "thumbprint": ""} for p in paths}
        with mock.patch.object(installer, "_signature_states", unsigned):
            self.assertTrue(installer.verify_bundle(self.bundle)["ok"])
            refused = installer.verify_bundle(self.bundle, require_signature=True)
        self.assertFalse(refused["ok"])
        self.assertIn("not signed", " ".join(refused["problems"]))

    def test_a_signature_from_another_publisher_is_refused(self):
        (self.bundle / installer.INFO_NAME).write_text(json.dumps({
            "version": "0.2.0",
            "signing": {"status": "signed", "thumbprint": "AAAA",
                        "signer": "CN=CoopAgents"},
        }), encoding="utf-8")
        states = lambda paths: {
            p.name: {"status": "Valid", "signer": "CN=Someone Else",
                     "thumbprint": "BBBB"} for p in paths
        }
        with mock.patch.object(installer, "_signature_states", states):
            check = installer.verify_bundle(self.bundle)
        self.assertFalse(check["ok"])
        self.assertIn("different publisher", " ".join(check["problems"]))

    def test_a_release_that_records_a_publisher_must_be_signed(self):
        (self.bundle / installer.INFO_NAME).write_text(json.dumps({
            "version": "0.2.0",
            "signing": {"status": "signed", "thumbprint": "ABCDEF",
                        "signer": "CN=CoopAgents"},
        }), encoding="utf-8")
        unsigned = lambda paths: {
            p.name: {"status": "NotSigned", "signer": "", "thumbprint": ""}
            for p in paths
        }
        with mock.patch.object(installer, "_signature_states", unsigned):
            check = installer.verify_bundle(self.bundle)
        self.assertFalse(check["ok"])
        self.assertIn("records a publisher", " ".join(check["problems"]))

    def test_the_recorded_publisher_is_accepted(self):
        (self.bundle / installer.INFO_NAME).write_text(json.dumps({
            "version": "0.2.0",
            "signing": {"status": "signed", "thumbprint": "ABCDEF",
                        "signer": "CN=CoopAgents"},
        }), encoding="utf-8")
        states = lambda paths: {
            p.name: {"status": "Valid", "signer": "CN=CoopAgents",
                     "thumbprint": "ab cd ef"} for p in paths
        }
        with mock.patch.object(installer, "_signature_states", states):
            check = installer.verify_bundle(self.bundle, require_signature=True)
        self.assertTrue(check["ok"])
        self.assertEqual(check["signer"], "CN=CoopAgents")
        self.assertIn("signed by CN=CoopAgents", installer.describe_verification(check))

    def test_verification_can_be_skipped_for_a_custom_build(self):
        (self.bundle / installer.INFO_NAME).write_text(json.dumps({
            "version": "0.2.0",
            "artifacts": {installer.EXE_NAME: {"sha256": "0" * 64}},
        }), encoding="utf-8")
        installer.install(self.target, skip_verification=True)
        self.assertEqual(installer.installed_version(self.target), "0.2.0")

    def test_versions_compare_numerically(self):
        self.assertLess(installer.version_key("0.9.0"), installer.version_key("0.10.0"))
        self.assertLess(installer.version_key("1.0"), installer.version_key("1.0.1"))

    def test_describe_target_names_the_update(self):
        self.old_install()
        self.assertIn("0.1.0 → 0.2.0", installer.describe_target(self.target))

    def test_a_locked_exe_means_the_app_is_running(self):
        self.old_install()
        exe = self.target / installer.EXE_NAME
        with mock.patch.object(installer, "_locked", REAL_LOCKED), \
                mock.patch.object(
                    installer.Path, "open", side_effect=PermissionError("locked")
                ), mock.patch.object(installer.os, "access", return_value=True):
            self.assertTrue(installer.is_running(self.target))
        with mock.patch.object(installer, "_locked", REAL_LOCKED), \
                mock.patch.object(
                    installer.Path, "open", side_effect=PermissionError("read-only")
                ), mock.patch.object(installer.os, "access", return_value=False):
            self.assertFalse(installer.is_running(self.target))
        self.assertTrue(exe.is_file())


if __name__ == "__main__":
    unittest.main()
