"""``coopagents doctor``: what this install is, in a form someone can read.

A bug report that starts with "it does not work" cannot be acted on. The
report this builds answers the questions that decide what to look at next -
which version and build is running, from which source, which data folder, is a
server already listening, is the log growing, is an update available - and it
prints them, or zips them, without a single API key in it.

Every string goes through :func:`redact` before it is printed, written or
zipped: key-shaped tokens, ``TOKEN=value`` pairs, ``Authorization`` values and
credentials inside URLs are replaced. The ``.env`` beside the exe is reported
by the names of its settings only; its values are never read into the report.
"""

from __future__ import annotations

import json
import os
import platform
import re
import sys
import urllib.request
import zipfile
from datetime import datetime, timezone
from pathlib import Path

from . import update as updates
from .applog import log_path
from .config import VERSION, Settings

REDACTED = "<redacted>"
MAX_LOG_LINES = 60
MAX_ZIP_LOG_BYTES = 1_500_000

# Everything here is a shape a key takes on this machine: our own sk-ag-/sk-cl-
# keys, OpenAI-style keys, GitHub tokens, and any long random token in a
# KEY=value pair.
_TOKENS = (
    re.compile(r"\bsk-(?:ag-|cl-|live-|test-)?[A-Za-z0-9_\-]{12,}"),
    re.compile(r"\bgh[pousr]_[A-Za-z0-9]{20,}"),
    re.compile(r"\bgithub_pat_[A-Za-z0-9_]{20,}"),
    re.compile(r"\b[A-Za-z0-9_\-]{40,}\b"),  # a bare token with no prefix
)
# `Authorization: Bearer ...` carries whatever follows on the same line.
_HEADER = re.compile(r"(?i)\b((?:authorization|x-api-key)\s*:\s*)[^\r\n]+")
_URL_CREDENTIALS = re.compile(r"(?i)\b([a-z][a-z0-9+.-]*://)[^/\s:@]+:[^/\s@]+@")
_ASSIGNMENT = re.compile(
    r"(?i)\b([A-Za-z0-9_.\-]*(?:key|token|secret|password|passwd|credential)"
    r"[A-Za-z0-9_.\-]*)\s*[=:]\s*(\"[^\"]*\"|'[^']*'|[^\s,;]+)"
)


# Words that describe a setting without being one: "provider key: yes" is a
# report line, not a secret, and redacting it would make the report useless.
_INERT = {
    "", "yes", "no", "on", "off", "true", "false", "set", "unset",
    "present", "absent", "none", "not checked",
}


def _mask_assignment(match: re.Match) -> str:
    value = match.group(2).strip().strip("\"'").lower()
    if value in _INERT:
        return match.group(0)
    return f"{match.group(1)}={REDACTED}"


def redact(text) -> str:
    """Replace anything that looks like a credential in ``text``."""
    out = str(text or "")
    out = _HEADER.sub(lambda match: f"{match.group(1)}{REDACTED}", out)
    out = _URL_CREDENTIALS.sub(lambda match: f"{match.group(1)}{REDACTED}@", out)
    for pattern in _TOKENS:
        out = pattern.sub(REDACTED, out)
    out = _ASSIGNMENT.sub(_mask_assignment, out)
    return out


# ------------------------------------------------------------------ gatherers
def _frozen() -> bool:
    return bool(getattr(sys, "frozen", False))


def build_info() -> dict:
    """The provenance record beside the installed (or built) exe."""
    candidates = []
    if _frozen():
        candidates.append(Path(sys.executable).resolve().parent / "build-info.json")
    candidates.append(
        Path(__file__).resolve().parent.parent / "dist" / "CoopAgents"
        / "build-info.json"
    )
    for path in candidates:
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if isinstance(data, dict):
            signing = data.get("signing") or {}
            return {
                "path": str(path),
                "version": str(data.get("version") or ""),
                "built_at": str(data.get("built_at") or ""),
                "source_sha256": str(data.get("source_sha256") or ""),
                "source_files": data.get("source_files") or 0,
                "signing": str(signing.get("status") or "unsigned"),
                "signer": str(signing.get("signer") or ""),
                "artifacts": {
                    name: str(record.get("sha256") or "")
                    for name, record in (data.get("artifacts") or {}).items()
                    if isinstance(record, dict)
                },
            }
    return {}


def _hash_matches(path: Path, expected: str) -> bool | None:
    if not expected or not path.is_file():
        return None
    digest = __import__("hashlib").sha256()
    try:
        with path.open("rb") as handle:
            for chunk in iter(lambda: handle.read(1 << 20), b""):
                digest.update(chunk)
    except OSError:
        return None
    return digest.hexdigest() == expected


def artifact_state(info: dict, folder: Path | None = None) -> dict:
    """Do the exes on disk still hash to what the build recorded?"""
    if not info:
        return {}
    if folder is None:
        folder = (Path(sys.executable).resolve().parent if _frozen()
                  else Path(__file__).resolve().parent.parent / "dist" / "CoopAgents")
    state = {}
    for name, expected in (info.get("artifacts") or {}).items():
        state[name] = _hash_matches(Path(folder) / name, expected)
    return state


def server_state(data_dir) -> dict:
    """The recorded endpoint, and whether it answers right now."""
    path = Path(data_dir) / "endpoint.json"
    try:
        recorded = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        recorded = {}
    if not isinstance(recorded, dict):
        recorded = {}
    url = str(recorded.get("url") or "").strip()
    state = {
        "endpoint_file": path.is_file(),
        "url": url,
        "pid": recorded.get("pid"),
        "answers": False,
    }
    if url:
        try:
            with urllib.request.urlopen(url.rstrip("/") + "/health", timeout=1.5) as response:
                state["answers"] = 200 <= response.status < 300
        except (OSError, ValueError):
            state["answers"] = False
    return state


def registry_summary(settings: Settings) -> dict:
    """Agents and connections by name; keys are reported as present or not."""
    from .config import Registry

    try:
        registry = Registry(Path(settings.data_dir) / "registry.json")
    except Exception as exc:  # a corrupt registry is itself worth reporting
        return {"error": f"{type(exc).__name__}: {exc}"}
    return {
        "agents": [
            {
                "id": agent.id,
                "role": agent.role,
                "provider": agent.provider,
                "enabled": bool(agent.enabled),
                "has_provider_key": bool(agent.provider_key),
            }
            for agent in registry.agents()
        ],
        "clients": len(registry.clients()),
    }


def env_names() -> list[str]:
    """Credential settings that are set, by name only - never their values."""
    interesting = ("_KEY", "_TOKEN", "_SECRET", "_PASSWORD")
    return sorted(
        name for name in os.environ
        if name.upper().endswith(interesting)
    )


def env_file_keys(path) -> list[str]:
    """The names in a ``.env``; the values are never read out of this file."""
    try:
        lines = Path(path).read_text(encoding="utf-8").splitlines()
    except OSError:
        return []
    names = []
    for raw in lines:
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        names.append(redact(line.split("=", 1)[0].strip()))
    return names


def _log_state(path: Path) -> dict:
    state = {"path": str(path), "exists": path.is_file()}
    for candidate in sorted(path.parent.glob(path.name + "*")) if path.parent.is_dir() else []:
        if candidate.is_file():
            state[candidate.name] = f"{candidate.stat().st_size} bytes"
    return state


def tail(path: Path, lines: int = MAX_LOG_LINES) -> list[str]:
    """The last ``lines`` of a log, redacted, without loading a huge file."""
    try:
        size = path.stat().st_size
    except OSError:
        return []
    window = min(size, 256 * 1024)
    try:
        with path.open("rb") as handle:
            handle.seek(size - window)
            text = handle.read().decode("utf-8", "replace")
    except OSError:
        return []
    return [redact(line) for line in text.splitlines()[-max(1, lines):]]


# -------------------------------------------------------------------- report
def collect(settings: Settings | None = None) -> dict:
    settings = settings or Settings.load()
    data_dir = Path(settings.data_dir)
    info = build_info()
    from .config import env_file

    return {
        "app": "CoopAgents",
        "version": VERSION,
        "generated_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "frozen": _frozen(),
        "python": platform.python_version(),
        "executable": sys.executable,
        "platform": platform.platform(),
        "install_dir": str(Path(sys.executable).resolve().parent) if _frozen() else "",
        "data_dir": str(data_dir),
        "build": info,
        "hashes": artifact_state(info),
        "log": _log_state(log_path(data_dir)),
        "env_file": {
            "path": str(env_file()),
            "exists": Path(env_file()).is_file(),
            "names": env_file_keys(env_file()),
        },
        "env_set": env_names(),
        "server": server_state(data_dir),
        "registry": registry_summary(settings),
        "update": updates.cached(data_dir) or {"status": "not checked"},
    }


def _yes(value) -> str:
    return {True: "yes", False: "no", None: "not checked"}.get(value, str(value))


def report(settings: Settings | None = None, log_lines: int = MAX_LOG_LINES) -> str:
    """A plain-text report that is safe to paste into an issue."""
    settings = settings or Settings.load()
    data = collect(settings)
    build = data.get("build") or {}
    lines = [
        f"CoopAgents doctor - {data['generated_at']}",
        "",
        f"version        {data['version']}",
        f"running as     {'installed app' if data['frozen'] else 'source checkout'}",
        f"python         {data['python']}",
        f"executable     {data['executable']}",
        f"platform       {data['platform']}",
    ]
    if data["install_dir"]:
        lines.append(f"install folder {data['install_dir']}")
    lines += [
        f"data folder    {data['data_dir']}",
        "",
        "build",
    ]
    if build:
        lines += [
            f"  version      {build.get('version') or '?'}",
            f"  built        {build.get('built_at') or '?'}",
            f"  source       {str(build.get('source_sha256') or '?')[:12]} "
            f"({build.get('source_files') or '?'} files)",
            f"  signing      {build.get('signing') or 'unsigned'}"
            + (f" ({build.get('signer')})" if build.get("signer") else ""),
            f"  record       {build.get('path')}",
        ]
        for name, matched in (data.get("hashes") or {}).items():
            lines.append(f"  {name:<12} hash matches the record: {_yes(matched)}")
    else:
        lines.append("  no build-info.json - this install has no provenance record")

    server = data.get("server") or {}
    lines += [
        "",
        "server",
        f"  endpoint     {server.get('url') or 'not recorded'}",
        f"  answers      {'yes' if server.get('answers') else 'no'}"
        f"{' (pid ' + str(server.get('pid')) + ')' if server.get('pid') else ''}",
        "",
        "registry",
    ]
    registry = data.get("registry") or {}
    if registry.get("error"):
        lines.append(f"  unreadable: {registry['error']}")
    else:
        lines.append(f"  {len(registry.get('agents') or [])} agent(s), "
                     f"{registry.get('clients', 0)} client(s)")
        for agent in registry.get("agents") or []:
            lines.append(
                f"  {agent['id']:<14} {agent['role']:<10} {agent['provider']:<10} "
                f"{'on' if agent['enabled'] else 'off':<4} "
                f"provider key: {'yes' if agent['has_provider_key'] else 'no'}"
            )
    env_file = data.get("env_file") or {}
    lines += [
        "",
        "settings",
        f"  .env         {env_file.get('path')} "
        f"({'found' if env_file.get('exists') else 'not found'})",
    ]
    if env_file.get("names"):
        lines.append(f"  .env names   {', '.join(env_file['names'])}")
    if data.get("env_set"):
        lines.append(f"  set in env   {', '.join(data['env_set'])}")
    update = data.get("update") or {}
    lines += [
        "",
        "update",
        f"  status       {update.get('status')}",
    ]
    if update.get("repo"):
        lines.append(f"  repository   {update['repo']}")
    if update.get("latest"):
        lines.append(f"  latest       {update['latest']} "
                     f"(running {update.get('current')})")
    if update.get("error"):
        lines.append(f"  last error   {update['error']}")
    if update.get("status") == "unconfigured":
        lines.append("  set COOPAGENTS_UPDATE_REPO=owner/name to check for updates")
    log = data.get("log") or {}
    lines += [
        "",
        f"log            {log.get('path')}",
        *(f"  {name}: {size}" for name, size in log.items()
          if name not in {"path", "exists"}),
    ]
    tail_lines = tail(log_path(data["data_dir"]), log_lines)
    if tail_lines:
        lines += ["", f"last {len(tail_lines)} log line(s)", *tail_lines]
    return "\n".join(redact(line) for line in lines) + "\n"


def bundle(settings: Settings | None = None, folder=None) -> Path:
    """Write the report and a redacted copy of the log into one zip."""
    settings = settings or Settings.load()
    data_dir = Path(settings.data_dir)
    stamp = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S")
    target = Path(folder) if folder else data_dir / f"diagnostics-{stamp}.zip"
    target.parent.mkdir(parents=True, exist_ok=True)
    text = report(settings)
    log = log_path(data_dir)
    payload = ""
    if log.is_file():
        try:
            raw = log.read_bytes()[-MAX_ZIP_LOG_BYTES:]
            payload = redact(raw.decode("utf-8", "replace"))
        except OSError:
            payload = ""
    with zipfile.ZipFile(target, "w", zipfile.ZIP_DEFLATED) as archive:
        archive.writestr("doctor.txt", text)
        if payload:
            archive.writestr("coopagents.log", payload)
    return target
