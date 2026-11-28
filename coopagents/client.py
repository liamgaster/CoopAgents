"""HTTP client for the CoopAgents API, used by the GUI, the CLI and the agents."""

from __future__ import annotations

import json
import urllib.error
import urllib.parse
import urllib.request


class ApiError(RuntimeError):
    def __init__(self, status: int, code: str, message: str):
        super().__init__(f"{code}: {message}")
        self.status = status
        self.code = code
        self.message = message


class ApiClient:
    def __init__(self, base_url: str, api_key: str, timeout: float = 60.0):
        self.base_url = (base_url or "").rstrip("/")
        self.api_key = api_key or ""
        self.timeout = timeout

    # ----------------------------------------------------------- plumbing
    def _request(
        self,
        method: str,
        path: str,
        body: dict | None = None,
        query: dict | None = None,
        timeout: float | None = None,
    ) -> dict:
        url = f"{self.base_url}{path}"
        if query:
            url += "?" + urllib.parse.urlencode(query)
        data = None if body is None else json.dumps(body).encode("utf-8")
        request = urllib.request.Request(
            url,
            data=data,
            method=method,
            headers={
                "Content-Type": "application/json",
                "X-API-Key": self.api_key,
            },
        )
        try:
            with urllib.request.urlopen(request, timeout=timeout or self.timeout) as response:
                raw = response.read()
        except urllib.error.HTTPError as exc:
            raw = exc.read()
            code, message = "http_error", f"HTTP {exc.code}"
            try:
                error = json.loads(raw).get("error") or {}
                code = error.get("code", code)
                message = error.get("message", message)
            except (ValueError, AttributeError):
                if raw:
                    message = raw[:300].decode("utf-8", "replace")
            raise ApiError(exc.code, code, message) from exc
        except (urllib.error.URLError, OSError) as exc:
            raise ApiError(0, "unreachable", f"{self.base_url} is unreachable: {exc}") from exc
        try:
            return json.loads(raw or b"{}")
        except ValueError as exc:
            raise ApiError(0, "bad_response", "server did not answer with JSON") from exc

    # --------------------------------------------------------------- api
    def health(self, timeout: float = 10) -> dict:
        return self._request("GET", "/health", timeout=timeout)

    def whoami(self) -> dict:
        return self._request("GET", "/v1/whoami")

    def agents(self) -> list[dict]:
        return self._request("GET", "/v1/agents")["agents"]

    def add_agent(self, **fields) -> dict:
        return self._request("POST", "/v1/agents", fields)["agent"]

    def update_agent(self, agent_id: str, **fields) -> dict:
        return self._request("PATCH", f"/v1/agents/{agent_id}", fields)["agent"]

    def models(self, **config) -> dict:
        """The model ids a provider offers, without saving an agent."""
        return self._request("POST", "/v1/providers/models", config, timeout=60)

    def providers(self) -> list[dict]:
        """The providers an operator can connect, and where each key comes from."""
        return self._request("GET", "/v1/providers")["providers"]

    def connect_provider(self, provider: str, provider_key: str, **fields) -> dict:
        """Point every agent (or the named ones) at one provider with one key."""
        body = {"provider": provider, "provider_key": provider_key, **fields}
        return self._request("POST", "/v1/providers/connect", body, timeout=60)

    def test_agent(self, **config) -> dict:
        """Test a provider configuration without saving an agent."""
        return self._request("POST", "/v1/agents/test", config, timeout=180)["result"]

    def test_saved_agent(self, agent_id: str, **overrides) -> dict:
        """Test a saved agent; its stored provider key is used unless overridden."""
        return self._request(
            "POST", f"/v1/agents/{agent_id}/test", overrides, timeout=180
        )["result"]

    def tasks(self, limit: int = 50) -> list[dict]:
        return self._request("GET", "/v1/tasks", query={"limit": limit})["tasks"]

    def create_task(
        self,
        prompt: str,
        agents: list[str] | None = None,
        rounds: int = 2,
        strategy: str = "split",
        wait: bool = False,
        callback_url: str = "",
        approval: str = "ask",
        project: str = "",
        max_tokens: int = 0,
        max_calls: int = 0,
        git: bool = False,
    ) -> dict:
        body = {"prompt": prompt, "rounds": rounds, "strategy": strategy,
                "wait": wait, "approval": approval}
        if git:
            body["git"] = True
        if project:
            body["project"] = project
        if agents is not None:
            body["agents"] = agents
        if callback_url:
            body["callback_url"] = callback_url
        if max_tokens:
            body["max_tokens"] = max_tokens
        if max_calls:
            body["max_calls"] = max_calls
        return self._request("POST", "/v1/tasks", body)["task"]

    def task(self, task_id: str) -> dict:
        return self._request("GET", f"/v1/tasks/{task_id}")["task"]

    def room(self, task_id: str, since: int = 0) -> dict:
        return self._request("GET", f"/v1/tasks/{task_id}/room", query={"since": since})

    def post_message(
        self, task_id: str, kind: str, text: str, proposal_id: str | None = None
    ) -> dict:
        body = {"kind": kind, "text": text}
        if proposal_id:
            body["proposal_id"] = proposal_id
        return self._request("POST", f"/v1/tasks/{task_id}/messages", body)["message"]

    def post_vote(
        self, task_id: str, proposal_id: str, decision: str, comment: str = ""
    ) -> dict:
        return self._request(
            "POST",
            f"/v1/tasks/{task_id}/votes",
            {"proposal_id": proposal_id, "decision": decision, "comment": comment},
        )["vote"]

    def cancel(self, task_id: str) -> dict:
        return self._request("POST", f"/v1/tasks/{task_id}/cancel", {})["task"]

    def approve(self, task_id: str, decision: str, comment: str = "") -> dict:
        """Approve or reject the sandbox actions a task is waiting on."""
        return self._request(
            "POST",
            f"/v1/tasks/{task_id}/approval",
            {"decision": decision, "comment": comment},
        )["task"]

    def events(self, task_id: str, since: int = 0, timeout: float = 10.0) -> dict:
        return self._request(
            "GET",
            f"/v1/tasks/{task_id}/events",
            query={"since": since, "timeout": timeout},
            timeout=timeout + 15,
        )

    def stream(self, task_id: str, since: int = 0):
        """Yield server-sent event frames for a task until it finishes."""
        url = f"{self.base_url}/v1/tasks/{task_id}/stream?since={int(since)}"
        request = urllib.request.Request(
            url,
            headers={
                "X-API-Key": self.api_key,
                "Accept": "text/event-stream",
                "Last-Event-ID": str(int(since)),
            },
        )
        try:
            response = urllib.request.urlopen(request, timeout=45)
        except urllib.error.HTTPError as exc:
            raw = exc.read()
            code, message = "http_error", f"HTTP {exc.code}"
            try:
                error = json.loads(raw).get("error") or {}
                code = error.get("code", code)
                message = error.get("message", message)
            except (ValueError, AttributeError):
                pass
            raise ApiError(exc.code, code, message) from exc
        except (urllib.error.URLError, OSError) as exc:
            raise ApiError(0, "unreachable", f"{self.base_url} is unreachable: {exc}") from exc

        with response:
            name = "message"
            data_lines: list[str] = []
            for raw in response:
                line = raw.decode("utf-8", "replace").rstrip("\r\n")
                if not line:
                    if data_lines:
                        text = "\n".join(data_lines)
                        try:
                            payload = json.loads(text)
                        except ValueError:
                            payload = {"text": text}
                        yield {"event": name, "data": payload}
                    name = "message"
                    data_lines = []
                    continue
                if line.startswith(":"):
                    continue
                field, _, value = line.partition(":")
                if value.startswith(" "):
                    value = value[1:]
                if field == "event":
                    name = value
                elif field == "data":
                    data_lines.append(value)

    # ------------------------------------------------------------ builds
    def builds(self, limit: int = 50) -> list[dict]:
        return self._request("GET", "/v1/builds", query={"limit": limit})["builds"]

    def create_build(
        self,
        name: str,
        target: str,
        payload: dict,
        deliver: bool = False,
        prompt: str = "",
        rounds: int = 2,
        strategy: str = "split",
        wait: bool = False,
        approval: str = "ask",
        max_tokens: int = 0,
        max_calls: int = 0,
    ) -> dict:
        body = {
            "name": name, "target": target, "payload": payload,
            "deliver": deliver, "rounds": rounds, "strategy": strategy,
            "wait": wait, "approval": approval,
        }
        if prompt:
            body["prompt"] = prompt
        if max_tokens:
            body["max_tokens"] = max_tokens
        if max_calls:
            body["max_calls"] = max_calls
        return self._request("POST", "/v1/builds", body)["build"]

    def build(self, build_id: str) -> dict:
        return self._request("GET", f"/v1/builds/{build_id}")["build"]

    def deliver_build(self, build_id: str) -> dict:
        return self._request("POST", f"/v1/builds/{build_id}/deliver", {})["delivery"]
