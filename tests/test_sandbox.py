"""Workspace confinement tests."""

import tempfile
import unittest
from pathlib import Path

from coopagents.sandbox import SandboxError, Workspace, approval_for, is_local_check


class WorkspaceTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name) / "task"
        self.ws = Workspace(self.root)

    def tearDown(self):
        self.tmp.cleanup()

    def test_write_and_read_inside_the_workspace(self):
        result = self.ws.write("src/main.py", "print('hi')\n")
        self.assertEqual(result, {"path": "src/main.py", "bytes": 12})
        self.assertEqual(
            (self.root / "src" / "main.py").read_text(encoding="utf-8"),
            "print('hi')\n",
        )
        self.assertEqual(self.ws.listing(), ["src/main.py"])

    def test_escaping_and_absolute_paths_are_refused(self):
        for bad in ("../outside.txt", "src/../../outside.txt", "/etc/passwd",
                    "C:\\Windows\\evil.txt"):
            with self.subTest(path=bad):
                with self.assertRaises(SandboxError):
                    self.ws.write(bad, "x")

    def test_read_is_confined_and_reports_truncation(self):
        self.ws.write("big.txt", "0123456789")
        result = self.ws.read("big.txt", max_bytes=4)
        self.assertEqual(result["content"], "0123")
        self.assertTrue(result["truncated"])
        self.assertEqual(result["bytes"], 10)
        with self.assertRaises(SandboxError):
            self.ws.read("../outside.txt")
        with self.assertRaises(SandboxError):
            self.ws.read("missing.txt")
        with self.assertRaises(SandboxError):
            self.ws.read(".")

    def test_diff_shows_the_change_a_write_would_make(self):
        preview = self.ws.diff("notes/a.md", "one\ntwo\n")
        self.assertTrue(preview["changed"])
        self.assertTrue(preview["new"])
        self.assertIn("--- /dev/null", preview["diff"])
        self.assertIn("+one", preview["diff"])

        self.ws.write("notes/a.md", "one\ntwo\n")
        edit = self.ws.diff("notes/a.md", "one\nthree\n")
        self.assertIn("-two", edit["diff"])
        self.assertIn("+three", edit["diff"])
        self.assertFalse(edit["new"])

        same = self.ws.diff("notes/a.md", "one\ntwo\n")
        self.assertFalse(same["changed"])
        self.assertEqual(same["diff"], "")
        with self.assertRaises(SandboxError):
            self.ws.diff("../outside.txt", "x")

    def test_commands_outside_the_allowlist_are_refused(self):
        with self.assertRaises(SandboxError):
            self.ws.run(["curl", "http://example.com"])

    def test_allowed_command_runs_inside_the_workspace(self):
        self.ws.write("hello.txt", "hi")
        result = self.ws.run(["python", "-c", "print(open('hello.txt').read())"])
        self.assertEqual(result["exit_code"], 0, result)
        self.assertIn("hi", result["stdout"])
        self.assertFalse(result["timed_out"])


class ApprovalPolicyTest(unittest.TestCase):
    def test_reads_auto_approve_and_writes_ask(self):
        self.assertEqual(approval_for({"tool": "read_file", "path": "a.txt"}), "auto")
        self.assertEqual(
            approval_for({"tool": "write_file", "path": "a.txt", "content": "x"}),
            "ask",
        )

    def test_allowlisted_tests_and_linters_auto_approve(self):
        for argv in (
            ["pytest", "-q"],
            ["python", "-m", "unittest", "discover"],
            ["python3", "-m", "ruff", "check", "."],
            ["npm", "test"],
            ["npm", "run", "lint"],
            ["cargo", "test"],
            ["go", "vet", "./..."],
            ["make", "check"],
        ):
            with self.subTest(argv=argv):
                self.assertTrue(is_local_check(argv))
                self.assertEqual(approval_for({"tool": "run", "argv": argv}), "auto")

    def test_other_and_network_touching_commands_ask(self):
        for argv in (
            ["python", "-c", "print(1)"],
            ["git", "push"],
            ["git", "fetch"],
            ["npm", "install"],
            ["pip", "install", "requests"],
            ["curl", "http://example.com"],
            ["pytest", "https://example.com/test_api.py"],
        ):
            with self.subTest(argv=argv):
                self.assertFalse(is_local_check(argv))
                self.assertEqual(approval_for({"tool": "run", "argv": argv}), "ask")

    def test_an_unknown_tool_asks(self):
        self.assertEqual(approval_for({"tool": "http_get", "url": "x"}), "ask")


if __name__ == "__main__":
    unittest.main()
