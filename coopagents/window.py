"""The desktop window: the browser UI in a window of its own.

Three ways, best first:

1. `pywebview`, when it is installed: the OS webview (WebView2 on Windows,
   WebKit elsewhere) inside a plain native window.
2. Chrome, Edge, Chromium or Brave in `--app` mode: a real window with no tabs,
   no address bar and no menus, using a browser that is already on the machine.
   It gets a throwaway profile, so it never mixes with the user's browser.
3. The default browser, as a last resort.

The window receives the operator key in the URL fragment (`#key=...`), which the
page moves into `sessionStorage` and erases from the address, so the key never
appears in a request line, a query string or the page's HTML.

The window is only a view: closing it leaves the server and any task it is
running up. Press Enter in the terminal to open the window again, or Ctrl+C to
stop the server. A native webview can only run one window per process, so after
a pywebview window closes the wrapper keeps the server up and asks for
`coopagents window` again, which reattaches to it.
"""

from __future__ import annotations

import logging
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import urllib.parse
import urllib.request
import webbrowser
from pathlib import Path

from . import update as updates
from .applog import setup_logging
from .config import Registry, Settings, VERSION
from .server import RuntimeLocked, read_endpoint, start_server

logger = logging.getLogger(__name__)

BROWSER_NAMES = ("msedge", "chrome", "chromium", "google-chrome", "brave")
WINDOWS_RELATIVES = (
    r"Microsoft\Edge\Application\msedge.exe",
    r"Google\Chrome\Application\chrome.exe",
    r"Chromium\Application\chrome.exe",
    r"BraveSoftware\Brave-Browser\Application\brave.exe",
)


def _say(message: str) -> None:
    print(message, flush=True)


def ui_url(base: str, key: str) -> str:
    """The UI address with the key in the fragment, where a server never sees it."""
    return f"{base}/ui#key={urllib.parse.quote(key, safe='')}"


def find_browser() -> str | None:
    """Path to a Chromium-family browser that can run in app mode, or None."""
    for name in BROWSER_NAMES:
        path = shutil.which(name)
        if path:
            return path
    if os.name == "nt":
        roots = (
            os.environ.get("ProgramFiles(x86)"),
            os.environ.get("ProgramFiles"),
            os.environ.get("LOCALAPPDATA"),
        )
        for root in roots:
            if not root:
                continue
            for relative in WINDOWS_RELATIVES:
                candidate = Path(root) / relative
                if candidate.is_file():
                    return str(candidate)
    return None


def app_command(browser: str, url: str, profile_dir: Path) -> list[str]:
    """Arguments for a window with no browser chrome around the page."""
    return [
        browser,
        f"--app={url}",
        f"--user-data-dir={profile_dir}",
        "--window-size=1200,900",
        "--no-first-run",
        "--no-default-browser-check",
        "--disable-features=Translate,MediaRouter",
    ]


def _spawn(command: list[str]):
    return subprocess.Popen(
        command,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )


def _start_title_sync(view) -> None:
    """Start `_sync_title` for a window, on a daemon thread.

    `webview.start()` runs its callback in a non-daemon thread of its own, and a
    `evaluate_js` call made while a window is being torn down can block for good;
    Python then waits for that thread forever and the process never exits. By
    returning at once and polling on a daemon thread, a closed window cannot keep
    this process alive.
    """
    threading.Thread(target=_sync_title, args=(view,), daemon=True).start()


def _sync_title(view, interval: float = 2.0) -> None:
    """pywebview windows do not follow `document.title`; the page puts the
    count of tasks waiting for approval there, so copy it across."""
    while True:
        time.sleep(interval)
        try:
            title = str(view.evaluate_js("document.title") or "")
        except Exception:
            return
        if title and title != view.title:
            try:
                view.title = title
            except Exception:
                return


def _load_pywebview():
    try:
        import webview
    except Exception:  # not installed, or no usable GUI backend
        return None
    return webview


_WEBVIEW_STARTED = False
"""A native webview's event loop runs once per process: `webview.start()`
blocking through one window and then being asked for a second is not
portable, so this process tries it at most once."""


def open_ui(
    url: str,
    profile_dir: Path,
    prefer_browser: bool = False,
    browser: str | None = None,
) -> str:
    """Open the UI and block while its window is open.

    Returns how it was opened: "pywebview", "app-window" or "browser". The
    "browser" case returns at once; a tab is not a window to wait for.

    A webview is only started once per process, so a second call falls back to
    a browser window even when pywebview is installed.
    """
    global _WEBVIEW_STARTED
    if not prefer_browser:
        webview = _load_pywebview() if not _WEBVIEW_STARTED else None
        if webview is not None:
            _WEBVIEW_STARTED = True
            view = webview.create_window("CoopAgents", url, width=1200, height=900)
            try:
                webview.start(_start_title_sync, view)
            except Exception as exc:
                logger.warning("pywebview could not open a window: %s", exc)
                _say(f"pywebview could not open a window: {exc}")
            else:
                return "pywebview"
        browser = browser or find_browser()
        if browser:
            profile = Path(profile_dir)
            profile.mkdir(parents=True, exist_ok=True)
            try:
                _spawn(app_command(browser, url, profile)).wait()
            except OSError as exc:
                # A browser removed or blocked by policy should not stop the UI:
                # fall through to whatever the system opens.
                logger.warning("could not start %s: %s", browser, exc)
                _say(f"could not start {browser}: {exc}")
            else:
                return "app-window"
    try:
        opened = webbrowser.open(url)
    except Exception as exc:
        opened = False
        logger.warning("the default browser failed: %s", exc)
    shown = url.split("#")[0]
    if not opened:
        logger.error("no browser would open the UI at %s", shown)
        _say(f"no browser would open the UI; open {shown} yourself.")
    return "browser"


def wait_ready(base: str, timeout: float = 10.0) -> bool:
    """Poll `/health` until the API answers; the window needs it to be listening."""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            with urllib.request.urlopen(base + "/health", timeout=1.0) as response:
                if 200 <= response.status < 300:
                    return True
        except OSError:
            pass
        time.sleep(0.1)
    return False


def _serve_until_interrupt() -> None:
    """Keep this process alive, so its server and running task go on."""
    try:
        while True:
            time.sleep(1.0)
    except KeyboardInterrupt:
        pass


def _reopen_requested() -> bool:
    """After the window closes: Enter opens it again, Ctrl+C stops the server."""
    if sys.stdin is None or not sys.stdin.isatty():
        _say("no terminal to reopen it from; press Ctrl+C to stop the server.")
        _serve_until_interrupt()
        return False
    try:
        input("Press Enter to open the window again, or Ctrl+C to stop the server.")
    except (EOFError, KeyboardInterrupt):
        return False
    return True


def run_window(
    settings: Settings, port: int | None = None, prefer_browser: bool = False,
    keep_alive: bool = True,
) -> int:
    """Serve the API on loopback and show the UI in a window of its own.

    `keep_alive` is for the installed app: closing the window stops the server
    it started. The `window` command keeps that server (and its tasks) up for
    the terminal user, who can open the window again.
    """
    handle = None
    reused = False
    logfile = setup_logging(settings.data_dir)
    _say(f"log: {logfile}")
    logger.info("opening the window; server port %s", port or settings.port)
    try:
        try:
            handle = start_server(settings, port=port)
        except RuntimeLocked:
            endpoint = read_endpoint(settings.data_dir) or {}
            base = str(endpoint.get("url") or "").rstrip("/") or (
                f"http://127.0.0.1:{port or settings.port}"
            )
            key = Registry(settings.data_dir / "registry.json").operator_key
            reused = True
            _say(f"using the CoopAgents server already running at {base}")
        except OSError as exc:
            _say(f"error: cannot listen on port {port or settings.port}: {exc}")
            _say("another program may be using it; try --port 8766.")
            return 1
        else:
            base = f"http://127.0.0.1:{handle.httpd.server_address[1]}"
            key = handle.operator_key
        if not wait_ready(base):
            _say(f"error: no CoopAgents server answers at {base}")
            return 1
        _say(f"CoopAgents {VERSION} window  {base}/ui")
        # One quiet check per start: the page shows a line when a newer release
        # exists, and the answer is cached for a day either way.
        updates.background_check(settings.data_dir)
        if reused:
            _say("close the window when you are done; that server keeps running.")
        else:
            _say("close the window whenever you like; the server and its tasks "
                 "keep running.")
        while True:
            profile = Path(tempfile.mkdtemp(prefix="coopagents-window-"))
            try:
                method = open_ui(
                    ui_url(base, key), profile, prefer_browser=prefer_browser
                )
            finally:
                shutil.rmtree(profile, ignore_errors=True)
            if method == "browser":
                _say("the page is open in your browser; press Ctrl+C here to stop.")
                _serve_until_interrupt()
                return 0
            if handle is None:
                _say("window closed; the server you attached to keeps running.")
                return 0
            if not keep_alive:
                _say("window closed; the server is stopping.")
                return 0
            _say(f"window closed; the server and any running task keep going "
                 f"at {base}.")
            if method == "pywebview":
                # The toolkit's event loop has finished; a second webview.start()
                # in this process is not supported, so point at a new window.
                _say("pywebview runs one window per process, so it cannot open "
                     "another one here.")
                _say(f"run `python -m coopagents window` again to reattach to "
                     f"{base}, or press Ctrl+C to stop the server.")
                _serve_until_interrupt()
                return 0
            if not _reopen_requested():
                return 0
    finally:
        if handle is not None:
            handle.shutdown()
