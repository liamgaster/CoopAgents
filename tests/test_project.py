"""Starting a task from an existing project folder."""

import os
import tempfile
import unittest
from pathlib import Path

from coopagents.client import ApiClient, ApiError
from coopagents.config import Settings
from coopagents.project import ProjectError, prepare_project, seed_workspace
from coopagents.server import start_server


def write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


class SeedWorkspaceTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.data = self.root / "data"
        self.project = self.root / "project"
        self.workspace = self.data / "workspaces" / "t-1"

    def tearDown(self):
        self.tmp.cleanup()

    def test_copies_the_tree_but_not_git_internals(self):
        write(self.project / "src" / "app.py", "print('hi')\n")
        write(self.project / "README.md", "docs\n")
        write(self.project / ".git" / "config", "[core]\n")
        write(self.project / "sub" / ".git" / "HEAD", "ref: x\n")

        report = seed_workspace(self.workspace, self.project, data_dir=self.data)

        copied = sorted(
            str(path.relative_to(self.workspace)).replace("\\", "/")
            for path in self.workspace.rglob("*")
            if path.is_file()
        )
        self.assertEqual(copied, ["README.md", "src/app.py"])
        self.assertEqual(report["files"], 2)
        self.assertGreaterEqual(report["skipped"], 2)
        self.assertEqual(report["source"], str(self.project.resolve()))

    def test_a_nested_data_directory_is_never_copied(self):
        self.data = self.project / "harness-data"
        self.workspace = self.data / "workspaces" / "t-1"
        write(self.project / "src" / "app.py", "x\n")
        write(self.data / "state.db", "sqlite\n")
        write(self.data / "workspaces" / "old" / "note.txt", "old\n")

        seed_workspace(self.workspace, self.project, data_dir=self.data)

        copied = sorted(
            str(path.relative_to(self.workspace)).replace("\\", "/")
            for path in self.workspace.rglob("*")
            if path.is_file()
        )
        self.assertEqual(copied, ["src/app.py"])

    def test_symlinks_are_skipped_not_followed(self):
        outside = self.root / "outside.py"
        write(outside, "secret\n")
        write(self.project / "real.py", "real\n")
        try:
            os.symlink(outside, self.project / "link.py")
        except (OSError, NotImplementedError):
            self.skipTest("this machine does not allow creating symlinks")

        report = seed_workspace(self.workspace, self.project, data_dir=self.data)

        self.assertFalse((self.workspace / "link.py").exists())
        self.assertEqual(report["files"], 1)
        self.assertEqual((self.workspace / "real.py").read_text(), "real\n")

    def test_a_project_over_the_file_limit_is_refused(self):
        for index in range(3):
            write(self.project / f"f{index}.py", "x")

        with self.assertRaises(ProjectError) as caught:
            seed_workspace(
                self.workspace, self.project, data_dir=self.data, max_files=2
            )
        self.assertIn("larger than one task may copy", str(caught.exception))

    def test_a_project_over_the_byte_limit_is_refused(self):
        write(self.project / "big.bin", "x" * 64)

        with self.assertRaises(ProjectError):
            seed_workspace(
                self.workspace, self.project, data_dir=self.data, max_bytes=32
            )


class PrepareProjectTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.data = self.root / "data"

    def tearDown(self):
        self.tmp.cleanup()

    def test_a_missing_folder_is_refused(self):
        with self.assertRaises(ProjectError) as caught:
            prepare_project(self.root / "nope", self.data)
        self.assertIn("not found", str(caught.exception))

    def test_a_file_is_not_a_project(self):
        write(self.root / "a.py", "x")
        with self.assertRaises(ProjectError) as caught:
            prepare_project(self.root / "a.py", self.data)
        self.assertIn("not a folder", str(caught.exception))

    def test_the_data_directory_is_refused(self):
        write(self.data / "state.db", "sqlite")
        with self.assertRaises(ProjectError) as caught:
            prepare_project(self.data, self.data)
        self.assertIn("data directory", str(caught.exception))


class ProjectApiTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        settings = Settings(
            host="127.0.0.1", port=0, data_dir=self.root / "data", max_workers=2
        )
        self.handle = start_server(settings)
        self.client = ApiClient(self.handle.url, self.handle.operator_key)

    def tearDown(self):
        self.handle.shutdown()
        self.tmp.cleanup()

    def test_a_bad_project_is_a_400_not_a_queued_task(self):
        with self.assertRaises(ApiError) as caught:
            self.client.create_task("x", project=str(self.root / "missing"))
        self.assertEqual(caught.exception.status, 400)
        self.assertIn("project folder not found", caught.exception.message)
        self.assertEqual(self.handle.runtime.store.list_tasks(), [])

    def test_the_data_directory_is_refused_over_http(self):
        with self.assertRaises(ApiError) as caught:
            self.client.create_task("x", project=str(self.root / "data"))
        self.assertEqual(caught.exception.status, 400)
        self.assertIn("data directory", caught.exception.message)

    def test_a_valid_project_is_stored_and_visible(self):
        project = self.root / "project"
        write(project / "src" / "app.py", "x\n")

        task = self.handle.runtime.create_task(
            prompt="Explain the project", rounds=1, project=str(project)
        )

        self.assertEqual(task["project"], str(project.resolve()))
        fetched = self.client.task(task["id"])
        self.assertEqual(fetched["project"], str(project.resolve()))


if __name__ == "__main__":
    unittest.main()
