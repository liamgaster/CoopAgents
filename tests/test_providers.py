"""Provider transport: bounded retries, backoff and the per-call timeout."""

import json
import os
import socket
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest import mock

from coopagents.config import AgentConfig
from coopagents.providers import (
    MAX_ATTEMPTS,
    MAX_BACKOFF,
    LocalProvider,
    OpenAICompatibleProvider,
    Provider,
    ProviderError,
    models_for,
    notify_retry,
    provider_attempts,
    provider_for,
    provider_backoff,
    provider_hint,
    provider_timeout,
    retry_listener,
    stream_listener,
    usage_listener,
)

OK_BODY = {"choices": [{"message": {"content": "hello from the model"}}]}
USAGE_BODY = {
    "choices": [{"message": {"content": "hello from the model"}}],
    "usage": {"prompt_tokens": 11, "completion_tokens": 7, "total_tokens": 18},
}


class StubEndpoint:
    """A chat-completions endpoint that answers from a script of responses."""

    def __init__(self, responses, delay: float = 0.0):
        self.responses = list(responses)
        self.delay = delay
        self.hits = 0
        self.bodies: list[bytes] = []
        self.models = ["stub-model", "stub-large"]
        stub = self

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self):
                stub.hits += 1
                stub.bodies.append(
                    self.rfile.read(int(self.headers.get("Content-Length") or 0))
                )
                if stub.delay:
                    time.sleep(stub.delay)
                index = min(stub.hits - 1, len(stub.responses) - 1)
                status, body = stub.responses[index][:2]
                extra = stub.responses[index][2] if len(stub.responses[index]) > 2 else {}
                data = json.dumps(body).encode("utf-8")
                try:
                    self.send_response(status)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(data)))
                    for name, value in extra.items():
                        self.send_header(name, value)
                    self.end_headers()
                    self.wfile.write(data)
                except OSError:  # the client already gave up (timeout test)
                    pass

            def do_GET(self):
                data = json.dumps(
                    {"data": [{"id": name} for name in stub.models]}
                ).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def log_message(self, *args):
                pass

        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.httpd.daemon_threads = True
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self.thread.start()
        self.base_url = f"http://127.0.0.1:{self.httpd.server_address[1]}/v1"

    def close(self):
        self.httpd.shutdown()
        self.httpd.server_close()


class SseEndpoint:
    """A chat-completions endpoint that answers with server-sent events."""

    def __init__(self, frames):
        self.frames = list(frames)
        owner = self

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self):
                self.rfile.read(int(self.headers.get("Content-Length") or 0))
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.send_header("Cache-Control", "no-cache")
                self.end_headers()
                try:
                    for frame in owner.frames:
                        line = f"data: {json.dumps(frame)}\n\n"
                        self.wfile.write(line.encode("utf-8"))
                        self.wfile.flush()
                    self.wfile.write(b"data: [DONE]\n\n")
                except OSError:
                    pass

            def log_message(self, *args):
                pass

        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.httpd.daemon_threads = True
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self.thread.start()
        self.base_url = f"http://127.0.0.1:{self.httpd.server_address[1]}/v1"

    def close(self):
        self.httpd.shutdown()
        self.httpd.server_close()


def agent_for(base_url: str) -> AgentConfig:
    return AgentConfig(
        id="builder", name="Builder", role="builder", provider="openai",
        model="stub-model", base_url=base_url, provider_key="sk-test",
    )


class StreamingTest(unittest.TestCase):
    def test_the_local_provider_streams_its_own_answer(self):
        agent = AgentConfig(id="planner", name="Planner", role="planner")
        pieces: list[str] = []
        with stream_listener(lambda info: pieces.append(info["delta"])):
            text = LocalProvider().complete(
                agent, "s", "USER TASK:\nAdd a jump", "work"
            )
        self.assertTrue(pieces)
        self.assertEqual("".join(pieces), text)

    def test_openai_streams_deltas_then_returns_the_joined_answer(self):
        endpoint = SseEndpoint([
            {"choices": [{"delta": {"content": "Hello"}}]},
            {"choices": [{"delta": {"content": " there"}}]},
            {"choices": [],
             "usage": {"prompt_tokens": 3, "completion_tokens": 2,
                       "total_tokens": 5}},
        ])
        try:
            agent = agent_for(endpoint.base_url)
            provider = OpenAICompatibleProvider(agent, timeout=5, attempts=1)
            pieces: list[str] = []
            usage: list[dict] = []
            with stream_listener(lambda info: pieces.append(info["delta"])), \
                    usage_listener(usage.append):
                text = provider.complete(agent, "s", "u")
            self.assertEqual(text, "Hello there")
            self.assertEqual(pieces, ["Hello", " there"])
            self.assertEqual(usage[0]["total_tokens"], 5)
        finally:
            endpoint.close()

    def test_a_plain_json_answer_still_works_when_streaming_was_asked_for(self):
        endpoint = StubEndpoint([(200, OK_BODY)])
        try:
            agent = agent_for(endpoint.base_url)
            pieces: list[str] = []
            with stream_listener(lambda info: pieces.append(info["delta"])):
                text = OpenAICompatibleProvider(
                    agent, timeout=5, attempts=1
                ).complete(agent, "s", "u")
            self.assertEqual(text, "hello from the model")
            self.assertEqual(pieces, [])
        finally:
            endpoint.close()


class ProviderRetryTest(unittest.TestCase):
    def setUp(self):
        self.stub: StubEndpoint | None = None
        self.delays: list[float] = []

    def tearDown(self):
        if self.stub is not None:
            self.stub.close()

    def _provider(self, **overrides):
        options = {"timeout": 5, "attempts": 3, "backoff": 0.5,
                   "sleep": self.delays.append}
        options.update(overrides)
        return OpenAICompatibleProvider(agent_for(self.stub.base_url), **options)

    def test_retries_429_and_5xx_with_backoff_then_succeeds(self):
        self.stub = StubEndpoint([(429, {"error": "slow down"}), (503, {}),
                                  (200, OK_BODY)])
        text = self._provider().complete(agent_for(self.stub.base_url), "s", "u")

        self.assertEqual(text, "hello from the model")
        self.assertEqual(self.stub.hits, 3)
        self.assertEqual(self.delays, [0.5, 1.0])

    def test_persistent_5xx_stops_after_the_attempt_cap(self):
        self.stub = StubEndpoint([(503, {"error": "down"})])
        with self.assertRaises(ProviderError) as caught:
            self._provider().complete(agent_for(self.stub.base_url), "s", "u")

        self.assertEqual(self.stub.hits, 3)
        self.assertEqual(self.delays, [0.5, 1.0])
        self.assertIn("after 3 attempt(s)", str(caught.exception))

    def test_retry_after_header_sets_the_delay(self):
        self.stub = StubEndpoint([
            (429, {"error": "slow down"}, {"Retry-After": "3"}),
            (503, {}, {"Retry-After": "7"}),
            (200, OK_BODY),
        ])
        text = self._provider().complete(agent_for(self.stub.base_url), "s", "u")

        self.assertEqual(text, "hello from the model")
        self.assertEqual(self.stub.hits, 3)
        self.assertEqual(self.delays, [3.0, 7.0])

    def test_retry_after_is_honored_on_502_and_504(self):
        self.stub = StubEndpoint([
            (502, {"error": "bad gateway"}, {"Retry-After": "4"}),
            (504, {"error": "gateway timeout"}, {"Retry-After": "2"}),
            (200, OK_BODY),
        ])
        text = self._provider().complete(agent_for(self.stub.base_url), "s", "u")

        self.assertEqual(text, "hello from the model")
        self.assertEqual(self.stub.hits, 3)
        self.assertEqual(self.delays, [4.0, 2.0])

    def test_retry_after_on_502_is_capped_at_max_backoff(self):
        self.stub = StubEndpoint([
            (502, {}, {"Retry-After": "900"}),
            (200, OK_BODY),
        ])
        text = self._provider().complete(agent_for(self.stub.base_url), "s", "u")

        self.assertEqual(text, "hello from the model")
        self.assertEqual(self.delays, [MAX_BACKOFF])

    def test_retry_after_is_capped_and_ignored_when_unusable(self):
        self.stub = StubEndpoint([
            (429, {}, {"Retry-After": "600"}),
            (503, {}, {"Retry-After": "soon"}),
            (200, OK_BODY),
        ])
        text = self._provider().complete(agent_for(self.stub.base_url), "s", "u")

        self.assertEqual(text, "hello from the model")
        self.assertEqual(self.stub.hits, 3)
        self.assertEqual(self.delays, [MAX_BACKOFF, 1.0])

    def test_client_errors_are_not_retried(self):
        self.stub = StubEndpoint([(400, {"error": "bad key"})])
        with self.assertRaises(ProviderError) as caught:
            self._provider().complete(agent_for(self.stub.base_url), "s", "u")

        self.assertEqual(self.stub.hits, 1)
        self.assertEqual(self.delays, [])
        self.assertIn("HTTP 400", str(caught.exception))

    def test_network_errors_are_retried(self):
        with socket.socket() as sock:  # a port that was free a moment ago
            sock.bind(("127.0.0.1", 0))
            port = sock.getsockname()[1]
        provider = OpenAICompatibleProvider(
            agent_for(f"http://127.0.0.1:{port}/v1"),
            timeout=2, attempts=2, backoff=0, sleep=self.delays.append,
        )
        with self.assertRaises(ProviderError) as caught:
            provider.complete(agent_for("unused"), "s", "u")
        self.assertIn("after 2 attempt(s)", str(caught.exception))

    def test_retries_report_the_attempt_and_delay_to_the_listener(self):
        self.stub = StubEndpoint([(429, {"error": "slow down"}), (503, {}),
                                  (200, OK_BODY)])
        seen: list[dict] = []
        with retry_listener(seen.append):
            text = self._provider().complete(agent_for(self.stub.base_url), "s", "u")

        self.assertEqual(text, "hello from the model")
        self.assertEqual(
            [(item["attempt"], item["next_attempt"], item["delay"]) for item in seen],
            [(1, 2, 0.5), (2, 3, 1.0)],
        )
        self.assertTrue(all(item["agent"] == "builder" for item in seen))
        self.assertIn("HTTP 429", seen[0]["error"])
        self.assertIn("HTTP 503", seen[1]["error"])

    def test_retry_notice_says_where_the_delay_came_from(self):
        self.stub = StubEndpoint([
            (503, {"error": "down"}),
            (502, {"error": "bad gateway"}, {"Retry-After": "4"}),
            (200, OK_BODY),
        ])
        seen: list[dict] = []
        with retry_listener(seen.append):
            self._provider().complete(agent_for(self.stub.base_url), "s", "u")

        self.assertEqual([item["source"] for item in seen], ["backoff", "retry_after"])
        self.assertEqual([item["delay"] for item in seen], [0.5, 4.0])

    def test_listener_is_scoped_to_its_context(self):
        seen: list[dict] = []
        with retry_listener(seen.append):
            pass
        notify_retry(
            agent_id="builder", attempt=1, next_attempt=2, delay=0.5,
            error=ProviderError("HTTP 503"),
        )
        self.assertEqual(seen, [])

    def test_token_usage_is_reported_from_the_response(self):
        self.stub = StubEndpoint([(200, USAGE_BODY)])
        seen: list[dict] = []
        with usage_listener(seen.append):
            text = self._provider().complete(agent_for(self.stub.base_url), "s", "u")

        self.assertEqual(text, "hello from the model")
        self.assertEqual(seen, [{
            "agent": "builder", "model": "stub-model",
            "prompt_tokens": 11, "completion_tokens": 7, "total_tokens": 18,
        }])

    def test_a_response_without_usage_reports_nothing(self):
        self.stub = StubEndpoint([(200, OK_BODY)])
        seen: list[dict] = []
        with usage_listener(seen.append):
            self._provider().complete(agent_for(self.stub.base_url), "s", "u")

        self.assertEqual(seen, [])

    def test_per_call_timeout_is_configurable(self):
        self.stub = StubEndpoint([(200, OK_BODY)], delay=0.8)
        provider = self._provider(timeout=0.2, attempts=1)
        started = time.monotonic()
        with self.assertRaises(ProviderError):
            provider.complete(agent_for(self.stub.base_url), "s", "u")
        self.assertLess(time.monotonic() - started, 0.7)


class ScriptedProvider(Provider):
    """A provider whose model answer is fixed, for parsing tests."""

    def __init__(self, reply: str):
        self.reply = reply

    def complete(self, agent, system, user, kind="work"):
        return self.reply


class VoteParsingTest(unittest.TestCase):
    def test_empty_reply_cannot_count_as_approval(self):
        with self.assertRaises(ProviderError) as caught:
            ScriptedProvider("").vote(agent_for("unused"), "task", "1. do the thing")

        self.assertIn("no VOTE", str(caught.exception))
        self.assertIn("empty reply", str(caught.exception))

    def test_markerless_reply_cannot_count_as_approval(self):
        with self.assertRaises(ProviderError) as caught:
            ScriptedProvider("This looks great, ship it.").vote(
                agent_for("unused"), "task", "1. do the thing"
            )

        self.assertIn("no VOTE", str(caught.exception))
        self.assertIn("ship it", str(caught.exception))

    def test_a_marked_reply_still_votes(self):
        for reply, expected in (("VOTE: APPROVE\nfine", "approve"),
                                ("vote = reject\nneeds work", "reject")):
            verdict = ScriptedProvider(reply).vote(
                agent_for("unused"), "task", "1. do the thing"
            )
            self.assertEqual(verdict["decision"], expected)


class PlanChecksTest(unittest.TestCase):
    def test_a_plan_carries_check_commands_without_the_json_block(self):
        steps = ScriptedProvider(
            "1. Write the file\n"
            "2. Verify it\n"
            '```json\n{"checks": [["python", "-m", "pytest"]], "timeout": 30}\n```'
        ).propose(agent_for("unused"), "task", [{"id": "p", "role": "planner"}])

        self.assertEqual(
            steps[-1]["checks"], [{"argv": ["python", "-m", "pytest"], "timeout": 30}]
        )
        self.assertEqual([step["title"] for step in steps], ["Write the file", "Verify it"])

    def test_a_plan_without_checks_has_none(self):
        steps = ScriptedProvider("1. Write the file\n2. Report it").propose(
            agent_for("unused"), "task", [{"id": "p", "role": "planner"}]
        )
        self.assertTrue(all("checks" not in step for step in steps))


class ReviewPromptTest(unittest.TestCase):
    def test_the_review_prompt_shows_exit_codes_and_files_written(self):
        prompts: list[str] = []

        class Capturing(Provider):
            def complete(self, agent, system, user, kind="work"):
                prompts.append(user)
                return "ACCEPT score 0.9\nlooks right"

        result = Capturing().review(
            agent_for("unused"), "add a jump", {"title": "step"}, "the output",
            records=[
                {"kind": "write", "ok": True, "path": "src/player.py", "bytes": 42},
                {"kind": "run", "ok": False, "argv": ["python", "-m", "pytest"],
                 "exit_code": 1, "stdout": "", "stderr": "1 failed",
                 "duration_ms": 30},
            ],
        )

        self.assertEqual(result["verdict"], "accept")
        self.assertIn("wrote src/player.py (42 bytes)", prompts[0])
        self.assertIn("ran `python -m pytest` (exit 1", prompts[0])
        self.assertIn("stderr: 1 failed", prompts[0])


class ProviderConfigTest(unittest.TestCase):
    def tearDown(self):
        for name in ("COOPAGENTS_PROVIDER_TIMEOUT", "COOPAGENTS_PROVIDER_ATTEMPTS",
                     "COOPAGENTS_PROVIDER_BACKOFF"):
            os.environ.pop(name, None)

    def test_environment_overrides_are_bounded(self):
        with mock.patch.dict(os.environ, {
            "COOPAGENTS_PROVIDER_TIMEOUT": "30",
            "COOPAGENTS_PROVIDER_ATTEMPTS": "99",
            "COOPAGENTS_PROVIDER_BACKOFF": "0.25",
        }):
            self.assertEqual(provider_timeout(), 30.0)
            self.assertEqual(provider_attempts(), MAX_ATTEMPTS)
            self.assertEqual(provider_backoff(), 0.25)

    def test_invalid_values_fall_back_or_clamp(self):
        with mock.patch.dict(os.environ, {
            "COOPAGENTS_PROVIDER_TIMEOUT": "soon",
            "COOPAGENTS_PROVIDER_ATTEMPTS": "-3",
            "COOPAGENTS_PROVIDER_BACKOFF": "x",
        }):
            self.assertEqual(provider_timeout(), 120.0)
            self.assertEqual(provider_attempts(), 1)
            self.assertEqual(provider_backoff(), 1.0)


class ModelListTest(unittest.TestCase):
    def test_models_for_reads_the_provider_catalogue(self):
        stub = StubEndpoint([(200, OK_BODY)])
        try:
            agent = AgentConfig(
                id="builder", name="Builder", provider="opencode",
                base_url=stub.base_url, provider_key="sk-zen",
            )
            self.assertEqual(models_for(agent), ["stub-large", "stub-model"])
        finally:
            stub.close()

    def test_models_for_needs_a_key(self):
        with self.assertRaises(ProviderError) as caught:
            models_for(AgentConfig(
                id="builder", name="Builder", provider="opencode",
                base_url="http://127.0.0.1:9/v1",
            ))
        self.assertIn("provider key", str(caught.exception))

    def test_models_for_local_is_the_offline_model(self):
        agent = AgentConfig(id="builder", name="Builder", provider="local")
        self.assertEqual(models_for(agent), ["local-v1"])


class ProviderPresetTest(unittest.TestCase):
    """The named providers fill in their own endpoint and model."""

    def test_opencode_defaults_to_the_zen_gateway_and_a_model(self):
        provider = provider_for(AgentConfig(
            id="builder", name="Builder", provider="opencode", provider_key="sk-test",
        ))
        self.assertEqual(provider.base_url, "https://opencode.ai/zen/v1")
        self.assertEqual(provider.model, "glm-5.3")

    def test_opencode_speaks_chat_completions(self):
        stub = StubEndpoint([(200, OK_BODY)])
        try:
            agent = AgentConfig(
                id="builder", name="Builder", provider="opencode",
                base_url=stub.base_url, provider_key="sk-zen",
            )
            text = provider_for(agent).complete(agent, "system", "user")
        finally:
            stub.close()
        self.assertEqual(text, "hello from the model")
        self.assertEqual(stub.hits, 1)


class ReasoningModelSamplingTest(unittest.TestCase):
    """OpenAI reasoning models reject temperature on chat completions."""

    def _agent(self, model: str, base_url: str = "http://127.0.0.1:9/v1"):
        return AgentConfig(
            id="builder", name="Builder", role="builder", provider="openai",
            model=model, base_url=base_url, provider_key="sk-test",
        )

    def _sampling(self, model: str) -> dict:
        agent = self._agent(model)
        return OpenAICompatibleProvider(agent, timeout=5, attempts=1)._sampling()

    def test_reasoning_families_send_no_temperature(self):
        for model in ("gpt-5", "gpt-5-mini", "gpt-5.4", "gpt-5.6-sol",
                      "gpt-6-luna", "gpt-6.2-astra", "chatgpt-5",
                      "o1", "o3-mini", "o4-mini", "openai/gpt-6-luna"):
            with self.subTest(model=model):
                self.assertEqual(self._sampling(model), {})

    def test_other_models_keep_their_temperature(self):
        for model in ("gpt-4o-mini", "gpt-4.1", "gpt-3.5-turbo",
                      "stub-model", "glm-5.3", "MiniMax-M3", "syn:large:text"):
            with self.subTest(model=model):
                self.assertEqual(self._sampling(model), {"temperature": 0.3})

    def test_a_reasoning_request_body_carries_no_temperature(self):
        stub = StubEndpoint([(200, OK_BODY)])
        try:
            agent = self._agent("gpt-6-luna", stub.base_url)
            text = OpenAICompatibleProvider(
                agent, timeout=5, attempts=1
            ).complete(agent, "system", "user")
        finally:
            stub.close()
        self.assertEqual(text, "hello from the model")
        body = json.loads(stub.bodies[-1])
        self.assertNotIn("temperature", body)
        self.assertEqual(body["model"], "gpt-6-luna")


class ProviderHintTest(unittest.TestCase):
    """Known failures become a plain sentence with a next step."""

    def test_each_common_failure_gets_a_next_step(self):
        cases = [
            (401, '{"error":{"message":"Incorrect API key provided"}}',
             "API key was rejected"),
            (429, '{"error":{"code":"insufficient_quota"}}',
             "no remaining credit"),
            (429, '{"error":{"code":"rate_limit_exceeded"}}',
             "rate limiting this key"),
            (404, '{"error":{"code":"model_not_found"}}', "does not offer"),
            (500, "upstream exploded", "failing right now"),
            (400, '{"error":{"message":"context length exceeded"}}',
             "longer than this model"),
        ]
        for status, detail, expected in cases:
            hint = provider_hint(status, detail, provider="openai",
                                 model="gpt-6-luna")
            self.assertIsNotNone(hint, (status, detail))
            self.assertIn(expected, hint, (status, detail))

    def test_quota_is_not_reported_as_a_rate_limit(self):
        quota = provider_hint(429, '{"code":"insufficient_quota"}')
        self.assertIn("credit", quota)
        limited = provider_hint(429, '{"code":"rate_limit_exceeded"}')
        self.assertIn("rate limiting", limited)

    def test_an_invalid_key_hint_points_at_the_providers_key_page(self):
        hint = provider_hint(401, "invalid_api_key", provider="openrouter")
        self.assertIn("https://openrouter.ai/keys", hint)
        self.assertNotIn("https", provider_hint(401, "invalid_api_key"))

    def test_a_retired_model_is_named_in_the_hint(self):
        hint = provider_hint(404, '{"error":{"code":"model_not_found"}}',
                             model="gpt-4o-mini")
        self.assertIn("gpt-4o-mini", hint)

    def test_an_unknown_failure_keeps_the_vendor_text(self):
        self.assertIsNone(provider_hint(400, '{"error":{"message":"bad"}}'))
        self.assertIsNone(provider_hint(418, "teapot"))

    def test_a_401_from_the_endpoint_keeps_the_raw_body_beside_the_hint(self):
        body = {"error": {"code": "invalid_api_key", "message": "bad key"}}
        endpoint = StubEndpoint([(401, body)])
        try:
            agent = AgentConfig(
                id="builder", name="Builder", role="builder",
                provider="openrouter", model="stub-model",
                base_url=endpoint.base_url, provider_key="sk-test",
            )
            with self.assertRaises(ProviderError) as caught:
                OpenAICompatibleProvider(
                    agent, timeout=5, attempts=1
                ).complete(agent, "system", "user")
        finally:
            endpoint.close()
        error = caught.exception
        self.assertEqual(error.status, 401)
        self.assertIn("API key was rejected", error.hint)
        self.assertIn("openrouter.ai/keys", error.hint)
        self.assertIn("invalid_api_key", error.detail)
        self.assertIn("invalid_api_key", str(error))


TEMPERATURE_400 = {"error": {"message": (
    "Unsupported parameter: 'temperature' is not supported with this model."
)}}


class SamplingFallbackTest(unittest.TestCase):
    """A 400 that complains about temperature gets one retry without it."""

    def test_a_temperature_400_is_retried_once_without_sampling(self):
        endpoint = StubEndpoint([(400, TEMPERATURE_400), (200, OK_BODY)])
        try:
            agent = agent_for(endpoint.base_url)
            text = OpenAICompatibleProvider(
                agent, timeout=5, attempts=1
            ).complete(agent, "system", "user")
        finally:
            endpoint.close()
        self.assertEqual(text, "hello from the model")
        self.assertEqual(endpoint.hits, 2)
        self.assertIn("temperature", json.loads(endpoint.bodies[0]))
        self.assertNotIn("temperature", json.loads(endpoint.bodies[1]))

    def test_the_fallback_happens_only_once(self):
        endpoint = StubEndpoint([(400, TEMPERATURE_400)])
        try:
            agent = agent_for(endpoint.base_url)
            with self.assertRaises(ProviderError) as caught:
                OpenAICompatibleProvider(
                    agent, timeout=5, attempts=1
                ).complete(agent, "system", "user")
        finally:
            endpoint.close()
        self.assertEqual(endpoint.hits, 2)
        self.assertIn("temperature", str(caught.exception))

    def test_a_model_that_already_sends_none_is_not_retried(self):
        endpoint = StubEndpoint([(400, TEMPERATURE_400)])
        try:
            agent = AgentConfig(
                id="builder", name="Builder", role="builder", provider="openai",
                model="gpt-6-luna", base_url=endpoint.base_url,
                provider_key="sk-test",
            )
            with self.assertRaises(ProviderError):
                OpenAICompatibleProvider(
                    agent, timeout=5, attempts=1
                ).complete(agent, "system", "user")
        finally:
            endpoint.close()
        self.assertEqual(endpoint.hits, 1)
        self.assertNotIn("temperature", json.loads(endpoint.bodies[0]))

    def test_a_400_about_something_else_is_not_retried(self):
        endpoint = StubEndpoint([(400, {"error": {"message": "bad request"}})])
        try:
            agent = agent_for(endpoint.base_url)
            with self.assertRaises(ProviderError):
                OpenAICompatibleProvider(
                    agent, timeout=5, attempts=1
                ).complete(agent, "system", "user")
        finally:
            endpoint.close()
        self.assertEqual(endpoint.hits, 1)


if __name__ == "__main__":
    unittest.main()
