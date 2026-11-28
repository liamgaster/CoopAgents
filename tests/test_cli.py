"""Terminal approval prompts must re-check the task before asking."""

import io
import unittest
from unittest import mock

from coopagents.cli import (
    _handle_approval, _print_outcome, build_parser, cmd_gui, cmd_tasks,
)


class StubClient:
    def __init__(self, task):
        self.task_data = task
        self.calls = []

    def task(self, task_id):
        return self.task_data

    def approve(self, task_id, decision):
        self.calls.append((task_id, decision))


EVENT = {
    "kind": "approval.requested",
    "data": {
        "workspace": "ws",
        "actions": [{"tool": "write_file", "path": "a.txt", "content": "x"}],
    },
}


def run_prompt(task):
    client = StubClient(task)
    out = io.StringIO()
    with mock.patch("sys.stdin", io.StringIO()), mock.patch("sys.stdout", out):
        _handle_approval(client, "task-1", EVENT)
    return client, out.getvalue()


class CliOutcomeTest(unittest.TestCase):
    def test_passing_checks_are_printed_with_the_sandbox_line(self):
        task = {
            "status": "done", "phase": "done",
            "consensus": {"reached": True},
            "result": {
                "workspace": "ws",
                "execution": [{"ok": True, "kind": "write", "path": "a.txt"}],
                "verification": [{
                    "ok": True, "argv": ["python", "-m", "pytest"],
                    "exit_code": 0, "duration_ms": 1200,
                }],
            },
        }
        out = io.StringIO()
        with mock.patch("sys.stdout", out):
            _print_outcome(task)
        text = out.getvalue()
        self.assertIn("sandbox: 1/1 actions ok", text)
        self.assertIn("checks: 1/1 passed", text)
        self.assertIn("passed  `python -m pytest` (exit 0, 1200 ms)", text)

    def test_failed_check_is_named_in_the_outcome(self):
        task = {
            "status": "failed", "phase": "failed",
            "error": "VerificationFailed: check failed",
            "result": {
                "workspace": "ws",
                "execution": [],
                "verification": [{
                    "ok": False, "argv": ["python", "-m", "pytest"],
                    "exit_code": 1, "duration_ms": 800,
                }],
            },
        }
        out = io.StringIO()
        with mock.patch("sys.stdout", out):
            _print_outcome(task)
        text = out.getvalue()
        self.assertIn("checks: 0/1 passed", text)
        self.assertIn("FAILED  `python -m pytest` (exit 1)", text)


class CliApprovalTest(unittest.TestCase):
    def test_finished_task_is_not_offered(self):
        client, out = run_prompt({
            "status": "cancelled",
            "approval": {"status": "cancelled", "actions": []},
        })
        self.assertIn("already finished", out)
        self.assertNotIn("Approve these actions", out)
        self.assertEqual(client.calls, [])

    def test_expired_approval_is_not_offered(self):
        client, out = run_prompt({
            "status": "rejected",
            "approval": {"status": "expired", "actions": []},
        })
        self.assertIn("already finished", out)
        self.assertEqual(client.calls, [])

    def test_rejected_approval_on_a_live_task_is_not_offered(self):
        client, out = run_prompt({
            "status": "awaiting_approval",
            "approval": {"status": "rejected", "actions": []},
        })
        self.assertIn("already settled (rejected)", out)
        self.assertNotIn("Approve these actions", out)
        self.assertEqual(client.calls, [])

    def test_pending_approval_still_prompts(self):
        client, out = run_prompt({
            "status": "awaiting_approval",
            "approval": {"status": "pending", "actions": []},
        })
        self.assertIn("Tool actions waiting for approval", out)
        self.assertIn("not a terminal", out)
        self.assertEqual(client.calls, [])


class TasksListTest(unittest.TestCase):
    """`tasks` shows id, status, consensus and prompt, and skips builds."""

    def run_tasks(self, tasks, limit=50):
        client = mock.Mock()
        client.tasks.return_value = tasks
        ctx = mock.Mock(client=client)
        out = io.StringIO()
        with mock.patch("coopagents.cli.ClientContext", return_value=ctx), \
             mock.patch("sys.stdout", out):
            code = cmd_tasks(mock.Mock(limit=limit))
        return code, out.getvalue(), client

    def test_lists_tasks_with_consensus_and_skips_builds(self):
        code, out, client = self.run_tasks([
            {"id": "t-1", "type": "task", "status": "done",
             "prompt": "Add a double jump",
             "consensus": {"reached": True, "rounds": 2}},
            {"id": "b-1", "type": "build", "status": "done",
             "prompt": "build it", "consensus": {"reached": True}},
            {"id": "t-2", "type": "task", "status": "failed",
             "prompt": "Break things", "consensus": None},
        ])
        self.assertEqual(code, 0)
        self.assertIn("t-1", out)
        self.assertNotIn("b-1", out)
        self.assertIn("reached round 2", out)
        self.assertIn("Add a double jump", out)
        self.assertIn("failed", out)
        self.assertIn("attach <id>", out)
        client.tasks.assert_called_once_with(limit=50)

    def test_empty_history_says_so(self):
        code, out, _ = self.run_tasks([])
        self.assertEqual(code, 0)
        self.assertIn("no past tasks", out)


class GuiCommandTest(unittest.TestCase):
    def test_gui_opens_the_webview_window_and_stops_with_it(self):
        with mock.patch("coopagents.window.run_window", return_value=0) as runner, \
                mock.patch("coopagents.cli.Settings.load"):
            code = cmd_gui(mock.Mock(port=8799, browser=True))
        self.assertEqual(code, 0)
        kwargs = runner.call_args.kwargs
        self.assertEqual(kwargs["port"], 8799)
        self.assertTrue(kwargs["prefer_browser"])
        self.assertFalse(kwargs["keep_alive"])

    def test_gui_accepts_a_port_and_browser_flag(self):
        args = build_parser().parse_args(["gui", "--port", "9000", "--browser"])
        self.assertEqual(args.port, 9000)
        self.assertTrue(args.browser)
        self.assertEqual(build_parser().parse_args(["gui"]).port, None)


class StrategyFlagTest(unittest.TestCase):
    def test_strategy_defaults_to_split_on_run_and_build(self):
        self.assertEqual(build_parser().parse_args(["run", "do it"]).strategy, "split")
        self.assertEqual(build_parser().parse_args(["build"]).strategy, "split")

    def test_focus_is_accepted_on_run_and_build(self):
        self.assertEqual(
            build_parser().parse_args(["run", "do it", "--strategy", "focus"]).strategy,
            "focus",
        )
        self.assertEqual(
            build_parser().parse_args(["build", "--strategy", "focus"]).strategy,
            "focus",
        )


if __name__ == "__main__":
    unittest.main()
