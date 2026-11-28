"""CoopAgents Uninstall: remove the program, shortcuts and the Settings > Apps
entry, and leave the user's settings and task data alone.

The app is installed per-user in ``%LOCALAPPDATA%\\Programs\\CoopAgents`` and
its data lives in ``%LOCALAPPDATA%\\CoopAgents`` (see
``coopagents.config.default_data_dir``). This uninstaller never deletes that
data folder: reinstalling later finds the same registry, keys and tasks.

Windows cannot delete a folder that contains the running exe, so the real work
happens in a copy under %TEMP%: this process starts it, exits, and that copy
removes the install folder and then itself.
"""

from __future__ import annotations

import argparse
import os
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path

APP_NAME = "CoopAgents"
UNINSTALL_KEY = r"Software\Microsoft\Windows\CurrentVersion\Uninstall\CoopAgents"


# --------------------------------------------------------------- locations
def install_dir() -> Path:
    return Path(sys.executable).resolve().parent


def _home() -> Path:
    return Path(os.environ.get("USERPROFILE") or Path.home())


def data_dir() -> Path:
    base = os.environ.get("LOCALAPPDATA") or str(_home() / "AppData" / "Local")
    return Path(base) / APP_NAME


def shortcut_paths() -> list[Path]:
    appdata = Path(os.environ.get("APPDATA") or _home() / "AppData" / "Roaming")
    return [
        _home() / "Desktop" / f"{APP_NAME}.lnk",
        appdata / "Microsoft" / "Windows" / "Start Menu" / "Programs"
        / APP_NAME / f"{APP_NAME}.lnk",
    ]


# ----------------------------------------------------------------- removal
def remove_shortcuts() -> None:
    links = shortcut_paths()
    for link in links:
        try:
            link.unlink()
        except OSError:
            pass
    try:
        links[1].parent.rmdir()
    except OSError:
        pass


def unregister() -> None:
    """Drop the Settings > Apps entry (HKCU, so no administrator needed)."""
    try:
        import winreg
    except ImportError:
        return
    try:
        winreg.DeleteKey(winreg.HKEY_CURRENT_USER, UNINSTALL_KEY)
    except OSError:
        pass


def previous_dir(target: Path) -> Path:
    """The folder the last update replaced (see ``installer.keep_previous``)."""
    return Path(target).parent / f"{APP_NAME}.previous"


def remove_program(target: Path, attempts: int = 40) -> bool:
    """Delete the install folder, retrying while its exe lets go of itself."""
    for attempt in range(attempts):
        try:
            shutil.rmtree(target)
            return True
        except FileNotFoundError:
            return True
        except OSError:
            if attempt == attempts - 1:
                return False
            time.sleep(0.25)
    return False


def remove_self_later() -> None:
    """Let the temp copy of this exe delete itself after it exits."""
    if not getattr(sys, "frozen", False):
        return
    exe = Path(sys.executable)
    command = (
        f'cmd /c ping -n 3 127.0.0.1 >nul & del /f /q "{exe}" '
        f'& rmdir "{exe.parent}"'
    )
    flags = (
        getattr(subprocess, "CREATE_NO_WINDOW", 0)
        | getattr(subprocess, "DETACHED_PROCESS", 0)
    )
    subprocess.Popen(command, creationflags=flags)


def purge(target: Path) -> int:
    remove_shortcuts()
    unregister()
    removed = remove_program(target)
    # The kept previous version is program files, not user data, so it goes too.
    remove_program(previous_dir(target))
    remove_self_later()
    return 0 if removed else 1


def restart_from_temp(target: Path) -> int:
    """Copy this exe to %TEMP% and let that copy delete the program folder."""
    folder = Path(tempfile.mkdtemp(prefix="coopagents-uninstall-"))
    copy = folder / "Uninstall.exe"
    shutil.copy2(sys.executable, copy)
    subprocess.Popen(
        [str(copy), "--purge", "--dir", str(target)],
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    return 0


# --------------------------------------------------------------------- gui
def confirm(target: Path) -> bool:
    import tkinter as tk
    from tkinter import ttk

    root = tk.Tk()
    root.title(f"Uninstall {APP_NAME}")
    root.resizable(False, False)
    frame = ttk.Frame(root, padding=20)
    frame.grid(row=0, column=0, sticky="nsew")

    ttk.Label(
        frame, text=f"Remove {APP_NAME}?", font=("Segoe UI", 14, "bold")
    ).grid(row=0, column=0, sticky="w")
    ttk.Label(
        frame,
        text=(
            f"Program folder: {target}\n"
            f"Shortcuts: Desktop and Start Menu\n\n"
            f"Your settings, agent registry and task data stay in\n"
            f"{data_dir()}"
        ),
        justify="left",
    ).grid(row=1, column=0, sticky="w", pady=(8, 16))

    answer = {"remove": False}

    def remove() -> None:
        answer["remove"] = True
        root.destroy()

    buttons = ttk.Frame(frame)
    buttons.grid(row=2, column=0, sticky="e")
    ttk.Button(buttons, text=f"Remove {APP_NAME}", command=remove).grid(
        row=0, column=0, padx=(0, 8)
    )
    ttk.Button(buttons, text="Cancel", command=root.destroy).grid(row=0, column=1)
    root.bind("<Escape>", lambda event: root.destroy())
    root.mainloop()
    return answer["remove"]


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(prog=f"Uninstall {APP_NAME}")
    parser.add_argument("--dir", default="", help="the program folder")
    parser.add_argument("--purge", action="store_true",
                        help="delete without asking (internal)")
    parser.add_argument("--silent", action="store_true",
                        help="uninstall without showing the window")
    args = parser.parse_args(argv)
    target = Path(args.dir).expanduser() if args.dir else install_dir()
    if args.purge:
        return purge(target)
    if args.silent:
        return restart_from_temp(target)
    if not confirm(target):
        return 0
    return restart_from_temp(target)


if __name__ == "__main__":
    sys.exit(main())
