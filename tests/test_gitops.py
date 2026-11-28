"""Git capture: agreed work becomes a branch and a patch, never a surprise push."""

import os
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from coopagents import gitops


def _git(*args, cwd):
    return subprocess.run(
        ["git", *args], cwd=str(cwd), capture_output=True, text=True, timeout=60
    )


@unittest.skipUnless(gitops.git_available(), "git is not installed")
class GitCaptureTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.repo = Path(self.tmp.name) / "project"
        self.repo.mkdir()
        _git("init", "-q", cwd=self.repo)
        (self.repo / "main.py").write_text("print('v1')\n", encoding="utf-8")
        _git("-c", "user.name=T", "-c", "user.email=t@example.com",
             "add", "-A", cwd=self.repo)
        _git("-c", "user.name=T", "-c", "user.email=t@example.com",
             "commit", "-q", "-m", "initial", cwd=self.repo)

        self.workspace = Path(self.tmp.name) / "workspace"
        self.workspace.mkdir()
        (self.workspace / "main.py").write_text("print('v2')\n", encoding="utf-8")
        (self.workspace / "new.txt").write_text("new\n", encoding="utf-8")

    def tearDown(self):
        self.tmp.cleanup()

    def test_capture_commits_on_a_branch_without_touching_the_project(self):
        patches = Path(self.tmp.name) / "patches"
        record = gitops.capture(
            self.repo, self.workspace, task_id="task-123", title="Double jump",
            patch_dir=patches,
        )
        self.assertTrue(record["changed"], record)
        self.assertEqual(record["branch"], "coopagents/task-123")
        self.assertTrue(record["commit"])
        self.assertEqual(record["error"], "")
        self.assertFalse(record["pushed"])

        patch = Path(record["patch"])
        self.assertTrue(patch.is_file())
        text = patch.read_text(encoding="utf-8")
        self.assertIn("+print('v2')", text)
        self.assertIn("new.txt", text)

        # The project itself keeps its own branch and its own files.
        branches = _git("branch", "--list", "coopagents/*", cwd=self.repo).stdout
        self.assertEqual(branches.strip(), "")
        self.assertEqual(
            (self.repo / "main.py").read_text(encoding="utf-8"), "print('v1')\n"
        )
        self.assertFalse((self.repo / "new.txt").exists())

    def test_no_changes_is_reported_not_committed(self):
        (self.workspace / "main.py").write_text("print('v1')\n", encoding="utf-8")
        (self.workspace / "new.txt").unlink()
        record = gitops.capture(self.repo, self.workspace, task_id="task-123")
        self.assertFalse(record["changed"])
        self.assertIn("no changes", record.get("reason", ""))

    def test_a_plain_folder_is_not_a_repository(self):
        plain = Path(self.tmp.name) / "plain"
        plain.mkdir()
        record = gitops.capture(plain, self.workspace, task_id="t")
        self.assertTrue(record["enabled"])
        self.assertFalse(record["changed"])
        self.assertIn("not a git repository", record["error"])


class GitFlagTest(unittest.TestCase):
    def test_the_task_flag_wins_and_the_environment_is_the_default(self):
        with mock.patch.dict(os.environ, {"COOPAGENTS_GIT": "1"}):
            self.assertTrue(gitops.enabled_flag({}))
            self.assertTrue(gitops.enabled_flag({"git": True}))
            self.assertFalse(gitops.enabled_flag({"git": False}))
        with mock.patch.dict(os.environ, {"COOPAGENTS_GIT": ""}):
            self.assertFalse(gitops.enabled_flag({}))
            self.assertTrue(gitops.enabled_flag({"git": True}))


if __name__ == "__main__":
    unittest.main()
