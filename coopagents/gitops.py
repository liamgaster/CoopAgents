"""Turn an agreed task into a reviewable branch, and optionally a pull request.

The sandbox works on a copy of the project, so this is where the copy's changes
are put back on top of the project's own history: a throwaway clone of the real
repository, the workspace files copied over it, one commit on a branch, and a
patch file that survives even when no remote is configured.

Pushing and opening a pull request are opt-in (`COOPAGENTS_GIT_PUSH=1` and a
`GITHUB_TOKEN`), and every failure is reported in the returned record instead of
failing the task: a missing remote must never undo agreed, checked work.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import tempfile
import urllib.error
import urllib.request
from pathlib import Path

MAX_PATCH_BYTES = 2 * 1024 * 1024
GITHUB_API = "https://api.github.com"


class GitError(RuntimeError):
    pass


def _env_bool(name: str, default: bool = False) -> bool:
    raw = os.environ.get(name, "").strip().lower()
    if not raw:
        return default
    return raw not in ("0", "false", "no", "off")


def enabled_flag(task: dict) -> bool:
    """Whether this task should commit its result: per task, else the env default."""
    value = (task or {}).get("git")
    if value is None:
        return _env_bool("COOPAGENTS_GIT")
    return bool(value)


def git_available() -> bool:
    return shutil.which("git") is not None


def _git(*argv, cwd, timeout: float = 120, env: dict | None = None):
    try:
        return subprocess.run(
            ["git", *[str(part) for part in argv]],
            cwd=str(cwd),
            capture_output=True,
            timeout=timeout,
            env=env,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise GitError(f"could not run git: {exc}") from exc


def _out(proc) -> str:
    return proc.stdout.decode("utf-8", "replace").strip()


def _err(proc) -> str:
    return proc.stderr.decode("utf-8", "replace").strip()


def is_repo(path: str | Path | None) -> bool:
    if not path or not git_available():
        return False
    try:
        proc = _git("rev-parse", "--is-inside-work-tree", cwd=path, timeout=30)
    except GitError:
        return False
    return proc.returncode == 0 and _out(proc) == "true"


def remote_url(repo: str | Path) -> str:
    try:
        proc = _git("remote", "get-url", "origin", cwd=repo, timeout=30)
    except GitError:
        return ""
    return _out(proc) if proc.returncode == 0 else ""


def _github_slug(url: str) -> tuple[str, str] | None:
    """(owner, repo) for a GitHub remote, https or ssh, with or without .git."""
    match = re.search(r"github\.com[:/]+([^/]+)/([^/#?]+)", str(url or ""))
    if not match:
        return None
    owner, repo = match.group(1), match.group(2)
    if repo.endswith(".git"):
        repo = repo[:-4]
    return (owner, repo) if owner and repo else None


def _scrub(text: str, secret: str) -> str:
    text = str(text or "")
    if secret:
        text = text.replace(secret, "***")
    return " ".join(text.split())[:600]


def _branch_name(task_id: str) -> str:
    clean = re.sub(r"[^A-Za-z0-9._-]+", "-", str(task_id or "task"))[:40].strip("-")
    return f"coopagents/{clean or 'task'}"


def _copy_workspace(workspace: Path, clone: Path) -> None:
    """Put the task workspace's files over the clone, never its .git or temp."""
    ignore = shutil.ignore_patterns(".git", ".tmp", "*.pyc", "__pycache__")
    shutil.copytree(workspace, clone, dirs_exist_ok=True, ignore=ignore)


def _patch_text(clone: Path) -> str:
    proc = _git("format-patch", "-1", "--stdout", cwd=clone, timeout=60)
    if proc.returncode != 0:
        return ""
    return proc.stdout.decode("utf-8", "replace")[:MAX_PATCH_BYTES]


def _open_pr(owner: str, repo: str, head: str, base: str, title: str,
             body: str, token: str) -> str:
    payload = json.dumps({
        "title": title, "head": head, "base": base, "body": body,
    }).encode("utf-8")
    request = urllib.request.Request(
        f"{GITHUB_API}/repos/{owner}/{repo}/pulls",
        data=payload,
        method="POST",
        headers={
            "Accept": "application/vnd.github+json",
            "Authorization": f"Bearer {token}",
            "Content-Type": "application/json",
            "User-Agent": "CoopAgents",
        },
    )
    try:
        with urllib.request.urlopen(request, timeout=45) as response:
            data = json.loads(response.read() or b"{}")
    except urllib.error.HTTPError as exc:
        detail = exc.read()[:300].decode("utf-8", "replace")
        exc.close()
        raise GitError(f"GitHub refused the pull request: HTTP {exc.code}: {detail}") from exc
    except (urllib.error.URLError, OSError) as exc:
        raise GitError(f"could not reach GitHub: {exc}") from exc
    return str(data.get("html_url") or "")


def capture(
    project: str | Path,
    workspace: str | Path,
    *,
    task_id: str,
    title: str = "",
    body: str = "",
    patch_dir: str | Path | None = None,
    base_branch: str = "",
    push: bool | None = None,
    token: str = "",
) -> dict:
    """Commit the workspace changes on a branch of a clone of `project`.

    Returns a record for the task result. Nothing here raises for an expected
    failure (not a repository, no git, a refused push): the caller keeps the
    agreed work and the record says what happened.
    """
    record: dict = {"enabled": True, "changed": False, "branch": "",
                    "base": "", "commit": "", "patch": "", "pushed": False,
                    "pr_url": "", "stat": "", "error": ""}
    workspace = Path(workspace)
    project = Path(project) if project else None
    if not git_available():
        return {**record, "error": "git is not installed on this machine"}
    if project is None or not is_repo(project):
        return {**record, "error": "the project folder is not a git repository"}
    if not workspace.is_dir():
        return {**record, "error": "the task workspace does not exist"}

    if push is None:
        push = _env_bool("COOPAGENTS_GIT_PUSH")
    token = str(token or os.environ.get("COOPAGENTS_GIT_TOKEN")
                or os.environ.get("GITHUB_TOKEN") or "")
    branch = _branch_name(task_id)
    record["branch"] = branch

    temp = Path(tempfile.mkdtemp(prefix="coopagents-git-"))
    clone = temp / "clone"
    try:
        cloned = _git("clone", "--quiet", "--no-hardlinks", str(project), str(clone),
                      cwd=temp, timeout=180)
        if cloned.returncode != 0:
            return {**record, "error": f"could not clone the project: {_scrub(_err(cloned), token)}"}

        head = _git("rev-parse", "--abbrev-ref", "HEAD", cwd=clone, timeout=30)
        base = _out(head) if head.returncode == 0 else ""
        if not base or base == "HEAD":
            base = str(base_branch or "main")
        record["base"] = base

        checked = _git("checkout", "-q", "-b", branch, cwd=clone, timeout=60)
        if checked.returncode != 0:
            return {**record, "error": f"could not create {branch}: {_scrub(_err(checked), token)}"}

        _copy_workspace(workspace, clone)
        added = _git("add", "-A", cwd=clone, timeout=120)
        if added.returncode != 0:
            return {**record, "error": f"could not stage the changes: {_scrub(_err(added), token)}"}
        status = _git("status", "--porcelain", cwd=clone, timeout=60)
        if not _out(status):
            return {**record, "reason": "the agreed work made no changes to the project"}

        commit = _git(
            "-c", "user.name=CoopAgents", "-c", "user.email=coopagents@localhost",
            "commit", "-q", "-m", (title or "CoopAgents: agreed change")[:200],
            cwd=clone, timeout=120,
        )
        if commit.returncode != 0:
            return {**record, "error": f"could not commit: {_scrub(_err(commit), token)}"}

        sha = _git("rev-parse", "HEAD", cwd=clone, timeout=30)
        record["commit"] = _out(sha)
        stat = _git("show", "--stat", "--oneline", "--no-color", "HEAD", cwd=clone,
                    timeout=60)
        record["stat"] = _out(stat)[:4000]
        record["changed"] = True

        patch = _patch_text(clone)
        if patch and patch_dir:
            try:
                target = Path(patch_dir)
                target.mkdir(parents=True, exist_ok=True)
                path = target / f"{branch.split('/')[-1]}.patch"
                path.write_text(patch, encoding="utf-8")
                record["patch"] = str(path)
            except OSError as exc:
                record["patch_error"] = str(exc)

        remote = remote_url(project)
        if push and remote:
            env = {**os.environ, "GIT_TERMINAL_PROMPT": "0"}
            push_url = remote
            if token and remote.startswith("https://github.com/"):
                push_url = remote.replace(
                    "https://github.com/", f"https://x-access-token:{token}@github.com/", 1
                )
            pushed = _git("push", "--quiet", push_url,
                          f"HEAD:refs/heads/{branch}", cwd=clone, timeout=180, env=env)
            if pushed.returncode != 0:
                record["error"] = f"push failed: {_scrub(_err(pushed), token)}"
            else:
                record["pushed"] = True
                slug = _github_slug(remote)
                if token and slug:
                    try:
                        record["pr_url"] = _open_pr(
                            slug[0], slug[1], branch, base,
                            (title or "CoopAgents: agreed change")[:240],
                            body or "Created by CoopAgents from an agreed, checked task.",
                            token,
                        )
                    except GitError as exc:
                        record["pr_error"] = _scrub(str(exc), token)
        elif push and not remote:
            record["error"] = "no git remote is configured, so nothing was pushed"
        return record
    except GitError as exc:
        return {**record, "error": _scrub(str(exc), token)}
    finally:
        shutil.rmtree(temp, ignore_errors=True)
