"""Harness tests: the unanimity gate and the offline providers."""

import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

from coopagents.config import AgentConfig, Settings, utc_now
from coopagents.harness import (
    BudgetExceeded, Cancelled, Orchestrator, OrchestrationError, VerificationFailed,
)
from coopagents.providers import (
    LocalProvider, ProviderError, notify_retry, notify_usage,
)
from coopagents.server import start_server


class LocalProviderTest(unittest.TestCase):
    def setUp(self):
        self.agent = AgentConfig(id="planner", name="Planner", role="planner")
        self.provider = LocalProvider()

    def test_propose_produces_steps(self):
        steps = self.provider.propose(
            self.agent, "Fix the jump height", [{"id": "planner", "role": "planner"}]
        )
        self.assertGreaterEqual(len(steps), 3)
        self.assertTrue(all(step["title"] for step in steps))

    def test_vote_approves_and_review_accepts(self):
        self.assertEqual(
            self.provider.vote(self.agent, "task", "1. do the thing")["decision"],
            "approve",
        )
        self.assertEqual(
            self.provider.review(self.agent, "task", {"title": "step"}, "done")["verdict"],
            "accept",
        )

    def test_implement_is_not_empty(self):
        text = self.provider.implement(
            self.agent, "task", "1. step", {"title": "step"}
        )["text"]
        self.assertIn("Deliverable", text)


class RejectAllProvider(LocalProvider):
    def vote(self, voter, prompt, proposal_text, round_no=1, context=""):
        return {"decision": "reject", "comment": "does not match what the user asked"}


class OutageProvider(LocalProvider):
    """The providers of the agents named in `down` are unreachable."""

    down: set[str] = set()
    implement_down: set[str] = set()

    def _maybe_down(self, agent):
        if agent.id in self.down:
            raise ProviderError(f"{agent.id}: model endpoint unreachable")

    def propose(self, agent, prompt, roster, feedback="", round_no=1):
        self._maybe_down(agent)
        return super().propose(agent, prompt, roster, feedback, round_no)

    def vote(self, voter, prompt, proposal_text, round_no=1, context=""):
        self._maybe_down(voter)
        return super().vote(voter, prompt, proposal_text, round_no, context)

    def implement(self, agent, prompt, plan_text, step, context="", feedback=""):
        self._maybe_down(agent)
        if agent.id in self.implement_down:
            raise ProviderError(f"{agent.id}: model endpoint unreachable")
        return super().implement(agent, prompt, plan_text, step, context, feedback)


class MeteredProvider(LocalProvider):
    """Reports token usage for every call, like a real endpoint does."""

    tokens = 4

    def complete(self, agent, system, user, kind="work"):
        notify_usage(agent_id=agent.id, model="metered", usage={
            "prompt_tokens": self.tokens,
            "completion_tokens": 0,
            "total_tokens": self.tokens,
        })
        return super().complete(agent, system, user, kind)


class ObjectionProvider(LocalProvider):
    """Critic rejects the first proposal, then agrees; records what it was told."""

    def __init__(self):
        self.vote_calls: list[tuple[str, int, str]] = []
        self.implement_contexts: list[str] = []

    def vote(self, voter, prompt, proposal_text, round_no=1, context=""):
        self.vote_calls.append((voter.id, round_no, context))
        if voter.id == "critic" and round_no == 1:
            return {"decision": "reject", "comment": "needs a rollback path"}
        return super().vote(voter, prompt, proposal_text, round_no, context)

    def implement(self, agent, prompt, plan_text, step, context="", feedback=""):
        self.implement_contexts.append(context)
        return super().implement(agent, prompt, plan_text, step, context, feedback)


class BackoffProvider(LocalProvider):
    """Announces a backoff the way the HTTP provider does, then answers."""

    def propose(self, agent, prompt, roster, feedback="", round_no=1):
        notify_retry(
            agent_id=agent.id, attempt=1, next_attempt=2, delay=1.5, source="retry_after",
            error=ProviderError(f"{agent.id}: model endpoint returned HTTP 503: down"),
        )
        return super().propose(agent, prompt, roster, feedback, round_no)


class ToolProvider(LocalProvider):
    """Writes a file and then inspects it, so both tools are exercised."""

    def implement(self, agent, prompt, plan_text, step, context="", feedback=""):
        return {
            "text": "wrote and read a note",
            "actions": [
                {"tool": "write_file", "path": "work/note.txt",
                 "content": "hello sandbox"},
                {"tool": "read_file", "path": "work/note.txt"},
            ],
        }


class ReadOnlyProvider(LocalProvider):
    """Only inspects files, never writes or runs anything."""

    def implement(self, agent, prompt, plan_text, step, context="", feedback=""):
        return {"text": "read a note",
                "actions": [{"tool": "read_file", "path": "note.txt"}]}


class RiggedProvider(LocalProvider):
    """Returns one fixed action list for the single step of its plan."""

    def __init__(self, actions):
        self.actions = list(actions)

    def propose(self, agent, prompt, roster, feedback="", round_no=1):
        return super().propose(agent, prompt, roster, feedback, round_no)[:1]

    def implement(self, agent, prompt, plan_text, step, context="", feedback=""):
        return {"text": "did the step",
                "actions": [dict(action) for action in self.actions]}


class RecordingCriticProvider(ToolProvider):
    """Records the sandbox results the critic is shown."""

    def __init__(self):
        self.review_records: list[list[dict]] = []

    def review(self, reviewer, prompt, step, output, records=None):
        self.review_records.append(list(records or []))
        return super().review(reviewer, prompt, step, output, records)


class CheckPlanProvider(LocalProvider):
    """The agreed plan carries check commands that must exit 0."""

    def __init__(self, checks=None):
        self.checks = list(checks or [])

    def propose(self, agent, prompt, roster, feedback="", round_no=1):
        steps = super().propose(agent, prompt, roster, feedback, round_no)
        if self.checks:
            steps[-1]["checks"] = [
                {"argv": argv, "timeout": 30} for argv in self.checks
            ]
        return steps


class ReviseProvider(ToolProvider):
    """The critic asks for a fix once; the fix writes a corrected file."""

    def __init__(self):
        self.fixed = 0
        self.review_calls = 0
        self.review_records: list[list[dict]] = []

    def implement(self, agent, prompt, plan_text, step, context="", feedback=""):
        if feedback:
            self.fixed += 1
            return {
                "text": f"fixed: {feedback}",
                "actions": [{"tool": "write_file", "path": "work/fixed.txt",
                             "content": "corrected"}],
            }
        return super().implement(agent, prompt, plan_text, step, context, feedback)

    def review(self, reviewer, prompt, step, output, records=None):
        self.review_calls += 1
        self.review_records.append(list(records or []))
        if self.review_calls == 1:
            return {"verdict": "revise", "score": 0.4,
                    "feedback": "write the corrected file"}
        return {"verdict": "accept", "score": 0.9, "feedback": "fixed"}


class FixAndCheckProvider(ReviseProvider):
    """A fix plus a plan check that only passes once the fix is on disk."""

    def __init__(self, checks=None):
        super().__init__()
        self.checks = list(checks or [])

    def propose(self, agent, prompt, roster, feedback="", round_no=1):
        steps = super().propose(agent, prompt, roster, feedback, round_no)
        if self.checks:
            steps[-1]["checks"] = [
                {"argv": argv, "timeout": 30} for argv in self.checks
            ]
        return steps


class OrchestratorTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        settings = Settings(
            host="127.0.0.1", port=0, data_dir=Path(self.tmp.name), max_workers=4
        )
        self.handle = start_server(settings)
        self.runtime = self.handle.runtime

    def tearDown(self):
        self.handle.shutdown()
        self.tmp.cleanup()

    def _orchestrator(self, task, provider_factory=None, cancel=None,
                      approval_timeout=600.0):
        return Orchestrator(
            base_url=self.handle.url,
            task=task,
            agents=self.runtime.registry.agents(),
            store=self.runtime.store,
            emit=self.runtime.emitter(task["id"]),
            provider_factory=provider_factory or (lambda agent: LocalProvider()),
            cancel=cancel,
            workspace_root=self.runtime.settings.data_dir / "workspaces",
            approval_timeout=approval_timeout,
        )

    def test_task_starts_from_an_existing_project(self):
        source_tmp = tempfile.TemporaryDirectory()
        self.addCleanup(source_tmp.cleanup)
        source = Path(source_tmp.name) / "project"
        (source / "src").mkdir(parents=True)
        (source / "src" / "app.py").write_text("print('hi')\n", encoding="utf-8")
        (source / ".git").mkdir()
        (source / ".git" / "config").write_text("x", encoding="utf-8")

        task = self.runtime.create_task(
            prompt="Explain the project", rounds=1, approval="auto",
            project=str(source),
        )
        outcome = self._orchestrator(task).run()

        self.assertEqual(outcome["status"], "done")
        self.assertEqual(task["project"], str(source.resolve()))
        stored = self.runtime.store.get_task(task["id"])
        workspace = Path(stored["workspace"])
        self.assertEqual(
            (workspace / "src" / "app.py").read_text(encoding="utf-8"),
            "print('hi')\n",
        )
        self.assertFalse((workspace / ".git").exists())
        kinds = [
            event["kind"]
            for event in self.runtime.store.events(task["id"], limit=1000)
        ]
        self.assertIn("project.copied", kinds)

    def test_agents_agree_over_the_api_then_implement(self):
        task = self.runtime.create_task(
            prompt="Add a double jump to the player", rounds=2, approval="auto"
        )
        outcome = self._orchestrator(task).run()

        self.assertEqual(outcome["status"], "done")
        consensus = outcome["consensus"]
        self.assertTrue(consensus["reached"])
        self.assertEqual(
            set(consensus["approved"]), {"planner", "researcher", "builder", "critic"}
        )

        messages = self.runtime.store.messages(task["id"])
        kinds = [m["kind"] for m in messages]
        self.assertIn("proposal", kinds)
        self.assertIn("implementation", kinds)
        self.assertIn("final", kinds)
        # every message was posted through the API by an agent with its own key
        self.assertEqual(
            {m["author"] for m in messages},
            {"planner", "researcher", "builder", "critic"},
        )
        votes = self.runtime.store.votes(task["id"])
        self.assertEqual({v["decision"] for v in votes}, {"approve"})
        self.assertEqual(len(votes), 3)

    def test_split_spreads_the_plan_steps_across_the_builders(self):
        task = self.runtime.create_task(
            prompt="Add a double jump to the player", rounds=1, approval="auto",
            strategy="split",
        )
        outcome = self._orchestrator(task).run()

        self.assertEqual(outcome["status"], "done")
        implementations = outcome["result"]["implementations"]
        self.assertEqual([item["step"] for item in implementations], ["s1", "s2", "s3"])
        self.assertEqual(
            {item["agent"] for item in implementations}, {"researcher", "builder"}
        )

    def test_focus_gives_every_builder_the_whole_task(self):
        task = self.runtime.create_task(
            prompt="Add a double jump to the player", rounds=1, approval="auto",
            strategy="focus",
        )
        outcome = self._orchestrator(task).run()

        self.assertEqual(outcome["status"], "done")
        implementations = outcome["result"]["implementations"]
        self.assertEqual(len(implementations), 1)
        self.assertEqual(implementations[0]["step"], "all")
        self.assertEqual(implementations[0]["agent"], outcome["result"]["attempts"][0]["agent"])

        attempts = outcome["result"]["attempts"]
        self.assertEqual(len(attempts), 2)
        self.assertEqual({item["agent"] for item in attempts}, {"researcher", "builder"})
        self.assertEqual(sum(1 for item in attempts if item["chosen"]), 1)
        self.assertEqual(outcome["result"]["strategy"], "focus")
        kinds = [
            event["kind"]
            for event in self.runtime.store.events(task["id"], limit=1000)
        ]
        self.assertIn("implement.chosen", kinds)

    def test_the_focus_winner_is_reviewed_against_the_sandbox_records(self):
        provider = RecordingCriticProvider()
        task = self.runtime.create_task(
            prompt="inspect the workspace", rounds=1, approval="auto",
            strategy="focus",
        )
        outcome = self._orchestrator(
            task, provider_factory=lambda agent: provider
        ).run()

        self.assertEqual(outcome["status"], "done")
        # Two prose-only reviews choose the attempt, then one judges what ran.
        self.assertEqual(len(provider.review_records), 3)
        self.assertEqual(
            [bool(batch) for batch in provider.review_records],
            [False, False, True],
        )
        records = provider.review_records[-1]
        writes = [r for r in records if r.get("kind") == "write" and r.get("ok")]
        reads = [r for r in records if r.get("kind") == "read" and r.get("ok")]
        self.assertTrue(writes)
        self.assertTrue(reads)
        self.assertEqual(reads[0]["content"], "hello sandbox")
        self.assertEqual(len(outcome["result"]["checks"]), 1)
        self.assertEqual(outcome["result"]["checks"][0]["verdict"], "accept")

    def test_an_unknown_strategy_is_refused(self):
        task = self.runtime.create_task(prompt="Anything", rounds=1)
        with self.assertRaises(OrchestrationError):
            self._orchestrator({**task, "strategy": "round-robin"})

    def test_no_unanimity_means_nothing_is_built(self):
        task = self.runtime.create_task(
            prompt="Replace the whole combat system", rounds=2, approval="auto"
        )
        outcome = self._orchestrator(
            task, provider_factory=lambda agent: RejectAllProvider()
        ).run()

        self.assertEqual(outcome["status"], "no_consensus")
        self.assertFalse(outcome["consensus"]["reached"])
        kinds = [m["kind"] for m in self.runtime.store.messages(task["id"])]
        self.assertNotIn("implementation", kinds)
        self.assertEqual(outcome["result"]["implementations"], [])

    def test_read_actions_run_and_return_the_file(self):
        task = self.runtime.create_task(
            prompt="inspect the workspace", rounds=1, approval="auto"
        )
        outcome = self._orchestrator(
            task, provider_factory=lambda agent: ToolProvider()
        ).run()
        self.assertEqual(outcome["status"], "done")
        execution = outcome["result"]["execution"]
        self.assertEqual(
            [record["kind"] for record in execution],
            ["write", "read"] * len(outcome["result"]["plan"].splitlines()),
        )
        read = execution[1]
        self.assertTrue(read["ok"], read)
        self.assertEqual(read["content"], "hello sandbox")
        self.assertFalse(read["truncated"])

    def test_read_actions_need_approval_too(self):
        task = self.runtime.create_task(
            prompt="inspect the workspace", rounds=1, approval="ask"
        )
        outcome: dict = {}
        thread = threading.Thread(
            target=lambda: outcome.update(
                self._orchestrator(
                    task, provider_factory=lambda agent: ToolProvider()
                ).run()
            )
        )
        thread.start()
        state: dict = {}
        deadline = time.time() + 15
        while time.time() < deadline:
            state = (self.runtime.store.get_task(task["id"]) or {}).get("approval") or {}
            if state.get("status") == "pending":
                break
            time.sleep(0.1)
        self.assertEqual(state.get("status"), "pending")
        tools = {action["tool"] for action in state.get("actions") or []}
        self.assertEqual(tools, {"write_file", "read_file"})
        workspace = Path(self.runtime.settings.data_dir, "workspaces", task["id"])
        self.assertFalse([p for p in workspace.rglob("*") if p.is_file()])

        self.runtime.store.update_task(
            task["id"], approval={**state, "status": "approved", "decided_at": utc_now()}
        )
        thread.join(30)
        self.assertEqual(outcome.get("status"), "done")
        self.assertEqual(
            outcome["result"]["execution"][1]["content"], "hello sandbox"
        )

    def test_policy_mode_auto_approves_reads_without_a_prompt(self):
        task = self.runtime.create_task(
            prompt="inspect the workspace", rounds=1, approval="policy"
        )
        workspace = self.runtime.settings.data_dir / "workspaces" / task["id"]
        workspace.mkdir(parents=True, exist_ok=True)
        (workspace / "note.txt").write_text("read me", encoding="utf-8")

        outcome = self._orchestrator(
            task, provider_factory=lambda agent: ReadOnlyProvider()
        ).run()

        self.assertEqual(outcome["status"], "done")
        execution = outcome["result"]["execution"]
        self.assertTrue(execution)
        self.assertEqual({record["kind"] for record in execution}, {"read"})
        self.assertTrue(all(record["ok"] for record in execution), execution)
        self.assertEqual(execution[0]["content"], "read me")
        state = (self.runtime.store.get_task(task["id"]) or {}).get("approval") or {}
        self.assertEqual(state.get("status"), "approved")
        self.assertEqual(state.get("comment"), "auto-approved")

    def test_policy_mode_still_asks_for_writes_and_unlisted_runs(self):
        task = self.runtime.create_task(
            prompt="inspect the workspace", rounds=1, approval="policy"
        )
        provider = RiggedProvider([
            {"tool": "write_file", "path": "work/note.txt", "content": "hello"},
            {"tool": "run", "argv": ["python", "-m", "pytest"]},
            {"tool": "run", "argv": ["python", "-c", "print('anything')"]},
        ])
        orchestrator = self._orchestrator(
            task, provider_factory=lambda agent: provider
        )
        outcome: dict = {}
        thread = threading.Thread(target=lambda: outcome.update(orchestrator.run()))
        thread.start()
        try:
            pending = self._decide_next(task["id"], "approved")
        finally:
            thread.join(30)

        self.assertEqual(outcome.get("status"), "done")
        # the allowlisted test command was approved by the policy, not by us
        self.assertEqual({action["tool"] for action in pending},
                         {"write_file", "run"})
        self.assertEqual(
            {tuple(action.get("argv") or []) for action in pending
             if action["tool"] == "run"},
            {("python", "-c", "print('anything')")},
        )

    def test_approval_timeout_expires_the_pending_record(self):
        task = self.runtime.create_task(
            prompt="inspect the workspace", rounds=1, approval="ask"
        )
        outcome = self._orchestrator(
            task, provider_factory=lambda agent: ToolProvider(), approval_timeout=5
        ).run()
        self.assertEqual(outcome["status"], "rejected")
        state = (self.runtime.store.get_task(task["id"]) or {}).get("approval") or {}
        self.assertEqual(state.get("status"), "expired")
        workspace = Path(self.runtime.settings.data_dir, "workspaces", task["id"])
        self.assertFalse([p for p in workspace.rglob("*") if p.is_file()])

    def test_the_critic_review_is_given_what_the_sandbox_did(self):
        task = self.runtime.create_task(
            prompt="inspect the workspace", rounds=1, approval="auto"
        )
        provider = RecordingCriticProvider()
        outcome = self._orchestrator(
            task, provider_factory=lambda agent: provider
        ).run()

        self.assertEqual(outcome["status"], "done")
        records = [record for batch in provider.review_records for record in batch]
        writes = [r for r in records if r.get("kind") == "write" and r.get("ok")]
        reads = [r for r in records if r.get("kind") == "read" and r.get("ok")]
        self.assertTrue(writes)
        self.assertTrue(reads)
        self.assertEqual(reads[0]["content"], "hello sandbox")

    def test_a_passing_plan_check_keeps_the_task_done(self):
        provider = CheckPlanProvider([["python", "-c", "print('checks passed')"]])
        task = self.runtime.create_task(
            prompt="inspect the workspace", rounds=1, approval="auto"
        )
        outcome = self._orchestrator(
            task, provider_factory=lambda agent: provider
        ).run()

        self.assertEqual(outcome["status"], "done")
        verification = outcome["result"]["verification"]
        self.assertEqual(len(verification), 1)
        self.assertTrue(verification[0]["ok"])
        self.assertEqual(verification[0]["exit_code"], 0)
        self.assertIn("checks passed", verification[0]["stdout"])

    def test_a_failing_plan_check_fails_the_task_and_names_the_command(self):
        provider = CheckPlanProvider([["python", "-c", "raise SystemExit(3)"]])
        task = self.runtime.create_task(
            prompt="inspect the workspace", rounds=1, approval="auto"
        )
        with self.assertRaises(VerificationFailed) as caught:
            self._orchestrator(
                task, provider_factory=lambda agent: provider
            ).run()

        message = str(caught.exception)
        self.assertIn("check failed", message)
        self.assertIn("python -c raise SystemExit(3)", message)
        self.assertIn("exited 3", message)
        self.assertFalse(caught.exception.result["verification"][0]["ok"])

    def _decide_next(self, task_id: str, decision: str,
                     deadline_seconds: float = 20.0) -> list[dict]:
        """Answer the next pending approval prompt, skipping settled ones."""
        deadline = time.time() + deadline_seconds
        while time.time() < deadline:
            state = (self.runtime.store.get_task(task_id) or {}).get("approval") or {}
            if state.get("status") == "pending":
                actions = state.get("actions") or []
                self.runtime.store.update_task(
                    task_id,
                    approval={**state, "status": decision, "decided_at": utc_now()},
                )
                return actions
            time.sleep(0.05)
        self.fail("no approval prompt appeared")

    def test_reviewer_fixes_run_before_the_recheck(self):
        provider = ReviseProvider()
        task = self.runtime.create_task(
            prompt="inspect the workspace", rounds=1, approval="auto"
        )
        outcome = self._orchestrator(
            task, provider_factory=lambda agent: provider
        ).run()

        self.assertEqual(outcome["status"], "done")
        self.assertGreaterEqual(provider.fixed, 1)
        workspace = Path(outcome["result"]["workspace"])
        self.assertEqual((workspace / "work" / "fixed.txt").read_text(), "corrected")
        written = [
            record.get("path") for record in outcome["result"]["execution"]
            if record.get("kind") == "write"
        ]
        self.assertIn("work/fixed.txt", written)
        # the recheck was given the fix's own tool records
        seen = [
            record.get("path")
            for batch in provider.review_records for record in batch
        ]
        self.assertIn("work/fixed.txt", seen)

    def test_fix_actions_wait_for_approval(self):
        provider = ReviseProvider()
        task = self.runtime.create_task(
            prompt="inspect the workspace", rounds=1, approval="ask"
        )
        orchestrator = self._orchestrator(
            task, provider_factory=lambda agent: provider
        )
        outcome: dict = {}
        thread = threading.Thread(target=lambda: outcome.update(orchestrator.run()))
        thread.start()
        try:
            self.assertEqual(
                {action["tool"] for action in self._decide_next(task["id"], "approved")},
                {"write_file", "read_file"},
            )
            fixes = self._decide_next(task["id"], "approved")
            paths = {
                action.get("path") for action in fixes
                if action.get("tool") == "write_file"
            }
            self.assertEqual(paths, {"work/fixed.txt"})
        finally:
            thread.join(30)
        self.assertEqual(outcome.get("status"), "done")
        workspace = Path(outcome["result"]["workspace"])
        self.assertEqual((workspace / "work" / "fixed.txt").read_text(), "corrected")

    def test_rejected_fixes_stop_the_run(self):
        provider = ReviseProvider()
        task = self.runtime.create_task(
            prompt="inspect the workspace", rounds=1, approval="ask"
        )
        orchestrator = self._orchestrator(
            task, provider_factory=lambda agent: provider
        )
        outcome: dict = {}
        thread = threading.Thread(target=lambda: outcome.update(orchestrator.run()))
        thread.start()
        try:
            self._decide_next(task["id"], "approved")
            self._decide_next(task["id"], "rejected")
        finally:
            thread.join(30)

        self.assertEqual(outcome.get("status"), "rejected")
        self.assertIn("rejected the fixes", outcome["result"]["summary"])
        self.assertTrue(outcome["result"]["execution"])
        self.assertFalse(
            (Path(outcome["result"]["workspace"]) / "work" / "fixed.txt").exists()
        )

    def test_plan_checks_cover_the_fixed_result(self):
        provider = FixAndCheckProvider([
            ["python", "-c",
             "import pathlib, sys; sys.exit(0 if "
             "pathlib.Path('work/fixed.txt').read_text() == 'corrected' else 1)"],
        ])
        task = self.runtime.create_task(
            prompt="inspect the workspace", rounds=1, approval="auto"
        )
        outcome = self._orchestrator(
            task, provider_factory=lambda agent: provider
        ).run()

        self.assertEqual(outcome["status"], "done")
        self.assertGreaterEqual(provider.fixed, 1)
        self.assertTrue(outcome["result"]["verification"][0]["ok"])

    def test_the_server_records_a_failed_check_as_the_task_error(self):
        task = self.runtime.create_task(
            prompt="inspect the workspace", rounds=1, approval="auto"
        )
        failure = VerificationFailed(
            "check failed: `python -m pytest` exited 1",
            records=[{"argv": ["python", "-m", "pytest"], "ok": False,
                      "exit_code": 1, "stderr": "1 failed"}],
        )
        failure.result = {"summary": "", "verification": failure.records}
        with mock.patch("coopagents.harness.Orchestrator.run", side_effect=failure):
            self.runtime.run_task(task["id"])

        failed = self.runtime.store.get_task(task["id"])
        self.assertEqual(failed["status"], "failed")
        self.assertIn("python -m pytest", failed["error"])
        self.assertIn("exited 1", failed["error"])
        self.assertFalse(failed["result"]["verification"][0]["ok"])
        self.assertEqual(failed["result"]["error"], failed["error"])

    def test_voters_and_builders_see_the_room(self):
        task = self.runtime.create_task(
            prompt="Add a double jump to the player", rounds=2, approval="auto"
        )
        provider = ObjectionProvider()
        outcome = self._orchestrator(
            task, provider_factory=lambda agent: provider
        ).run()

        self.assertEqual(outcome["status"], "done")
        round_two = [
            context for agent, round_no, context in provider.vote_calls
            if round_no == 2 and context
        ]
        self.assertTrue(round_two)
        # the critic's round-1 objection reaches every round-2 voter
        for context in round_two:
            self.assertIn("needs a rollback path", context)
            self.assertIn("critic voted reject", context)
        # builders get the room too, not just other implementation prose
        self.assertTrue(provider.implement_contexts)
        for context in provider.implement_contexts:
            self.assertIn("MESSAGES:", context)
            self.assertIn("[proposal]", context)

    def test_an_empty_room_adds_no_prompt_section(self):
        task = self.runtime.create_task(
            prompt="Add a double jump to the player", rounds=1, approval="auto"
        )
        orchestrator = self._orchestrator(task)
        self.assertEqual(
            orchestrator._room_context({"messages": [], "votes": []}),
            "",
        )

    def test_every_model_call_is_counted_per_agent(self):
        task = self.runtime.create_task(
            prompt="Add a double jump to the player", rounds=1, approval="auto"
        )
        outcome = self._orchestrator(task).run()

        self.assertEqual(outcome["status"], "done")
        usage = outcome["result"]["usage"]
        self.assertGreater(usage["calls"], 0)
        self.assertEqual(
            usage["calls"], sum(b["calls"] for b in usage["by_agent"].values())
        )
        # the offline provider reports no tokens, so only calls are known
        self.assertEqual(usage["total_tokens"], 0)
        self.assertIn("planner", usage["by_agent"])
        self.assertEqual(usage["limits"], {"tokens": None, "calls": None})

    def test_token_usage_is_summed_per_task_and_agent(self):
        task = self.runtime.create_task(
            prompt="Add a double jump to the player", rounds=1, approval="auto"
        )
        outcome = self._orchestrator(
            task, provider_factory=lambda agent: MeteredProvider()
        ).run()

        usage = outcome["result"]["usage"]
        self.assertEqual(usage["total_tokens"], usage["calls"] * MeteredProvider.tokens)
        self.assertEqual(
            usage["total_tokens"],
            sum(b["total_tokens"] for b in usage["by_agent"].values()),
        )

    def test_a_call_ceiling_stops_the_task_before_the_extra_call(self):
        task = self.runtime.create_task(
            prompt="Add a double jump to the player", rounds=1,
            approval="auto", max_calls=1,
        )
        with self.assertRaises(BudgetExceeded) as caught:
            self._orchestrator(task).run()

        self.assertIn("model-call ceiling", str(caught.exception))
        self.assertEqual(caught.exception.usage["calls"], 1)
        self.assertEqual(caught.exception.usage["limits"]["calls"], 1)

    def test_a_token_ceiling_stops_the_task_after_the_call_that_crossed_it(self):
        task = self.runtime.create_task(
            prompt="Add a double jump to the player", rounds=1,
            approval="auto", max_tokens=1,
        )
        with self.assertRaises(BudgetExceeded) as caught:
            self._orchestrator(
                task, provider_factory=lambda agent: MeteredProvider()
            ).run()

        self.assertIn("token ceiling", str(caught.exception))
        self.assertEqual(caught.exception.usage["total_tokens"], MeteredProvider.tokens)
        self.assertEqual(caught.exception.usage["calls"], 1)

    def test_the_server_records_a_budget_stop_as_the_task_error(self):
        task = self.runtime.create_task(
            prompt="Add a double jump to the player", rounds=1,
            approval="auto", max_calls=1,
        )
        self.runtime.run_task(task["id"])

        failed = self.runtime.store.get_task(task["id"])
        self.assertEqual(failed["status"], "failed")
        self.assertIn("model-call ceiling", failed["error"])
        self.assertEqual(failed["result"]["usage"]["calls"], 1)
        self.assertEqual(failed["limits"]["max_calls"], 1)

    def _run_with_outage(self, task, down, implement_down=frozenset()):
        provider = OutageProvider()
        provider.down = set(down)
        provider.implement_down = set(implement_down)
        outcome = self._orchestrator(
            task, provider_factory=lambda agent: provider
        ).run()
        kinds = [e["kind"] for e in self.runtime.store.events(task["id"], limit=1000)]
        return outcome, kinds

    def test_one_voter_outage_does_not_kill_the_task(self):
        task = self.runtime.create_task(
            prompt="Add a double jump to the player", rounds=2, approval="auto"
        )
        outcome, kinds = self._run_with_outage(task, {"critic"})

        self.assertEqual(outcome["status"], "done")
        self.assertEqual(
            set(outcome["consensus"]["approved"]), {"planner", "researcher", "builder"}
        )
        self.assertIn("agent.unavailable", kinds)

    def test_a_retry_is_announced_with_its_attempt_and_delay(self):
        task = self.runtime.create_task(
            prompt="Add a double jump to the player", rounds=1, approval="auto"
        )
        outcome = self._orchestrator(
            task, provider_factory=lambda agent: BackoffProvider()
        ).run()

        self.assertEqual(outcome["status"], "done")
        retries = [
            event for event in self.runtime.store.events(task["id"], limit=1000)
            if event["kind"] == "provider.retry"
        ]
        self.assertEqual(len(retries), 1)
        event = retries[0]
        # stored events keep an event's extra keys under its `data` column
        data = event["data"]["data"]
        self.assertEqual(event["agent"], "planner")
        self.assertEqual(data["attempt"], 1)
        self.assertEqual(data["next_attempt"], 2)
        self.assertAlmostEqual(data["delay"], 1.5)
        self.assertIn("HTTP 503", data["error"])
        self.assertEqual(data["source"], "retry_after")
        self.assertIn("1.5s", event["text"])
        self.assertIn("attempt 1 failed", event["text"])
        self.assertIn("Retry-After header", event["text"])

    def test_dropped_agent_is_named_in_consensus_and_result(self):
        task = self.runtime.create_task(
            prompt="Add a double jump to the player", rounds=2, approval="auto"
        )
        outcome, _ = self._run_with_outage(task, {"critic"})

        consensus = outcome["consensus"]
        self.assertEqual(consensus["dropped"], ["critic"])
        self.assertIn("critic", consensus["dropout_reasons"])
        self.assertIn("critic", consensus["text"])
        self.assertEqual(outcome["result"]["consensus"]["dropped"], ["critic"])
        self.assertEqual(outcome["result"]["dropped"], ["critic"])

        stored = self.runtime.store.get_task(task["id"]) or {}
        self.assertEqual((stored.get("consensus") or {}).get("dropped"), ["critic"])
        self.assertIn("critic", (stored.get("consensus") or {}).get("text") or "")
        self.assertNotIn("builder", consensus["dropped"])

    def test_planner_outage_falls_back_to_another_agent(self):
        task = self.runtime.create_task(
            prompt="Add a double jump to the player", rounds=2, approval="auto"
        )
        outcome, kinds = self._run_with_outage(task, {"planner"})

        self.assertEqual(outcome["status"], "done")
        proposals = [
            m for m in self.runtime.store.messages(task["id"]) if m["kind"] == "proposal"
        ]
        self.assertTrue(proposals)
        self.assertNotEqual(proposals[0]["author"], "planner")
        self.assertIn("agent.unavailable", kinds)

    def test_builder_outage_is_covered_by_another_agent(self):
        task = self.runtime.create_task(
            prompt="Add a double jump to the player", rounds=1, approval="auto"
        )
        outcome, kinds = self._run_with_outage(task, set(), implement_down={"builder"})

        self.assertEqual(outcome["status"], "done")
        implementations = outcome["result"]["implementations"]
        self.assertEqual(len(implementations), len(outcome["result"]["plan"].splitlines()))
        self.assertEqual({item["agent"] for item in implementations}, {"researcher"})
        self.assertIn("implement.failover", kinds)
        # the builder's provider failed while implementing, after the vote
        self.assertEqual(outcome["consensus"]["dropped"], ["builder"])
        self.assertIn("builder", outcome["consensus"]["text"])
        stored = self.runtime.store.get_task(task["id"]) or {}
        self.assertEqual((stored.get("consensus") or {}).get("dropped"), ["builder"])

    def test_too_few_agents_left_fails_clearly(self):
        task = self.runtime.create_task(prompt="anything", rounds=2, approval="auto")
        with self.assertRaises(OrchestrationError) as caught:
            self._run_with_outage(task, {"researcher", "builder", "critic"})
        self.assertIn("too few agents", str(caught.exception))

    def test_every_provider_down_fails_with_a_clear_error(self):
        task = self.runtime.create_task(prompt="anything", rounds=2, approval="auto")
        with self.assertRaises(OrchestrationError) as caught:
            self._run_with_outage(
                task, {"planner", "researcher", "builder", "critic"}
            )
        self.assertIn("no agent could propose", str(caught.exception))

    def test_cancel_stops_before_deliberation(self):
        task = self.runtime.create_task(prompt="anything", rounds=1, approval="auto")
        cancel = threading.Event()
        cancel.set()
        with self.assertRaises(Cancelled):
            self._orchestrator(task, cancel=cancel).run()


if __name__ == "__main__":
    unittest.main()
