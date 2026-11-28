"""Where the desktop app records what happened, and how a failure is shown.

A packaged CoopAgents has no console: a windowed build's ``sys.stdout`` and
``sys.stderr`` are ``None``, so a traceback written to them disappears. Every
run therefore logs to a rotating file inside the data folder, and a fatal error
is shown in a small dialog naming that file.

Keys never reach the dialog or a log line: the dialog carries the exception's
type and the log path, and a traceback contains source lines, not the values
that flowed through them.
"""

from __future__ import annotations

import logging
import os
import sys
import traceback
from pathlib import Path

APP_NAME = "CoopAgents"
LOGGER_NAME = "coopagents"
MAX_BYTES = 1_048_576
BACKUP_COUNT = 5
_FORMAT = "%(asctime)s %(levelname)-7s %(name)s: %(message)s"


def log_dir(data_dir) -> Path:
    return Path(data_dir) / "logs"


def log_path(data_dir) -> Path:
    """The one file to ask for when something went wrong."""
    return log_dir(data_dir) / "coopagents.log"


def _has_console() -> bool:
    return sys.stdout is not None and sys.stderr is not None


class _FileHandler(logging.Handler):
    """Append-and-close per record, rotating at ``max_bytes``.

    No handle is held between writes, so the log can be read, mailed or deleted
    while the app runs, and a temporary data folder can be removed the moment
    the app stops.
    """

    def __init__(self, path: Path, max_bytes: int = MAX_BYTES,
                 backups: int = BACKUP_COUNT):
        super().__init__()
        self.path = Path(path)
        self.max_bytes = max_bytes
        self.backups = backups

    def emit(self, record: logging.LogRecord) -> None:
        try:
            message = self.format(record) + "\n"
            encoded = message.encode("utf-8", "replace")
            if self.path.is_file() and (
                self.path.stat().st_size + len(encoded) > self.max_bytes
            ):
                self._rotate()
            self.path.parent.mkdir(parents=True, exist_ok=True)
            with self.path.open("a", encoding="utf-8") as handle:
                handle.write(message)
        except Exception:
            self.handleError(record)

    def _rotate(self) -> None:
        for index in range(self.backups, 0, -1):
            source = self.path if index == 1 else self.path.with_name(
                f"{self.path.name}.{index - 1}"
            )
            target = self.path.with_name(f"{self.path.name}.{index}")
            try:
                os.replace(source, target)
            except OSError:
                pass


def setup_logging(data_dir, level: int = logging.INFO) -> Path:
    """Log to ``<data dir>/logs/coopagents.log``; the console too, when present."""
    path = log_path(data_dir)
    logger = logging.getLogger(LOGGER_NAME)
    logger.setLevel(level)
    logger.propagate = False
    for handler in list(logger.handlers):
        logger.removeHandler(handler)
        try:
            handler.close()
        except Exception:
            pass
    formatter = logging.Formatter(_FORMAT)
    file_handler = _FileHandler(path)
    file_handler.setFormatter(formatter)
    logger.addHandler(file_handler)
    if _has_console():
        stream = logging.StreamHandler()
        stream.setFormatter(formatter)
        logger.addHandler(stream)
    if not logger.handlers:
        logger.addHandler(logging.NullHandler())
    if file_handler is not None:
        logger.info("%s started; log file %s", APP_NAME, path)
    return path


def _append(path: Path, text: str) -> None:
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("a", encoding="utf-8") as handle:
            handle.write(text if text.endswith("\n") else text + "\n")
    except OSError:
        pass


def show_fatal(message: str) -> None:
    """A message box, so a windowed build cannot fail without saying so."""
    try:
        import ctypes

        ctypes.windll.user32.MessageBoxW(None, message, APP_NAME, 0x10)
        return
    except Exception:
        pass
    try:
        import tkinter as tk
        from tkinter import messagebox

        root = tk.Tk()
        root.withdraw()
        messagebox.showerror(APP_NAME, message)
        root.destroy()
    except Exception:
        print(message, file=sys.stderr or sys.__stderr__)


def record_fatal(exc: BaseException, data_dir) -> Path:
    """Write the full traceback to the log and tell the user where it is."""
    path = log_path(data_dir)
    text = "".join(
        traceback.format_exception(type(exc), exc, exc.__traceback__)
    )
    logger = logging.getLogger(LOGGER_NAME)
    logger.critical("fatal error\n%s", text)
    if not logger.handlers:
        _append(path, f"fatal error\n{text}")
    show_fatal(
        f"{APP_NAME} stopped because of an error ({type(exc).__name__}).\n\n"
        f"Details were written to:\n{path}"
    )
    return path


def install_excepthook(data_dir) -> None:
    """Log errors that nothing caught, instead of losing them in a windowed exe."""
    folder = Path(data_dir)

    def hook(exc_type, exc, tb) -> None:
        logger = logging.getLogger(LOGGER_NAME)
        logger.critical("uncaught error", exc_info=(exc_type, exc, tb))
        show_fatal(
            f"{APP_NAME} hit an unexpected error ({exc_type.__name__}).\n\n"
            f"Details were written to:\n{log_path(folder)}"
        )

    sys.excepthook = hook

    def thread_hook(args) -> None:
        logger = logging.getLogger(LOGGER_NAME)
        logger.critical(
            "uncaught error in thread %s",
            getattr(args.thread, "name", "?"),
            exc_info=(args.exc_type, args.exc_value, args.exc_traceback),
        )
        show_fatal(
            f"An agent stopped because of an error "
            f"({args.exc_type.__name__}).\n\n"
            f"Details were written to:\n{log_path(folder)}"
        )

    import threading

    threading.excepthook = thread_hook
