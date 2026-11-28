"""API tests: keys, the room, the consensus gate and build delivery."""

import contextlib
import io
import json
import os
import tempfile
import time
import threading
import unittest
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest import mock

from coopagents.client import ApiClient, ApiError
from coopagents.config import Settings, utc_now
from coopagents.connections import ConnectionStore, mask
from coopagents.providers import ProviderError
from coopagents.server import Runtime, RuntimeLocked, read_endpoint, start_server
from coopagents.store import Store


class StubModelProvider:
    """A provider whose completion answers OK, or raises the error it was given."""

    def __init__(self, reply="OK", error=None):
        self.reply = reply
        self.error = error
        self.calls = []

    def complete(self, agent, system, user, kind="work"):
        self.calls.append(agent)
        if self.error is not None:
            raise self.error
        return self.reply


class StubGameServer:
    """A stand-in for an external game server that accepts build manifests."""

    def __init__(self):
        self.received = []
        owner = self

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self):  # noqa: N802
                length = int(self.headers.get("Content-Length") or 0)
                owner.received.append(json.loads(self.rfile.read(length) or b"{}"))
                raw = b'{"ok": true}'
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

            def log_message(self, fmt, *args):
                pass

        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.httpd.server_address[1]}/builds"
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self.thread.start()

    def close(self):
        self.httpd.shutdown()
        self.httpd.server_close()


class ApiTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.settings_obj = Settings(
            host="127.0.0.1", port=0, data_dir=Path(self.tmp.name), max_workers=4,
        )
        self.handle = start_server(self.settings_obj)
        self.operator = ApiClient(self.handle.url, self.handle.operator_key)

    def tearDown(self):
        self.handle.shutdown()
        self.tmp.cleanup()

    def test_health_is_open_and_keys_are_required(self):
        self.assertTrue(ApiClient(self.handle.url, "").health()["ok"])
        with self.assertRaises(ApiError) as ctx:
            ApiClient(self.handle.url, "sk-wrong").agents()
        self.assertEqual(ctx.exception.status, 401)

    def test_task_agreement_room_and_result(self):
        task = self.operator.create_task(
            "Add a double jump to the player", wait=True, approval="auto"
        )
        self.assertEqual(task["status"], "done")
        self.assertTrue((task["consensus"] or {}).get("reached"))

        room = self.operator.room(task["id"])
        kinds = [m["kind"] for m in room["messages"]]
        for kind in ("proposal", "implementation", "final"):
            self.assertIn(kind, kinds)
        self.assertEqual({v["decision"] for v in room["votes"]}, {"approve"})
        self.assertIn("double jump", (task["result"] or {}).get("summary", ""))
        self.assertEqual(task["strategy"], "split")

    def test_a_task_can_focus_every_agent_on_the_whole_task(self):
        task = self.operator.create_task(
            "Audit the jump physics", wait=True, approval="auto", strategy="focus"
        )
        self.assertEqual(task["status"], "done")
        self.assertEqual(task["strategy"], "focus")
        self.assertEqual(task["result"]["strategy"], "focus")
        steps = {item["step"] for item in task["result"]["implementations"]}
        self.assertEqual(steps, {"all"})

    def test_an_unknown_strategy_is_a_bad_request(self):
        with self.assertRaises(ApiError) as ctx:
            self.operator.create_task("Anything", strategy="divide-and-conquer")
        self.assertEqual(ctx.exception.status, 400)
        self.assertIn("strategy", ctx.exception.message)

    def test_agents_speak_with_their_own_key(self):
        task = self.operator.create_task(
            "Tag the spawn point", wait=True, approval="auto"
        )
        builder = self.handle.runtime.registry.get_agent("builder")
        agent_client = ApiClient(self.handle.url, builder.access_key)
        message = agent_client.post_message(task["id"], "note", "spawn heights checked")
        self.assertEqual(message["author"], "builder")

        with self.assertRaises(ApiError) as ctx:
            self.operator.post_message(task["id"], "note", "spoofed agent")
        self.assertEqual(ctx.exception.status, 403)

    def test_build_without_a_game_server_stays_local(self):
        build = self.operator.create_build(
            "level-tweak", "game-server", {"level": 3}, wait=True, approval="auto"
        )
        self.assertEqual(build["status"], "done")
        self.assertTrue(build["result"]["consensus"]["reached"])
        delivery = self.operator.deliver_build(build["id"])
        self.assertFalse(delivery["ok"])
        self.assertIn("no game server", delivery["error"])


    def _wait_task(self, task_id: str, predicate, timeout: float = 25.0) -> dict:
        deadline = time.time() + timeout
        last = None
        while time.time() < deadline:
            last = self.operator.task(task_id)
            if predicate(last):
                return last
            time.sleep(0.1)
        self.fail(f"timed out waiting on {task_id}: {last and last['phase']}")

    def test_tool_actions_wait_for_approval_and_then_run(self):
        task = self.operator.create_task(
            "Add a double jump", rounds=1, approval="ask"
        )
        pending = self._wait_task(
            task["id"], lambda t: (t.get("approval") or {}).get("status") == "pending"
        )
        self.assertEqual(pending["phase"], "awaiting_approval")
        workspace = Path(pending["workspace"])
        self.assertEqual([p for p in workspace.rglob("*") if p.is_file()], [])

        self.operator.approve(task["id"], "approve")
        done = self._wait_task(task["id"], lambda t: t["status"] in {"done", "failed"})
        self.assertEqual(done["status"], "done", done.get("error"))
        self.assertTrue(done["result"]["execution"])
        self.assertTrue([p for p in workspace.rglob("*") if p.is_file()])

    def test_policy_mode_only_asks_for_the_writes(self):
        task = self.operator.create_task(
            "Add a double jump", rounds=1, approval="policy"
        )
        pending = self._wait_task(
            task["id"], lambda t: (t.get("approval") or {}).get("status") == "pending"
        )
        actions = pending["approval"]["actions"]
        self.assertTrue(actions)
        self.assertEqual({action["tool"] for action in actions}, {"write_file"})
        # Approval is a review of the change: every write carries its diff.
        for action in actions:
            self.assertIn("diff", action)
            self.assertIn("+++", action["diff"])
            self.assertIn(action["path"], action["diff"])

        self.operator.approve(task["id"], "approve")
        done = self._wait_task(task["id"], lambda t: t["status"] in {"done", "failed"})
        self.assertEqual(done["status"], "done", done.get("error"))

    def test_cancel_while_awaiting_approval_clears_the_prompt(self):
        task = self.operator.create_task(
            "Add a double jump", rounds=1, approval="ask"
        )
        self._wait_task(
            task["id"], lambda t: (t.get("approval") or {}).get("status") == "pending"
        )
        self.operator.cancel(task["id"])
        cancelled = self._wait_task(task["id"], lambda t: t["status"] == "cancelled")
        state = cancelled.get("approval") or {}
        self.assertEqual(state.get("status"), "cancelled")
        with self.assertRaises(ApiError) as ctx:
            self.operator.approve(task["id"], "approve")
        self.assertEqual(ctx.exception.status, 409)

    def test_rejecting_the_actions_writes_nothing(self):
        task = self.operator.create_task(
            "Add a double jump", rounds=1, approval="ask"
        )
        pending = self._wait_task(
            task["id"], lambda t: (t.get("approval") or {}).get("status") == "pending"
        )
        self.operator.approve(task["id"], "reject")
        rejected = self._wait_task(task["id"], lambda t: t["status"] == "rejected")
        self.assertEqual(rejected["result"]["execution"], [])
        self.assertFalse(
            [p for p in Path(pending["workspace"]).rglob("*") if p.is_file()]
        )

    def test_auto_approval_produces_real_files(self):
        task = self.operator.create_task(
            "Add a double jump", rounds=1, wait=True, approval="auto"
        )
        self.assertEqual(task["status"], "done")
        files = [p for p in Path(task["workspace"]).rglob("*") if p.is_file()]
        self.assertTrue(files)
        self.assertTrue(all(path.suffix == ".md" for path in files))

    def test_agent_connection_test_runs_a_provider_round_trip(self):
        result = self.operator.test_agent(provider="local")
        self.assertTrue(result["ok"], result)
        self.assertTrue(result["reply"])
        created = self.operator.add_agent(
            name="sidekick", role="builder", provider="local"
        )
        again = self.operator.test_saved_agent(created["id"])
        self.assertTrue(again["ok"], again)

    def test_model_list_returns_the_local_model(self):
        result = self.operator.models(provider="local")
        self.assertTrue(result["ok"], result)
        self.assertEqual(result["models"], ["local-v1"])

    def test_model_list_needs_a_client_key(self):
        critic = self.handle.runtime.registry.get_agent("critic")
        with self.assertRaises(ApiError) as ctx:
            ApiClient(self.handle.url, critic.access_key).models(provider="local")
        self.assertEqual(ctx.exception.status, 403)

    def test_agent_test_needs_a_client_key(self):
        critic = self.handle.runtime.registry.get_agent("critic")
        with self.assertRaises(ApiError) as ctx:
            ApiClient(self.handle.url, critic.access_key).test_agent(provider="local")
        self.assertEqual(ctx.exception.status, 403)

    def test_openai_agent_without_key_reports_the_problem(self):
        result = self.operator.test_agent(
            provider="openai", base_url="http://127.0.0.1:9/v1"
        )
        self.assertFalse(result["ok"])
        self.assertIn("provider key", result["error"])

    def test_sse_replays_the_room_and_closes(self):
        task = self.operator.create_task(
            "Add a double jump to the player", wait=True, approval="auto"
        )
        frames = list(self.operator.stream(task["id"]))
        names = [frame["event"] for frame in frames]
        self.assertIn("done", names)
        kinds = [frame["data"].get("kind") for frame in frames]
        self.assertIn("message", kinds)
        self.assertEqual(frames[-1]["data"].get("status"), "done")

    def test_cors_preflight_is_opt_in(self):
        os.environ["COOPAGENTS_CORS"] = "https://editor.example"
        try:
            request = urllib.request.Request(
                self.handle.url + "/health", method="OPTIONS"
            )
            with urllib.request.urlopen(request, timeout=10) as response:
                self.assertEqual(response.status, 204)
                self.assertEqual(
                    response.headers.get("Access-Control-Allow-Origin"),
                    "https://editor.example",
                )
        finally:
            os.environ.pop("COOPAGENTS_CORS", None)


class DeliveryTest(unittest.TestCase):
    def setUp(self):
        self.stub = StubGameServer()
        self.tmp = tempfile.TemporaryDirectory()
        self.handle = start_server(Settings(
            host="127.0.0.1", port=0, data_dir=Path(self.tmp.name), max_workers=4,
            game_server_url=self.stub.url, game_server_key="srv-key",
        ))
        self.operator = ApiClient(self.handle.url, self.handle.operator_key)

    def tearDown(self):
        self.handle.shutdown()
        self.tmp.cleanup()
        self.stub.close()

    def test_agreed_build_is_delivered_to_the_game_server(self):
        build = self.operator.create_build(
            "level-tweak", "game-server", {"level": 3}, deliver=True, wait=True,
            approval="auto",
        )
        self.assertEqual(build["status"], "done")
        self.assertTrue(build["delivery"]["ok"], build["delivery"])
        self.assertTrue(self.stub.received)
        manifest = self.stub.received[0]
        self.assertEqual(manifest["kind"], "coopagents.build")
        self.assertTrue(manifest["build"]["consensus"]["reached"])
        self.assertEqual(manifest["payload"]["level"], 3)


class RestartRecoveryTest(unittest.TestCase):
    """No task survives the server that was running it."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.settings = Settings(
            host="127.0.0.1", port=0, data_dir=Path(self.tmp.name), max_workers=2,
        )

    def tearDown(self):
        self.tmp.cleanup()

    def test_restart_expires_the_stranded_approval(self):
        store = Store(self.settings.data_dir / "state.db")
        task_id = "task-stranded"
        workspace = self.settings.data_dir / "workspaces" / task_id
        store.create_task(
            id=task_id, prompt="Add a double jump",
            created_at=utc_now(), updated_at=utc_now(), approval_mode="ask",
        )
        store.update_task(
            task_id, status="awaiting_approval", phase="awaiting_approval",
            workspace=str(workspace),
            approval={
                "status": "pending",
                "mode": "ask",
                "workspace": str(workspace),
                "actions": [{"tool": "write_file", "path": "a.txt", "content": "x"}],
            },
        )

        started = io.StringIO()
        with contextlib.redirect_stdout(started):
            runtime = Runtime(self.settings)
        try:
            self.assertEqual(runtime.recovered_tasks, 1)
            self.assertIn("recovered 1 stranded task", started.getvalue())
            task = runtime.store.get_task(task_id)
            self.assertEqual(task["status"], "failed")
            self.assertEqual(task["phase"], "failed")
            self.assertIn("restarted", task["error"])
            self.assertIn("awaited approval", task["error"])
            state = task["approval"]
            self.assertEqual(state["status"], "expired")
            self.assertTrue(state.get("decided_at"))
            self.assertIn("restarted", state["comment"])
            self.assertFalse(workspace.exists())
            kinds = [event["kind"] for event in runtime.store.events(task_id)]
            self.assertIn("approval.closed", kinds)
            self.assertIn("task.failed", kinds)
        finally:
            runtime.close()

        quiet = io.StringIO()
        with contextlib.redirect_stdout(quiet):
            again = Runtime(self.settings)
        try:
            self.assertEqual(again.recovered_tasks, 0)
            self.assertNotIn("stranded", quiet.getvalue())
            self.assertEqual(again.store.get_task(task_id)["status"], "failed")
        finally:
            again.close()

    def test_the_owner_publishes_and_withdraws_its_endpoint(self):
        handle = start_server(self.settings)
        try:
            endpoint = read_endpoint(self.settings.data_dir)
            self.assertEqual(endpoint["url"], handle.url)
            self.assertEqual(endpoint["pid"], os.getpid())
        finally:
            handle.shutdown()
        self.assertIsNone(read_endpoint(self.settings.data_dir))

        free = Runtime(self.settings)
        try:
            self.assertIsNone(read_endpoint(self.settings.data_dir))
        finally:
            free.close()

    def test_second_server_refuses_the_owned_data_dir(self):
        """A live instance must not have its tasks failed by a newcomer."""
        handle = start_server(self.settings)
        task = None
        try:
            operator = ApiClient(handle.url, handle.operator_key)
            task = operator.create_task("Add a double jump", rounds=1, approval="ask")
            deadline = time.time() + 25
            while time.time() < deadline:
                task = operator.task(task["id"])
                if (
                    task["phase"] == "awaiting_approval"
                    and (task.get("approval") or {}).get("status") == "pending"
                ):
                    break
                time.sleep(0.1)
            self.assertEqual(task["phase"], "awaiting_approval")
            self.assertEqual((task.get("approval") or {}).get("status"), "pending")

            with self.assertRaises(RuntimeLocked) as ctx:
                Runtime(self.settings)
            self.assertIn("already using", str(ctx.exception))
            self.assertIn(str(self.settings.data_dir), str(ctx.exception))

            live = operator.task(task["id"])
            self.assertEqual(live["status"], task["status"])
            self.assertEqual(live["phase"], "awaiting_approval")
            self.assertEqual(live["approval"]["status"], "pending")
            self.assertEqual(live.get("error"), None)

            operator.cancel(task["id"])
            deadline = time.time() + 25
            while time.time() < deadline:
                task = operator.task(task["id"])
                if task["status"] in {"done", "failed", "cancelled", "rejected"}:
                    break
                time.sleep(0.1)
            self.assertEqual(task["status"], "cancelled")
        finally:
            handle.shutdown()

        # once the owner stops, the directory is free again
        reopened = Runtime(self.settings)
        try:
            self.assertEqual(reopened.recovered_tasks, 0)
            self.assertEqual(reopened.store.get_task(task["id"])["status"], "cancelled")
        finally:
            reopened.close()


    @staticmethod
    def _seed_checkpointed(store: Store, task_id: str, phase: str = "vote") -> None:
        proposal = {
            "id": "p1-abc123", "round": 1, "author": "planner",
            "text": "1. Produce the offline deliverable",
            "steps": [{"id": "s1", "title": "Produce the offline deliverable"}],
        }
        store.create_task(
            id=task_id, prompt="Add a double jump", rounds=1,
            approval_mode="auto", created_at=utc_now(), updated_at=utc_now(),
            checkpoint={"phase": phase, "round": 1, "proposal": proposal,
                        "feedback": "", "usage": {"by_agent": {}}},
        )
        store.update_task(task_id, status="running", phase=phase)

    def test_checkpointed_task_resumes_instead_of_failing(self):
        store = Store(self.settings.data_dir / "state.db")
        task_id = "task-resumable"
        self._seed_checkpointed(store, task_id)

        started = io.StringIO()
        with contextlib.redirect_stdout(started):
            handle = start_server(self.settings)
        try:
            runtime = handle.runtime
            self.assertEqual(runtime.resumed_tasks, 1)
            self.assertEqual(runtime.recovered_tasks, 0)
            self.assertIn("resuming 1 checkpointed task", started.getvalue())
            deadline = time.time() + 40
            task = runtime.store.get_task(task_id)
            while time.time() < deadline and task["status"] not in {
                "done", "failed", "cancelled", "no_consensus", "rejected"
            }:
                time.sleep(0.1)
                task = runtime.store.get_task(task_id)
            self.assertEqual(task["status"], "done", task.get("error"))
            kinds = [event["kind"] for event in runtime.store.events(task_id)]
            self.assertIn("task.resumed", kinds)
            self.assertIn("consensus.reached", kinds)
            # The kept proposal was voted on again rather than regenerated.
            self.assertNotIn("task.failed", kinds)
        finally:
            handle.shutdown()

    def test_resume_can_be_disabled(self):
        store = Store(self.settings.data_dir / "state.db")
        task_id = "task-not-resumed"
        self._seed_checkpointed(store, task_id)

        started = io.StringIO()
        with mock.patch.dict(os.environ, {"COOPAGENTS_RESUME": "0"}):
            with contextlib.redirect_stdout(started):
                runtime = Runtime(self.settings)
        try:
            self.assertEqual(runtime.resumed_tasks, 0)
            self.assertEqual(runtime.recovered_tasks, 1)
            self.assertEqual(runtime.store.get_task(task_id)["status"], "failed")
            kinds = [event["kind"] for event in runtime.store.events(task_id)]
            self.assertNotIn("task.resumed", kinds)
        finally:
            runtime.close()

    def test_restart_fails_every_task_no_worker_owns(self):
        store = Store(self.settings.data_dir / "state.db")
        seeds = {
            "task-queued": ("queued", "queued"),
            "task-running": ("running", "implement"),
            "task-done": ("done", "done"),
        }
        for task_id, (status, phase) in seeds.items():
            store.create_task(
                id=task_id, prompt="Add a double jump",
                created_at=utc_now(), updated_at=utc_now(),
            )
            store.update_task(task_id, status=status, phase=phase)

        started = io.StringIO()
        with contextlib.redirect_stdout(started):
            runtime = Runtime(self.settings)
        try:
            self.assertIn("recovered 2 stranded tasks", started.getvalue())
            self.assertEqual(runtime.recovered_tasks, 2)
            for task_id in ("task-queued", "task-running"):
                task = runtime.store.get_task(task_id)
                self.assertEqual(task["status"], "failed")
                self.assertEqual(task["phase"], "failed")
                self.assertIn("restarted", task["error"])
                kinds = [event["kind"] for event in runtime.store.events(task_id)]
                self.assertIn("task.failed", kinds)
                self.assertNotIn("approval.closed", kinds)
            self.assertEqual(runtime.store.get_task("task-running")["error"],
                             "the server restarted while this task was running")
            self.assertEqual(runtime.store.get_task("task-done")["status"], "done")
        finally:
            runtime.close()


class ConnectionsApiTest(unittest.TestCase):
    """The window's Connections panel reaches the local store through /v1."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.settings = Settings(
            host="127.0.0.1", port=0, data_dir=Path(self.tmp.name), max_workers=2,
        )
        self.handle = start_server(self.settings)

    def tearDown(self):
        self.handle.shutdown()
        self.tmp.cleanup()

    def call(self, method, path, body=None, key=None):
        raw = json.dumps(body).encode("utf-8") if body is not None else None
        request = urllib.request.Request(
            self.handle.url + path, data=raw, method=method,
            headers={
                "X-API-Key": key or self.handle.operator_key,
                "Content-Type": "application/json",
            },
        )
        try:
            with urllib.request.urlopen(request, timeout=10) as response:
                return response.status, json.loads(response.read() or b"{}")
        except urllib.error.HTTPError as exc:
            payload = exc.read() or b"{}"
            exc.close()
            return exc.code, json.loads(payload)

    def test_a_saved_token_is_masked_and_sealed_on_disk(self):
        status, data = self.call("POST", "/v1/connections", {
            "service": "github", "label": "work", "token": "ghp_secret_token",
        })
        self.assertEqual(status, 200, data)
        saved = data["connection"]
        self.assertTrue(saved["has_token"])
        self.assertEqual(saved["token"], mask("ghp_secret_token"))
        self.assertNotIn("secret", json.dumps(data))

        path = Path(self.tmp.name) / "connections.json"
        self.assertNotIn("ghp_secret_token", path.read_text(encoding="utf-8"))
        self.assertEqual(ConnectionStore(path).get(saved["id"]).token, "ghp_secret_token")

        status, data = self.call("GET", "/v1/connections")
        self.assertEqual(status, 200)
        self.assertEqual([item["id"] for item in data["connections"]], [saved["id"]])
        self.assertIn("github", [item["slug"] for item in data["services"]])

    def test_an_edit_without_a_token_keeps_the_saved_one(self):
        _, data = self.call("POST", "/v1/connections", {
            "service": "github", "token": "ghp_one",
        })
        saved = data["connection"]
        status, data = self.call("POST", "/v1/connections", {
            "id": saved["id"], "service": "github", "label": "renamed",
        })
        self.assertEqual(status, 200)
        self.assertEqual(data["connection"]["label"], "renamed")
        self.assertEqual(data["connection"]["token"], mask("ghp_one"))
        store = ConnectionStore(Path(self.tmp.name) / "connections.json")
        self.assertEqual(store.get(saved["id"]).token, "ghp_one")

    def test_a_probe_of_an_unreachable_site_reports_the_failure(self):
        status, data = self.call("POST", "/v1/connections/test", {
            "service": "custom", "base_url": "http://127.0.0.1:1", "token": "x",
        })
        self.assertEqual(status, 200)
        self.assertFalse(data["result"]["ok"])
        self.assertIn("unreachable", data["result"]["error"])

    # ---------------------------------------------------- model providers
    def test_the_provider_catalog_carries_each_key_page(self):
        status, data = self.call("GET", "/v1/providers")
        self.assertEqual(status, 200, data)
        by_slug = {item["slug"]: item for item in data["providers"]}
        self.assertNotIn("local", by_slug)
        self.assertEqual(by_slug["openrouter"]["key_url"], "https://openrouter.ai/keys")
        self.assertEqual(
            by_slug["openrouter"]["base_url"], "https://openrouter.ai/api/v1"
        )
        for item in data["providers"]:
            self.assertTrue(item["key_url"].startswith("https://"), item)

    def test_connecting_a_provider_saves_the_key_on_every_agent(self):
        provider = StubModelProvider()
        with mock.patch("coopagents.server.models_for",
                        return_value=["openrouter/free"]), \
                mock.patch("coopagents.server.provider_for", return_value=provider):
            status, data = self.call("POST", "/v1/providers/connect", {
                "provider": "openrouter", "provider_key": "sk-or-test",
            })
        self.assertEqual(status, 200, data)
        self.assertTrue(data["ok"], data)
        self.assertEqual(data["model"], "openrouter/free")
        agents = self.handle.runtime.registry.agents()
        self.assertEqual(sorted(data["connected"]), sorted(a.id for a in agents))
        for agent in agents:
            self.assertEqual(agent.provider, "openrouter")
            self.assertEqual(agent.provider_key, "sk-or-test")
            self.assertEqual(agent.base_url, "https://openrouter.ai/api/v1")
        self.assertNotIn("sk-or-test", json.dumps([a.public() for a in agents]))

    def test_connecting_only_the_named_agents_leaves_the_rest_alone(self):
        with mock.patch("coopagents.server.models_for",
                        return_value=["auto-model-basic"]), \
                mock.patch("coopagents.server.provider_for",
                           return_value=StubModelProvider()):
            status, data = self.call("POST", "/v1/providers/connect", {
                "provider": "nanogpt", "provider_key": "sk-nano-test",
                "agents": ["builder"],
            })
        self.assertEqual(status, 200, data)
        self.assertEqual(data["connected"], ["builder"])
        registry = self.handle.runtime.registry
        self.assertEqual(registry.get_agent("builder").provider, "nanogpt")
        self.assertNotEqual(registry.get_agent("planner").provider, "nanogpt")

    def test_a_rejected_key_changes_no_agent(self):
        before = [(a.id, a.provider) for a in self.handle.runtime.registry.agents()]
        with mock.patch(
            "coopagents.server.models_for",
            side_effect=ProviderError("openrouter: model list returned HTTP 401"),
        ):
            status, data = self.call("POST", "/v1/providers/connect", {
                "provider": "openrouter", "provider_key": "sk-or-bad",
            })
        self.assertEqual(status, 200)
        self.assertFalse(data["ok"])
        self.assertIn("401", data["error"])
        after = [(a.id, a.provider) for a in self.handle.runtime.registry.agents()]
        self.assertEqual(after, before)

    def test_connect_proves_one_completion_with_the_model_it_saves(self):
        provider = StubModelProvider()
        with mock.patch("coopagents.server.models_for",
                        return_value=["openrouter/free"]), \
                mock.patch("coopagents.server.provider_for", return_value=provider):
            status, data = self.call("POST", "/v1/providers/connect", {
                "provider": "openrouter", "provider_key": "sk-or-test",
            })
        self.assertEqual(status, 200, data)
        self.assertTrue(data["ok"], data)
        self.assertEqual(len(provider.calls), 1)
        probed = provider.calls[0]
        self.assertEqual(probed.model, "openrouter/free")
        self.assertEqual(probed.provider, "openrouter")
        self.assertEqual(probed.provider_key, "sk-or-test")

    def test_the_preset_model_is_kept_and_never_replaced_by_the_first_listed(self):
        before = [
            (a.id, a.provider, a.model)
            for a in self.handle.runtime.registry.agents()
        ]
        provider = StubModelProvider()
        with mock.patch(
            "coopagents.server.models_for",
            return_value=["text-embedding-3-small", "whisper-1", "dall-e-3"],
        ), mock.patch("coopagents.server.provider_for", return_value=provider):
            status, data = self.call("POST", "/v1/providers/connect", {
                "provider": "openai", "provider_key": "sk-narrow-plan",
            })
        self.assertEqual(status, 200)
        self.assertFalse(data["ok"])
        self.assertIn("gpt-6-luna", data["error"])
        self.assertIn("3 model(s)", data["error"])
        self.assertEqual(data["connected"], [])
        self.assertEqual(provider.calls, [])
        after = [
            (a.id, a.provider, a.model)
            for a in self.handle.runtime.registry.agents()
        ]
        self.assertEqual(after, before)

    def test_a_key_that_lists_models_but_cannot_chat_is_not_saved(self):
        before = [
            (a.id, a.provider, a.model, a.provider_key)
            for a in self.handle.runtime.registry.agents()
        ]
        provider = StubModelProvider(error=ProviderError(
            "connect: model endpoint returned HTTP 429: insufficient_quota",
            hint="The account behind this key has no remaining credit.",
            detail='{"error":{"code":"insufficient_quota"}}',
            status=429,
        ))
        with mock.patch("coopagents.server.models_for",
                        return_value=["gpt-6-luna"]), \
                mock.patch("coopagents.server.provider_for", return_value=provider):
            status, data = self.call("POST", "/v1/providers/connect", {
                "provider": "openai", "provider_key": "sk-unfunded",
            })
        self.assertEqual(status, 200)
        self.assertFalse(data["ok"])
        self.assertIn("no remaining credit", data["error"])
        self.assertNotIn("{", data["error"])
        self.assertIn("insufficient_quota", data["detail"])
        self.assertEqual(data["connected"], [])
        after = [
            (a.id, a.provider, a.model, a.provider_key)
            for a in self.handle.runtime.registry.agents()
        ]
        self.assertEqual(after, before)

    def test_connecting_needs_a_provider_that_takes_a_key_and_a_key(self):
        status, _ = self.call("POST", "/v1/providers/connect", {
            "provider": "local", "provider_key": "x",
        })
        self.assertEqual(status, 400)
        status, _ = self.call("POST", "/v1/providers/connect", {
            "provider": "openrouter",
        })
        self.assertEqual(status, 400)

    def test_connecting_needs_a_client_key(self):
        critic = self.handle.runtime.registry.get_agent("critic")
        status, _ = self.call("POST", "/v1/providers/connect", {
            "provider": "openrouter", "provider_key": "sk-or-test",
        }, key=critic.access_key)
        self.assertEqual(status, 403)

    def test_remove_deletes_the_entry(self):
        _, data = self.call("POST", "/v1/connections", {"service": "slack", "token": "x"})
        connection_id = data["connection"]["id"]
        self.assertEqual(
            self.call("POST", f"/v1/connections/{connection_id}/remove")[0], 200
        )
        self.assertEqual(self.call("GET", "/v1/connections")[1]["connections"], [])
        self.assertEqual(
            self.call("POST", f"/v1/connections/{connection_id}/remove")[0], 404
        )

    def test_agent_keys_cannot_read_or_write_connections(self):
        builder = self.handle.runtime.registry.get_agent("builder")
        self.assertEqual(
            self.call("GET", "/v1/connections", key=builder.access_key)[0], 403
        )
        self.assertEqual(
            self.call("POST", "/v1/connections", {"service": "github"},
                      key=builder.access_key)[0],
            403,
        )


if __name__ == "__main__":
    unittest.main()
