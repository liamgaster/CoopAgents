"""Settings, the agent registry and the API key each agent/client owns."""

from __future__ import annotations

import json
import os
import re
import secrets
import sys
import threading
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path

from .secrets import PREFIX as SEALED_PREFIX, available as seal_available, protect, unprotect

APP_NAME = "coopagents"
VERSION = "0.1.0"

# The release page the app checks for updates at. A fresh install therefore
# knows where to look; COOPAGENTS_UPDATE_REPO (environment or the app's .env)
# overrides it, and "none" turns the check off.
UPDATE_REPO = "liamgaster/CoopAgents"

ROLES = ("planner", "researcher", "builder", "critic")
PROVIDERS = (
    "local", "openai", "opencode", "openrouter", "nanogpt", "minimax", "synthetic",
)

# How the GUI names each provider, and the endpoint/model it fills in.
PROVIDER_LABELS = {
    "local": "local (offline stand-in)",
    "openai": "openai (any OpenAI-compatible endpoint)",
    "opencode": "opencode (OpenCode Zen gateway)",
    "openrouter": "OpenRouter (one key, every model)",
    "nanogpt": "NanoGPT (one key, every model)",
    "minimax": "MiniMax (M-series coding plan)",
    "synthetic": "Synthetic (any client)",
}
PROVIDER_BASE_URLS = {
    "openai": "https://api.openai.com/v1",
    "opencode": "https://opencode.ai/zen/v1",
    "openrouter": "https://openrouter.ai/api/v1",
    "nanogpt": "https://api.nano-gpt.com/api/v1",
    "minimax": "https://api.minimax.io/v1",
    "synthetic": "https://api.synthetic.new/v1",
}
PROVIDER_MODELS = {
    "local": "local-v1",
    "openai": "gpt-6-luna",
    "opencode": "glm-5.3",
    "openrouter": "openrouter/free",
    "nanogpt": "auto-model-basic",
    "minimax": "MiniMax-M3",
    "synthetic": "syn:large:text",
}

# Where a developer signs in to create a key for each provider. The UI puts
# this on a button, so connecting an agent never means hunting for the page.
PROVIDER_KEY_URLS = {
    "openai": "https://platform.openai.com/api-keys",
    "opencode": "https://opencode.ai/console/account",
    "openrouter": "https://openrouter.ai/keys",
    "nanogpt": "https://nano-gpt.com/api",
    "minimax": "https://platform.minimax.io/console/keys",
    "synthetic": "https://dev.synthetic.new/keys",
}


def default_model(provider: str) -> str:
    return PROVIDER_MODELS.get(provider) or PROVIDER_MODELS["local"]


def default_base_url(provider: str) -> str:
    return PROVIDER_BASE_URLS.get(provider, "")


def provider_key_url(provider: str) -> str:
    """The provider's own page for signing in and copying an API key."""
    return PROVIDER_KEY_URLS.get(provider, "")


def connectable_providers() -> list[dict]:
    """The providers an operator can connect with one key, in menu order."""
    return [
        {
            "slug": slug,
            "label": PROVIDER_LABELS.get(slug, slug),
            "base_url": default_base_url(slug),
            "model": default_model(slug),
            "key_url": provider_key_url(slug),
        }
        for slug in PROVIDERS
        if slug != "local"
    ]

# id, display name, role
DEFAULT_AGENTS = (
    ("planner", "Planner", "planner"),
    ("researcher", "Researcher", "researcher"),
    ("builder", "Builder", "builder"),
    ("critic", "Critic", "critic"),
)

PROJECT_ROOT = Path(__file__).resolve().parent.parent


def _frozen() -> bool:
    return bool(getattr(sys, "frozen", False))


def default_data_dir() -> Path:
    """Where settings, the registry and task workspaces live.

    A packaged build has no writable source tree: its code sits in a temporary
    extraction directory, so keep data with the user's other app data instead.
    """
    if _frozen():
        base = os.environ.get("LOCALAPPDATA") or str(Path.home() / "AppData" / "Local")
        return Path(base) / "CoopAgents"
    return PROJECT_ROOT / "data"


def env_file() -> Path:
    """The .env a packaged app reads, next to its exe; the repo one otherwise."""
    if _frozen():
        return Path(sys.executable).resolve().parent / ".env"
    return PROJECT_ROOT / ".env"


def _load_env_file(path: Path) -> None:
    """Read simple KEY=VALUE lines; real environment variables win."""
    if not path.is_file():
        return
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except OSError:
        return
    for raw in lines:
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        key = key.strip()
        if not key or key in os.environ:
            continue
        os.environ[key] = value.strip().strip('"').strip("'")


def new_key(prefix: str) -> str:
    return f"{prefix}-{secrets.token_hex(16)}"


def new_id() -> str:
    return uuid.uuid4().hex


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


@dataclass
class Settings:
    host: str = "127.0.0.1"
    port: int = 8765
    data_dir: Path = field(default_factory=default_data_dir)
    max_workers: int = 4
    game_server_url: str = ""
    game_server_key: str = ""
    game_server_name: str = ""
    approval_timeout: float = 600.0
    # Default ceilings for tasks that do not set their own; 0 means no ceiling.
    max_task_tokens: int = 0
    max_task_calls: int = 0

    @classmethod
    def load(cls) -> "Settings":
        _load_env_file(env_file())
        home = os.environ.get("COOPAGENTS_HOME", "").strip()
        try:
            port = int(os.environ.get("COOPAGENTS_PORT", "8765"))
        except ValueError:
            port = 8765
        try:
            workers = int(os.environ.get("COOPAGENTS_WORKERS", "4"))
        except ValueError:
            workers = 4
        try:
            approval_timeout = float(os.environ.get("COOPAGENTS_APPROVAL_TIMEOUT", "600"))
        except ValueError:
            approval_timeout = 600.0
        try:
            max_task_tokens = int(os.environ.get("COOPAGENTS_MAX_TASK_TOKENS", "0"))
        except ValueError:
            max_task_tokens = 0
        try:
            max_task_calls = int(os.environ.get("COOPAGENTS_MAX_TASK_CALLS", "0"))
        except ValueError:
            max_task_calls = 0
        return cls(
            host=os.environ.get("COOPAGENTS_HOST", "127.0.0.1"),
            port=port,
            data_dir=Path(home).expanduser() if home else default_data_dir(),
            max_workers=max(1, workers),
            game_server_url=os.environ.get("GAME_SERVER_URL", ""),
            game_server_key=os.environ.get("GAME_SERVER_KEY", ""),
            game_server_name=os.environ.get("GAME_SERVER_NAME", ""),
            approval_timeout=max(5.0, approval_timeout),
            max_task_tokens=max(0, max_task_tokens),
            max_task_calls=max(0, max_task_calls),
        )


@dataclass
class AgentConfig:
    """One cooperating agent.

    access_key   -- the key this agent presents to our own API.
    provider_key -- the key for the upstream model endpoint this agent calls
                    (e.g. a cloud or game-server model gateway).
    """

    id: str
    name: str
    role: str = "builder"
    provider: str = "local"
    model: str = "local-v1"
    base_url: str = ""
    access_key: str = ""
    provider_key: str = ""
    enabled: bool = True

    def public(self, include_keys: bool = False) -> dict:
        data = {
            "id": self.id,
            "name": self.name,
            "role": self.role,
            "provider": self.provider,
            "model": self.model,
            "base_url": self.base_url,
            "enabled": bool(self.enabled),
            "has_provider_key": bool(self.provider_key),
        }
        if include_keys:
            data["access_key"] = self.access_key
        return data


class Registry:
    """JSON registry of agents and clients, each with their own API key."""

    def __init__(self, path: Path):
        self.path = Path(path)
        self._lock = threading.RLock()
        self._agents: dict[str, AgentConfig] = {}
        self._clients: dict[str, dict] = {}
        self.load()

    # ---------------------------------------------------------------- io
    def load(self) -> None:
        with self._lock:
            data: dict = {}
            if self.path.is_file():
                try:
                    data = json.loads(self.path.read_text(encoding="utf-8"))
                except (OSError, ValueError):
                    data = {}
            for item in data.get("agents", []):
                try:
                    agent = AgentConfig(**item)
                except TypeError:
                    continue
                agent.access_key = unprotect(agent.access_key)
                if not agent.access_key:
                    agent.access_key = new_key("sk-ag")
                agent.provider_key = unprotect(agent.provider_key)
                self._agents[agent.id] = agent
            for item in data.get("clients", []):
                if isinstance(item, dict) and item.get("access_key"):
                    key = unprotect(str(item["access_key"]))
                    if key:
                        self._clients[str(item.get("id") or "client")] = {
                            **item, "access_key": key
                        }
            changed = False
            if not self._agents:
                self._bootstrap_agents()
                changed = True
            if not self._clients:
                self._clients["operator"] = {
                    "id": "operator",
                    "name": "GUI / operator",
                    "access_key": new_key("sk-cl"),
                }
                changed = True
            if changed or self._reseal_needed(data):
                self.save()

    @staticmethod
    def _reseal_needed(data: dict) -> bool:
        """True when an older registry still has a readable secret in it.

        Registry files written before DPAPI support hold plain-text keys. They
        are read either way; one save puts them behind the current user again,
        so the migration does not wait for the next key change.
        """
        if not seal_available():
            return False
        values: list[str] = []
        agents = data.get("agents") if isinstance(data.get("agents"), list) else []
        clients = data.get("clients") if isinstance(data.get("clients"), list) else []
        for item in agents:
            if isinstance(item, dict):
                values += [str(item.get("access_key") or ""),
                           str(item.get("provider_key") or "")]
        for item in clients:
            if isinstance(item, dict):
                values.append(str(item.get("access_key") or ""))
        return any(value and not value.startswith(SEALED_PREFIX) for value in values)

    def save(self) -> None:
        with self._lock:
            data = {
                "agents": [
                    {
                        "id": a.id,
                        "name": a.name,
                        "role": a.role,
                        "provider": a.provider,
                        "model": a.model,
                        "base_url": a.base_url,
                        "access_key": protect(a.access_key),
                        "provider_key": protect(a.provider_key),
                        "enabled": a.enabled,
                    }
                    for a in self._agents.values()
                ],
                "clients": [
                    {**c, "access_key": protect(str(c.get("access_key") or ""))}
                    for c in self._clients.values()
                ],
            }
            self.path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.path.with_suffix(".tmp")
            tmp.write_text(json.dumps(data, indent=2), encoding="utf-8")
            os.replace(tmp, self.path)

    def _bootstrap_agents(self) -> None:
        for agent_id, name, role in DEFAULT_AGENTS:
            self._agents[agent_id] = AgentConfig(
                id=agent_id, name=name, role=role, access_key=new_key("sk-ag")
            )

    # ------------------------------------------------------------ queries
    def agents(self) -> list[AgentConfig]:
        with self._lock:
            order = {role: i for i, role in enumerate(ROLES)}
            return sorted(
                self._agents.values(),
                key=lambda a: (order.get(a.role, len(ROLES)), a.id),
            )

    def get_agent(self, agent_id: str) -> AgentConfig | None:
        with self._lock:
            return self._agents.get(agent_id)

    def clients(self) -> list[dict]:
        with self._lock:
            return [dict(c) for c in self._clients.values()]

    @property
    def operator_key(self) -> str:
        with self._lock:
            return str(self._clients.get("operator", {}).get("access_key", ""))

    def principal_by_key(self, key: str) -> dict | None:
        """Resolve a presented API key to {'kind': 'client'|'agent', ...}."""
        if not key:
            return None
        with self._lock:
            for client in self._clients.values():
                if secrets.compare_digest(str(client.get("access_key", "")), key):
                    return {
                        "kind": "client",
                        "id": str(client.get("id")),
                        "name": str(client.get("name") or client.get("id")),
                    }
            for agent in self._agents.values():
                if secrets.compare_digest(agent.access_key, key):
                    return {"kind": "agent", "id": agent.id, "name": agent.name}
        return None

    # ------------------------------------------------------------ mutations
    def add_agent(
        self,
        name: str,
        role: str = "builder",
        provider: str = "local",
        model: str = "",
        base_url: str = "",
        provider_key: str = "",
    ) -> AgentConfig:
        name = (name or "").strip() or "Agent"
        role = role if role in ROLES else "builder"
        provider = provider if provider in PROVIDERS else "local"
        with self._lock:
            base = re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-") or "agent"
            agent_id = base
            n = 2
            while agent_id in self._agents:
                agent_id = f"{base}-{n}"
                n += 1
            agent = AgentConfig(
                id=agent_id,
                name=name,
                role=role,
                provider=provider,
                model=model or default_model(provider),
                base_url=base_url.strip(),
                access_key=new_key("sk-ag"),
                provider_key=provider_key.strip(),
            )
            self._agents[agent_id] = agent
            self.save()
            return agent

    def update_agent(self, agent_id: str, **fields) -> AgentConfig | None:
        allowed = {"name", "role", "provider", "model", "base_url", "provider_key", "enabled"}
        with self._lock:
            agent = self._agents.get(agent_id)
            if agent is None:
                return None
            for key, value in fields.items():
                if key not in allowed or value is None:
                    continue
                if key == "role" and value not in ROLES:
                    continue
                if key == "provider" and value not in PROVIDERS:
                    continue
                if key == "enabled":
                    value = bool(value)
                setattr(agent, key, value)
            self.save()
            return agent

    def agent_keys(self) -> list[tuple[str, str]]:
        with self._lock:
            return [(a.id, a.access_key) for a in self.agents()]
