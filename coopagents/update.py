"""Is there a newer CoopAgents? Ask the release page, once a day, quietly.

The app is installed per user and has no updater of its own, so the one thing
it can do is say that a newer build exists. This module:

* reads the latest published release from GitHub Releases, over HTTPS, with
  ``urllib`` - no dependency, no background service;
* compares it with the running ``VERSION`` numerically, so ``0.10.0`` is newer
  than ``0.9.0``;
* keeps the answer in ``<data dir>/update-check.json`` and asks GitHub at most
  once per ``CHECK_INTERVAL``, so opening the window forty times is one request;
* never installs anything by itself. The setup is only downloaded when the
  user asks for it, is checked against the size and sha256 GitHub publishes
  for that asset, and is then opened for the person to finish.

The repository is the app's own (``config.UPDATE_REPO``), so a fresh install
knows where to look. ``COOPAGENTS_UPDATE_REPO`` (``owner/name``, or a github.com
URL), in the environment or in the app's own ``.env``, overrides it; the value
``none`` turns the check off, which reports ``unconfigured``.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import subprocess
import tempfile
import threading
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

from .config import UPDATE_REPO, VERSION

logger = logging.getLogger(__name__)

CACHE_NAME = "update-check.json"
CHECK_INTERVAL = 24 * 60 * 60  # seconds between two looks at GitHub
TIMEOUT = 6.0
API = "https://api.github.com/repos/{repo}/releases/latest"
SETUP_NAME = "CoopAgents-Setup.exe"
DOWNLOAD_TIMEOUT = 180.0
MAX_NOTES = 800

# The app's own repository, used when nothing else names one. Tests and forks
# replace it; COOPAGENTS_UPDATE_REPO still wins.
DEFAULT_REPO = UPDATE_REPO

_RUNNING = threading.Lock()


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


class UpdateError(Exception):
    """The release page could not be read; the reason is for the log."""


def repo_slug(value: str | None = None) -> str:
    """``owner/name`` for the checker, or "" when the check is turned off.

    An empty value is not a request for "no repository": callers pass "" when
    they have no opinion, so the environment decides and then the app's own
    repository does. ``COOPAGENTS_UPDATE_REPO=none`` is how a user opts out.
    """
    text = str(value or "").strip()
    if not text:
        text = os.environ.get("COOPAGENTS_UPDATE_REPO", "").strip()
    if not text:
        text = str(DEFAULT_REPO or "").strip()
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


def _setup_asset(payload: dict) -> dict:
    """The release's setup, with the checksum GitHub computed for it."""
    for asset in payload.get("assets") or []:
        if not isinstance(asset, dict):
            continue
        if str(asset.get("name") or "") != SETUP_NAME:
            continue
        if str(asset.get("state") or "uploaded") != "uploaded":
            continue
        url = str(asset.get("browser_download_url") or "")
        if not url.startswith("https://github.com/"):
            return {}
        return {
            "name": SETUP_NAME,
            "url": url,
            "size": int(asset.get("size") or 0),
            "digest": str(asset.get("digest") or "").strip().lower(),
        }
    return {}


def fetch_latest(repo: str, timeout: float = TIMEOUT) -> dict:
    """The newest published release: version, page URL, notes, date, setup."""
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
        "asset": _setup_asset(payload),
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
        "asset": latest.get("asset") or {},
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


# ------------------------------------------------------------------ install
def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with Path(path).open("rb") as handle:
        for chunk in iter(lambda: handle.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


def download(
    result: dict,
    dest_dir=None,
    timeout: float = DOWNLOAD_TIMEOUT,
) -> Path:
    """Fetch the release's setup and prove it is the published one.

    The size and the sha256 come from the release API, not from the download,
    so a truncated file or a swapped asset is refused. Nothing is run here:
    the file is returned for the caller (or the person) to start.
    """
    asset = result.get("asset") or {}
    url = str(asset.get("url") or "")
    digest = str(asset.get("digest") or "").lower()
    if not url:
        raise UpdateError(f"the release has no {SETUP_NAME} attached")
    if not digest.startswith("sha256:"):
        raise UpdateError("the release publishes no sha256 for its setup")
    folder = Path(dest_dir) if dest_dir else Path(tempfile.gettempdir()) / "CoopAgents-update"
    folder.mkdir(parents=True, exist_ok=True)
    version = str(result.get("latest") or "new")
    target = folder / f"CoopAgents-Setup-{version}.exe"
    partial = target.with_suffix(".part")
    request = urllib.request.Request(
        url,
        headers={
            "Accept": "application/octet-stream",
            "User-Agent": f"CoopAgents/{VERSION}",
        },
    )
    size = 0
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response, \
                partial.open("wb") as handle:
            for chunk in iter(lambda: response.read(1 << 20), b""):
                handle.write(chunk)
                size += len(chunk)
    except (urllib.error.URLError, OSError) as exc:
        partial.unlink(missing_ok=True)
        reason = getattr(exc, "reason", exc)
        raise UpdateError(f"could not download the setup: {reason}") from exc
    actual = _sha256_file(partial)
    expected = digest[len("sha256:"):]
    if actual != expected:
        partial.unlink(missing_ok=True)
        raise UpdateError(
            "the downloaded setup does not match the checksum the release "
            f"publishes ({actual[:12]} != {expected[:12]})"
        )
    if asset.get("size") and size != int(asset["size"]):
        partial.unlink(missing_ok=True)
        raise UpdateError(
            f"the downloaded setup is {size} bytes, but the release says "
            f"{asset['size']}"
        )
    os.replace(partial, target)
    logger.info("downloaded %s to %s", version, target)
    return target


def install(
    result: dict,
    dest_dir=None,
    timeout: float = DOWNLOAD_TIMEOUT,
    launcher=None,
) -> Path:
    """Download and verify the setup, then open it.

    The setup replaces a folder, so it cannot run while the app holds its exe
    open: it is opened here and the person closes CoopAgents to let it finish.
    The setup keeps the previous version (``--rollback``) and puts the old
    folder back if the swap fails.
    """
    if os.name != "nt":
        raise UpdateError("the CoopAgents setup can only run on Windows")
    setup = download(result, dest_dir=dest_dir, timeout=timeout)
    (launcher or subprocess.Popen)([str(setup)])
    return setup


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
