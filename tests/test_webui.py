"""The browser UI is served by the API itself and needs no build step."""

import tempfile
import unittest
import urllib.request
from pathlib import Path

from coopagents.config import Settings
from coopagents.server import start_server


class WebUiTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.settings_obj = Settings(
            host="127.0.0.1", port=0, data_dir=Path(self.tmp.name), max_workers=2,
        )
        self.handle = start_server(self.settings_obj)

    def tearDown(self):
        self.handle.shutdown()
        self.tmp.cleanup()

    def _get(self, path: str):
        request = urllib.request.Request(self.handle.url + path)
        with urllib.request.urlopen(request, timeout=10) as response:
            return response.status, response.headers, response.read().decode("utf-8")

    def test_page_is_served_without_a_key(self):
        status, headers, body = self._get("/ui")
        self.assertEqual(status, 200)
        self.assertEqual(
            headers["Content-Type"], "text/html; charset=utf-8"
        )
        self.assertEqual(headers["Cache-Control"], "no-store")
        self.assertIn("default-src 'self'", headers["Content-Security-Policy"])
        for marker in (
            '<html lang="en">',
            '<a class="skip" href="#main">',
            '<label for="api-key">',
            '<label for="task-prompt">',
            '<label for="task-project">',
            '<label for="task-rounds">',
            '<label for="task-strategy">',
            '<option value="focus">',
            'id="task-strategy-fact"',
            '<label for="task-approval">',
            '<label for="agent-name">',
            '<label for="agent-role">',
            '<label for="agent-provider">',
            '<label for="agent-enabled">',
            '<label for="agent-provider-key">',
            'aria-label="Agents"',
            'aria-live="polite"',
            'role="status"',
            'aria-label="Messages from the team"',
            'id="app-icon"',
            'setAppBadge',
            'function paintWaiting',
            'aria-label="Builds"',
            '<label for="build-name">',
            '<label for="build-target">',
            '<label for="build-payload">',
            'for="build-deliver"',
            'aria-label="Connections"',
            '<label for="connection-service">',
            '<label for="connection-token">',
            'function loadBuilds',
            'function loadConnections',
            'function renderConnections',
            'aria-label="Providers"',
            'id="provider-list"',
            'id="agent-key-link"',
            'function loadProviders',
            'function renderProviders',
            'function connectProvider',
            'rel="noopener noreferrer"',
            'a.button',
            'class="app-nav"',
            'data-view="home"',
            'data-view="connections"',
            'data-view="settings"',
            'id="view-home"',
            'id="view-settings"',
            'id="view-connections"',
            'function showView',
            'class="log pane"',
        ):
            self.assertIn(marker, body)

    def test_root_redirects_to_the_ui(self):
        status, headers, body = self._get("/")
        self.assertEqual(status, 200)
        self.assertIn('<label for="task-prompt">', body)

    def test_the_page_does_not_contain_any_key(self):
        _, _, body = self._get("/ui")
        self.assertNotIn(self.handle.operator_key, body)
        for agent_id, key in self.handle.runtime.registry.agent_keys():
            self.assertNotIn(key, body, agent_id)
