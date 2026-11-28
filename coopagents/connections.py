"""Outbound account connections (GitHub and other sites), stored locally.

A connection is a service, the account it belongs to and the token that reaches
it. Tokens live only in `<data>/connections.json` on this machine; they are
never sent to the CoopAgents API and never shown again in the window.
"""

from __future__ import annotations

import json
import os
import urllib.error
import urllib.request
import uuid
from dataclasses import asdict, dataclass, field
from pathlib import Path

from .config import utc_now
from .secrets import protect, unprotect


@dataclass(frozen=True)
class Service:
    """A site we know how to talk to, and how to prove the token works."""

    slug: str
    label: str
    base_url: str
    probe_path: str = ""
    token_hint: str = "token or API key"
    headers: dict = field(default_factory=dict)


SERVICES: dict[str, Service] = {
    service.slug: service
    for service in (
        Service(
            "github", "GitHub", "https://api.github.com", "/user",
            "personal access token (classic `repo`, or a fine-grained token)",
            {"Accept": "application/vnd.github+json"},
        ),
        Service(
            "gitlab", "GitLab", "https://gitlab.com/api/v4", "/user",
            "personal access token with `api` scope",
        ),
        Service(
            "notion", "Notion", "https://api.notion.com/v1", "/users/me",
            "internal integration token",
            {"Notion-Version": "2022-06-28"},
        ),
        Service(
            "slack", "Slack", "https://slack.com/api", "/auth.test",
            "bot or user OAuth token",
        ),
        Service(
            "google-drive", "Google Drive", "https://www.googleapis.com/drive/v3",
            "/about?fields=user", "OAuth access token",
        ),
        Service(
            "custom", "Other site", "", "", "token or API key",
        ),
    )
}


def service_for(slug: str) -> Service:
    return SERVICES.get(slug) or SERVICES["custom"]


def mask(token: str) -> str:
    token = str(token or "")
    if not token:
        return ""
    if len(token) <= 8:
        return "•" * len(token)
    return f"••••{token[-4:]}"


@dataclass
class Connection:
    """One connected account: a site, a label and the token that reaches it."""

    id: str
    service: str = "github"
    label: str = ""
    account: str = ""
    base_url: str = ""
    token: str = ""
    created: str = field(default_factory=utc_now)

    @property
    def preset(self) -> Service:
        return service_for(self.service)

    @property
    def url(self) -> str:
        return (self.base_url or self.preset.base_url).rstrip("/")

    def public(self) -> dict:
        data = asdict(self)
        data["token"] = mask(self.token)
        data["has_token"] = bool(self.token)
        return data


def _account_from(body: dict, service: Service) -> str:
    """Pick a human handle out of whatever the site's profile route returned."""
    if not isinstance(body, dict):
        return ""
    for key in ("login", "username", "name", "display_name", "email"):
        value = body.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip()
    user = body.get("user")
    if isinstance(user, dict):
        for key in ("display_name", "email", "name"):
            value = user.get(key)
            if isinstance(value, str) and value.strip():
                return value.strip()
    bot = body.get("bot") if service.slug == "slack" else None
    if isinstance(bot, dict):
        return " ".join(str(part) for part in bot.values() if part)
    return ""


def probe(connection: Connection, timeout: float = 15.0) -> dict:
    """Ask the site who the token belongs to. Never raises."""
    service = connection.preset
    url = (connection.base_url or service.base_url or "").rstrip("/")
    if not url:
        return {"ok": False, "error": "set the site's base URL first"}
    if service.probe_path:
        url += "/" + service.probe_path.lstrip("/")
    headers = {"Accept": "application/json", **service.headers}
    if connection.token:
        headers["Authorization"] = f"Bearer {connection.token}"
    request = urllib.request.Request(url, method="GET", headers=headers)
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            raw = response.read(4000)
            status = getattr(response, "status", 200)
    except urllib.error.HTTPError as exc:
        detail = exc.read()[:300].decode("utf-8", "replace")
        exc.close()
        return {
            "ok": False,
            "status": exc.code,
            "error": f"HTTP {exc.code}: {detail}".strip(),
        }
    except (urllib.error.URLError, OSError) as exc:
        return {"ok": False, "error": f"{url} is unreachable: {exc}"}
    try:
        body = json.loads(raw or b"{}")
    except ValueError:
        body = {}
    return {
        "ok": True,
        "status": status,
        "account": _account_from(body, service),
        "detail": f"HTTP {status}",
    }


class ConnectionStore:
    """`connections.json` in the data directory: read, add, update, remove."""

    def __init__(self, path: Path):
        self.path = Path(path)
        self._items: list[Connection] = []
        self.load()

    def load(self) -> None:
        self._items = []
        if not self.path.is_file():
            return
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return
        for item in data.get("connections", []) if isinstance(data, dict) else []:
            if not isinstance(item, dict) or not item.get("id"):
                continue
            try:
                connection = Connection(**item)
            except TypeError:
                continue
            connection.token = unprotect(connection.token)
            self._items.append(connection)

    def save(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        payload = {"connections": [self._stored(c) for c in self._items]}
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps(payload, indent=2), encoding="utf-8")
        try:
            os.chmod(tmp, 0o600)
        except OSError:  # Windows: the file inherits the folder's permissions
            pass
        os.replace(tmp, self.path)

    @staticmethod
    def _stored(connection: Connection) -> dict:
        """The on-disk form: the token is sealed, the rest is unchanged."""
        item = asdict(connection)
        item["token"] = protect(connection.token)
        return item

    def all(self) -> list[Connection]:
        return list(self._items)

    def get(self, connection_id: str) -> Connection | None:
        return next((c for c in self._items if c.id == connection_id), None)

    def upsert(self, connection: Connection) -> Connection:
        if not connection.id:
            connection.id = new_connection_id(connection.service)
        for index, existing in enumerate(self._items):
            if existing.id == connection.id:
                self._items[index] = connection
                break
        else:
            self._items.append(connection)
        self.save()
        return connection

    def remove(self, connection_id: str) -> bool:
        before = len(self._items)
        self._items = [c for c in self._items if c.id != connection_id]
        if len(self._items) == before:
            return False
        self.save()
        return True


def new_connection_id(service: str) -> str:
    slug = service_for(service).slug
    return f"{slug}-{uuid.uuid4().hex[:8]}"


def store_for(data_dir: Path) -> ConnectionStore:
    return ConnectionStore(Path(data_dir) / "connections.json")
