"""Cooperative AI agents: a threaded harness, an HTTP API and a desktop window.

The desktop window is the JS UI in a native webview; it runs the API server in
process (or attaches to one already running on this machine), and the same API
serves game servers and cloud hosts.
"""

from .config import APP_NAME, VERSION, AgentConfig, Registry, Settings

__all__ = ["APP_NAME", "VERSION", "AgentConfig", "Registry", "Settings"]
