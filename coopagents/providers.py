"""Model providers used by the agents.

Every agent calls its provider with its *own* key, so one agent can be a local
offline stand-in while another talks to a cloud/game-server model gateway.
"""

from __future__ import annotations

import contextlib
import datetime
import email.utils
import json
import os
import re
import threading
import time
import urllib.error
import urllib.request

from .config import (
    AgentConfig,
    VERSION,
    default_base_url,
    default_model,
    provider_key_url,
)

# Some gateways (OpenCode Zen sits behind Cloudflare) reject urllib's default
# "Python-urllib/x.y" signature with a 403, so every request names itself.
USER_AGENT = f"coopagents/{VERSION}"


class ProviderError(RuntimeError):
    """A failed model call, with a plain-language hint when one is known.

    The message stays the endpoint's own text so logs and existing checks keep
    it, while `hint` is the sentence to show someone (with the next step) and
    `detail` is the vendor's raw answer for the UI's provider-response line.
    """

    def __init__(self, message: str, *, hint: str | None = None,
                 detail: str | None = None, status: int | None = None):
        super().__init__(message)
        self.hint = hint
        self.detail = message if detail is None else detail
        self.status = status

    def __str__(self) -> str:
        raw = super().__str__()
        return f"{self.hint} [{raw}]" if self.hint else raw


def provider_hint(status: int | None, detail: str = "", *,
                  provider: str = "", model: str = "") -> str | None:
    """A plain sentence and the next step for a known provider failure.

    An unrecognised failure returns None, so callers show the vendor's text
    unchanged rather than a guess. The raw detail is kept by ProviderError.
    """
    text = str(detail or "").lower()
    key_page = provider_key_url(provider) if provider else ""
    key_step = f" Copy a current key from {key_page}." if key_page else ""
    if status == 401 or "invalid_api_key" in text or "invalid api key" in text:
        return "The API key was rejected." + key_step
    if (status == 402 or "insufficient_quota" in text
            or "credit balance" in text or "billing" in text):
        return ("The account behind this key has no remaining credit. "
                "Add credit with the provider; the key itself is fine.")
    if status == 403:
        return ("The provider refused this request for this key. Check the "
                "key's permissions or plan, or try another model.")
    if (status == 404 or "model_not_found" in text
            or "model not found" in text or "does not exist" in text):
        name = f" {model}" if model else " that model"
        return (f"The provider does not offer{name} with this key. Pick a "
                "current model for the agent.")
    if status == 429 or "rate_limit" in text or "too many requests" in text:
        return ("The provider is rate limiting this key. Wait a minute and try "
                "again; a run already retried automatically.")
    if ("context_length" in text or "context length" in text
            or "too many tokens" in text):
        return ("The prompt is longer than this model accepts. Shorten the "
                "task or choose a model with a larger context window.")
    if "temperature" in text:
        return ("This model refuses sampling settings, even without them. Use "
                "the provider's default model for this agent.")
    if status is not None and status >= 500:
        return (f"The provider is failing right now (HTTP {status}). Retry "
                "shortly; the run already retried automatically.")
    if status is None:
        return ("The provider could not be reached from this machine. Check "
                "the network and the base URL, then try again.")
    return None


def _http_error(agent: AgentConfig, status: int, detail: str, model: str,
                source: str = "model endpoint") -> ProviderError:
    """One endpoint failure, carrying both the hint and the raw body."""
    message = f"{agent.id}: {source} returned HTTP {status}: {detail}"
    return ProviderError(
        message,
        hint=provider_hint(status, detail, provider=agent.provider, model=model),
        detail=detail,
        status=status,
    )


class _StreamingUnsupported(Exception):
    """The endpoint refused stream mode, so the call falls back to one answer."""


class _SamplingRejected(Exception):
    """The endpoint refused the sampling parameters: retry once without them."""

    def __init__(self, error: ProviderError):
        super().__init__(str(error))
        self.error = error


def _rejects_sampling(detail: str) -> bool:
    """A 400 that complains about temperature wants no sampling parameters.

    Wording varies ("Unsupported parameter: 'temperature' is not supported with
    this model", "This model doesn't support the temperature field"), so the
    field name is the signal.
    """
    return "temperature" in str(detail or "").lower()


class _Transient(Exception):
    """An upstream failure worth retrying: HTTP 429, a 5xx or a network error."""

    def __init__(self, error: ProviderError, retry_after: float | None = None):
        super().__init__(str(error))
        self.error = error
        self.retry_after = retry_after


DEFAULT_TIMEOUT = 120.0
DEFAULT_ATTEMPTS = 3
MAX_ATTEMPTS = 6
DEFAULT_BACKOFF = 1.0
MAX_BACKOFF = 20.0


def provider_timeout() -> float:
    """Per-call timeout in seconds (`COOPAGENTS_PROVIDER_TIMEOUT`)."""
    try:
        value = float(os.environ.get("COOPAGENTS_PROVIDER_TIMEOUT", ""))
    except ValueError:
        return DEFAULT_TIMEOUT
    return value if value > 0 else DEFAULT_TIMEOUT


def provider_attempts() -> int:
    """Calls per model request (`COOPAGENTS_PROVIDER_ATTEMPTS`, 1-6)."""
    try:
        value = int(os.environ.get("COOPAGENTS_PROVIDER_ATTEMPTS", ""))
    except ValueError:
        return DEFAULT_ATTEMPTS
    return max(1, min(MAX_ATTEMPTS, value))


def provider_backoff() -> float:
    """First retry delay in seconds; doubles per attempt (`COOPAGENTS_PROVIDER_BACKOFF`)."""
    try:
        value = float(os.environ.get("COOPAGENTS_PROVIDER_BACKOFF", ""))
    except ValueError:
        return DEFAULT_BACKOFF
    return max(0.0, min(MAX_BACKOFF, value))


def _retry_after(value) -> float | None:
    """Seconds a `Retry-After` header asks for: delta-seconds or an HTTP date."""
    text = str(value or "").strip()
    if not text:
        return None
    try:
        return max(0.0, float(text))
    except ValueError:
        pass
    try:
        when = email.utils.parsedate_to_datetime(text)
    except (TypeError, ValueError):
        return None
    if when is None:
        return None
    if when.tzinfo is None:
        when = when.replace(tzinfo=datetime.timezone.utc)
    now = datetime.datetime.now(datetime.timezone.utc)
    return max(0.0, (when - now).total_seconds())


# A retry notice belongs to the thread making the call, so task threads that
# share a cached provider cannot swap each other's listeners.
_RETRY_LISTENER = threading.local()


@contextlib.contextmanager
def retry_listener(callback):
    """Send retry notices raised in this thread to `callback` while active."""
    previous = getattr(_RETRY_LISTENER, "callback", None)
    _RETRY_LISTENER.callback = callback
    try:
        yield
    finally:
        _RETRY_LISTENER.callback = previous


def notify_retry(*, agent_id: str, attempt: int, next_attempt: int,
                 delay: float, error, source: str = "backoff") -> None:
    """Announce a backoff before sleeping, so a waiting call does not look hung.

    `source` says where the delay came from: "retry_after" when the endpoint's
    `Retry-After` header set it, "backoff" for the computed exponential wait.
    """
    callback = getattr(_RETRY_LISTENER, "callback", None)
    if callback is None:
        return
    try:
        callback({
            "agent": agent_id,
            "attempt": attempt,
            "next_attempt": next_attempt,
            "delay": delay,
            "error": str(error),
            "source": source,
        })
    except Exception:  # a broken listener must not break the call
        pass


# Token usage belongs to the thread making the call, like retry notices, so a
# cached provider shared by task threads cannot bill another task's tokens.
_USAGE_LISTENER = threading.local()


@contextlib.contextmanager
def usage_listener(callback):
    """Send token usage from this thread's model calls to `callback`."""
    previous = getattr(_USAGE_LISTENER, "callback", None)
    _USAGE_LISTENER.callback = callback
    try:
        yield
    finally:
        _USAGE_LISTENER.callback = previous


def _token_count(value) -> int:
    try:
        return max(0, int(value))
    except (TypeError, ValueError):
        return 0


def notify_usage(*, agent_id: str, model: str, usage) -> None:
    """Report what one model call consumed, when the endpoint reports usage.

    An endpoint that omits `usage` reports nothing: the call is still counted,
    but its tokens are unknown rather than guessed.
    """
    callback = getattr(_USAGE_LISTENER, "callback", None)
    if callback is None or not isinstance(usage, dict):
        return
    prompt = _token_count(usage.get("prompt_tokens"))
    completion = _token_count(usage.get("completion_tokens"))
    total = _token_count(usage.get("total_tokens")) or prompt + completion
    if not (prompt or completion or total):
        return
    try:
        callback({
            "agent": agent_id,
            "model": model,
            "prompt_tokens": prompt,
            "completion_tokens": completion,
            "total_tokens": total,
        })
    except Exception:  # a broken listener must not break the call
        pass


# Live token output also belongs to the calling thread, so two task threads
# sharing one provider never interleave their streamed text.
_STREAM_LISTENER = threading.local()


@contextlib.contextmanager
def stream_listener(callback):
    """Send streamed model deltas from this thread's calls to `callback`."""
    previous = getattr(_STREAM_LISTENER, "callback", None)
    _STREAM_LISTENER.callback = callback
    try:
        yield
    finally:
        _STREAM_LISTENER.callback = previous


def streaming_active() -> bool:
    return getattr(_STREAM_LISTENER, "callback", None) is not None


def notify_token(*, agent_id: str, delta: str) -> None:
    """Report one piece of a model answer as it arrives."""
    callback = getattr(_STREAM_LISTENER, "callback", None)
    if callback is None or not delta:
        return
    try:
        callback({"agent": agent_id, "delta": delta})
    except Exception:  # a broken listener must not break the call
        pass


ROLE_SYSTEM = {
    "planner": (
        "You are the lead planner of a team of cooperating AI agents. The team "
        "must agree on a plan before anything is built. Keep the user's actual "
        "request and their constraints in front of you at all times."
    ),
    "researcher": (
        "You are the research agent. Gather the facts, constraints and prior "
        "art the plan needs, and check that the proposal answers what the user "
        "asked for. Name your assumptions."
    ),
    "builder": (
        "You are the builder agent. Produce the actual deliverable: code, "
        "configuration, text or a data structure, complete enough to be used. "
        "State what you assume."
    ),
    "critic": (
        "You are the strict review agent. Judge outputs against the user's "
        "task, not against what the team would prefer to build."
    ),
}


def _short(text: str, limit: int = 120) -> str:
    text = " ".join(str(text or "").split())
    return text if len(text) <= limit else text[: limit - 1].rstrip() + "…"


def _section(text: str, marker: str) -> str:
    if marker not in text:
        return ""
    rest = text.split(marker, 1)[1]
    return rest.split("\n\n", 1)[0].strip()


JSON_BLOCK = re.compile(r"```(?:json)?\s*(\{.*?\})\s*```", re.DOTALL)


def split_actions(text: str) -> tuple[str, list[dict]]:
    """Separate an agent's prose from the JSON block listing its tool actions."""
    text = str(text or "")
    for raw in reversed(JSON_BLOCK.findall(text)):
        try:
            data = json.loads(raw)
        except ValueError:
            continue
        if not isinstance(data, dict):
            continue
        actions: list[dict] = []
        for item in data.get("reads") or []:
            path = item.get("path") if isinstance(item, dict) else item
            if isinstance(path, str) and path.strip():
                actions.append({"tool": "read_file", "path": path.strip()})
        for item in data.get("files") or []:
            if isinstance(item, dict) and item.get("path"):
                actions.append({
                    "tool": "write_file",
                    "path": str(item["path"]),
                    "content": str(item.get("content") or ""),
                })
        for command in data.get("commands") or []:
            if isinstance(command, list) and command:
                actions.append({
                    "tool": "run",
                    "argv": [str(part) for part in command],
                    "timeout": data.get("timeout") or 60,
                })
        body = JSON_BLOCK.sub("", text).strip() or text.strip()
        return body, actions[:40]
    return text.strip(), []


MAX_CHECKS = 3


def _checks_from(data: dict) -> list[dict]:
    """Normalise a plan's `checks` block into argv lists."""
    checks: list[dict] = []
    for command in data.get("checks") or []:
        argv = command
        timeout = data.get("timeout") or 60
        if isinstance(command, dict):
            argv = command.get("argv") or command.get("command")
            timeout = command.get("timeout") or timeout
        if (
            isinstance(argv, list)
            and argv
            and all(isinstance(part, str) and part.strip() for part in argv)
        ):
            checks.append({"argv": list(argv), "timeout": timeout})
        if len(checks) >= MAX_CHECKS:
            break
    return checks


def split_checks(text: str) -> tuple[str, list[dict]]:
    """Separate a plan's prose from the check commands it has to pass.

    The plan carries `{"checks": [["python", "-m", "pytest"]]}`: those
    commands must exit 0 in the task workspace or the task is not done.
    """
    text = str(text or "")
    chosen = None
    checks: list[dict] = []
    for match in JSON_BLOCK.finditer(text):
        try:
            data = json.loads(match.group(1))
        except ValueError:
            continue
        if not isinstance(data, dict) or not isinstance(data.get("checks"), list):
            continue
        parsed = _checks_from(data)
        if parsed:
            chosen, checks = match, parsed
    if chosen is None:
        return text, []
    prose = (text[: chosen.start()] + text[chosen.end():]).strip()
    return prose, checks


def describe_check(record: dict) -> str:
    """One result-panel line for a plan check: what ran and how it ended."""
    argv = " ".join(str(part) for part in record.get("argv") or [])
    if record.get("ok"):
        return f"passed  `{argv}` (exit 0, {record.get('duration_ms', 0)} ms)"
    if record.get("timed_out"):
        return f"FAILED  `{argv}` (timed out)"
    return f"FAILED  `{argv}` (exit {record.get('exit_code')})"


def describe_records(records) -> str:
    """What the sandbox actually did, for a reviewer to judge."""
    lines: list[str] = []
    for record in records or []:
        kind = record.get("kind")
        if kind == "write":
            if record.get("ok"):
                lines.append(
                    f"- wrote {record.get('path')} ({record.get('bytes', 0)} bytes)"
                )
            else:
                lines.append(
                    f"- write FAILED {record.get('path')}: {record.get('error')}"
                )
            continue
        if kind == "read":
            if record.get("ok"):
                lines.append(
                    f"- read {record.get('path')} ({record.get('bytes', 0)} bytes)"
                )
            else:
                lines.append(
                    f"- read FAILED {record.get('path')}: {record.get('error')}"
                )
            continue
        argv = " ".join(str(part) for part in record.get("argv") or [])
        note = ", timed out" if record.get("timed_out") else ""
        lines.append(
            f"- ran `{argv}` (exit {record.get('exit_code')}{note}, "
            f"{record.get('duration_ms', 0)} ms)"
        )
        for stream in ("stdout", "stderr"):
            text = " ".join(str(record.get(stream) or "").split())
            if text:
                lines.append(f"  {stream}: {text[:400]}")
        if record.get("error"):
            lines.append(f"  error: {record.get('error')}")
    return "\n".join(lines) if lines else "(nothing ran in the workspace)"


def _parse_steps(text: str) -> list[str]:
    steps: list[str] = []
    for raw in str(text or "").splitlines():
        line = raw.strip()
        line = re.sub(r"^(?:[-*•]|\d+[.)])\s*", "", line).strip()
        line = line.strip("*_ ").strip()
        if not line or len(line) < 4:
            continue
        if line.lower().startswith(("here", "sure", "these", "the plan", "steps:")):
            continue
        steps.append(line)
    return steps[:6]


class Provider:
    """Turns a role + task into text. Subclasses only implement complete()."""

    kind = "base"

    def complete(self, agent: AgentConfig, system: str, user: str, kind: str = "work") -> str:
        raise NotImplementedError

    # ------------------------------------------------------------ pipeline
    def propose(
        self,
        agent: AgentConfig,
        prompt: str,
        roster: list[dict],
        feedback: str = "",
        round_no: int = 1,
    ) -> list[dict]:
        team = "\n".join(f"- {r['id']} ({r['role']})" for r in roster)
        parts = [
            f"TASK:\n{prompt}",
            f"TEAM:\n{team}",
        ]
        if feedback:
            parts.append(
                "YOUR TEAMMATE'S OBJECTIONS TO THE PREVIOUS PROPOSAL:\n" + feedback
            )
        parts.append(
            f"Write round {round_no} of the plan as 3 to 5 numbered steps that "
            "deliver exactly what the task asks for. One step per line."
        )
        parts.append(
            "If the plan can be proved by a command, end with one fenced json "
            'block like {"checks": [["python", "-m", "pytest"]]}. Each check '
            "runs inside the task workspace and must exit 0 or the task fails. "
            "Only include checks that prove the task is really done."
        )
        text = self.complete(agent, ROLE_SYSTEM["planner"], "\n\n".join(parts), "propose")
        prose, checks = split_checks(text)
        titles = _parse_steps(prose)
        if not titles:
            titles = [f"Produce the result for: {_short(prompt, 100)}"]
        steps = [{"id": f"s{i + 1}", "title": title} for i, title in enumerate(titles)]
        if checks:
            steps[-1]["checks"] = checks
        return steps

    def vote(
        self, voter: AgentConfig, prompt: str, proposal_text: str, round_no: int = 1,
        context: str = "",
    ) -> dict:
        system = (
            "You are part of a team that must agree unanimously before anything "
            "is built. Judge whether this proposal delivers what the user asked "
            "for, and weigh the objections your teammates have already raised in "
            "the room instead of voting as if you were alone. Answer on two "
            "lines: first exactly 'VOTE: APPROVE' or 'VOTE: REJECT', then one or "
            "two sentences of reasoning."
        )
        parts = [
            f"USER TASK:\n{prompt}",
            f"PROPOSAL (round {round_no}):\n{proposal_text}",
        ]
        if context:
            parts.append("THE ROOM (your teammates' messages and votes):\n" + context)
        parts.append("Does the team build this, or does it need another round?")
        user = "\n\n".join(parts)
        text = str(self.complete(voter, system, user, "vote") or "").strip()
        hit = re.search(r"VOTE\s*[:=]\s*(APPROVE|REJECT)", text, re.IGNORECASE)
        if not hit:
            # A reply without a vote line is not consent: counting it as approve
            # would let a build through on a garbled answer, and guessing reject
            # would hide a broken model behind a normal-looking objection.
            excerpt = _short(" ".join(text.split()), 80) or "(empty reply)"
            raise ProviderError(
                f"agent {voter.id} sent no VOTE: APPROVE/REJECT line, so the "
                f"reply is not a vote: {excerpt}"
            )
        return {"decision": hit.group(1).lower(), "comment": text}

    def implement(
        self,
        agent: AgentConfig,
        prompt: str,
        plan_text: str,
        step: dict,
        context: str = "",
        feedback: str = "",
    ) -> dict:
        system = ROLE_SYSTEM.get(agent.role, ROLE_SYSTEM["builder"])
        parts = [
            f"USER TASK:\n{prompt}",
            f"AGREED PLAN:\n{plan_text}",
            f"YOUR STEP:\n{step.get('title', '')}",
            "ROOM SO FAR (teammates' results, votes and reviews):\n"
            f"{context or '(none yet)'}",
        ]
        if feedback:
            parts.append(f"THE REVIEWER ASKED FOR THIS FIX:\n{feedback}")
        parts.append(
            "Implement your step now. Produce the real deliverable, not a summary. "
            "Then append one fenced json block with the workspace files to read, "
            "the files to write and the commands to run, for example: "
            '{"reads": ["src/main.py"], '
            '"files": [{"path": "src/main.py", "content": "..."}], '
            '"commands": [["python", "-m", "pytest"]]}. '
            "Use relative paths only. A human must approve the list before it runs."
        )
        text = str(self.complete(agent, system, "\n\n".join(parts), "implement") or "")
        if not text.strip():
            raise ProviderError(f"agent {agent.id} returned an empty implementation")
        body, actions = split_actions(text)
        return {"text": body, "actions": actions}

    def review(
        self, reviewer: AgentConfig, prompt: str, step: dict, output: str,
        records: list[dict] | None = None,
    ) -> dict:
        system = (
            "You are the strict review agent. Compare the output with the user's "
            "task and the agreed step, and check it against what actually ran in "
            "the sandbox: a non-zero exit, stderr, a failed write or a missing "
            "file is a defect, not a detail. Start with ACCEPT or REVISE, then a "
            "score from 0 to 1, then concrete feedback."
        )
        user = (
            f"USER TASK:\n{prompt}\n\n"
            f"STEP:\n{step.get('title', '')}\n\n"
            "SANDBOX RESULTS (what actually ran in the task workspace):\n"
            f"{describe_records(records)}\n\n"
            f"OUTPUT TO REVIEW:\n{output}\n\n"
            "Start with ACCEPT or REVISE, then a score 0-1, then feedback."
        )
        text = str(self.complete(reviewer, system, user, "review") or "").strip()
        upper = text.upper()
        verdict = "revise" if "REVISE" in upper and "ACCEPT" not in upper else "accept"
        score = None
        hit = re.search(r"score\s*[:=]?\s*([01](?:\.\d+)?)", text, re.IGNORECASE)
        if hit:
            try:
                score = max(0.0, min(1.0, float(hit.group(1))))
            except ValueError:
                score = None
        return {"verdict": verdict, "score": score, "feedback": text}

    def synthesize(self, lead: AgentConfig, prompt: str, outputs: list[dict]) -> dict:
        body = "\n\n".join(
            f"### {o['agent']} ({o['role']}) — {o['step']}\n{o['text']}"
            for o in outputs
        )
        system = (
            "You are the lead agent. Merge the agreed, implemented work into one "
            "final answer for the user. Keep it concrete and leave out chatter."
        )
        user = f"USER TASK:\n{prompt}\n\nIMPLEMENTED WORK:\n{body}\n\nFinal answer:"
        text = str(self.complete(lead, system, user, "synthesize") or "").strip()
        if not text:
            raise ProviderError("the lead agent returned an empty synthesis")
        return {"text": text}


class LocalProvider(Provider):
    """Offline, deterministic stand-in so the whole pipeline runs with no keys.

    It performs no network calls and makes no factual claims; it exists to
    exercise the deliberation, the API traffic and the build gate end to end.
    """

    kind = "local"

    def complete(self, agent: AgentConfig, system: str, user: str, kind: str = "work") -> str:
        text = self._compose(agent, system, user, kind)
        # No network to stream from, so show the same answer in readable pieces.
        for start in range(0, len(text), 24):
            notify_token(agent_id=agent.id, delta=text[start:start + 24])
        return text

    def implement(
        self,
        agent: AgentConfig,
        prompt: str,
        plan_text: str,
        step: dict,
        context: str = "",
        feedback: str = "",
    ) -> dict:
        """Offline deliverable: the prose plus one real file in the workspace."""
        parts = [f"USER TASK:\n{prompt}", f"AGREED PLAN:\n{plan_text}",
                 f"YOUR STEP:\n{step.get('title', '')}"]
        if feedback:
            parts.append(f"THE REVIEWER ASKED FOR THIS FIX:\n{feedback}")
        parts.append("Implement your step now.")
        text = self.complete(
            agent, ROLE_SYSTEM.get(agent.role, ROLE_SYSTEM["builder"]),
            "\n\n".join(parts), "implement",
        )
        step_id = step.get("id") or "step"
        path = f"notes/{step_id}-{agent.id}.md"
        content = f"# {step.get('title', '')}\n\n{text}\n"
        return {"text": text, "actions": [
            {"tool": "write_file", "path": path, "content": content}
        ]}

    def _compose(self, agent: AgentConfig, system: str, user: str, kind: str = "work") -> str:
        task = _section(user, "TASK:") or _section(user, "USER TASK:") or _short(user, 200)
        step = _section(user, "STEP:") or _section(user, "YOUR STEP:")

        if kind in ("plan", "propose"):
            words = [w for w in re.findall(r"[A-Za-z][A-Za-z0-9_-]{3,}", task)][:3]
            focus = " / ".join(words) or "the deliverable"
            steps = [
                f"Confirm what the user asked for and the success checks for {focus}",
                f"Produce the {agent.role} contribution for {focus}",
                "Verify the result against the user's request and package it",
            ]
            return "\n".join(f"{i + 1}. {s}" for i, s in enumerate(steps))

        if kind == "vote":
            return (
                "VOTE: APPROVE\n"
                "The plan covers the user's request and each step has an owner; "
                "nothing extra is being built."
            )

        if kind == "review":
            return (
                "ACCEPT score 0.82\n"
                "The output addresses the agreed step, names its assumptions and "
                "is concrete enough to use. No blocking issues."
            )

        if kind == "implement":
            return (
                f"{agent.name} ({agent.role}) implemented: {step or _short(task, 100)}\n\n"
                "Deliverable:\n"
                f"- Inputs: what the step needs, and where it comes from\n"
                f"- Result: the concrete artifact for \"{_short(step or task, 90)}\"\n"
                "- Notes: produced by the offline local provider; configure a model "
                "key on this agent to get real model work"
            )

        if kind == "synthesize":
            return (
                f"Result for: {_short(task, 180)}\n\n"
                f"{agent.name} merged the implemented, agreed work of the team. "
                "The full deliverables are recorded with this task.\n\n"
                "Note: this run used the offline local provider."
            )

        return (
            f"{agent.name} ({agent.role}) — {step or 'working the task'}\n\n"
            f"Goal: {_short(task, 180)}\n\n"
            "Assumptions: local offline provider, no external data was fetched."
        )


class OpenAICompatibleProvider(Provider):
    """Any OpenAI-compatible chat-completions endpoint (cloud or game server)."""

    kind = "openai"

    def __init__(
        self,
        agent: AgentConfig,
        *,
        timeout: float | None = None,
        attempts: int | None = None,
        backoff: float | None = None,
        sleep=None,
    ):
        if not agent.provider_key:
            raise ProviderError(
                f"agent {agent.id} has no provider key; set it before using "
                "the openai provider"
            )
        self.agent = agent
        self.base_url = (
            agent.base_url or default_base_url(agent.provider) or "https://api.openai.com/v1"
        ).rstrip("/")
        self.model = agent.model
        # AgentConfig defaults to the local model, so treat it as "unset" for
        # a cloud provider rather than asking OpenAI for "local-v1".
        if not self.model or (agent.provider != "local" and self.model == "local-v1"):
            self.model = default_model(agent.provider)
        self.key = agent.provider_key
        self.timeout = float(timeout) if timeout is not None else provider_timeout()
        self.attempts = (
            max(1, min(MAX_ATTEMPTS, int(attempts)))
            if attempts is not None
            else provider_attempts()
        )
        self.backoff = max(0.0, float(backoff)) if backoff is not None else provider_backoff()
        self.sleep = sleep or time.sleep

    def complete(self, agent: AgentConfig, system: str, user: str, kind: str = "work") -> str:
        messages = [
            {"role": "system", "content": system},
            {"role": "user", "content": user},
        ]
        samplings = [self._sampling()]
        if samplings[0]:
            # One shot without sampling parameters: an unknown model id, or a
            # router that picks its own model, can still refuse temperature.
            samplings.append({})
        last: ProviderError | None = None
        for sampling in samplings:
            try:
                return self._complete_once(agent, messages, sampling)
            except _SamplingRejected as exc:
                last = exc.error
        raise last or ProviderError(f"{agent.id}: model endpoint rejected the request")

    def _complete_once(self, agent: AgentConfig, messages: list[dict],
                       sampling: dict) -> str:
        if streaming_active():
            try:
                return self._stream_completion(agent, messages, sampling)
            except _StreamingUnsupported:
                # The gateway rejected stream mode before answering; ask once
                # for a normal completion instead of failing the task.
                pass
        payload = {"model": self.model, "messages": messages, **sampling}
        raw = self._post_with_retries(self._request_for(payload))
        return self._parse_completion(agent, raw)

    def _sampling(self) -> dict:
        """Sampling knobs this model accepts.

        Chat Completions rejects temperature on OpenAI's reasoning models: the
        gpt-5 (mini/nano/pro) and o-series reject it at every effort, and
        gpt-5.1+/gpt-6 accept it only at reasoning effort "none", which this
        client never asks for. The model id is free text and may carry a gateway
        prefix ("openai/gpt-6-luna"), so match the last path segment.
        """
        name = str(self.model or "").strip().lower().rsplit("/", 1)[-1]
        if name.startswith(("gpt-5", "gpt-6", "chatgpt-5")):
            return {}
        if name.split("-", 1)[0] in ("o1", "o3", "o4"):
            return {}
        return {"temperature": 0.3}

    def _request_for(self, payload: dict) -> urllib.request.Request:
        data = json.dumps(payload).encode("utf-8")
        return urllib.request.Request(
            f"{self.base_url}/chat/completions",
            data=data,
            method="POST",
            headers={
                "Content-Type": "application/json",
                "Authorization": f"Bearer {self.key}",
                "Accept": "application/json, text/event-stream",
                "User-Agent": USER_AGENT,
            },
        )

    def _parse_completion(self, agent: AgentConfig, raw: bytes) -> str:
        try:
            body = json.loads(raw)
            content = body["choices"][0]["message"]["content"]
        except (ValueError, KeyError, IndexError, TypeError) as exc:
            raise ProviderError(f"{agent.id}: unexpected model response") from exc
        if not str(content or "").strip():
            raise ProviderError(f"{agent.id}: model returned an empty answer")
        notify_usage(agent_id=agent.id, model=self.model, usage=body.get("usage"))
        return str(content)

    def _stream_completion(self, agent: AgentConfig, messages: list[dict],
                           sampling: dict) -> str:
        """Read the endpoint's SSE deltas, announcing each piece as it arrives."""
        payload = {
            "model": self.model,
            "messages": messages,
            **sampling,
            "stream": True,
            "stream_options": {"include_usage": True},
        }
        request = self._request_for(payload)
        emitted = False
        last: ProviderError | None = None
        for attempt in range(1, self.attempts + 1):
            try:
                chunks: list[str] = []
                usage = None
                with urllib.request.urlopen(request, timeout=self.timeout) as response:
                    content_type = str(response.headers.get("Content-Type") or "")
                    if "text/event-stream" not in content_type.lower():
                        # Some gateways ignore `stream`; read the plain answer.
                        return self._parse_completion(agent, response.read())
                    for raw_line in response:
                        line = raw_line.decode("utf-8", "replace").strip()
                        if not line or line.startswith(":"):
                            continue
                        if not line.startswith("data:"):
                            continue
                        data = line[5:].strip()
                        if data == "[DONE]":
                            break
                        try:
                            frame = json.loads(data)
                        except ValueError:
                            continue
                        if isinstance(frame, dict) and frame.get("usage"):
                            usage = frame["usage"]
                        for choice in (frame.get("choices") or []):
                            delta = (choice.get("delta") or {}).get("content")
                            if not isinstance(delta, str) or not delta:
                                continue
                            chunks.append(delta)
                            emitted = True
                            notify_token(agent_id=agent.id, delta=delta)
                text = "".join(chunks)
                if not text.strip():
                    raise ProviderError(f"{agent.id}: model returned an empty answer")
                notify_usage(agent_id=agent.id, model=self.model, usage=usage)
                return text
            except urllib.error.HTTPError as exc:
                detail = exc.read()[:400].decode("utf-8", "replace")
                code = exc.code
                exc.close()
                error = _http_error(agent, code, detail, self.model)
                if code == 400 and not emitted and _rejects_sampling(detail):
                    raise _SamplingRejected(error) from exc
                if code in (400, 404, 415, 422) and not emitted:
                    raise _StreamingUnsupported(detail)
                if (code == 429 or code >= 500) and not emitted and attempt < self.attempts:
                    last = error
                    delay = min(MAX_BACKOFF, self.backoff * (2 ** (attempt - 1)))
                    notify_retry(agent_id=agent.id, attempt=attempt,
                                 next_attempt=attempt + 1, delay=delay, error=error)
                    if delay:
                        self.sleep(delay)
                    continue
                raise error from exc
            except (urllib.error.URLError, OSError) as exc:
                error = ProviderError(
                    f"{agent.id}: model endpoint unreachable: {exc}",
                    hint=provider_hint(None), detail=str(exc),
                )
                if not emitted and attempt < self.attempts:
                    last = error
                    delay = min(MAX_BACKOFF, self.backoff * (2 ** (attempt - 1)))
                    notify_retry(agent_id=agent.id, attempt=attempt,
                                 next_attempt=attempt + 1, delay=delay, error=error)
                    if delay:
                        self.sleep(delay)
                    continue
                raise error from exc
        raise ProviderError(f"{last} (after {self.attempts} attempt(s))")

    # ---------------------------------------------------------- transport
    def _post_with_retries(self, request: urllib.request.Request) -> bytes:
        """Retry 429/5xx/network failures with exponential backoff, then give up."""
        last: ProviderError | None = None
        for attempt in range(1, self.attempts + 1):
            try:
                return self._post(request)
            except _Transient as exc:
                last = exc.error
                if attempt >= self.attempts:
                    break
                delay = min(MAX_BACKOFF, self.backoff * (2 ** (attempt - 1)))
                source = "backoff"
                if exc.retry_after is not None:
                    delay = min(MAX_BACKOFF, exc.retry_after)
                    source = "retry_after"
                notify_retry(
                    agent_id=self.agent.id,
                    attempt=attempt,
                    next_attempt=attempt + 1,
                    delay=delay,
                    error=last,
                    source=source,
                )
                if delay:
                    self.sleep(delay)
        raise ProviderError(f"{last} (after {self.attempts} attempt(s))")

    def _post(self, request: urllib.request.Request) -> bytes:
        try:
            with urllib.request.urlopen(request, timeout=self.timeout) as response:
                return response.read()
        except urllib.error.HTTPError as exc:
            detail = exc.read()[:400].decode("utf-8", "replace")
            code = exc.code
            retry_after = (
                _retry_after(exc.headers.get("Retry-After"))
                if code == 429 or code >= 500
                else None
            )
            exc.close()
            error = _http_error(self.agent, code, detail, self.model)
            if code == 400 and _rejects_sampling(detail):
                raise _SamplingRejected(error) from exc
            if code == 429 or code >= 500:
                raise _Transient(error, retry_after) from exc
            raise error from exc
        except (urllib.error.URLError, OSError) as exc:
            raise _Transient(
                ProviderError(
                    f"{self.agent.id}: model endpoint unreachable: {exc}",
                    hint=provider_hint(None), detail=str(exc),
                )
            ) from exc


def models_for(agent: AgentConfig, timeout: float | None = None) -> list[str]:
    """The model ids this provider offers (`GET {base}/models`).

    A connected provider should show what it can run instead of asking the
    user to type a model id from memory.
    """
    if agent.provider == "local":
        return [default_model("local")]
    base = (agent.base_url or default_base_url(agent.provider) or "").rstrip("/")
    if not base:
        raise ProviderError("set the provider's base URL first")
    if not agent.provider_key:
        raise ProviderError(f"agent {agent.id} has no provider key")
    request = urllib.request.Request(
        f"{base}/models",
        headers={
            "Accept": "application/json",
            "Authorization": f"Bearer {agent.provider_key}",
            "User-Agent": USER_AGENT,
        },
    )
    try:
        with urllib.request.urlopen(
            request, timeout=timeout or provider_timeout()
        ) as response:
            raw = response.read()
    except urllib.error.HTTPError as exc:
        code = exc.code
        detail = exc.read()[:300].decode("utf-8", "replace")
        exc.close()
        raise _http_error(agent, code, detail, "", source="model list") from exc
    except (urllib.error.URLError, OSError) as exc:
        raise ProviderError(f"{base} is unreachable: {exc}",
                            hint=provider_hint(None), detail=str(exc)) from exc
    try:
        body = json.loads(raw)
    except ValueError as exc:
        raise ProviderError("unexpected model list response") from exc
    items = body.get("data") if isinstance(body, dict) else body
    ids = []
    for item in items or []:
        value = item.get("id") or item.get("name") if isinstance(item, dict) else item
        if isinstance(value, str) and value.strip():
            ids.append(value.strip())
    models = sorted(set(ids))
    if not models:
        raise ProviderError("the endpoint returned no models")
    return models


_CACHE: dict[tuple, Provider] = {}
_CACHE_LOCK = threading.Lock()


def provider_for(agent: AgentConfig) -> Provider:
    key = (agent.provider, agent.base_url, agent.model, agent.id, agent.provider_key)
    with _CACHE_LOCK:
        provider = _CACHE.get(key)
        if provider is None:
            # Every provider except the offline stand-in speaks the OpenAI
            # chat-completions protocol, so new gateways need no new class.
            if agent.provider == "local":
                provider = LocalProvider()
            else:
                provider = OpenAICompatibleProvider(agent)
            _CACHE[key] = provider
        return provider
