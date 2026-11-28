"""The deliberation harness.

Agents do not share an in-process scratchpad. Each agent holds its own API key,
reads the shared room and posts into it over HTTP, the same way an external
agent process would. The team may only implement anything once every
participant has voted approve on the same proposal.
"""

from __future__ import annotations

import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from contextlib import contextmanager
from pathlib import Path

from . import gitops
from .client import ApiClient, ApiError
from .config import AgentConfig, new_id, utc_now
from .project import ProjectError, seed_workspace
from .providers import (
    MAX_CHECKS, ProviderError, provider_for, retry_listener, stream_listener,
    usage_listener,
)
from .sandbox import SandboxError, Workspace, approval_for

MAX_ACTIONS = 40
STRATEGIES = ("split", "focus")
# Checkpoint phases that are already past deliberation: resume in the build.
RESUME_IMPLEMENT_PHASES = (
    "implement", "approval", "executed", "review", "checks", "checked",
    "summary", "done",
)
MAX_APPROVAL_DIFF_CHARS = 60000
TOKEN_EVENT_CHARS = 240
TOKEN_EVENT_SECONDS = 0.2
ROOM_CONTEXT_MESSAGES = 12
ROOM_CONTEXT_VOTES = 10
ROOM_CONTEXT_CHARS = 700


class OrchestrationError(RuntimeError):
    pass


class Cancelled(RuntimeError):
    pass


class BudgetExceeded(OrchestrationError):
    """The task hit its token ceiling or its model-call ceiling."""

    def __init__(self, message: str, usage: dict):
        super().__init__(message)
        self.usage = usage


class VerificationFailed(OrchestrationError):
    """An agreed plan check did not exit 0, so the task is not done."""

    def __init__(self, message: str, records: list[dict] | None = None,
                 result: dict | None = None):
        super().__init__(message)
        self.records = list(records or [])
        self.result = dict(result or {})


def _limit(value) -> int:
    try:
        return max(0, int(value or 0))
    except (TypeError, ValueError):
        return 0


class AgentSession:
    """One agent's own connection to the shared API, authenticated with its key."""

    def __init__(self, base_url: str, agent: AgentConfig):
        self.agent = agent
        self.client = ApiClient(base_url, agent.access_key, timeout=120)

    def read_room(self, task_id: str, since: int = 0) -> dict:
        return self.client.room(task_id, since=since)

    def say(self, task_id: str, kind: str, text: str, proposal_id: str | None = None) -> dict:
        return self.client.post_message(task_id, kind=kind, text=text, proposal_id=proposal_id)

    def vote(self, task_id: str, proposal_id: str, decision: str, comment: str) -> dict:
        return self.client.post_vote(task_id, proposal_id, decision, comment)


class Orchestrator:
    """Runs one task: propose, debate, require unanimity, then implement."""

    def __init__(
        self,
        *,
        base_url: str,
        task: dict,
        agents: list[AgentConfig],
        store,
        emit=None,
        max_workers: int = 4,
        provider_factory=provider_for,
        cancel: threading.Event | None = None,
        workspace_root: Path | str | None = None,
        data_dir: Path | str | None = None,
        approval_timeout: float = 600.0,
    ):
        self.base_url = base_url
        self.task = task
        self.task_id = task["id"]
        self.prompt = task["prompt"]
        self.store = store
        self.workspace_root = Path(workspace_root or Path.cwd() / "data" / "workspaces")
        self.data_dir = Path(data_dir) if data_dir else self.workspace_root.parent
        self.approval_timeout = max(5.0, float(approval_timeout))
        self.emit_fn = emit or (lambda event: None)
        self.max_workers = max(1, int(max_workers))
        self.provider_factory = provider_factory
        self._cancel = cancel
        self._sessions: dict[str, AgentSession] = {}
        self._lock = threading.Lock()
        self._unavailable: set[str] = set()
        self._dropout_reasons: dict[str, str] = {}
        self.rounds = max(1, min(5, int(task.get("rounds") or 2)))
        strategy = str(task.get("strategy") or "split").strip().lower()
        if strategy not in STRATEGIES:
            raise OrchestrationError(
                "strategy must be one of: " + ", ".join(STRATEGIES)
            )
        self.strategy = strategy
        limits = task.get("limits") or {}
        self.max_tokens = _limit(limits.get("max_tokens"))
        self.max_calls = _limit(limits.get("max_calls"))
        self._usage: dict[str, dict] = {}
        self.checkpoint = dict(task.get("checkpoint") or {})
        saved = (self.checkpoint.get("usage") or {}).get("by_agent") or {}
        for agent_id, bucket in saved.items():
            if not isinstance(bucket, dict):
                continue
            self._usage[str(agent_id)] = {
                "calls": _limit(bucket.get("calls")),
                "prompt_tokens": _limit(bucket.get("prompt_tokens")),
                "completion_tokens": _limit(bucket.get("completion_tokens")),
                "total_tokens": _limit(bucket.get("total_tokens")),
            }
        self.git_enabled = gitops.enabled_flag(task)

        wanted = set(task.get("agents") or [])
        enabled = [a for a in agents if a.enabled]
        self.participants = [a for a in enabled if not wanted or a.id in wanted]
        if not self.participants:
            raise OrchestrationError("no enabled agents to run this task")
        self.lead = next(
            (a for a in self.participants if a.role == "planner"), self.participants[0]
        )
        self._agents_by_id = {a.id: a for a in self.participants}

    # ------------------------------------------------------------ plumbing
    def _emit(self, event: dict) -> None:
        event = dict(event)
        event.setdefault("ts", utc_now())
        try:
            self.emit_fn(event)
        except Exception:  # a broken listener must not kill the run
            pass

    def _check(self) -> None:
        if self._cancel is not None and self._cancel.is_set():
            raise Cancelled("the task was cancelled")

    # -------------------------------------------------------------- usage
    def _bucket(self, agent: AgentConfig) -> dict:
        return self._usage.setdefault(
            agent.id,
            {"calls": 0, "prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0},
        )

    def _count_call(self, agent: AgentConfig) -> None:
        """Count one model call, refusing it once the task is at its call cap."""
        message = ""
        with self._lock:
            used = sum(bucket["calls"] for bucket in self._usage.values())
            if self.max_calls and used >= self.max_calls:
                message = (
                    f"model-call ceiling reached: this task already made {used} of "
                    f"{self.max_calls} allowed call(s); raise max_calls to continue"
                )
            else:
                self._bucket(agent)["calls"] += 1
        if message:
            raise BudgetExceeded(message, self.usage())

    def _add_usage(self, agent: AgentConfig, info: dict) -> None:
        with self._lock:
            bucket = self._bucket(agent)
            for field in ("prompt_tokens", "completion_tokens", "total_tokens"):
                bucket[field] += _limit(info.get(field))

    def usage(self) -> dict:
        """Tokens and calls this task has spent, per agent and in total."""
        with self._lock:
            by_agent = {
                agent_id: dict(bucket) for agent_id, bucket in self._usage.items()
            }
        totals = {
            field: sum(bucket[field] for bucket in by_agent.values())
            for field in ("calls", "prompt_tokens", "completion_tokens", "total_tokens")
        }
        return {
            **totals,
            "by_agent": by_agent,
            "limits": {"tokens": self.max_tokens or None,
                       "calls": self.max_calls or None},
        }

    def _enforce_token_limit(self) -> None:
        if not self.max_tokens:
            return
        usage = self.usage()
        if usage["total_tokens"] > self.max_tokens:
            raise BudgetExceeded(
                f"token ceiling reached: this task used {usage['total_tokens']} of "
                f"{self.max_tokens} allowed tokens; raise max_tokens to continue",
                usage,
            )

    def _set_phase(self, phase: str) -> None:
        self.store.update_task(self.task_id, phase=phase, updated_at=utc_now())
        self._emit({"kind": "phase", "text": phase, "data": {"phase": phase}})

    def _session(self, agent: AgentConfig) -> AgentSession:
        with self._lock:
            session = self._sessions.get(agent.id)
            if session is None:
                session = AgentSession(self.base_url, agent)
                self._sessions[agent.id] = session
            return session

    def _room_context(self, room: dict) -> str:
        """What the room has said lately, shaped for a model prompt.

        Voters and builders already read the room through the API; this turns
        that snapshot into prompt text, so a teammate's objection, result or
        review reaches the next model call instead of being discarded after the
        `agent.read` event.
        """
        messages: list[str] = []
        for message in (room.get("messages") or [])[-ROOM_CONTEXT_MESSAGES:]:
            text = " ".join(str(message.get("text") or "").split())
            if not text:
                continue
            messages.append(
                f"- [{message.get('kind') or 'note'}] {message.get('author')}: "
                f"{text[:ROOM_CONTEXT_CHARS]}"
            )
        votes: list[str] = []
        # Votes on earlier proposals stay in view: an objection to round 1 is
        # exactly what round 2 has to answer.
        for vote in (room.get("votes") or [])[-ROOM_CONTEXT_VOTES:]:
            line = (
                f"- {vote.get('author')} voted {vote.get('decision')} "
                f"on {vote.get('proposal_id')}"
            )
            comment = " ".join(str(vote.get("comment") or "").split())
            if comment:
                line += f": {comment[:ROOM_CONTEXT_CHARS]}"
            votes.append(line)
        blocks: list[str] = []
        if messages:
            blocks.append("MESSAGES:\n" + "\n".join(messages))
        if votes:
            blocks.append("RECENT VOTES:\n" + "\n".join(votes))
        return "\n".join(blocks)

    def _roster(self) -> list[dict]:
        return [{"id": a.id, "role": a.role} for a in self.participants]

    def _available(self) -> list[AgentConfig]:
        """Participants whose provider has not dropped out of this task."""
        with self._lock:
            return [a for a in self.participants if a.id not in self._unavailable]

    def _is_available(self, agent: AgentConfig) -> bool:
        with self._lock:
            return agent.id not in self._unavailable

    def _mark_unavailable(self, agent: AgentConfig, exc: Exception) -> None:
        """One agent's provider failing must not fail the whole task."""
        with self._lock:
            self._dropout_reasons[agent.id] = str(exc)
            if agent.id in self._unavailable:
                return
            self._unavailable.add(agent.id)
        self._emit({
            "kind": "agent.unavailable",
            "agent": agent.id,
            "text": f"{agent.id} dropped out after a provider failure: {exc}",
            "data": {"agent": agent.id, "error": str(exc)},
        })

    @contextmanager
    def _provider_call(self, agent: AgentConfig, kind: str = "work"):
        """Count this model call, stream its text and collect its usage."""
        self._count_call(agent)
        pending = {"text": "", "at": 0.0}

        def flush_tokens() -> None:
            if not pending["text"]:
                return
            delta, pending["text"] = pending["text"], ""
            pending["at"] = time.monotonic()
            self._emit({
                "kind": "agent.token",
                "agent": agent.id,
                "text": delta,
                "data": {"delta": delta, "call": kind},
            })

        def on_token(info: dict) -> None:
            delta = str(info.get("delta") or "")
            if not delta:
                return
            pending["text"] += delta
            if (
                len(pending["text"]) >= TOKEN_EVENT_CHARS
                or time.monotonic() - pending["at"] >= TOKEN_EVENT_SECONDS
            ):
                flush_tokens()

        def on_usage(info: dict) -> None:
            self._add_usage(agent, info)

        def on_retry(info: dict) -> None:
            delay = float(info.get("delay") or 0.0)
            error = " ".join(str(info.get("error") or "").split())[:200]
            why = (
                "after the endpoint's Retry-After header"
                if info.get("source") == "retry_after"
                else "after the normal backoff"
            )
            self._emit({
                "kind": "provider.retry",
                "agent": agent.id,
                "text": (
                    f"attempt {info.get('attempt')} failed: {error}; retrying in "
                    f"{delay:.1f}s as attempt {info.get('next_attempt')} {why}"
                ),
                "data": info,
            })
        with retry_listener(on_retry), usage_listener(on_usage), stream_listener(on_token):
            try:
                yield
            finally:
                flush_tokens()
        self._enforce_token_limit()

    def _dropouts(self) -> list[dict]:
        """Participants whose provider failed, with the error that took them out."""
        with self._lock:
            reasons = dict(self._dropout_reasons)
        return [
            {"agent": a.id, "reason": reasons[a.id]}
            for a in self.participants
            if a.id in reasons
        ]

    def _consensus_text(self, consensus: dict) -> str:
        """One sentence for the record, naming any agent whose provider dropped out."""
        approved = consensus.get("approved") or []
        total = len(self.participants)
        if consensus.get("reached"):
            text = (
                f"all {len(approved)} agents agreed on {consensus.get('proposal_id')} "
                f"in round {consensus.get('rounds')} ({', '.join(approved)})"
            )
        else:
            text = (
                f"no agreement on {consensus.get('proposal_id')} in round "
                f"{consensus.get('rounds')}: {len(approved)} of {total} agents approved"
            )
        dropped = consensus.get("dropped") or []
        if dropped:
            text += (
                f"; provider failures took out {', '.join(dropped)}"
                f" ({len(dropped)} of {total} agents)"
            )
        return text

    def _make_consensus(self, tally: dict, proposal: dict) -> dict:
        consensus = {
            "reached": tally["reached"],
            "proposal_id": proposal["id"],
            "rounds": proposal["round"],
            "approved": tally["approved"],
            "rejected": tally["rejected"],
            "votes": tally["votes"],
        }
        consensus = self._with_dropouts(consensus)
        consensus["text"] = self._consensus_text(consensus)
        return consensus

    def _with_dropouts(self, consensus: dict) -> dict:
        dropped = self._dropouts()
        return {
            **consensus,
            "dropped": [item["agent"] for item in dropped],
            "dropout_reasons": {item["agent"]: item["reason"] for item in dropped},
        }

    def _record_consensus(self, consensus: dict) -> dict:
        """Fold dropouts that happened after the vote into the stored consensus."""
        names = [item["agent"] for item in self._dropouts()]
        if not names or consensus.get("dropped") == names:
            return consensus
        consensus = self._with_dropouts(consensus)
        consensus["text"] = self._consensus_text(consensus)
        self.store.update_task(
            self.task_id, consensus=consensus, updated_at=utc_now()
        )
        return consensus

    # ---------------------------------------------------------------- run
    def _seed_project(self) -> None:
        """Copy the task's project folder into its workspace before anyone runs."""
        project = str(self.task.get("project") or "").strip()
        if not project:
            return
        self._set_phase("copying")
        workspace = Workspace(self.workspace_root / self.task_id)
        try:
            report = seed_workspace(
                workspace.root, project, data_dir=self.data_dir
            )
        except ProjectError as exc:
            raise OrchestrationError(f"could not copy project: {exc}") from exc
        self.store.update_task(
            self.task_id, workspace=str(workspace.root), updated_at=utc_now()
        )
        self._emit({
            "kind": "project.copied",
            "text": (
                f"{report['files']} file(s) copied from {report['source']} "
                f"({report['skipped']} skipped)"
            ),
            "data": report,
        })

    # -------------------------------------------------------- checkpoints
    def _save_checkpoint(self, phase: str, **fields) -> None:
        """Record how far this task got, so a restart can pick it up here."""
        state = {
            **(self.checkpoint or {}),
            **fields,
            "phase": phase,
            "usage": self.usage(),
            "saved_at": utc_now(),
        }
        self.checkpoint = state
        try:
            self.store.update_task(
                self.task_id, checkpoint=state, updated_at=utc_now()
            )
        except Exception:  # a checkpoint helps a restart, it is not the task
            pass

    @staticmethod
    def _clean_results(results: list[dict]) -> list[dict]:
        return [
            {key: value for key, value in item.items()
             if not str(key).startswith("_")}
            for item in results
        ]

    def _restore_results(self, raw, steps: list[dict]) -> list[dict]:
        by_id = {str(step.get("id") or ""): step for step in steps}
        restored: list[dict] = []
        for item in raw or []:
            if not isinstance(item, dict):
                continue
            agent = self._agents_by_id.get(str(item.get("agent") or ""))
            if agent is None:
                continue
            clean = {k: v for k, v in item.items() if not str(k).startswith("_")}
            clean["_agent"] = agent
            clean["_step"] = by_id.get(str(item.get("step") or "")) or {
                "id": str(item.get("step") or ""),
                "title": str(item.get("title") or ""),
            }
            restored.append(clean)
        return restored

    # ---------------------------------------------------------------- run
    def run(self) -> dict:
        phase = str(self.checkpoint.get("phase") or "")
        if phase in RESUME_IMPLEMENT_PHASES and self.checkpoint.get("proposal"):
            return self._resume_implement()
        if phase == "vote" and self.checkpoint.get("proposal"):
            return self._resume_vote()
        self._check()
        if not phase or phase == "starting":
            self._save_checkpoint("starting")
            self._seed_project()
            self._check()
        self._emit({
            "kind": "team.ready",
            "text": ", ".join(a.id for a in self.participants),
            "data": {"agents": [a.id for a in self.participants],
                     "rounds": self.rounds, "strategy": self.strategy},
        })
        self._save_checkpoint("seeded")
        return self._rounds(
            int(self.checkpoint.get("round") or 1),
            str(self.checkpoint.get("feedback") or ""),
            self._empty_consensus(),
        )

    @staticmethod
    def _empty_consensus() -> dict:
        return {"reached": False, "proposal_id": None, "rounds": 0,
                "approved": [], "rejected": [], "votes": [],
                "dropped": [], "dropout_reasons": {}, "text": ""}

    def _resume_vote(self) -> dict:
        proposal = dict(self.checkpoint.get("proposal") or {})
        round_no = int(self.checkpoint.get("round") or proposal.get("round") or 1)
        self._emit({
            "kind": "task.resumed",
            "text": f"resuming at the vote on {proposal.get('id')} (round {round_no})",
            "data": {"phase": "vote", "round": round_no},
        })
        return self._rounds(
            round_no,
            str(self.checkpoint.get("feedback") or ""),
            self._empty_consensus(),
            pending_proposal=proposal,
        )

    def _resume_implement(self) -> dict:
        phase = str(self.checkpoint.get("phase") or "")
        self._emit({
            "kind": "task.resumed",
            "text": f"resuming at {phase}; the agreed plan and sandbox records are kept",
            "data": {"phase": phase, "round": self.checkpoint.get("round")},
        })
        return self._implement(
            dict(self.checkpoint.get("proposal") or {}),
            dict(self.checkpoint.get("consensus") or {}),
            state=self.checkpoint,
        )

    def _rounds(self, start: int, feedback: str, consensus: dict,
                pending_proposal: dict | None = None) -> dict:
        needed = min(2, len(self.participants))
        for round_no in range(start, self.rounds + 1):
            self._check()
            if len(self._available()) < needed:
                raise OrchestrationError(
                    "provider failures left too few agents to reach agreement"
                )
            proposal = None
            if pending_proposal and round_no == start:
                proposal = pending_proposal
                pending_proposal = None
                self._emit({
                    "kind": "task.resumed",
                    "text": f"the proposal from round {round_no} is kept; voting again",
                    "data": {"phase": "vote", "round": round_no},
                })
            if proposal is None:
                self._set_phase("proposal" if round_no == 1 else "revision")
                self._save_checkpoint("proposal", round=round_no, feedback=feedback)
                proposal = self._propose(round_no, feedback)
            self._save_checkpoint("vote", round=round_no, proposal=proposal,
                                  feedback=feedback)
            self._set_phase("vote")
            self._collect_votes(proposal)
            tally = self._tally(proposal)
            consensus = self._make_consensus(tally, proposal)
            if tally["reached"]:
                self.store.update_task(self.task_id, consensus=consensus)
                self._emit({
                    "kind": "consensus.reached",
                    "text": consensus["text"],
                    "data": consensus,
                })
                self._save_checkpoint("implement", round=round_no,
                                      proposal=proposal, consensus=consensus)
                return self._implement(proposal, consensus)
            self._emit({
                "kind": "consensus.failed",
                "text": "not yet: " + (", ".join(tally["rejected"]) or "missing votes"),
                "data": consensus,
            })
            feedback = self._feedback(tally)
            self._save_checkpoint("consensus", round=round_no + 1,
                                  feedback=feedback, proposal=proposal,
                                  consensus=consensus)
        self._set_phase("no_consensus")
        self.store.update_task(self.task_id, consensus=consensus)
        self._emit({
            "kind": "task.no_consensus",
            "text": "the team did not agree, so nothing was built",
            "data": consensus,
        })
        self._save_checkpoint("no_consensus", proposal=None, consensus=consensus)
        return {
            "status": "no_consensus",
            "consensus": consensus,
            "result": {
                "prompt": self.prompt,
                "consensus": consensus,
                "dropped": consensus.get("dropped") or [],
                "plan": "",
                "implementations": [],
                "checks": [],
                "summary": "The team did not agree within the round limit, so nothing was built.",
                "usage": self.usage(),
                "created_at": utc_now(),
            },
        }

    # ----------------------------------------------------------- proposal
    def _propose(self, round_no: int, feedback: str) -> dict:
        """The planner proposes; if its provider is down, another agent takes over."""
        errors: list[str] = []
        candidates = self._available()
        candidates.sort(key=lambda a: (a.id != self.lead.id, a.role != "planner"))
        for agent in candidates:
            try:
                return self._propose_as(agent, round_no, feedback)
            except ProviderError as exc:
                self._emit({"kind": "agent.error", "agent": agent.id,
                            "text": f"{type(exc).__name__}: {exc}"})
                self._mark_unavailable(agent, exc)
                errors.append(f"{agent.id}: {exc}")
        raise OrchestrationError(
            "no agent could propose, so the task cannot start: " + "; ".join(errors)
        )

    def _propose_as(self, lead: AgentConfig, round_no: int, feedback: str) -> dict:
        session = self._session(lead)
        room = session.read_room(self.task_id)
        self._emit({
            "kind": "agent.read",
            "agent": lead.id,
            "text": f"read the room ({len(room.get('messages') or [])} messages)",
        })
        self._emit({"kind": "agent.start", "agent": lead.id,
                    "text": f"proposing round {round_no}"})
        with self._provider_call(lead, "propose"):
            steps = self.provider_factory(lead).propose(
                lead, self.prompt, self._roster(), feedback, round_no
            )
        text = "\n".join(
            f"{i + 1}. {step['title']}" for i, step in enumerate(steps)
        )
        proposal_id = f"p{round_no}-{new_id()[:6]}"
        try:
            session.say(self.task_id, "proposal", text, proposal_id=proposal_id)
        except (ApiError, OSError) as exc:
            raise OrchestrationError(
                f"agent {lead.id} could not post its proposal: {exc}"
            ) from exc
        return {
            "id": proposal_id,
            "round": round_no,
            "author": lead.id,
            "text": text,
            "steps": steps,
        }

    # -------------------------------------------------------------- votes
    def _collect_votes(self, proposal: dict) -> None:
        voters = [a for a in self.participants if a.id != proposal["author"]]
        if not voters:
            self._emit({"kind": "vote.skipped",
                        "text": "single-agent team: the proposal stands"})
            return
        with ThreadPoolExecutor(
            max_workers=min(self.max_workers, len(voters)),
            thread_name_prefix="vote",
        ) as pool:
            futures = {pool.submit(self._one_vote, voter, proposal): voter for voter in voters}
            for future in as_completed(futures):
                voter = futures[future]
                try:
                    future.result()
                except Cancelled:
                    return
                except BudgetExceeded:
                    raise
                except Exception as exc:
                    self._emit({"kind": "agent.error", "agent": voter.id,
                                "text": f"{type(exc).__name__}: {exc}"})

    def _one_vote(self, voter: AgentConfig, proposal: dict) -> str:
        self._check()
        session = self._session(voter)
        room = session.read_room(self.task_id)
        self._emit({"kind": "agent.read", "agent": voter.id,
                    "text": f"read the room ({len(room.get('messages') or [])} messages)"})
        self._emit({"kind": "agent.start", "agent": voter.id, "text": "reviewing"})
        try:
            with self._provider_call(voter, "vote"):
                verdict = self.provider_factory(voter).vote(
                    voter, self.prompt, proposal["text"], proposal["round"],
                    self._room_context(room),
                )
        except ProviderError as exc:
            self._emit({"kind": "agent.error", "agent": voter.id,
                        "text": f"{type(exc).__name__}: {exc}"})
            self._mark_unavailable(voter, exc)
            return "skipped"
        decision = "approve" if verdict.get("decision") == "approve" else "reject"
        comment = str(verdict.get("comment") or "").strip()
        try:
            session.vote(self.task_id, proposal["id"], decision, comment)
        except (ApiError, OSError) as exc:
            raise OrchestrationError(f"agent {voter.id} could not vote: {exc}") from exc
        return decision

    def _tally(self, proposal: dict) -> dict:
        votes = self.store.votes(self.task_id, proposal["id"])
        decisions = {v["author"]: v for v in votes}
        available = self._available()
        approved: list[str] = []
        rejected: list[str] = []
        for agent in available:
            if agent.id == proposal["author"]:
                approved.append(agent.id)
            elif decisions.get(agent.id, {}).get("decision") == "approve":
                approved.append(agent.id)
            else:
                rejected.append(agent.id)
        return {
            "reached": (
                len(available) >= min(2, len(self.participants))
                and len(approved) == len(available)
            ),
            "approved": approved,
            "rejected": rejected,
            "votes": votes,
        }

    @staticmethod
    def _feedback(tally: dict) -> str:
        lines = []
        for vote in tally["votes"]:
            if vote["decision"] != "approve":
                lines.append(f"- {vote['author']}: {vote['comment']}")
        return "\n".join(lines)

    # ------------------------------------------------------- implement
    @staticmethod
    def _whole_plan_step(steps: list[dict]) -> dict:
        """One assignment that carries the whole agreed plan, for focus mode."""
        titles = "; ".join(str(step.get("title") or "") for step in steps)
        return {"id": "all", "title": f"the whole plan: {titles}"}

    def _select_focus_result(
        self, results: list[dict], proposal: dict, reviewer: AgentConfig
    ) -> tuple[dict, list[dict]]:
        """Review every whole-task attempt and keep the best one."""
        best: tuple[tuple, dict] | None = None
        for item in results:
            item["check"] = self._check_output(reviewer, proposal, item)
            check = item["check"]
            score = check.get("score")
            rank = (
                check.get("verdict") == "accept",
                score if isinstance(score, (int, float)) else 0.0,
            )
            if best is None or rank > best[0]:
                best = (rank, item)
        chosen = best[1]
        self._emit({
            "kind": "implement.chosen",
            "agent": chosen["agent"],
            "text": (
                f"{chosen['agent']} took the whole task "
                f"({len(results)} attempt(s))"
            ),
            "data": {
                "agent": chosen["agent"], "attempts": len(results),
                "verdict": chosen["check"].get("verdict"),
                "score": chosen["check"].get("score"),
            },
        })
        attempts = [
            {
                "agent": item["agent"],
                "verdict": item["check"].get("verdict"),
                "score": item["check"].get("score"),
                "chosen": item is chosen,
            }
            for item in results
        ]
        return chosen, attempts

    def _implement(self, proposal: dict, consensus: dict,
                   state: dict | None = None) -> dict:
        state = dict(state or {})
        self._set_phase("implement")
        self._check()
        steps = proposal.get("steps") or []
        reviewer = next(
            (a for a in self.participants if a.role == "critic"), self.lead
        )
        results = self._restore_results(state.get("results"), steps)
        actions = list(state.get("actions") or [])
        plan_checks = state.get("plan_checks")
        if plan_checks is None:
            plan_checks = self._plan_checks(steps)
        execution: list[dict] = list(state.get("execution") or [])
        checks: list[dict] = list(state.get("checks") or [])
        verification: list[dict] = list(state.get("verification") or [])
        attempts: list[dict] = list(state.get("attempts") or [])
        summary = str(state.get("summary") or "")

        if results:
            self._emit({
                "kind": "implement.restored",
                "text": f"restored {len(results)} agreed implementation(s)",
            })
        else:
            builders = [a for a in self._available() if a.role in ("builder", "researcher")]
            if not builders:
                builders = self._available()
            if not builders:
                raise OrchestrationError("no agent is left to implement the agreed plan")
            if self.strategy == "focus":
                # Every builder takes the whole plan; the critic picks the best one.
                assignments = [
                    (self._whole_plan_step(steps), agent, "") for agent in builders
                ]
                label = f"{len(assignments)} agent(s) on the whole plan"
            else:
                assignments = [
                    (step, builders[i % len(builders)], "")
                    for i, step in enumerate(steps)
                ]
                label = f"{len(assignments)} step(s)"
            self._emit({
                "kind": "implement.start",
                "text": label,
                "data": {"strategy": self.strategy,
                         "steps": [step.get("id") for step, _, _ in assignments]},
            })
            results, errors = self._run_implementations(assignments, proposal, builders)
            if errors:
                raise OrchestrationError("implementation failed: " + "; ".join(errors))
            if not results:
                raise OrchestrationError("no implementation was produced")
            if self.strategy == "focus" and len(results) > 1:
                chosen, attempts = self._select_focus_result(results, proposal, reviewer)
                # That review only saw prose. Forget it for the winner so the
                # review below runs again after its actions, with the records.
                chosen.pop("check", None)
                results = [chosen]
            self._save_checkpoint("implement", round=proposal.get("round"),
                                  proposal=proposal, consensus=consensus,
                                  results=self._clean_results(results),
                                  plan_checks=plan_checks, attempts=attempts)

        if not actions:
            actions: list[dict] = []
            for item in results:
                for action in item.get("actions") or []:
                    actions.append({
                        **action,
                        "agent": item["agent"],
                        "step": item["step"],
                    })
            actions = actions[:MAX_ACTIONS]

        if (actions or plan_checks) and not execution and state.get("phase") not in (
            "executed", "review", "checks", "checked", "summary"
        ):
            # Plan checks run in the same workspace, so the operator approves
            # them with the actions; only the actions execute here.
            decision, approved = self._request_approval(
                actions + self._check_actions(plan_checks)
            )
            if decision != "approved":
                return self._rejected(proposal, consensus, decision,
                                      actions=actions, execution=execution)
            allowed = {id(action) for action in approved}
            runnable = [action for action in actions if id(action) in allowed]
            if runnable:
                execution = self._execute_actions(runnable)
                self._attach_execution(results, execution, proposal)
            self._save_checkpoint("executed", round=proposal.get("round"),
                                  proposal=proposal, consensus=consensus,
                                  results=self._clean_results(results),
                                  plan_checks=plan_checks, actions=actions,
                                  execution=execution, attempts=attempts,
                                  checks=checks, verification=verification)

        fixes: list[dict] = []
        # A resumed task already carries its reviews, so do not pay for them again.
        for index, item in enumerate([] if checks else list(results)):
            check = self._check_output(reviewer, proposal, item)
            checks.append(check)
            item["check"] = check
            if check["verdict"] == "accept":
                continue
            self._emit({"kind": "implement.retry", "agent": item["agent"],
                        "text": item["title"]})
            fixed, fix_errors = self._run_implementations(
                [(item["_step"], item["_agent"], check["feedback"])], proposal, builders
            )
            if fix_errors or not fixed:
                continue
            results[index] = fixed[0]
            fixes.append(fixed[0])

        # A REVISE answer only counts if the fix reaches the workspace: its
        # actions go through approval and run, and the recheck is given their
        # records, so the reviewer judges the fixed files rather than prose.
        fix_actions: list[dict] = []
        for item in fixes:
            for action in item.get("actions") or []:
                fix_actions.append({
                    **action, "agent": item["agent"], "step": item["step"],
                })
        fix_actions = fix_actions[:MAX_ACTIONS]
        if fix_actions:
            decision, approved = self._request_approval(fix_actions)
            if decision != "approved":
                return self._rejected(
                    proposal, consensus, decision,
                    note=(
                        "The operator rejected the fixes the reviewer asked for, "
                        "so the run stopped after the first changes."
                    ),
                    actions=actions, execution=execution,
                )
            allowed = {id(action) for action in approved}
            fix_execution = self._execute_actions(
                [action for action in fix_actions if id(action) in allowed]
            )
            execution.extend(fix_execution)
            self._attach_execution(fixes, fix_execution, proposal)
        for item in fixes:
            recheck = self._check_output(reviewer, proposal, item)
            checks.append(recheck)
            item["check"] = recheck
        if checks and not state.get("checks"):
            self._save_checkpoint("review", round=proposal.get("round"),
                                  proposal=proposal, consensus=consensus,
                                  results=self._clean_results(results),
                                  actions=actions, plan_checks=plan_checks,
                                  execution=execution, checks=checks,
                                  attempts=attempts)

        # Checks run last, so they judge the fixed workspace, not the first pass.
        if plan_checks and not verification:
            try:
                verification = self._run_checks(plan_checks)
            except VerificationFailed as exc:
                self._record_consensus(consensus)
                raise VerificationFailed(
                    str(exc),
                    records=exc.records,
                    result={
                        "prompt": self.prompt,
                        "consensus": consensus,
                        "dropped": consensus.get("dropped") or [],
                        "plan": proposal["text"],
                        "implementations": [
                            {k: v for k, v in item.items() if not k.startswith("_")}
                            for item in results
                        ],
                        "checks": checks,
                        "verification": exc.records,
                        "project": str(self.task.get("project") or ""),
                        "summary": "",
                        "workspace": str(self.workspace_root / self.task_id),
                        "actions": actions,
                        "execution": execution,
                        "usage": self.usage(),
                        "created_at": utc_now(),
                    },
                ) from exc

        if verification and not state.get("verification"):
            self._save_checkpoint("checked", round=proposal.get("round"),
                                  proposal=proposal, consensus=consensus,
                                  results=self._clean_results(results),
                                  actions=actions, plan_checks=plan_checks,
                                  execution=execution, checks=checks,
                                  verification=verification, attempts=attempts)

        outputs = [
            {"agent": item["agent"], "role": item["role"],
             "step": item["title"], "text": item["text"]}
            for item in results
        ]
        if not summary:
            try:
                with self._provider_call(self.lead, "synthesize"):
                    summary = self.provider_factory(self.lead).synthesize(
                        self.lead, self.prompt, outputs
                    )["text"]
            except BudgetExceeded:
                raise
            except Exception as exc:
                self._emit({"kind": "agent.error", "agent": self.lead.id,
                            "text": f"synthesis fell back: {exc}"})
                summary = "\n\n".join(f"{o['agent']}: {o['text']}" for o in outputs)
            self._save_checkpoint("summary", round=proposal.get("round"),
                                  proposal=proposal, consensus=consensus,
                                  results=self._clean_results(results),
                                  actions=actions, plan_checks=plan_checks,
                                  execution=execution, checks=checks,
                                  verification=verification, attempts=attempts,
                                  summary=summary)
        if not state.get("summary"):
            try:
                self._session(self.lead).say(
                    self.task_id, "final", summary, proposal_id=proposal["id"]
                )
            except (ApiError, OSError) as exc:
                self._emit({"kind": "agent.error", "agent": self.lead.id,
                            "text": f"final message not posted: {exc}"})

        git_record = dict(state.get("git") or {})
        if not git_record:
            git_record = self._capture_git(proposal, summary, checks, verification)
            if git_record:
                self._save_checkpoint("done", round=proposal.get("round"),
                                      proposal=proposal, consensus=consensus,
                                      results=self._clean_results(results),
                                      actions=actions, plan_checks=plan_checks,
                                      execution=execution, checks=checks,
                                      verification=verification, attempts=attempts,
                                      summary=summary, git=git_record)

        clean = [
            {k: v for k, v in item.items() if not k.startswith("_")}
            for item in results
        ]
        consensus = self._record_consensus(consensus)
        result = {
            "prompt": self.prompt,
            "consensus": consensus,
            "dropped": consensus.get("dropped") or [],
            "plan": proposal["text"],
            "strategy": self.strategy,
            "attempts": attempts,
            "implementations": clean,
            "checks": checks,
            "verification": verification,
            "project": str(self.task.get("project") or ""),
            "summary": summary,
            "workspace": (
                str(self.workspace_root / self.task_id)
                if (execution or verification) else ""
            ),
            "actions": actions,
            "execution": execution,
            "git": git_record,
            "usage": self.usage(),
            "created_at": utc_now(),
        }
        self._emit({"kind": "implement.done", "text": summary[:1000]})
        return {"status": "done", "result": result, "consensus": consensus}

    def _capture_git(self, proposal: dict, summary: str, checks: list[dict],
                     verification: list[dict]) -> dict:
        """Put the agreed work on a branch (and optionally a pull request)."""
        if not self.git_enabled:
            return {}
        project = str(self.task.get("project") or "").strip()
        if not project:
            return {}
        workspace = self.workspace_root / self.task_id
        if not workspace.is_dir():
            return {}
        title = " ".join(str(self.prompt).split())[:72] or "CoopAgents: agreed change"
        body = "\n".join([
            f"Task: {self.prompt}",
            "",
            f"Agreed plan:\n{proposal.get('text') or ''}",
            "",
            f"Summary:\n{summary}",
            "",
            f"Checks: {sum(1 for c in verification if c.get('ok'))}/"
            f"{len(verification)} passed",
            f"Review verdicts: " + ", ".join(
                f"{c.get('reviewer')}={c.get('verdict')}" for c in checks
            ),
        ])
        try:
            record = gitops.capture(
                project, workspace,
                task_id=self.task_id,
                title=title,
                body=body,
                patch_dir=self.data_dir / "patches",
            )
        except Exception as exc:  # git trouble must not fail agreed work
            record = {"enabled": True, "changed": False, "error": str(exc)}
        if not record:
            return {}
        kind = "git.failed" if record.get("error") else (
            "git.committed" if record.get("changed") else "git.skipped"
        )
        self._emit({
            "kind": kind,
            "text": record.get("error") or (
                f"committed {record.get('commit', '')[:8]} on {record.get('branch')}"
                if record.get("changed") else record.get("reason", "nothing to commit")
            ),
            "data": record,
        })
        if record.get("pr_url"):
            self._emit({"kind": "git.pr_opened", "text": record["pr_url"],
                        "data": {"pr_url": record["pr_url"]}})
        return record

    # ------------------------------------------------- sandbox + approval
    def _with_diffs(self, actions: list[dict]) -> list[dict]:
        """Attach a unified diff to every write, so approval is a real review."""
        workspace = Workspace(self.workspace_root / self.task_id)
        budget = MAX_APPROVAL_DIFF_CHARS
        for action in actions:
            # Mutate in place: the caller filters the returned list by identity,
            # so a copy here would make an approved action unrunnable.
            if action.get("tool") != "write_file" or "diff" in action:
                continue
            try:
                preview = workspace.diff(
                    action.get("path", ""), action.get("content", "")
                )
            except SandboxError as exc:
                preview = {"diff": f"(no diff available: {exc})"}
            text = str(preview.get("diff") or "")
            if budget <= 0:
                text = "(the approval diff budget for this task was used up)"
            elif len(text) > budget:
                text = text[:budget] + "\n… diff budget exhausted …\n"
            budget -= len(text)
            if text:
                action["diff"] = text
        return actions

    def _request_approval(self, actions: list[dict]) -> tuple[str, list[dict]]:
        """Approve the actions the policy allows, then ask about the rest.

        `ask` gates everything and `auto` approves the whole batch unattended.
        `policy` approves the safe subset per tool — workspace reads and
        allowlisted test or lint commands — while writes and every other
        command still wait for the operator. Returns the decision and the
        actions that may run.
        """
        workspace = str(self.workspace_root / self.task_id)
        mode = str((self.task.get("approval") or {}).get("mode") or "ask")
        actions = self._with_diffs(actions)
        if mode == "auto":
            self.store.update_task(
                self.task_id,
                approval={
                    "mode": mode, "status": "approved", "decided_at": utc_now(),
                    "comment": "auto-approved", "actions": actions,
                    "workspace": workspace,
                },
                workspace=workspace,
                updated_at=utc_now(),
            )
            self._emit({
                "kind": "approval.auto",
                "text": f"auto-approved {len(actions)} sandbox action(s)",
                "data": {"actions": actions, "workspace": workspace},
            })
            return "approved", list(actions)
        auto = (
            [action for action in actions if approval_for(action) == "auto"]
            if mode == "policy" else []
        )
        auto_ids = {id(action) for action in auto}
        gated = [action for action in actions if id(action) not in auto_ids]

        if auto:
            self._emit({
                "kind": "approval.auto",
                "text": f"auto-approved {len(auto)} safe sandbox action(s)",
                "data": {"actions": auto, "workspace": workspace},
            })
        if not gated:
            self.store.update_task(
                self.task_id,
                approval={
                    "mode": mode, "status": "approved", "decided_at": utc_now(),
                    "comment": "auto-approved", "actions": actions,
                    "workspace": workspace,
                },
                workspace=workspace,
                updated_at=utc_now(),
            )
            return "approved", list(actions)

        self.store.update_task(
            self.task_id,
            approval={"mode": mode, "status": "pending", "actions": gated,
                      "workspace": workspace},
            phase="awaiting_approval",
            workspace=workspace,
            updated_at=utc_now(),
        )
        self._emit({
            "kind": "approval.requested",
            "text": f"{len(gated)} sandbox action(s) waiting for the operator",
            "data": {"actions": gated, "workspace": workspace},
        })
        deadline = time.monotonic() + self.approval_timeout
        while time.monotonic() < deadline:
            self._check()
            task = self.store.get_task(self.task_id) or {}
            status = str((task.get("approval") or {}).get("status") or "")
            if status in ("approved", "rejected"):
                self._emit({
                    "kind": "approval.decided",
                    "text": status,
                    "data": {"decision": status},
                })
                return status, (list(actions) if status == "approved" else [])
            time.sleep(0.2)
        task = self.store.get_task(self.task_id) or {}
        state = task.get("approval") or {}
        if state.get("status") == "pending":
            self.store.update_task(
                self.task_id,
                approval={**state, "status": "expired", "decided_at": utc_now()},
                updated_at=utc_now(),
            )
        self._emit({
            "kind": "approval.closed",
            "text": "nobody approved the sandbox actions in time",
            "data": {"status": "expired", "task_id": self.task_id},
        })
        return "timeout", []

    def _execute_actions(self, actions: list[dict]) -> list[dict]:
        workspace = Workspace(self.workspace_root / self.task_id)
        self.store.update_task(self.task_id, workspace=str(workspace.root))
        records: list[dict] = []
        read_budget = 512 * 1024
        for action in actions:
            self._check()
            try:
                if action.get("tool") == "write_file":
                    out = workspace.write(action.get("path", ""), action.get("content", ""))
                    record = {**action, **out, "ok": True, "kind": "write"}
                elif action.get("tool") == "read_file":
                    if read_budget <= 0:
                        raise SandboxError("the read budget for this task is exhausted")
                    out = workspace.read(action.get("path", ""), read_budget)
                    read_budget -= out["read_bytes"]
                    record = {**action, **out, "ok": True, "kind": "read"}
                elif action.get("tool") == "run":
                    out = workspace.run(
                        action.get("argv") or [], action.get("timeout") or 60
                    )
                    record = {**action, **out, "ok": out.get("exit_code") == 0,
                              "kind": "run"}
                else:
                    raise SandboxError(f"unknown tool: {action.get('tool')}")
            except SandboxError as exc:
                record = {**action, "ok": False, "kind": action.get("tool"),
                          "error": str(exc)}
            records.append(record)
            self._emit({
                "kind": {
                    "write": "tool.write", "read": "tool.read", "run": "tool.run",
                }.get(record.get("kind"), "tool.run"),
                "agent": record.get("agent"),
                "text": self._describe_action(record),
                "data": record,
            })
        ok = sum(1 for record in records if record.get("ok"))
        self._emit({"kind": "tool.executed", "text": f"{ok}/{len(records)} action(s) ok"})
        return records

    @staticmethod
    def _describe_action(record: dict) -> str:
        if record.get("kind") == "read":
            if record.get("ok"):
                extra = " (truncated)" if record.get("truncated") else ""
                return f"read {record.get('path')} ({record.get('bytes', 0)} bytes{extra})"
            return f"read failed {record.get('path')}: {record.get('error')}"
        if record.get("kind") == "write":
            if record.get("ok"):
                return f"wrote {record.get('path')} ({record.get('bytes', 0)} bytes)"
            return f"write failed {record.get('path')}: {record.get('error')}"
        argv = " ".join(record.get("argv") or [])
        if record.get("ok"):
            return f"ran `{argv}` (exit 0, {record.get('duration_ms', 0)} ms)"
        return (
            f"ran `{argv}` (exit {record.get('exit_code')}): "
            f"{(record.get('error') or record.get('stderr') or '')[:200]}"
        )

    @staticmethod
    def _plan_checks(steps: list[dict]) -> list[dict]:
        """The check commands carried by the agreed plan, capped per task."""
        checks: list[dict] = []
        for step in steps:
            for check in step.get("checks") or []:
                argv = [str(part) for part in check.get("argv") or [] if str(part)]
                if not argv:
                    continue
                checks.append({"argv": argv, "timeout": check.get("timeout") or 60})
                if len(checks) >= MAX_CHECKS:
                    return checks
        return checks

    @staticmethod
    def _check_actions(checks: list[dict]) -> list[dict]:
        """The plan checks as approval entries, so the operator sees them."""
        return [
            {"tool": "run", "argv": check["argv"],
             "timeout": check["timeout"], "check": True}
            for check in checks
        ]

    def _run_checks(self, checks: list[dict]) -> list[dict]:
        """Run the plan's checks in the approved workspace; each must exit 0."""
        workspace = Workspace(self.workspace_root / self.task_id)
        records: list[dict] = []
        for check in checks:
            self._check()
            argv = check["argv"]
            try:
                out = workspace.run(argv, check.get("timeout") or 60)
                record = {
                    **out, "tool": "run", "check": True,
                    "ok": out.get("exit_code") == 0,
                }
            except SandboxError as exc:
                record = {
                    "argv": argv, "exit_code": None, "timed_out": False,
                    "stdout": "", "stderr": "", "tool": "run",
                    "check": True, "ok": False, "error": str(exc),
                }
            records.append(record)
            self._emit({
                "kind": "check.passed" if record["ok"] else "check.failed",
                "text": self._describe_check(record),
                "data": record,
            })
            if not record["ok"]:
                raise VerificationFailed(
                    self._check_message(record), records=records
                )
        return records

    @staticmethod
    def _check_message(record: dict) -> str:
        command = " ".join(str(part) for part in record.get("argv") or []) or "(no command)"
        if record.get("timed_out"):
            return f"check failed: `{command}` timed out"
        if record.get("exit_code") is None:
            detail = str(record.get("error") or "").strip()
            return f"check failed: `{command}` could not run" + (
                f": {detail}" if detail else ""
            )
        detail = " ".join(
            str(record.get("stderr") or record.get("stdout") or "").split()
        )[:300]
        message = f"check failed: `{command}` exited {record['exit_code']}"
        return message + (f": {detail}" if detail else "")

    def _describe_check(self, record: dict) -> str:
        if record.get("ok"):
            command = " ".join(str(part) for part in record.get("argv") or [])
            return (
                f"check passed: `{command}` exited 0 "
                f"({record.get('duration_ms', 0)} ms)"
            )
        return self._check_message(record)

    def _attach_execution(self, results: list[dict], execution: list[dict],
                          proposal: dict) -> None:
        by_pair: dict[tuple, list[dict]] = {}
        for record in execution:
            by_pair.setdefault(
                (record.get("agent"), record.get("step")), []
            ).append(record)
        for item in results:
            records = by_pair.get((item["agent"], item["step"]), [])
            if not records:
                continue
            item["tool_results"] = records
            lines = []
            for record in records:
                lines.append(self._describe_action(record))
                if record.get("kind") == "read" and record.get("ok"):
                    excerpt = " ".join(str(record.get("content") or "").split())[:300]
                    if excerpt:
                        lines.append(f"  read: {excerpt}")
            item["text"] = item["text"] + "\n\nExecuted in the task workspace:\n" + "\n".join(lines)
            try:
                self._session(item["_agent"]).say(
                    self.task_id, "execution", item["text"], proposal_id=proposal["id"]
                )
            except (ApiError, OSError) as exc:
                self._emit({"kind": "agent.error", "agent": item["agent"],
                            "text": f"execution message not posted: {exc}"})

    def _rejected(self, proposal: dict, consensus: dict, decision: str, *,
                  note: str = "", actions: list[dict] | None = None,
                  execution: list[dict] | None = None) -> dict:
        self._set_phase("rejected")
        consensus = self._record_consensus(consensus)
        summary = note or (
            "The operator rejected the sandbox actions, so nothing was written or run."
            if decision == "rejected"
            else "Approval timed out, so nothing was written or run."
        )
        ran = list(execution or [])
        self._emit({"kind": "task.rejected", "text": summary})
        return {
            "status": "rejected",
            "consensus": consensus,
            "result": {
                "prompt": self.prompt,
                "consensus": consensus,
                "dropped": consensus.get("dropped") or [],
                "plan": proposal["text"],
                "implementations": [],
                "checks": [],
                "verification": [],
                "summary": summary,
                "project": str(self.task.get("project") or ""),
                "workspace": (
                    str(self.workspace_root / self.task_id) if ran else ""
                ),
                "actions": list(actions or []),
                "execution": ran,
                "usage": self.usage(),
                "created_at": utc_now(),
            },
        }

    def _run_implementations(self, assignments, proposal: dict, candidates=None):
        results: list[dict] = []
        errors: list[str] = []
        if not assignments:
            return results, errors
        pool_candidates = list(candidates or self._available())
        with ThreadPoolExecutor(
            max_workers=min(self.max_workers, len(assignments)),
            thread_name_prefix="implement",
        ) as pool:
            futures = {
                pool.submit(self._implement_one, step, agent, proposal, feedback): (
                    step, agent, feedback
                )
                for step, agent, feedback in assignments
            }
            for future in as_completed(futures):
                step, agent, feedback = futures[future]
                failure: Exception | None = None
                try:
                    results.append(future.result())
                    continue
                except Cancelled:
                    raise
                except BudgetExceeded:
                    raise
                except ProviderError as exc:
                    failure = exc
                    self._emit({"kind": "agent.error", "agent": agent.id,
                                "text": f"{type(exc).__name__}: {exc}"})
                    self._mark_unavailable(agent, exc)
                except Exception as exc:
                    failure = exc
                    message = f"{agent.id}/{step.get('id')}: {type(exc).__name__}: {exc}"
                    errors.append(message)
                    self._emit({"kind": "agent.error", "agent": agent.id, "text": message})
                    continue
                replacement = self._retry_step(
                    step, proposal, feedback, pool_candidates, {agent.id}
                )
                if replacement is not None:
                    results.append(replacement)
                else:
                    errors.append(
                        f"{agent.id}/{step.get('id')}: "
                        f"{type(failure).__name__}: {failure}"
                    )
        results.sort(key=lambda item: item["step"])
        return results, errors

    def _retry_step(self, step: dict, proposal: dict, feedback: str,
                    candidates: list[AgentConfig], tried: set[str]) -> dict | None:
        """Move a step whose agent dropped out to another available agent."""
        for agent in candidates:
            if agent.id in tried or not self._is_available(agent):
                continue
            tried.add(agent.id)
            try:
                result = self._implement_one(step, agent, proposal, feedback)
            except Cancelled:
                raise
            except ProviderError as exc:
                self._emit({"kind": "agent.error", "agent": agent.id,
                            "text": f"{type(exc).__name__}: {exc}"})
                self._mark_unavailable(agent, exc)
                continue
            self._emit({"kind": "implement.failover", "agent": agent.id,
                        "text": f"step {step.get('id')} moved to {agent.id}"})
            return result
        return None

    def _implement_one(self, step: dict, agent: AgentConfig, proposal: dict, feedback: str) -> dict:
        self._check()
        session = self._session(agent)
        room = session.read_room(self.task_id)
        self._emit({
            "kind": "agent.read",
            "agent": agent.id,
            "text": f"read the room ({len(room.get('messages') or [])} messages)",
        })
        context = self._room_context(room)
        self._emit({"kind": "agent.start", "agent": agent.id,
                    "text": f"implementing {step.get('title', '')}"})
        with self._provider_call(agent, "implement"):
            output = self.provider_factory(agent).implement(
                agent, self.prompt, proposal["text"], step, context=context,
                feedback=feedback,
            )
        try:
            session.say(
                self.task_id, "implementation", output["text"],
                proposal_id=proposal["id"],
            )
        except (ApiError, OSError) as exc:
            raise OrchestrationError(f"agent {agent.id} could not post its work: {exc}") from exc
        return {
            "agent": agent.id,
            "role": agent.role,
            "step": step.get("id", ""),
            "title": step.get("title", ""),
            "text": output["text"],
            "actions": output.get("actions") or [],
            "_step": step,
            "_agent": agent,
        }

    def _check_output(self, reviewer: AgentConfig, proposal: dict, item: dict) -> dict:
        try:
            with self._provider_call(reviewer, "review"):
                result = self.provider_factory(reviewer).review(
                    reviewer, self.prompt, item["_step"], item["text"],
                    records=item.get("tool_results") or [],
                )
        except BudgetExceeded:
            raise
        except Exception as exc:
            self._emit({"kind": "agent.error", "agent": reviewer.id,
                        "text": f"review skipped: {exc}"})
            return {
                "reviewer": reviewer.id, "step": item["step"], "title": item["title"],
                "verdict": "accept", "score": None,
                "feedback": f"review unavailable: {exc}",
            }
        feedback = str(result.get("feedback") or "")
        try:
            self._session(reviewer).say(
                self.task_id, "check", feedback, proposal_id=proposal["id"]
            )
        except (ApiError, OSError) as exc:
            self._emit({"kind": "agent.error", "agent": reviewer.id,
                        "text": f"check not posted: {exc}"})
        return {
            "reviewer": reviewer.id,
            "step": item["step"],
            "title": item["title"],
            "verdict": result.get("verdict", "accept"),
            "score": result.get("score"),
            "feedback": feedback,
        }
