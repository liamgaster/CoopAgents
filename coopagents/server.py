"""The API framework: tasks, the agent room, votes, builds and delivery.

Runs on 127.0.0.1 for the desktop window, or bound to a game server / cloud host.
Only the standard library is used, so it starts on any Python 3.10+ box.
"""

from __future__ import annotations

import json
import os
import re
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

from .bus import EventBus
from .connections import SERVICES, Connection, probe, service_for, store_for
from .config import (
    PROVIDERS, ROLES, VERSION, AgentConfig, Registry, Settings, connectable_providers,
    default_base_url, default_model,
    new_id, utc_now,
)
from .gameserver import GameServerLink, post_json
from .harness import Cancelled, Orchestrator
from .project import ProjectError, prepare_project
from .providers import models_for, provider_for
from .store import Store
from .update import UpdateError, cached as cached_update, install as install_update
from .webui import PAGE as WEB_UI_PAGE

TERMINAL = {"done", "failed", "cancelled", "no_consensus", "rejected"}
MAX_BODY = 5 * 1024 * 1024
ENDPOINT_FILE = "endpoint.json"


def read_endpoint(data_dir: Path) -> dict | None:
    """Where the server that owns `data_dir` listens, if it recorded it.

    A second window that finds the directory locked uses this to attach to the
    running server instead of refusing to start.
    """
    try:
        info = json.loads((data_dir / ENDPOINT_FILE).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(info, dict):
        return None
    url = str(info.get("url") or "").strip()
    if not url:
        return None
    return {"url": url, "pid": info.get("pid")}


class ApiError(Exception):
    def __init__(self, status: int, code: str, message: str):
        super().__init__(message)
        self.status = status
        self.code = code
        self.message = message


def manifest_for(task: dict) -> dict:
    result = task.get("result") or {}
    return {
        "kind": "coopagents.build",
        "version": VERSION,
        "created_at": utc_now(),
        "build": {
            "id": task["id"],
            "name": task.get("name") or "",
            "target": task.get("target") or "",
            "status": task.get("status"),
            "consensus": task.get("consensus"),
        },
        "summary": result.get("summary", ""),
        "plan": result.get("plan", ""),
        "implementations": result.get("implementations", []),
        "checks": result.get("checks", []),
        "payload": task.get("payload") or {},
        "environment": {
            "agents": task.get("agents") or [],
            "target": task.get("target") or "",
        },
    }


def _preview_agent(body: dict, base: AgentConfig | None = None) -> AgentConfig:
    """Build the config a test should run, optionally on top of a saved agent."""
    provider = str(body.get("provider") or (base.provider if base else "local"))
    if provider not in PROVIDERS:
        raise ApiError(400, "bad_request", f"provider must be one of {', '.join(PROVIDERS)}")
    role = str(body.get("role") or (base.role if base else "builder"))
    if role not in ROLES:
        raise ApiError(400, "bad_request", f"role must be one of {', '.join(ROLES)}")
    model = str(body.get("model") or (base.model if base else "")) or default_model(
        provider
    )
    base_url = body.get("base_url")
    if base_url is None:
        base_url = base.base_url if base else ""
    key = str(body.get("provider_key") or "").strip()
    return AgentConfig(
        id=base.id if base else "preview",
        name=str(body.get("name") or (base.name if base else "Preview")),
        role=role,
        provider=provider,
        model=model,
        base_url=str(base_url).strip(),
        provider_key=key or (base.provider_key if base else ""),
        enabled=bool(base.enabled) if base else True,
    )


class RuntimeLocked(RuntimeError):
    """Another server process already owns this data directory."""


class DataDirLock:
    """An exclusive OS-level lock on the data directory.

    Startup recovery fails every non-terminal task, so a second server pointed at
    the same directory would fail tasks the first one is still running. The lock
    is held for the runtime's lifetime and dropped by the OS if the process dies.
    """

    def __init__(self, path: Path):
        self.path = path
        self._handle = None

    def acquire(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        handle = open(self.path, "a+b")
        try:
            # Windows locks a byte range, so the file has to hold that byte
            handle.seek(0, os.SEEK_END)
            if handle.tell() == 0:
                handle.write(b"\0")
                handle.flush()
            handle.seek(0)
            if os.name == "nt":
                import msvcrt

                msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl

                fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            handle.close()
            raise RuntimeLocked(
                f"another CoopAgents server is already using {self.path.parent} "
                f"(lock file {self.path}); stop it before starting a second one"
            ) from exc
        self._handle = handle

    def release(self) -> None:
        handle, self._handle = self._handle, None
        if handle is None:
            return
        try:
            handle.seek(0)
            if os.name == "nt":
                import msvcrt

                msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                import fcntl

                fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
        except OSError:
            pass
        finally:
            handle.close()


class Runtime:
    def __init__(self, settings: Settings):
        settings.data_dir.mkdir(parents=True, exist_ok=True)
        self.settings = settings
        self.lock = DataDirLock(settings.data_dir / "runtime.lock")
        self.lock.acquire()
        try:
            self._claim(settings)
        except BaseException:
            self.lock.release()
            raise

    def _claim(self, settings: Settings) -> None:
        """Open the now-owned data directory and recover from the previous run."""
        self.registry = Registry(settings.data_dir / "registry.json")
        self.store = Store(settings.data_dir / "state.db")
        self.bus = EventBus()
        self.link = GameServerLink(
            settings.game_server_url, settings.game_server_key, settings.game_server_name
        )
        self.pool = ThreadPoolExecutor(
            max_workers=max(2, settings.max_workers + 1), thread_name_prefix="coop"
        )
        self.base_url = ""
        self._endpoint_written = False
        self._cancels: dict[str, threading.Event] = {}
        self._lock = threading.Lock()
        # Resumed tasks talk to the team over HTTP, so they wait until the
        # listener has an address to hand the orchestrator.
        self._pending_resume: list[str] = []
        self.resumed_tasks = 0
        self.recovered_tasks = self.recover_stale_tasks()
        if self.recovered_tasks:
            noun = "task" if self.recovered_tasks == 1 else "tasks"
            print(
                f"recovered {self.recovered_tasks} stranded {noun} from the "
                f"previous run (marked failed; nothing is running)"
            )
        if self.resumed_tasks:
            noun = "task" if self.resumed_tasks == 1 else "tasks"
            print(
                f"resuming {self.resumed_tasks} checkpointed {noun} from the "
                f"previous run (from their last saved step)"
            )

    def close(self) -> None:
        self.pool.shutdown(wait=False, cancel_futures=True)
        self._forget_endpoint()
        # Running turns may outlive this call; a new instance would fail them on
        # startup, which is the same outcome as a crash. Stop this one first.
        self.lock.release()

    def record_endpoint(self, url: str) -> None:
        """Publish our URL so a second GUI can attach instead of dead-ending."""
        self.base_url = url
        try:
            (self.settings.data_dir / ENDPOINT_FILE).write_text(
                json.dumps({"url": url, "pid": os.getpid()}), encoding="utf-8"
            )
        except OSError:
            return
        self._endpoint_written = True
        pending, self._pending_resume = self._pending_resume, []
        for task_id in pending:
            self.pool.submit(self.run_task, task_id)

    def _forget_endpoint(self) -> None:
        if not self._endpoint_written:
            return
        self._endpoint_written = False
        try:
            (self.settings.data_dir / ENDPOINT_FILE).unlink()
        except OSError:
            pass

    def recover_stale_tasks(self) -> int:
        """Take over the directory: resume checkpointed work, fail the rest.

        A task that saved a checkpoint is put back on the pool from that step,
        keeping its live usage and any implementation already produced. Only
        tasks with no checkpoint (or with resume disabled) are marked failed.
        """
        recovered = 0
        resume_enabled = os.environ.get("COOPAGENTS_RESUME", "1").strip().lower() \
            not in ("0", "false", "no", "off")
        for task in self.store.list_tasks(limit=100000):
            if task.get("status") in TERMINAL:
                continue
            emit = self.emitter(task["id"])
            awaiting = (task.get("approval") or {}).get("status") == "pending"
            if awaiting:
                self._close_pending_approval(
                    task["id"], "expired", emit,
                    comment="the server restarted while the task awaited approval; "
                            "it will ask again when the task resumes",
                )
            checkpoint = task.get("checkpoint") or {}
            phase = str(checkpoint.get("phase") or "")
            if resume_enabled and phase and phase != "no_consensus":
                self.store.update_task(
                    task["id"], status="queued", phase="recovering",
                    error=None, updated_at=utc_now(),
                )
                emit({
                    "kind": "task.resumed",
                    "text": f"the server restarted; resuming from {phase}",
                    "data": {"phase": phase},
                })
                with self._lock:
                    self._cancels[task["id"]] = threading.Event()
                self._pending_resume.append(task["id"])
                self.resumed_tasks += 1
                continue
            message = (
                "the server restarted while this task awaited approval"
                if awaiting
                else f"the server restarted while this task was {task['status']}"
            )
            self.store.update_task(
                task["id"], status="failed", phase="failed",
                error=message, updated_at=utc_now(),
            )
            emit({"kind": "task.failed", "text": message})
            recovered += 1
        return recovered

    def test_agent(self, agent: AgentConfig) -> dict:
        """One round trip through this agent's provider, for the GUI test button."""
        started = time.perf_counter()
        try:
            reply = provider_for(agent).complete(
                agent,
                "You are a connection test for a cooperating-agent team. "
                "Reply with the single word OK.",
                "ping",
                "work",
            )
        except Exception as exc:  # noqa: BLE001 - the failure is the test result
            hint = getattr(exc, "hint", None)
            return {
                "ok": False,
                "latency_ms": int((time.perf_counter() - started) * 1000),
                "error": hint or f"{type(exc).__name__}: {exc}",
                "detail": getattr(exc, "detail", None) or str(exc),
            }
        return {
            "ok": True,
            "latency_ms": int((time.perf_counter() - started) * 1000),
            "reply": str(reply)[:400],
        }

    # ------------------------------------------------------------ events
    def emitter(self, topic: str):
        def emit(event: dict) -> None:
            event = dict(event)
            event.setdefault("ts", utc_now())
            seq = self.store.add_event(topic, event)
            event["seq"] = seq
            self.bus.publish(topic, event)
        return emit

    # ------------------------------------------------------------- tasks
    def create_task(
        self,
        *,
        prompt: str,
        agent_ids: list[str] | None = None,
        rounds: int = 2,
        strategy: str = "split",
        callback_url: str = "",
        task_type: str = "task",
        name: str = "",
        target: str = "",
        payload: dict | None = None,
        deliver: bool = False,
        approval: str = "ask",
        project: str = "",
        max_tokens: int = 0,
        max_calls: int = 0,
        git: bool = False,
    ) -> dict:
        project = str(project or "").strip()
        if project:
            try:
                project = prepare_project(project, self.settings.data_dir)
            except ProjectError as exc:
                raise ApiError(400, "bad_project", str(exc)) from exc
        if agent_ids is None:
            agent_ids = [a.id for a in self.registry.agents() if a.enabled]
        task_id = new_id()
        now = utc_now()
        limits = {
            "max_tokens": max(0, int(max_tokens or self.settings.max_task_tokens)),
            "max_calls": max(0, int(max_calls or self.settings.max_task_calls)),
        }
        self.store.create_task(
            id=task_id,
            prompt=prompt,
            status="queued",
            phase="queued",
            created_at=now,
            updated_at=now,
            rounds=max(1, min(5, int(rounds or 2))),
            strategy=strategy,
            agents=agent_ids,
            callback_url=callback_url,
            task_type=task_type,
            name=name,
            target=target,
            payload=payload or {},
            deliver=deliver,
            approval_mode=approval,
            project=project,
            limits=limits,
            git=git,
        )
        with self._lock:
            self._cancels[task_id] = threading.Event()
        return self.store.get_task(task_id)

    def _close_pending_approval(self, task_id: str, reason: str, emit=None,
                                comment: str = "") -> None:
        """Settle a still-pending approval so no client sees a stale prompt."""
        task = self.store.get_task(task_id)
        if task is None:
            return
        state = task.get("approval") or {}
        if state.get("status") != "pending":
            return
        state = {**state, "status": reason, "decided_at": utc_now()}
        if comment:
            state["comment"] = comment
        self.store.update_task(task_id, approval=state, updated_at=utc_now())
        (emit or self.emitter(task_id))({
            "kind": "approval.closed",
            "text": f"pending approval closed: {reason}",
            "data": {"status": reason, "task_id": task_id},
        })

    def cancel_task(self, task_id: str) -> dict:
        task = self.store.get_task(task_id)
        if task is None:
            raise ApiError(404, "not_found", f"no task {task_id}")
        if task["status"] in TERMINAL:
            return task
        with self._lock:
            event = self._cancels.setdefault(task_id, threading.Event())
        event.set()
        if task["status"] == "queued":
            self._close_pending_approval(task_id, "cancelled")
            self.store.update_task(task_id, status="cancelled", phase="cancelled",
                                   updated_at=utc_now())
            self.emitter(task_id)({"kind": "task.cancelled", "text": "cancelled"})
        return self.store.get_task(task_id)

    def run_task(self, task_id: str) -> None:
        task = self.store.get_task(task_id)
        if task is None:
            return
        emit = self.emitter(task_id)
        with self._lock:
            cancel = self._cancels.setdefault(task_id, threading.Event())
        self.store.update_task(task_id, status="deliberating", phase="starting",
                               updated_at=utc_now())
        emit({"kind": "task.start", "text": task["prompt"][:500]})
        orchestrator = None
        try:
            agents = self.registry.agents()
            orchestrator = Orchestrator(
                base_url=self.base_url,
                task=task,
                agents=agents,
                store=self.store,
                emit=emit,
                max_workers=self.settings.max_workers,
                cancel=cancel,
                workspace_root=self.settings.data_dir / "workspaces",
                data_dir=self.settings.data_dir,
                approval_timeout=self.settings.approval_timeout,
            )
            outcome = orchestrator.run()
        except Cancelled:
            self._close_pending_approval(task_id, "cancelled", emit)
            self.store.update_task(task_id, status="cancelled", phase="cancelled",
                                   updated_at=utc_now())
            emit({"kind": "task.cancelled", "text": "the task was cancelled"})
            return
        except Exception as exc:
            message = f"{type(exc).__name__}: {exc}"
            self._close_pending_approval(task_id, "closed", emit)
            # Keep what the task spent before it failed, so the result panel and
            # CLI can show tokens and calls even for a budget stop.
            spent = orchestrator.usage() if orchestrator is not None else None
            # A failed verification carries what ran before it stopped, so the
            # result panel can show the check that failed and its output.
            result = dict(getattr(exc, "result", None) or {})
            if spent and (spent.get("calls") or spent.get("total_tokens")):
                result["usage"] = spent
            fields = {"status": "failed", "phase": "failed", "error": message,
                      "updated_at": utc_now()}
            if result:
                result["error"] = message
                fields["result"] = result
            self.store.update_task(task_id, **fields)
            emit({"kind": "task.failed", "text": message})
            return
        finally:
            with self._lock:
                self._cancels.pop(task_id, None)

        status = outcome.get("status") or "done"
        result = outcome.get("result")
        self._close_pending_approval(task_id, "closed", emit)
        self.store.update_task(
            task_id, status=status, phase=status, result=result,
            consensus=outcome.get("consensus"), updated_at=utc_now(),
        )
        if status == "done":
            summary = (result or {}).get("summary", "")
            emit({"kind": "task.done", "text": summary[:2000]})
            task = self.store.get_task(task_id)
            if task and task["type"] == "build" and task["deliver"]:
                try:
                    self.deliver_build(task_id, emit)
                except ApiError as exc:
                    emit({"kind": "build.delivery_failed", "text": exc.message})
        elif status == "rejected":
            emit({"kind": "task.rejected",
                  "text": "the operator rejected the sandbox actions"})
        else:
            emit({"kind": "task.no_consensus",
                  "text": "the team did not agree, so nothing was built"})
        if task and task.get("callback_url"):
            threading.Thread(
                target=self._callback, args=(task, outcome), daemon=True
            ).start()

    def _callback(self, task: dict, outcome: dict) -> None:
        emit = self.emitter(task["id"])
        payload = {
            "kind": "coopagents.result",
            "version": VERSION,
            "task": {"id": task["id"], "status": task["status"], "prompt": task["prompt"]},
            "result": outcome.get("result"),
        }
        delivery = post_json(
            task["callback_url"], payload,
            api_key=self.settings.game_server_key, attempts=2,
        )
        emit({
            "kind": "callback.sent" if delivery.get("ok") else "callback.failed",
            "text": task["callback_url"],
            "data": delivery,
        })

    def deliver_build(self, build_id: str, emit=None) -> dict:
        task = self.store.get_task(build_id)
        if task is None:
            raise ApiError(404, "not_found", f"no build {build_id}")
        if task.get("status") != "done" or not task.get("result"):
            raise ApiError(409, "not_ready", "this build has no agreed result yet")
        delivery = self.link.deliver(manifest_for(task))
        self.store.update_task(build_id, delivery=delivery, updated_at=utc_now())
        if emit is None:
            emit = self.emitter(build_id)
        emit({
            "kind": "build.delivered" if delivery.get("ok") else "build.delivery_failed",
            "text": delivery.get("error") or delivery.get("url", ""),
            "data": delivery,
        })
        return delivery


def _task_public(task: dict, full: bool = True) -> dict:
    keep = (
        "id", "type", "name", "prompt", "status", "phase", "created_at",
        "updated_at", "rounds", "strategy", "agents", "consensus", "error", "target",
        "deliver", "delivery", "approval", "workspace", "project", "limits",
        "git",
    )
    data = {k: task.get(k) for k in keep}
    if full:
        data["result"] = task.get("result")
        data["payload"] = task.get("payload")
    return data


class Handler(BaseHTTPRequestHandler):
    server_version = f"CoopAgents/{VERSION}"
    protocol_version = "HTTP/1.1"

    ROUTES = [
        ("GET", r"/", "h_webui_redirect"),
        ("GET", r"/ui", "h_webui"),
        ("GET", r"/health", "h_health"),
        ("GET", r"/v1/whoami", "h_whoami"),
        ("GET", r"/v1/update", "h_update"),
        ("POST", r"/v1/update/install", "h_update_install"),
        ("GET", r"/v1/agents", "h_agents_list"),
        ("POST", r"/v1/agents", "h_agents_create"),
        ("POST", r"/v1/agents/test", "h_agents_test"),
        ("POST", r"/v1/agents/(?P<agent_id>[\w.-]+)/test", "h_agents_test_existing"),
        ("GET", r"/v1/providers", "h_providers_list"),
        ("POST", r"/v1/providers/models", "h_providers_models"),
        ("POST", r"/v1/providers/connect", "h_providers_connect"),
        ("PATCH", r"/v1/agents/(?P<agent_id>[\w.-]+)", "h_agents_update"),
        ("GET", r"/v1/tasks", "h_tasks_list"),
        ("POST", r"/v1/tasks", "h_tasks_create"),
        ("GET", r"/v1/tasks/(?P<task_id>[\w-]+)", "h_tasks_get"),
        ("GET", r"/v1/tasks/(?P<task_id>[\w-]+)/room", "h_tasks_room"),
        ("GET", r"/v1/tasks/(?P<task_id>[\w-]+)/events", "h_tasks_events"),
        ("GET", r"/v1/tasks/(?P<task_id>[\w-]+)/stream", "h_tasks_stream"),
        ("POST", r"/v1/tasks/(?P<task_id>[\w-]+)/messages", "h_tasks_message"),
        ("POST", r"/v1/tasks/(?P<task_id>[\w-]+)/votes", "h_tasks_vote"),
        ("POST", r"/v1/tasks/(?P<task_id>[\w-]+)/cancel", "h_tasks_cancel"),
        ("POST", r"/v1/tasks/(?P<task_id>[\w-]+)/approval", "h_tasks_approval"),
        ("GET", r"/v1/builds", "h_builds_list"),
        ("POST", r"/v1/builds", "h_builds_create"),
        ("GET", r"/v1/builds/(?P<build_id>[\w-]+)", "h_builds_get"),
        ("POST", r"/v1/builds/(?P<build_id>[\w-]+)/deliver", "h_builds_deliver"),
        ("GET", r"/v1/connections", "h_connections_list"),
        ("POST", r"/v1/connections", "h_connections_save"),
        ("POST", r"/v1/connections/test", "h_connections_test"),
        ("POST", r"/v1/connections/(?P<connection_id>[\w-]+)/remove",
         "h_connections_remove"),
    ]

    # ----------------------------------------------------------- plumbing
    def log_message(self, fmt, *args):  # noqa: A003 - stdlib signature
        if os.environ.get("COOPAGENTS_DEBUG"):
            super().log_message(fmt, *args)

    def do_GET(self):  # noqa: N802
        self._handle("GET")

    def do_POST(self):  # noqa: N802
        self._handle("POST")

    def do_PATCH(self):  # noqa: N802
        self._handle("PATCH")

    def do_OPTIONS(self):  # noqa: N802
        try:
            self.send_response(204)
            self._cors()
            self.send_header("Content-Length", "0")
            self.end_headers()
        except (BrokenPipeError, ConnectionResetError):
            return

    def _cors(self) -> None:
        origin = os.environ.get("COOPAGENTS_CORS", "").strip()
        if not origin:
            return
        self.send_header("Access-Control-Allow-Origin", origin)
        self.send_header(
            "Access-Control-Allow-Headers",
            "X-API-Key, Authorization, Content-Type, Last-Event-ID",
        )
        self.send_header("Access-Control-Allow-Methods", "GET, POST, PATCH, OPTIONS")

    def _json(self, status: int, payload: dict) -> None:
        raw = json.dumps(payload).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(raw)))
        self.send_header("Cache-Control", "no-store")
        self._cors()
        self.end_headers()
        try:
            self.wfile.write(raw)
        except (BrokenPipeError, ConnectionResetError):
            pass

    def _html(self, html: str) -> None:
        raw = html.encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(raw)))
        self.send_header("Cache-Control", "no-store")
        self.send_header(
            "Content-Security-Policy",
            "default-src 'self'; script-src 'self' 'unsafe-inline'; "
            "style-src 'self' 'unsafe-inline'; connect-src 'self'; "
            "img-src 'self' data:; base-uri 'none'; form-action 'self'",
        )
        self.send_header("X-Content-Type-Options", "nosniff")
        self._cors()
        self.end_headers()
        try:
            self.wfile.write(raw)
        except (BrokenPipeError, ConnectionResetError):
            pass

    def _error(self, exc: ApiError) -> None:
        self._json(exc.status, {"error": {"code": exc.code, "message": exc.message}})

    def _body(self) -> dict:
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            raise ApiError(400, "bad_request", "invalid Content-Length")
        if length > MAX_BODY:
            raise ApiError(413, "too_large", "request body is too large")
        if length <= 0:
            return {}
        raw = self.rfile.read(length)
        try:
            body = json.loads(raw.decode("utf-8"))
        except (ValueError, UnicodeDecodeError):
            raise ApiError(400, "bad_json", "body must be JSON")
        if not isinstance(body, dict):
            raise ApiError(400, "bad_json", "body must be a JSON object")
        return body

    def _principal(self, rt: Runtime) -> dict:
        key = self.headers.get("X-API-Key") or ""
        auth = self.headers.get("Authorization") or ""
        if not key and auth.lower().startswith("bearer "):
            key = auth[7:].strip()
        principal = rt.registry.principal_by_key(key)
        if principal is None:
            raise ApiError(401, "unauthorized", "a valid agent or client API key is required")
        return principal

    @staticmethod
    def _need(principal: dict, kind: str) -> None:
        if principal["kind"] != kind:
            raise ApiError(403, "forbidden", f"this route needs a {kind} API key")

    @staticmethod
    def _agent_key(principal: dict) -> str:
        Handler._need(principal, "agent")
        return principal["id"]

    def _task(self, rt: Runtime, task_id: str) -> dict:
        task = rt.store.get_task(task_id)
        if task is None:
            raise ApiError(404, "not_found", f"no task {task_id}")
        return task

    # ------------------------------------------------------------- router
    def _handle(self, method: str) -> None:
        rt = self.server.runtime
        parsed = urlsplit(self.path)
        path = parsed.path.rstrip("/") or "/"
        query = parse_qs(parsed.query)
        try:
            body = self._body()
            for route_method, pattern, name in self.ROUTES:
                if route_method != method:
                    continue
                match = re.fullmatch(pattern, path)
                if not match:
                    continue
                result = getattr(self, name)(rt, match.groupdict(), body, query)
                if result is None:  # the handler streamed its own response
                    return
                status, payload = result
                self._json(status, payload)
                return
            raise ApiError(404, "not_found", f"no route for {method} {path}")
        except ApiError as exc:
            self._error(exc)
        except (BrokenPipeError, ConnectionResetError):
            return
        except Exception as exc:
            self._error(ApiError(500, "internal", f"{type(exc).__name__}: {exc}"))

    @staticmethod
    def _strategy(body: dict) -> str:
        strategy = str(body.get("strategy") or "split").strip().lower()
        if strategy not in ("split", "focus"):
            raise ApiError(400, "bad_request", "strategy must be split or focus")
        return strategy

    @staticmethod
    def _approval_mode(body: dict) -> str:
        mode = str(body.get("approval") or "ask").strip().lower()
        if mode not in ("ask", "policy", "auto"):
            raise ApiError(400, "bad_request", "approval must be ask, policy or auto")
        return mode

    @staticmethod
    def _int(value, default, low, high):
        try:
            number = int(value)
        except (TypeError, ValueError):
            return default
        return max(low, min(high, number))

    # ------------------------------------------------------------ routes
    def h_webui(self, rt, params, body, query):
        """The browser UI; it needs no key itself, its API calls do."""
        self._html(WEB_UI_PAGE)
        return None

    def h_webui_redirect(self, rt, params, body, query):
        self.send_response(303)
        self.send_header("Location", "/ui")
        self.send_header("Content-Length", "0")
        self._cors()
        self.end_headers()
        return None

    def h_health(self, rt, params, body, query):
        return 200, {
            "ok": True,
            "name": "coopagents",
            "version": VERSION,
            "game_server_configured": rt.link.configured,
        }

    def h_whoami(self, rt, params, body, query):
        return 200, {"principal": self._principal(rt)}

    def h_update(self, rt, params, body, query):
        """The last update check, if one has run; this route never fetches."""
        self._principal(rt)
        return 200, {"update": cached_update(rt.registry.path.parent)}

    def h_update_install(self, rt, params, body, query):
        """Download the newer release's setup, verify it and open it.

        Installing while the app runs cannot work - Windows keeps the exe
        locked - so this opens the setup and the person closes the window; the
        setup then swaps the folder, keeps the previous version and carries
        the .env over.
        """
        self._need(self._principal(rt), "client")
        result = cached_update(rt.registry.path.parent)
        if result.get("status") != "update":
            raise ApiError(409, "no_update", "there is no newer release to install")
        try:
            setup = install_update(result)
        except UpdateError as exc:
            raise ApiError(502, "update_failed", str(exc))
        return 200, {
            "setup": str(setup),
            "launched": True,
            "message": "The setup is open. Close CoopAgents to finish the update.",
        }

    def h_agents_list(self, rt, params, body, query):
        self._principal(rt)
        return 200, {"agents": [a.public() for a in rt.registry.agents()]}

    def h_agents_create(self, rt, params, body, query):
        self._need(self._principal(rt), "client")
        name = str(body.get("name") or "").strip()
        if not name:
            raise ApiError(400, "bad_request", "name is required")
        agent = rt.registry.add_agent(
            name=name,
            role=str(body.get("role") or "builder"),
            provider=str(body.get("provider") or "local"),
            model=str(body.get("model") or ""),
            base_url=str(body.get("base_url") or ""),
            provider_key=str(body.get("provider_key") or ""),
        )
        return 201, {"agent": agent.public(include_keys=True)}

    def h_agents_update(self, rt, params, body, query):
        self._need(self._principal(rt), "client")
        fields = {
            key: body[key]
            for key in ("name", "role", "provider", "model", "base_url",
                        "provider_key", "enabled")
            if key in body
        }
        agent = rt.registry.update_agent(params["agent_id"], **fields)
        if agent is None:
            raise ApiError(404, "not_found", f"no agent {params['agent_id']}")
        return 200, {"agent": agent.public()}

    def h_agents_test(self, rt, params, body, query):
        self._need(self._principal(rt), "client")
        return 200, {"result": rt.test_agent(_preview_agent(body))}

    def h_agents_test_existing(self, rt, params, body, query):
        self._need(self._principal(rt), "client")
        agent = rt.registry.get_agent(params["agent_id"])
        if agent is None:
            raise ApiError(404, "not_found", f"no agent {params['agent_id']}")
        return 200, {"result": rt.test_agent(_preview_agent(body, agent))}

    def h_providers_models(self, rt, params, body, query):
        """The model ids a provider offers, for the GUI's model picker."""
        self._need(self._principal(rt), "client")
        base = None
        agent_id = str(body.get("agent_id") or "").strip()
        if agent_id:
            base = rt.registry.get_agent(agent_id)
            if base is None:
                raise ApiError(404, "not_found", f"no agent {agent_id}")
        agent = _preview_agent(body, base)
        try:
            models = models_for(agent)
        except Exception as exc:  # noqa: BLE001 - the failure is the answer
            return 200, {
                "ok": False,
                "models": [],
                "error": getattr(exc, "hint", None) or str(exc),
                "detail": getattr(exc, "detail", None) or str(exc),
            }
        return 200, {"ok": True, "models": models, "provider": agent.provider}

    def h_providers_list(self, rt, params, body, query):
        """Every provider an operator can connect, with the page that issues its key."""
        self._principal(rt)
        return 200, {"providers": connectable_providers()}

    def h_providers_connect(self, rt, params, body, query):
        """Connect agents to one provider with one key, in a single call.

        The key is checked against the provider before anything is written, so a
        wrong key leaves every agent as it was. A working one is saved to each
        named agent (or all of them) and is used from their next model call.
        """
        self._need(self._principal(rt), "client")
        provider = str(body.get("provider") or "").strip()
        if provider not in PROVIDERS or provider == "local":
            raise ApiError(400, "bad_request", "choose a provider that takes a key")
        key = str(body.get("provider_key") or body.get("key") or "").strip()
        if not key:
            raise ApiError(400, "bad_request", "paste the provider's API key")
        base_url = str(body.get("base_url") or default_base_url(provider)).strip()
        wanted = body.get("agents")
        if isinstance(wanted, str):
            wanted = [part.strip() for part in wanted.split(",") if part.strip()]
        if wanted is not None and not isinstance(wanted, list):
            raise ApiError(400, "bad_request", "agents must be a list of agent ids")
        targets = [
            agent for agent in rt.registry.agents()
            if wanted is None or agent.id in wanted
        ]
        if wanted is not None:
            missing = sorted(set(wanted) - {agent.id for agent in targets})
            if missing:
                raise ApiError(404, "not_found", f"no agent {', '.join(missing)}")
            if not targets:
                raise ApiError(400, "bad_request", "name at least one agent")
        model = str(body.get("model") or "").strip()
        candidate = AgentConfig(
            id="connect",
            name="Connect",
            provider=provider,
            model=model or default_model(provider),
            base_url=base_url,
            provider_key=key,
        )
        try:
            models = models_for(candidate)
        except Exception as exc:  # noqa: BLE001 - the failure is the answer
            return 200, {
                "ok": False,
                "error": getattr(exc, "hint", None) or str(exc),
                "detail": getattr(exc, "detail", None) or str(exc),
                "models": [],
                "connected": [],
            }
        if not model:
            # Keep the provider's own default, but never substitute whatever the
            # key lists first: that can be an embedding or audio model that
            # cannot answer a chat completion at all.
            model = default_model(provider)
            if model not in models:
                return 200, {
                    "ok": False,
                    "error": (
                        f"{provider} does not offer {model} for this key, so "
                        f"nothing was saved. Pick one of the {len(models)} model(s) "
                        "this key lists and connect again."
                    ),
                    "models": models,
                    "connected": [],
                }
        # Listing models needs no credit and no plan entitlement, so a key that
        # lists fine can still fail every agent run. Prove one real completion
        # with the model we are about to save before writing anything.
        candidate.model = model
        result = rt.test_agent(candidate)
        if not result.get("ok"):
            return 200, {
                "ok": False,
                "error": str(
                    result.get("error") or "the provider refused a test completion"
                ),
                "detail": str(result.get("detail") or ""),
                "models": models,
                "connected": [],
            }
        for agent in targets:
            rt.registry.update_agent(
                agent.id,
                provider=provider,
                base_url=base_url,
                model=model,
                provider_key=key,
            )
        return 200, {
            "ok": True,
            "provider": provider,
            "base_url": base_url,
            "model": model,
            "models": models,
            "connected": [agent.id for agent in targets],
        }

    def h_tasks_list(self, rt, params, body, query):
        self._principal(rt)
        limit = self._int(query.get("limit", ["50"])[0], 50, 1, 200)
        return 200, {"tasks": [_task_public(t) for t in rt.store.list_tasks(limit=limit)]}

    def h_tasks_create(self, rt, params, body, query):
        self._need(self._principal(rt), "client")
        prompt = str(body.get("prompt") or "").strip()
        if not prompt:
            raise ApiError(400, "bad_request", "prompt is required")
        if len(prompt) > 8000:
            raise ApiError(400, "bad_request", "prompt is longer than 8000 characters")
        agents = body.get("agents")
        if agents is not None:
            if not isinstance(agents, list) or not all(isinstance(a, str) for a in agents):
                raise ApiError(400, "bad_request", "agents must be a list of agent ids")
            known = {a.id for a in rt.registry.agents()}
            unknown = [a for a in agents if a not in known]
            if unknown:
                raise ApiError(400, "bad_request", f"unknown agents: {', '.join(unknown)}")
        task = rt.create_task(
            prompt=prompt,
            agent_ids=agents,
            rounds=self._int(body.get("rounds"), 2, 1, 5),
            strategy=self._strategy(body),
            callback_url=str(body.get("callback_url") or ""),
            approval=self._approval_mode(body),
            project=str(body.get("project") or ""),
            max_tokens=self._int(body.get("max_tokens"), 0, 0, 10**9),
            max_calls=self._int(body.get("max_calls"), 0, 0, 10**9),
            git=bool(body.get("git")),
        )
        if body.get("wait"):
            rt.run_task(task["id"])
            return 201, {"task": _task_public(rt.store.get_task(task["id"]))}
        rt.pool.submit(rt.run_task, task["id"])
        return 202, {"task": _task_public(task)}

    def h_tasks_get(self, rt, params, body, query):
        self._principal(rt)
        return 200, {"task": _task_public(self._task(rt, params["task_id"]))}

    def h_tasks_room(self, rt, params, body, query):
        self._principal(rt)
        task = self._task(rt, params["task_id"])
        since = self._int(query.get("since", ["0"])[0], 0, 0, 10**9)
        messages = rt.store.messages(task["id"], since)
        votes = rt.store.votes(task["id"])
        return 200, {
            "task": _task_public(task, full=False),
            "phase": task["phase"],
            "messages": messages,
            "votes": votes,
            "consensus": task.get("consensus") or {"reached": False},
            "next": messages[-1]["seq"] if messages else since,
        }

    def h_tasks_events(self, rt, params, body, query):
        self._principal(rt)
        task = self._task(rt, params["task_id"])
        since = self._int(query.get("since", ["0"])[0], 0, 0, 10**9)
        try:
            timeout = float(query.get("timeout", ["10"])[0])
        except ValueError:
            timeout = 10.0
        timeout = max(0.0, min(25.0, timeout))
        events = rt.store.events(task["id"], since)
        if not events and timeout > 0:
            rt.bus.wait(task["id"], since, timeout)
            events = rt.store.events(task["id"], since)
        task = rt.store.get_task(task["id"])
        return 200, {
            "events": events,
            "next": events[-1]["seq"] if events else since,
            "status": task["status"],
            "phase": task["phase"],
            "done": task["status"] in TERMINAL,
        }

    def _sse_start(self) -> None:
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream; charset=utf-8")
        self.send_header("Cache-Control", "no-cache, no-store")
        self.send_header("Connection", "close")
        self.send_header("X-Accel-Buffering", "no")
        self._cors()
        self.end_headers()
        self.close_connection = True
        self.wfile.flush()

    def _sse_raw(self, text: str) -> None:
        self.wfile.write(text.encode("utf-8"))
        self.wfile.flush()

    def _sse_frame(self, event_id, name: str, data: dict) -> None:
        self._sse_raw(
            f"id: {event_id}\nevent: {name}\ndata: {json.dumps(data)}\n\n"
        )

    def h_tasks_stream(self, rt, params, body, query):
        """Server-sent events for one task: replay from `since`, then live."""
        self._principal(rt)
        task = self._task(rt, params["task_id"])
        since = self._int(query.get("since", ["0"])[0], 0, 0, 10**9)
        last_id = self.headers.get("Last-Event-ID")
        if last_id:
            since = max(since, self._int(last_id, since, 0, 10**9))
        self._sse_start()
        idle = 0.0
        try:
            while True:
                events = rt.store.events(task["id"], since)
                for event in events:
                    since = event["seq"]
                    self._sse_frame(since, event.get("kind") or "event", event)
                if events:
                    idle = 0.0
                task = rt.store.get_task(task["id"])
                if task is None:
                    self._sse_frame(since, "done", {"status": "failed"})
                    return None
                if task["status"] in TERMINAL and not events:
                    self._sse_frame(since, "done", {
                        "kind": "done",
                        "task_id": task["id"],
                        "status": task["status"],
                        "phase": task["phase"],
                    })
                    return None
                if not events:
                    rt.bus.wait(task["id"], since, 5.0)
                    idle += 5.0
                    if idle >= 10.0:
                        self._sse_raw(": ping\n\n")
                        idle = 0.0
        except (BrokenPipeError, ConnectionResetError, OSError):
            return None

    def h_tasks_message(self, rt, params, body, query):
        principal = self._principal(rt)
        author = self._agent_key(principal)
        task = self._task(rt, params["task_id"])
        text = str(body.get("text") or "").strip()
        if not text:
            raise ApiError(400, "bad_request", "text is required")
        if len(text) > 20000:
            raise ApiError(400, "bad_request", "message is longer than 20000 characters")
        kind = str(body.get("kind") or "note")[:40]
        message = rt.store.add_message(
            task["id"],
            author=author,
            kind=kind,
            text=text,
            proposal_id=body.get("proposal_id"),
            ts=utc_now(),
        )
        rt.emitter(task["id"])({
            "kind": "message",
            "agent": author,
            "text": text[:500],
            "data": {"message_kind": kind, "seq": message["seq"],
                     "proposal_id": message.get("proposal_id")},
        })
        return 201, {"message": message}

    def h_tasks_vote(self, rt, params, body, query):
        principal = self._principal(rt)
        author = self._agent_key(principal)
        task = self._task(rt, params["task_id"])
        proposal_id = str(body.get("proposal_id") or "").strip()
        decision = str(body.get("decision") or "").strip().lower()
        if not proposal_id:
            raise ApiError(400, "bad_request", "proposal_id is required")
        if decision not in ("approve", "reject"):
            raise ApiError(400, "bad_request", "decision must be approve or reject")
        vote = rt.store.add_vote(
            task["id"],
            proposal_id=proposal_id,
            author=author,
            decision=decision,
            comment=str(body.get("comment") or "")[:8000],
            ts=utc_now(),
        )
        rt.emitter(task["id"])({
            "kind": "vote",
            "agent": author,
            "text": f"{decision} on {proposal_id}",
            "data": {"proposal_id": proposal_id, "decision": decision},
        })
        return 201, {"vote": vote, "votes": rt.store.votes(task["id"], proposal_id)}

    def h_tasks_cancel(self, rt, params, body, query):
        self._need(self._principal(rt), "client")
        return 200, {"task": _task_public(rt.cancel_task(params["task_id"]))}

    def h_tasks_approval(self, rt, params, body, query):
        self._need(self._principal(rt), "client")
        task = self._task(rt, params["task_id"])
        decision = str(body.get("decision") or "").strip().lower()
        if decision not in ("approve", "reject"):
            raise ApiError(400, "bad_request", "decision must be approve or reject")
        if task["status"] in TERMINAL:
            raise ApiError(409, "finished", "this task has already finished")
        state = task.get("approval") or {}
        if state.get("status") != "pending":
            raise ApiError(409, "not_pending", "this task is not waiting for tool approval")
        state = {
            **state,
            "status": "approved" if decision == "approve" else "rejected",
            "comment": str(body.get("comment") or "")[:2000],
            "decided_at": utc_now(),
        }
        rt.store.update_task(task["id"], approval=state, updated_at=utc_now())
        rt.emitter(task["id"])({
            "kind": "approval.decided",
            "text": decision,
            "data": {"decision": state["status"], "comment": state["comment"]},
        })
        return 200, {"task": _task_public(rt.store.get_task(task["id"]))}

    def h_builds_list(self, rt, params, body, query):
        self._principal(rt)
        limit = self._int(query.get("limit", ["50"])[0], 50, 1, 200)
        builds = rt.store.list_tasks(limit=limit, task_type="build")
        return 200, {"builds": [_task_public(b) for b in builds]}

    def h_builds_create(self, rt, params, body, query):
        self._need(self._principal(rt), "client")
        name = str(body.get("name") or "").strip()
        target = str(body.get("target") or "").strip() or "game-server"
        payload = body.get("payload") or {}
        if not isinstance(payload, dict):
            raise ApiError(400, "bad_request", "payload must be a JSON object")
        prompt = str(body.get("prompt") or "").strip()
        if not prompt:
            prompt = (
                f"Build '{name or 'build'}' for the connected target '{target}'. "
                f"The user's build request payload is:\n"
                f"{json.dumps(payload, indent=2)[:4000]}"
            )
        task = rt.create_task(
            prompt=prompt,
            rounds=self._int(body.get("rounds"), 2, 1, 5),
            strategy=self._strategy(body),
            task_type="build",
            name=name or "build",
            target=target,
            payload=payload,
            deliver=bool(body.get("deliver")),
            approval=self._approval_mode(body),
            max_tokens=self._int(body.get("max_tokens"), 0, 0, 10**9),
            max_calls=self._int(body.get("max_calls"), 0, 0, 10**9),
        )
        if body.get("wait"):
            rt.run_task(task["id"])
            return 201, {"build": _task_public(rt.store.get_task(task["id"]))}
        rt.pool.submit(rt.run_task, task["id"])
        return 202, {"build": _task_public(task)}

    def h_builds_get(self, rt, params, body, query):
        self._principal(rt)
        return 200, {"build": _task_public(self._task(rt, params["build_id"]))}

    def h_builds_deliver(self, rt, params, body, query):
        self._need(self._principal(rt), "client")
        return 200, {"delivery": rt.deliver_build(params["build_id"])}

    # ---------------------------------------------------------- connections
    # The store lives in the server's data directory and holds tokens, so every
    # route below needs a client key: agent keys cannot read other agents' secrets.
    def _connection_input(self, rt, body: dict):
        store = store_for(rt.settings.data_dir)
        connection_id = str(body.get("id") or "").strip()
        existing = store.get(connection_id) if connection_id else None
        service = service_for(str(
            body.get("service") or (existing.service if existing else "github")
        ))
        token = str(body.get("token") or "").strip()
        if not token and existing is not None:
            token = existing.token
        connection = Connection(
            id=connection_id,
            service=service.slug,
            label=str(body.get("label") or "").strip(),
            account=str(body.get("account") or "").strip(),
            base_url=str(body.get("base_url") or "").strip(),
            token=token,
        )
        if existing is not None:
            connection.created = existing.created
        return store, connection

    def h_connections_list(self, rt, params, body, query):
        self._need(self._principal(rt), "client")
        store = store_for(rt.settings.data_dir)
        return 200, {
            "connections": [c.public() for c in store.all()],
            "services": [
                {
                    "slug": service.slug,
                    "label": service.label,
                    "base_url": service.base_url,
                    "token_hint": service.token_hint,
                }
                for service in SERVICES.values()
            ],
            "path": str(store.path),
        }

    def h_connections_save(self, rt, params, body, query):
        self._need(self._principal(rt), "client")
        store, connection = self._connection_input(rt, body)
        if body.get("test"):
            result = probe(connection)
            if result.get("account") and not connection.account:
                connection.account = result["account"]
        saved = store.upsert(connection)
        return 200, {"connection": saved.public()}

    def h_connections_test(self, rt, params, body, query):
        self._need(self._principal(rt), "client")
        _, connection = self._connection_input(rt, body)
        return 200, {"result": probe(connection)}

    def h_connections_remove(self, rt, params, body, query):
        self._need(self._principal(rt), "client")
        store = store_for(rt.settings.data_dir)
        if not store.remove(params["connection_id"]):
            raise ApiError(404, "not_found", "no such connection")
        return 200, {"removed": True}


class ServerHandle:
    def __init__(self, httpd, runtime: Runtime, thread: threading.Thread):
        self.httpd = httpd
        self.runtime = runtime
        self.thread = thread
        host, port = httpd.server_address[:2]
        self.url = f"http://{host}:{port}"
        self.operator_key = runtime.registry.operator_key
        self.agent_keys = runtime.registry.agent_keys()

    def shutdown(self) -> None:
        try:
            self.httpd.shutdown()
            self.httpd.server_close()
        finally:
            self.runtime.close()


def start_server(settings: Settings, port: int | None = None) -> ServerHandle:
    """Bind the API and serve it on a background thread (used by the GUI/CLI)."""
    runtime = Runtime(settings)
    try:
        httpd = ThreadingHTTPServer(
            (settings.host, settings.port if port is None else port), Handler
        )
    except OSError:
        runtime.close()
        raise
    httpd.daemon_threads = True
    httpd.runtime = runtime
    thread = threading.Thread(
        target=httpd.serve_forever, name="coopagents-http", daemon=True
    )
    thread.start()
    # Resumed checkpoints are submitted here, once the API is accepting.
    runtime.record_endpoint(f"http://127.0.0.1:{httpd.server_address[1]}")
    return ServerHandle(httpd, runtime, thread)


def print_endpoint(
    settings: Settings, url: str, runtime: Runtime, public_url: str = ""
) -> None:
    print(f"CoopAgents {VERSION} API  {url}")
    if public_url:
        print(f"  public url:   {public_url}")
    print(f"  data:         {settings.data_dir}")
    print(f"  operator key: {runtime.registry.operator_key}")
    for agent_id, key in runtime.registry.agent_keys():
        print(f"  {agent_id:<12}  {key}")
    print(f"  game server:  {settings.game_server_url or '(not configured)'}")
    print(f"  web ui:       {url}/ui  (browser UI; paste the operator key)")
    print("  stream:       GET /v1/tasks/{id}/stream  (server-sent events)")
    print("Attach from anywhere with a client key, e.g.")
    print(f"  python -m coopagents attach <task-id> --server {public_url or url} --key <sk-cl-...>")
    print("Ctrl+C to stop.")


def serve_forever(settings: Settings, public_url: str = "") -> None:
    runtime = Runtime(settings)
    httpd = ThreadingHTTPServer((settings.host, settings.port), Handler)
    httpd.daemon_threads = True
    httpd.runtime = runtime
    thread = threading.Thread(
        target=httpd.serve_forever, name="coopagents-http", daemon=True
    )
    thread.start()
    # Resumed checkpoints are submitted here, once the API is accepting.
    runtime.record_endpoint(f"http://127.0.0.1:{httpd.server_address[1]}")
    print_endpoint(
        settings, f"http://{settings.host}:{httpd.server_address[1]}", runtime,
        public_url,
    )
    try:
        while thread.is_alive():
            thread.join(0.5)
    except KeyboardInterrupt:
        pass
    finally:
        try:
            httpd.shutdown()
            httpd.server_close()
        finally:
            runtime.close()
