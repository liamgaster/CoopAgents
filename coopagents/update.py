"""Is there a newer CoopAgents? Ask the release page, once a day, quietly.

The app is installed per user and has no updater of its own, so the one thing
it can do is say that a newer build exists. This module:

* reads the latest published release from GitHub Releases, over HTTPS, with
  ``urllib`` - no dependency, no background service;
* compares it with the running ``VERSION`` numerically, so ``0.10.0`` is newer
  than ``0.9.0``;
* keeps the answer in ``<data dir>/update-check.json`` and asks GitHub at most
  once per ``CHECK_INTERVAL``, so opening the window forty times is one request;
* never downloads or runs anything. An available update is a sentence in the
  UI and a link to the release page; installing it stays a deliberate act.

The repository is not guessed: ``COOPAGENTS_UPDATE_REPO`` (``owner/name``, or
a github.com URL) names it, and can also live in the app's own ``.env``, which
the installer carries across updates. Without it the check reports
``unconfigured`` and does nothing - it will not look at a repository nobody
chose.
"""

from __future__ import annotations

import json
import logging
import os
import threading
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

from .config import VERSION

logger = logging.getLogger(__name__)

CACHE_NAME = "update-check.json"
CHECK_INTERVAL = 24 * 60 * 60  # seconds between two looks at GitHub
TIMEOUT = 6.0
API = "https://api.github.com/repos/{repo}/releases/latest"
MAX_NOTES = 800

_RUNNING = threading.Lock()


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


class UpdateError(Exception):
    """The release page could not be read; the reason is for the log."""


def repo_slug(value: str | None = None) -> str:
    """``owner/name`` for the checker, or "" when nobody named a repository.

    An empty value is not a request for "no repository": callers pass "" when
    they have no opinion, so the environment still decides.
    """
    text = str(value or "").strip()
    if not text:
        text = os.environ.get("COOPAGENTS_UPDATE_REPO", "").strip()
    for prefix in ("https://github.com/", "http://github.com/", "github.com/"):
        if text.lower().startswith(prefix):
            text = text[len(prefix):]
            break
    text = text.strip().split("?")[0].split("#")[0].strip("/")
    if text.endswith(".git"):
        text = text[:-4]
    parts = [part for part in text.split("/") if part]
    if len(parts) != 2 or not all(part.replace("-", "").replace("_", "").replace(".", "").isalnum()
                                 for part in parts):
        return ""
    return "/".join(parts)


def parse_version(text: str) -> tuple[int, ...]:
    """``v0.2.0`` and ``0.2.0-beta.1`` both compare as numbers, not strings."""
    cleaned = str(text or "").strip().lstrip("vV")
    if not cleaned:
        return ()
    parts = []
    for piece in cleaned.split("."):
        digits = "".join(character for character in piece if character.isdigit())
        parts.append(int(digits) if digits else 0)
    while parts and parts[-1] == 0:
        parts.pop()
    return tuple(parts)


def is_newer(latest: str, current: str) -> bool:
    return bool(latest) and parse_version(latest) > parse_version(current)


# ------------------------------------------------------------------- network
def _get_json(url: str, timeout: float) -> dict:
    request = urllib.request.Request(
        url,
        headers={
            "Accept": "application/vnd.github+json",
            "User-Agent": f"CoopAgents/{VERSION}",
        },
    )
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            raw = response.read(1 << 20).decode("utf-8", "replace")
    except urllib.error.HTTPError as exc:
        if exc.code == 404:
            raise UpdateError(f"{url} has no published release") from exc
        raise UpdateError(f"the release page answered HTTP {exc.code}") from exc
    except (urllib.error.URLError, OSError) as exc:
        reason = getattr(exc, "reason", exc)
        raise UpdateError(f"cannot reach the release page: {reason}") from exc
    try:
        payload = json.loads(raw)
    except ValueError as exc:
        raise UpdateError("the release page did not answer with JSON") from exc
    if not isinstance(payload, dict):
        raise UpdateError("the release page answered with something unexpected")
    return payload


def _notes(text) -> str:
    body = str(text or "").replace("\r\n", "\n").strip()
    if len(body) > MAX_NOTES:
        body = body[:MAX_NOTES].rstrip() + "…"
    return body


def fetch_latest(repo: str, timeout: float = TIMEOUT) -> dict:
    """The newest published release: version, page URL, notes, date."""
    payload = _get_json(API.format(repo=repo), timeout)
    tag = str(payload.get("tag_name") or payload.get("name") or "").strip()
    if not tag:
        raise UpdateError("the newest release has no tag to compare")
    url = str(payload.get("html_url") or "").strip()
    if not url.startswith("https://github.com/"):
        url = ""
    return {
        "version": tag.lstrip("vV"),
        "tag": tag,
        "url": url,
        "notes": _notes(payload.get("body")),
        "published_at": str(payload.get("published_at") or ""),
    }


# --------------------------------------------------------------------- cache
def cache_path(data_dir) -> Path:
    return Path(data_dir) / CACHE_NAME


def read_cache(data_dir) -> dict:
    try:
        data = json.loads(cache_path(data_dir).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def write_cache(data_dir, result: dict) -> None:
    path = cache_path(data_dir)
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        temporary = path.with_suffix(".tmp")
        temporary.write_text(json.dumps(result, indent=2) + "\n", encoding="utf-8")
        os.replace(temporary, path)
    except OSError as exc:
        logger.debug("could not write %s: %s", path, exc)


def _age(result: dict) -> float:
    try:
        stamp = datetime.fromisoformat(str(result.get("checked_at") or ""))
    except ValueError:
        return float("inf")
    if stamp.tzinfo is None:
        stamp = stamp.replace(tzinfo=timezone.utc)
    return (datetime.now(timezone.utc) - stamp).total_seconds()


def cached(data_dir) -> dict:
    """The last answer, for showing without touching the network."""
    return read_cache(data_dir)


# ---------------------------------------------------------------------- check
def check(
    data_dir,
    current: str = "",
    repo: str = "",
    force: bool = False,
    timeout: float = TIMEOUT,
) -> dict:
    """Ask GitHub for the newest release, or return the stored answer.

    A failure is returned, not raised: no network, no release and a rate limit
    are all ordinary states of a desktop app, and none of them is worth a
    message box. Failures are not cached, so the next start tries again.
    """
    current = str(current or VERSION)
    slug = repo_slug(repo)
    previous = read_cache(data_dir)
    if not slug:
        result = {
            "status": "unconfigured",
            "current": current,
            "repo": "",
            "checked_at": utc_now(),
        }
        write_cache(data_dir, result)
        return result
    usable = (
        previous.get("repo") == slug
        and previous.get("current") == current
        and previous.get("status") in {"update", "current"}
    )
    if usable and not force and _age(previous) < CHECK_INTERVAL:
        return previous
    try:
        latest = fetch_latest(slug, timeout=timeout)
    except UpdateError as exc:
        logger.info("update check failed: %s", exc)
        return {
            "status": "unknown",
            "current": current,
            "repo": slug,
            "error": str(exc),
            "checked_at": utc_now(),
        }
    result = {
        "status": "update" if is_newer(latest["version"], current) else "current",
        "current": current,
        "latest": latest["version"],
        "tag": latest["tag"],
        "url": latest["url"],
        "notes": latest["notes"],
        "published_at": latest["published_at"],
        "repo": slug,
        "checked_at": utc_now(),
    }
    write_cache(data_dir, result)
    if result["status"] == "update":
        logger.info("a newer version is available: %s (running %s) at %s",
                    latest["version"], current, latest["url"])
    else:
        logger.info("running the newest version (%s)", current)
    return result


def background_check(data_dir, current: str = "", repo: str = "") -> None:
    """Start the check on a daemon thread; repeated calls collapse into one."""
    if not _RUNNING.acquire(blocking=False):
        return

    def run() -> None:
        try:
            check(data_dir, current=current, repo=repo)
        except Exception as exc:  # a background probe must never stop the app
            logger.debug("update check skipped: %s", exc)
        finally:
            _RUNNING.release()

    threading.Thread(target=run, name="coopagents-update-check", daemon=True).start()
