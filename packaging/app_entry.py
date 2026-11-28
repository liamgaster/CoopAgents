"""Entry script for the packaged CoopAgents app.

PyInstaller builds this as a windowed exe: double-clicking it opens the JS UI in
a native webview, and closing that window stops the server (no console). Since
there is no console to show a traceback in, a fatal error is written to the log
in the data folder and shown in a dialog that names it.
"""

import sys

from coopagents.applog import install_excepthook, record_fatal
from coopagents.config import Settings, default_data_dir
from coopagents.window import run_window


def main() -> int:
    try:
        settings = Settings.load()
    except Exception as exc:  # a malformed .env, or an unwritable data folder
        record_fatal(exc, default_data_dir())
        return 1
    install_excepthook(settings.data_dir)
    try:
        return run_window(settings, keep_alive=False)
    except Exception as exc:
        record_fatal(exc, settings.data_dir)
        return 1


if __name__ == "__main__":
    sys.exit(main())
