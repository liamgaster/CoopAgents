"""Per-task workspace: confined file writes and allowlisted commands.

Not an OS sandbox: it cannot stop an allowed interpreter from doing whatever it
is asked. It confines paths to the task workspace, refuses absolute/escaping
paths, runs argv lists without a shell, scrubs the environment, and only starts
executables from an allowlist, so an agent's actions stay inside the deliverable.
"""

from __future__ import annotations

import difflib
import os
import subprocess
import time
from pathlib import Path

MAX_FILE_BYTES = 512 * 1024
MAX_READ_BYTES = 128 * 1024
MAX_DIFF_CHARS = 20000
MAX_FILES = 200
MAX_OUTPUT = 20000

DEFAULT_COMMANDS = (
    "python", "python3", "py", "pytest", "node", "npm", "npx", "bun", "deno",
    "cargo", "rustc", "go", "dotnet", "make", "cmake", "git", "godot", "godot4",
)

ENV_KEEP = ("PATH", "PATHEXT", "SYSTEMROOT", "WINDIR", "COMSPEC", "USERPROFILE")


class SandboxError(RuntimeError):
    pass


def allowed_commands() -> set[str]:
    raw = os.environ.get("COOPAGENTS_ALLOWED_COMMANDS", "").strip()
    if raw:
        return {item.strip().lower() for item in raw.split(",") if item.strip()}
    return set(DEFAULT_COMMANDS)


def _command_name(argv0: str) -> str:
    name = Path(argv0.replace("\\", "/")).name.lower()
    if name.endswith(".exe"):
        name = name[:-4]
    return name


# Commands that may run without asking: project tests and linters. A prefix
# matches the start of argv, so flags and paths may follow it. Everything else
# asks, including installs, git, curl and bare interpreter calls.
_PYTHON_MODULES = ("unittest", "pytest", "flake8", "mypy", "pylint", "ruff", "doctest")
CHECK_PREFIXES = (
    ("pytest",), ("py.test",),
    *[(name, "-m", module)
      for name in ("python", "python3", "py") for module in _PYTHON_MODULES],
    ("node", "--test"),
    ("npm", "test"),
    ("npm", "run", "test"), ("npm", "run", "tests"),
    ("npm", "run", "lint"), ("npm", "run", "typecheck"), ("npm", "run", "check"),
    ("bun", "test"), ("bun", "run", "test"), ("bun", "run", "lint"),
    ("deno", "test"), ("deno", "lint"), ("deno", "check"),
    ("cargo", "test"), ("cargo", "check"), ("cargo", "clippy"),
    ("go", "test"), ("go", "vet"),
    ("dotnet", "test"),
    ("make", "test"), ("make", "lint"), ("make", "check"),
)

# A command carrying one of these words, or a URL, may reach the network even
# when its name looks local, so it never auto-approves.
NETWORK_WORDS = frozenset({
    "install", "add", "remove", "uninstall", "update", "upgrade", "publish",
    "deploy", "fetch", "pull", "push", "clone", "login", "download",
})
NETWORK_COMMANDS = frozenset({"curl", "wget", "http", "https", "pip", "pip3"})


def _network_touching(parts: list[str]) -> bool:
    for part in parts[1:]:
        if "://" in part or part.strip().lower().lstrip("-") in NETWORK_WORDS:
            return True
    return False


def is_local_check(argv) -> bool:
    """True for an allowlisted test or lint command with no network-touching part."""
    if not isinstance(argv, (list, tuple)) or not argv:
        return False
    parts = [str(part) for part in argv]
    name = _command_name(parts[0])
    if name in NETWORK_COMMANDS or name not in allowed_commands():
        return False
    if _network_touching(parts):
        return False
    return any(tuple(parts[: len(prefix)]) == prefix for prefix in CHECK_PREFIXES)


def approval_for(action) -> str:
    """The approval one sandbox action needs: 'auto' or 'ask'."""
    if not isinstance(action, dict):
        return "ask"
    tool = str(action.get("tool") or "").lower()
    if tool == "read_file":
        return "auto"
    if tool == "run" and is_local_check(action.get("argv") or []):
        return "auto"
    return "ask"


class Workspace:
    def __init__(self, root: Path | str):
        self.root = Path(root).resolve()
        self.root.mkdir(parents=True, exist_ok=True)
        (self.root / ".tmp").mkdir(exist_ok=True)

    # ------------------------------------------------------------ paths
    def _safe_path(self, rel) -> Path:
        text = str(rel or "").strip().replace("\\", "/")
        if not text:
            raise SandboxError("empty path")
        first = text.split("/", 1)[0]
        if text.startswith("/") or ":" in first:
            raise SandboxError(f"absolute paths are not allowed: {rel}")
        target = (self.root / text).resolve()
        if target != self.root and self.root not in target.parents:
            raise SandboxError(f"path escapes the task workspace: {rel}")
        if target == self.root:
            raise SandboxError("a path must name a file, not the workspace root")
        return target

    def _file_count(self) -> int:
        return sum(1 for path in self.root.rglob("*") if path.is_file())

    def write(self, rel, content) -> dict:
        target = self._safe_path(rel)
        data = str(content or "").encode("utf-8")
        if len(data) > MAX_FILE_BYTES:
            raise SandboxError(
                f"{rel} is {len(data)} bytes; the limit is {MAX_FILE_BYTES}"
            )
        if not target.exists() and self._file_count() >= MAX_FILES:
            raise SandboxError(f"the workspace already has {MAX_FILES} files")
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(data)
        return {"path": str(rel).replace("\\", "/"), "bytes": len(data)}

    def read(self, rel, max_bytes: int = MAX_READ_BYTES) -> dict:
        """Read one workspace file, confined like a write and size-capped."""
        target = self._safe_path(rel)
        if not target.is_file():
            raise SandboxError(f"no such file in the workspace: {rel}")
        try:
            limit = max(1, min(MAX_READ_BYTES, int(max_bytes)))
        except (TypeError, ValueError):
            limit = MAX_READ_BYTES
        size = target.stat().st_size
        with target.open("rb") as handle:
            raw = handle.read(limit)
        return {
            "path": str(rel).replace("\\", "/"),
            "bytes": size,
            "read_bytes": len(raw),
            "truncated": size > len(raw),
            "content": raw.decode("utf-8", "replace"),
        }

    def diff(self, rel, content) -> dict:
        """A unified diff of what writing `content` to `rel` would change.

        The operator approves a list of writes; this shows the actual edit so
        that approval is a review of the change, not of a file name.
        """
        target = self._safe_path(rel)
        path = str(rel).replace("\\", "/")
        old = ""
        if target.is_file():
            try:
                with target.open("r", encoding="utf-8", errors="replace") as handle:
                    old = handle.read(MAX_READ_BYTES)
            except OSError:
                old = ""
        new = str(content or "")
        if old == new:
            return {"path": path, "diff": "", "truncated": False, "changed": False}
        text = "".join(difflib.unified_diff(
            old.splitlines(keepends=True),
            new.splitlines(keepends=True),
            fromfile=f"a/{path}" if old else "/dev/null",
            tofile=f"b/{path}",
            n=3,
        ))
        truncated = len(text) > MAX_DIFF_CHARS
        if truncated:
            text = text[:MAX_DIFF_CHARS] + "\n… diff truncated …\n"
        return {
            "path": path,
            "diff": text,
            "truncated": truncated,
            "changed": True,
            "new": not old,
        }

    def listing(self, limit: int = 200) -> list[str]:
        out = []
        for path in sorted(self.root.rglob("*")):
            if path.is_file():
                out.append(str(path.relative_to(self.root)).replace("\\", "/"))
            if len(out) >= limit:
                break
        return out

    # --------------------------------------------------------- commands
    def run(self, argv, timeout: float = 60) -> dict:
        if (
            not isinstance(argv, (list, tuple))
            or not argv
            or not all(isinstance(part, str) and part for part in argv)
        ):
            raise SandboxError("argv must be a non-empty list of strings")
        name = _command_name(argv[0])
        allowed = allowed_commands()
        if name not in allowed:
            raise SandboxError(
                f"command not allowed: {name} (allowed: {', '.join(sorted(allowed))})"
            )
        try:
            seconds = float(timeout)
        except (TypeError, ValueError):
            seconds = 60.0
        seconds = max(1.0, min(300.0, seconds))

        env = {key: os.environ[key] for key in ENV_KEEP if key in os.environ}
        env.update({
            "HOME": str(self.root),
            "TEMP": str(self.root / ".tmp"),
            "TMP": str(self.root / ".tmp"),
            "PYTHONIOENCODING": "utf-8",
        })
        started = time.perf_counter()
        try:
            proc = subprocess.run(
                [str(part) for part in argv],
                cwd=str(self.root),
                capture_output=True,
                timeout=seconds,
                env=env,
            )
        except FileNotFoundError as exc:
            raise SandboxError(f"command not found: {argv[0]}") from exc
        except subprocess.TimeoutExpired:
            return {
                "argv": [str(part) for part in argv],
                "exit_code": None,
                "timed_out": True,
                "stdout": "",
                "stderr": f"timed out after {seconds:.0f}s",
                "duration_ms": int((time.perf_counter() - started) * 1000),
            }
        return {
            "argv": [str(part) for part in argv],
            "exit_code": proc.returncode,
            "timed_out": False,
            "stdout": proc.stdout.decode("utf-8", "replace")[:MAX_OUTPUT],
            "stderr": proc.stderr.decode("utf-8", "replace")[:MAX_OUTPUT],
            "duration_ms": int((time.perf_counter() - started) * 1000),
        }
