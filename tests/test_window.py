"""The window wrapper: the browser UI without a tab bar or browser chrome."""

import tempfile
import unittest
import urllib.request
from contextlib import redirect_stdout
from io import StringIO
from pathlib import Path
from unittest import mock

from coopagents import window
from coopagents.client import ApiClient
from coopagents.config import Registry, Settings
from coopagents.server import start_server


class UiUrlTest(unittest.TestCase):
    def test_key_goes_in_the_fragment_not_the_path_or_query(self):
        url = window.ui_url("http://127.0.0.1:8765", "sk-cl-a b&c")
        self.assertEqual(url, "http://127.0.0.1:8765/ui#key=sk-cl-a%20b%26c")
        self.assertNotIn("?key", url)

    def test_key_is_encoded(self):
        self.assertNotIn("&", window.ui_url("http://127.0.0.1:1", "a&b").split("#")[1])


class BrowserTest(unittest.TestCase):
    def test_app_command_hides_browser_chrome_and_isolates_the_profile(self):
        profile = Path("data") / "window-profile"
        command = window.app_command("chrome.exe", "http://127.0.0.1:1/ui#key=k", profile)
        self.assertEqual(command[0], "chrome.exe")
        self.assertIn("--app=http://127.0.0.1:1/ui#key=k", command)
        self.assertIn(f"--user-data-dir={profile}", command)
        self.assertIn("--no-first-run", command)
        self.assertNotIn("--new-window", command)

    def test_find_browser_uses_a_known_chromium_binary(self):
        def fake_which(name):
            return "C:/Edge/msedge.exe" if name == "msedge" else None

        with mock.patch.object(window.shutil, "which", side_effect=fake_which):
            self.assertEqual(window.find_browser(), "C:/Edge/msedge.exe")

    def test_find_browser_returns_none_when_nothing_is_installed(self):
        with mock.patch.object(window.shutil, "which", return_value=None), \
                mock.patch.object(window.os, "name", "posix"):
            self.assertIsNone(window.find_browser())


class OpenUiTest(unittest.TestCase):
    def setUp(self):
        # Whether a webview was already started is per process; keep tests apart.
        patcher = mock.patch.object(window, "_WEBVIEW_STARTED", False)
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_app_window_is_waited_for(self):
        process = mock.Mock()
        with mock.patch.object(window, "_load_pywebview", return_value=None), \
                mock.patch.object(window, "_spawn", return_value=process) as spawn, \
                mock.patch.object(window.webbrowser, "open") as opener, \
                mock.patch.object(window.Path, "mkdir") as mkdir:
            method = window.open_ui(
                "http://127.0.0.1:1/ui#key=k", Path("profile"), browser="chrome.exe"
            )
        self.assertEqual(method, "app-window")
        process.wait.assert_called_once_with()
        opener.assert_not_called()
        self.assertEqual(spawn.call_args[0][0][0], "chrome.exe")
        mkdir.assert_called_once_with(parents=True, exist_ok=True)

    def test_falls_back_to_the_default_browser(self):
        with mock.patch.object(window, "_load_pywebview", return_value=None), \
                mock.patch.object(window, "find_browser", return_value=None), \
                mock.patch.object(window.webbrowser, "open") as opener:
            method = window.open_ui("http://127.0.0.1:1/ui#key=k", Path("profile"))
        self.assertEqual(method, "browser")
        opener.assert_called_once_with("http://127.0.0.1:1/ui#key=k")

    def test_pywebview_is_used_when_it_is_installed(self):
        fake = mock.Mock()
        with mock.patch.object(window, "_load_pywebview", return_value=fake), \
                mock.patch.object(window, "find_browser") as finder:
            method = window.open_ui("http://127.0.0.1:1/ui#key=k", Path("profile"))
        self.assertEqual(method, "pywebview")
        fake.create_window.assert_called_once()
        fake.start.assert_called_once_with(
            window._start_title_sync, fake.create_window.return_value
        )
        finder.assert_not_called()

    def test_a_second_window_does_not_start_pywebview_again(self):
        fake = mock.Mock()
        process = mock.Mock()
        with mock.patch.object(window, "_load_pywebview", return_value=fake), \
                mock.patch.object(window, "find_browser", return_value="chrome.exe"), \
                mock.patch.object(window, "_spawn", return_value=process), \
                mock.patch.object(window.Path, "mkdir"):
            first = window.open_ui("http://127.0.0.1:1/ui#key=k", Path("profile"))
            second = window.open_ui("http://127.0.0.1:1/ui#key=k", Path("profile"))
        self.assertEqual(first, "pywebview")
        self.assertEqual(second, "app-window")
        fake.start.assert_called_once()
        fake.create_window.assert_called_once()
        process.wait.assert_called_once_with()

    def test_a_webview_that_will_not_start_falls_back_to_an_app_window(self):
        fake = mock.Mock()
        fake.start.side_effect = RuntimeError("no usable GUI backend")
        process = mock.Mock()
        with mock.patch.object(window, "_load_pywebview", return_value=fake), \
                mock.patch.object(window, "find_browser", return_value="chrome.exe"), \
                mock.patch.object(window, "_spawn", return_value=process), \
                mock.patch.object(window.Path, "mkdir"), \
                redirect_stdout(StringIO()) as out:
            method = window.open_ui("http://127.0.0.1:1/ui#key=k", Path("profile"))
        self.assertEqual(method, "app-window")
        process.wait.assert_called_once_with()
        self.assertIn("no usable GUI backend", out.getvalue())


class TitleSyncTest(unittest.TestCase):
    def test_the_title_poll_runs_on_a_daemon_thread(self):
        # pywebview runs start()'s callback in a non-daemon thread, and a poll
        # blocked in a closing window would then keep the process alive forever.
        view = mock.Mock()
        with mock.patch.object(window.threading, "Thread") as thread:
            window._start_title_sync(view)
        thread.assert_called_once_with(
            target=window._sync_title, args=(view,), daemon=True
        )
        thread.return_value.start.assert_called_once_with()

    def test_the_native_title_follows_the_page(self):
        view = mock.Mock()
        view.title = "CoopAgents"
        view.evaluate_js.side_effect = [
            "(1) CoopAgents — 1 task needs approval",
            RuntimeError("window closed"),
        ]
        with mock.patch.object(window.time, "sleep"):
            window._sync_title(view)
        self.assertEqual(view.title, "(1) CoopAgents — 1 task needs approval")
        self.assertEqual(view.evaluate_js.call_count, 2)


class RunWindowTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.settings = Settings(
            host="127.0.0.1", port=0, data_dir=Path(self.tmp.name), max_workers=1
        )

    def test_closing_the_window_leaves_the_server_and_its_tasks_running(self):
        seen = {"opens": 0, "urls": [], "status": []}
        key = Registry(self.settings.data_dir / "registry.json").operator_key

        def base_of(url: str) -> str:
            return url.split("#")[0].rsplit("/ui", 1)[0]

        def fake_open(url, profile_dir, prefer_browser=False):
            seen["opens"] += 1
            seen["urls"].append(url)
            with urllib.request.urlopen(url.split("#")[0], timeout=10) as response:
                seen["status"].append(response.status)
            if seen["opens"] == 1:
                seen["task"] = ApiClient(base_of(url), key).create_task(
                    "Add a double jump", rounds=1, approval="auto"
                )["id"]
            return "app-window"

        def reopen():
            # The window has closed: the server and its task must still answer
            # before we decide whether to open the window again.
            if seen["opens"] == 1:
                base = base_of(seen["urls"][0])
                with urllib.request.urlopen(base + "/health", timeout=10) as response:
                    seen["still_up"] = response.status
                seen["task_after"] = ApiClient(base, key).task(seen["task"])
                return True
            return False

        with mock.patch.object(window, "open_ui", side_effect=fake_open), \
                mock.patch.object(window, "_reopen_requested", side_effect=reopen), \
                redirect_stdout(StringIO()) as out:
            code = window.run_window(self.settings)

        self.assertEqual(code, 0)
        self.assertEqual(seen["opens"], 2)
        self.assertEqual(seen["still_up"], 200)
        self.assertEqual(seen["status"], [200, 200])
        self.assertIn("keep going", out.getvalue())
        self.assertEqual(seen["task_after"]["id"], seen["task"])

        for url in seen["urls"]:
            self.assertTrue(url.endswith("/ui#key=" + key))
        # both windows pointed at the same server
        self.assertEqual(
            seen["urls"][0].split("#")[0], seen["urls"][1].split("#")[0]
        )

        # The data directory is unlocked again, so Ctrl+C did stop the server.
        other = start_server(self.settings)
        try:
            self.assertTrue(other.url.startswith("http://127.0.0.1:"))
        finally:
            other.shutdown()

    def test_a_closed_pywebview_window_asks_for_the_window_command_again(self):
        seen = {"opens": 0}

        def fake_open(url, profile_dir, prefer_browser=False):
            seen["opens"] += 1
            with urllib.request.urlopen(url.split("#")[0], timeout=10) as response:
                seen["status"] = response.status
            return "pywebview"

        with mock.patch.object(window, "open_ui", side_effect=fake_open), \
                mock.patch.object(window, "_reopen_requested") as reopen, \
                mock.patch.object(window, "_serve_until_interrupt") as serve, \
                redirect_stdout(StringIO()) as out:
            code = window.run_window(self.settings)

        # The event loop is gone: no second window, no pointless Enter prompt.
        self.assertEqual(code, 0)
        self.assertEqual(seen["opens"], 1)
        reopen.assert_not_called()
        serve.assert_called_once_with()
        said = out.getvalue()
        self.assertIn("python -m coopagents window", said)
        self.assertIn("reattach", said)
        self.assertIn("Ctrl+C", said)

        # Ctrl+C in the terminal still stopped this server.
        other = start_server(self.settings)
        try:
            self.assertTrue(other.url.startswith("http://127.0.0.1:"))
        finally:
            other.shutdown()

    def test_the_gui_window_stops_its_server_when_it_closes(self):
        seen = {}

        def fake_open(url, profile_dir, prefer_browser=False):
            with urllib.request.urlopen(url.split("#")[0], timeout=10) as response:
                seen["status"] = response.status
            return "app-window"

        with mock.patch.object(window, "open_ui", side_effect=fake_open), \
                mock.patch.object(window, "_reopen_requested") as reopen, \
                redirect_stdout(StringIO()) as out:
            code = window.run_window(self.settings, keep_alive=False)

        self.assertEqual(code, 0)
        self.assertEqual(seen["status"], 200)
        reopen.assert_not_called()
        self.assertIn("server is stopping", out.getvalue())
        # The lock went with it, so the data directory can be served again.
        other = start_server(self.settings)
        try:
            self.assertTrue(other.url.startswith("http://127.0.0.1:"))
        finally:
            other.shutdown()

    def test_a_running_server_is_reused_instead_of_raising(self):
        holder = start_server(self.settings)
        seen = {}

        def fake_open(url, profile_dir, prefer_browser=False):
            seen["url"] = url
            with urllib.request.urlopen(url.split("#")[0], timeout=10) as response:
                seen["status"] = response.status
            return "app-window"

        try:
            with mock.patch.object(window, "open_ui", side_effect=fake_open), \
                    redirect_stdout(StringIO()) as out:
                code = window.run_window(self.settings)
            # Reusing the server must not shut it down: it still answers here.
            with urllib.request.urlopen(holder.url + "/health", timeout=10) as response:
                seen["after"] = response.status
        finally:
            holder.shutdown()

        self.assertEqual(code, 0)
        self.assertIn("already running", out.getvalue())
        self.assertEqual(seen["status"], 200)
        self.assertEqual(seen["after"], 200)
        self.assertTrue(seen["url"].startswith(holder.url + "/ui#key="))


if __name__ == "__main__":
    unittest.main()
