"""CoopAgents Setup: a windowed installer for the packaged desktop app.

The app tree is bundled beside this script as ``app/`` (PyInstaller
``--add-data``). Run the setup with no arguments for a small wizard, or with
``--silent`` to install without any window.

The app is per-user: it is copied to ``%LOCALAPPDATA%\\Programs\\CoopAgents``
and gets Desktop and Start Menu shortcuts. Settings and task data live in
``%LOCALAPPDATA%\\CoopAgents`` (see ``coopagents.config.default_data_dir``), so
reinstalling or removing the program folder never touches a user's data.

Upgrading is an update, not an overwrite:

* a running CoopAgents is detected before anything is copied, because Windows
  would otherwise fail halfway through;
* the new version is copied beside the install first, then swapped in, and the
  previous folder is put back if the swap fails;
* a ``.env`` beside the installed exe (the app's own provider settings) is
  carried over, and an older version is only installed with
  ``--allow-downgrade``;
* before anything is copied, every exe is checked against the hashes in the
  bundled ``build-info.json`` and, when the release is signed, against its
  Authenticode signature and recorded publisher, so a setup altered on the way
  here is refused instead of installed (``--skip-verification`` overrides it,
  ``--require-signature`` refuses an unsigned build);
* the folder that an update replaced is kept beside the install as
  ``CoopAgents.previous``, so ``--rollback`` can put it back without needing
  the old setup;
* ``build-info.json`` in the install folder says which version is there, so the
  wizard can show "0.1.0 → 0.2.0" instead of guessing.

Every step is written to ``%LOCALAPPDATA%\\CoopAgents\\logs\\setup.log``, because
a windowed setup has no console: ``--silent`` failures are recorded there too.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import shutil
import subprocess
import sys
import traceback
from datetime import datetime
from pathlib import Path

APP_NAME = "CoopAgents"
EXE_NAME = "CoopAgents.exe"
INFO_NAME = "build-info.json"
UNINSTALL_KEY = r"Software\Microsoft\Windows\CurrentVersion\Uninstall\CoopAgents"

try:  # the version the app reports, when the package is importable
    from coopagents.config import VERSION as APP_VERSION
except Exception:  # pragma: no cover - the setup always bundles it
    APP_VERSION = "0.1.0"


class InstallError(OSError):
    """A setup step worth showing to the user, not a traceback."""


# --------------------------------------------------------------- locations
def bundle_root() -> Path:
    return Path(getattr(sys, "_MEIPASS", Path(__file__).resolve().parent))


def bundled_app() -> Path:
    """The app tree this setup installs."""
    inside = bundle_root() / "app"
    if (inside / EXE_NAME).is_file():
        return inside
    # Running from a source checkout: use the app build made beside it.
    source = Path(__file__).resolve().parent.parent / "dist" / APP_NAME
    if (source / EXE_NAME).is_file():
        return source
    raise SystemExit(f"no {APP_NAME} build found next to this setup")


def default_install_dir() -> Path:
    base = os.environ.get("LOCALAPPDATA") or str(Path.home() / "AppData" / "Local")
    return Path(base) / "Programs" / APP_NAME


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


# -------------------------------------------------------------------- log
def log_file() -> Path:
    return data_dir() / "logs" / "setup.log"


def log(message: str) -> None:
    """Append one setup line; a failed install must leave a trail for support."""
    try:
        path = log_file()
        path.parent.mkdir(parents=True, exist_ok=True)
        stamp = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        with path.open("a", encoding="utf-8") as handle:
            handle.write(f"{stamp} setup: {message}\n")
    except OSError:
        pass


# ----------------------------------------------------------------- versions
def read_build_info(folder: Path) -> dict:
    try:
        data = json.loads((Path(folder) / INFO_NAME).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def installed_version(target: Path) -> str:
    """The version in the install folder, or "" for a pre-provenance install."""
    return str(read_build_info(target).get("version") or "")


def bundled_version() -> str:
    return str(read_build_info(bundled_app()).get("version") or APP_VERSION)


def previous_dir(target: Path) -> Path:
    """Where the folder an update replaced is kept (a sibling of the install)."""
    return Path(target).parent / f"{APP_NAME}.previous"


def previous_version(target: Path) -> str:
    return str(read_build_info(previous_dir(target)).get("version") or "")


def version_key(text: str) -> tuple[int, ...]:
    parts = []
    for piece in str(text or "").split("."):
        digits = "".join(character for character in piece if character.isdigit())
        parts.append(int(digits) if digits else 0)
    return tuple(parts)


def describe_target(target: Path) -> str:
    old = installed_version(target)
    new = bundled_version()
    if not old:
        return f"New install: version {new}."
    if version_key(new) > version_key(old):
        return f"Update: {old} → {new}."
    if version_key(new) < version_key(old):
        return f"Older version: {old} → {new}."
    return f"Reinstall: version {old}."


# ------------------------------------------------------------ verification
def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with Path(path).open("rb") as handle:
        for chunk in iter(lambda: handle.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _normalize(text: str) -> str:
    return " ".join(str(text or "").replace(",", " ").split()).lower()


def _signature_states(paths: list[Path]) -> dict[str, dict]:
    """Authenticode state for each exe, in one PowerShell call.

    Windows answers "Valid" only for a signature that verifies and chains to a
    trusted root, which is the question worth asking here. An empty result
    means the check could not run at all, not that a file is signed.
    """
    if os.name != "nt" or not paths:
        return {}
    quoted = ", ".join("'" + str(Path(path)).replace("'", "''") + "'" for path in paths)
    script = (
        "@(" + quoted + ") | ForEach-Object { "
        "$s = Get-AuthenticodeSignature -LiteralPath $_; "
        "'{0}|{1}|{2}|{3}' -f (Split-Path -Leaf $_), $s.Status, "
        "$(if ($s.SignerCertificate) { $s.SignerCertificate.Subject } else { '' }), "
        "$(if ($s.SignerCertificate) { $s.SignerCertificate.Thumbprint } else { '' }) }"
    )
    try:
        result = subprocess.run(
            ["powershell", "-NoProfile", "-NonInteractive", "-Command", script],
            check=False,
            capture_output=True,
            text=True,
            timeout=60,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
    except (OSError, subprocess.SubprocessError) as exc:
        log(f"signature check unavailable: {exc}")
        return {}
    if result.returncode != 0:
        log(f"signature check failed: {(result.stderr or '').strip()[:200]}")
        return {}
    states: dict[str, dict] = {}
    for line in (result.stdout or "").splitlines():
        parts = line.strip().split("|", 3)
        if len(parts) != 4 or not parts[0]:
            continue
        states[parts[0]] = {
            "status": parts[1].strip(),
            "signer": parts[2].strip(),
            "thumbprint": parts[3].strip(),
        }
    return states


def _require_signature(requested: bool | None) -> bool:
    if requested is not None:
        return bool(requested)
    return os.environ.get("COOPAGENTS_REQUIRE_SIGNED", "").strip().lower() in {
        "1", "true", "yes", "on"
    }


def verify_bundle(source: Path, require_signature: bool | None = None) -> dict:
    """Check the app this setup carries before any of it is installed.

    Two independent questions: do the bytes still match the hashes recorded
    when the build finished, and is the signature real and from the publisher
    that build recorded. A wrong hash is always fatal - the package is not the
    one that was built. An unsigned build fails when a signature is required,
    and also when the build itself records a publisher: a release that says it
    was signed must not be accepted unsigned.
    """
    source = Path(source)
    info = read_build_info(source)
    problems: list[str] = []
    verified: list[str] = []
    artifacts = info.get("artifacts") if isinstance(info.get("artifacts"), dict) else {}
    for name, record in artifacts.items():
        path = source / str(name)
        record = record if isinstance(record, dict) else {}
        expected = str(record.get("sha256") or "")
        if not path.is_file():
            problems.append(f"{name} is missing from this setup")
        elif not expected:
            continue
        elif _sha256(path) != expected:
            problems.append(
                f"{name} does not match the hash recorded when it was built"
            )
        else:
            verified.append(str(name))

    signing = info.get("signing") if isinstance(info.get("signing"), dict) else {}
    want_thumbprint = str(signing.get("thumbprint") or "").replace(" ", "").upper()
    want_signer = str(signing.get("signer") or "")
    exes = [source / name for name in (EXE_NAME, "Uninstall.exe")
            if (source / name).is_file()]
    states = _signature_states(exes)
    signed: list[str] = []
    unsigned: list[str] = []
    signer = ""
    for path in exes:
        state = states.get(path.name)
        if state is None:
            continue
        status = str(state.get("status") or "unknown")
        if status == "Valid":
            found_signer = str(state.get("signer") or "")
            found_thumbprint = str(state.get("thumbprint") or "").replace(" ", "").upper()
            if want_thumbprint and found_thumbprint != want_thumbprint:
                problems.append(
                    f"{path.name} is signed by a different publisher than this "
                    "release records"
                )
            elif want_signer and _normalize(found_signer) != _normalize(want_signer):
                problems.append(
                    f"{path.name} is signed by {found_signer}, not by {want_signer}"
                )
            else:
                signed.append(path.name)
                signer = signer or found_signer
        elif status in ("NotSigned", ""):
            unsigned.append(path.name)
        else:
            problems.append(f"{path.name}: Windows reports its signature as {status}")

    if _require_signature(require_signature) or str(signing.get("status") or "") == "signed":
        if not states:
            problems.append("a signature is required but could not be checked here")
        elif unsigned:
            if _require_signature(require_signature):
                problems.append(
                    "this build is not signed (" + ", ".join(unsigned)
                    + ") and a signature is required"
                )
            else:
                problems.append(
                    "this build is not signed (" + ", ".join(unsigned)
                    + ") but the release records a publisher, so it must be signed"
                )

    return {
        "ok": not problems,
        "problems": problems,
        "verified": verified,
        "signed": signed,
        "unsigned": unsigned,
        "signer": signer,
        "signature_checked": bool(states),
        "has_provenance": bool(artifacts),
    }


def describe_verification(check: dict) -> str:
    """One line for the setup log saying what was actually verified."""
    if check.get("has_provenance"):
        parts = [f"{len(check.get('verified') or [])} file hash(es) match "
                 "build-info.json"]
    else:
        parts = ["no build-info.json in this setup (hash check skipped)"]
    if not check.get("signature_checked"):
        parts.append("signature not checked")
    elif check.get("signed"):
        parts.append(f"signed by {check.get('signer') or 'the recorded publisher'}")
    else:
        parts.append("unsigned")
    return "; ".join(parts)


# -------------------------------------------------------------- running app
def _locked(exe: Path) -> bool:
    """True when Windows will not let this process write the exe."""
    try:
        with exe.open("r+b"):
            return False
    except FileNotFoundError:
        return False
    except PermissionError:
        # A read-only file also refuses a write; only a running one holds the
        # image open, and that is what blocks the swap.
        return os.access(exe, os.W_OK)
    except OSError:
        return True


def is_running(target: Path) -> bool:
    exe = Path(target) / EXE_NAME
    return exe.is_file() and _locked(exe)


# ----------------------------------------------------------------- actions
def _remove(path: Path) -> None:
    try:
        if path.is_dir():
            shutil.rmtree(path, ignore_errors=True)
        elif path.exists():
            path.unlink()
    except OSError:
        pass


def _keep_user_files(old: Path, new: Path) -> None:
    """Carry the app's own ``.env`` across an update; nothing else is user data."""
    if not old.is_dir():
        return
    source = old / ".env"
    if source.is_file() and not (new / ".env").is_file():
        try:
            shutil.copy2(source, new / ".env")
        except OSError as exc:
            log(f"could not keep the old .env: {exc}")


def install(
    target: Path,
    allow_downgrade: bool = False,
    require_signature: bool | None = None,
    skip_verification: bool = False,
) -> Path:
    """Install or update the bundled app in ``target``; return the installed exe."""
    source = bundled_app()
    target = Path(target).resolve()
    old_version = installed_version(target)
    new_version = bundled_version()
    log(f"install {new_version} into {target} (installed: {old_version or 'none'})")

    if skip_verification:
        log("verification skipped on request (--skip-verification)")
    else:
        check = verify_bundle(source, require_signature=require_signature)
        for problem in check["problems"]:
            log(f"verify: {problem}")
        if not check["ok"]:
            log("refused: this setup did not verify")
            raise InstallError(
                "This setup did not verify, so nothing was installed:\n\n  "
                + "\n  ".join(check["problems"])
                + "\n\nDownload it again from the release page."
            )
        log(f"verify: {describe_verification(check)}")

    if is_running(target):
        log("refused: the installed app is running")
        raise InstallError(
            f"{APP_NAME} is running. Close its window and run setup again; "
            "nothing was changed."
        )
    if (
        old_version
        and new_version
        and version_key(new_version) < version_key(old_version)
        and not allow_downgrade
    ):
        log("refused: the setup is older than the installed app")
        raise InstallError(
            f"This setup installs {new_version}, which is older than the "
            f"installed {old_version}. Run it with --allow-downgrade to go back."
        )

    target.parent.mkdir(parents=True, exist_ok=True)
    token = str(os.getpid())
    staging = target.parent / f".{APP_NAME}.new-{token}"
    backup = target.parent / f".{APP_NAME}.old-{token}"
    _remove(staging)
    _remove(backup)
    try:
        shutil.copytree(source, staging)
        _keep_user_files(target, staging)
        if target.exists():
            os.rename(target, backup)  # fails while the app holds its exe open
        try:
            os.rename(staging, target)
        except OSError:
            if backup.exists():
                os.rename(backup, target)
            raise
    except OSError as exc:
        _remove(staging)
        if backup.exists() and not target.exists():
            try:
                os.rename(backup, target)
            except OSError:
                pass
        log(f"install failed: {exc}\n{traceback.format_exc()}")
        raise InstallError(f"the install did not finish: {exc}") from exc

    exe = target / EXE_NAME
    if not exe.is_file():
        log(f"install failed: {exe} was not installed")
        raise InstallError(f"{exe} was not installed")
    keep_previous(backup, target)
    log(f"installed {new_version} at {exe}")
    return exe


def keep_previous(backup: Path, target: Path) -> Path | None:
    """Keep the folder an update replaced, so ``--rollback`` can put it back.

    Only one is kept: the previous install is the one worth going back to, and
    a chain of old versions would grow without anyone asking for it.
    """
    if not Path(backup).is_dir():
        return None
    previous = previous_dir(target)
    _remove(previous)
    try:
        os.rename(backup, previous)
    except OSError as exc:
        log(f"could not keep the previous version: {exc}")
        _remove(backup)
        return None
    log(f"kept the previous version in {previous}")
    return previous


def rollback(target: Path) -> Path:
    """Put back the version the last install replaced; return its exe."""
    target = Path(target).resolve()
    previous = previous_dir(target)
    if not (previous / EXE_NAME).is_file():
        raise InstallError(
            "There is no previous version to go back to: this install has not "
            "been updated yet."
        )
    if is_running(target):
        log("rollback refused: the installed app is running")
        raise InstallError(
            f"{APP_NAME} is running. Close its window and run setup again; "
            "nothing was changed."
        )
    token = str(os.getpid())
    discard = target.parent / f".{APP_NAME}.old-{token}"
    _remove(discard)
    log(f"rollback from {installed_version(target) or '?'} to "
        f"{previous_version(target) or '?'} in {target}")
    try:
        if target.exists():
            os.rename(target, discard)
        try:
            os.rename(previous, target)
        except OSError:
            if discard.exists():
                os.rename(discard, target)
            raise
    except OSError as exc:
        log(f"rollback failed: {exc}\n{traceback.format_exc()}")
        raise InstallError(f"the rollback did not finish: {exc}") from exc
    _remove(discard)
    exe = target / EXE_NAME
    log(f"rolled back to {installed_version(target) or 'the previous version'}")
    return exe


def make_shortcut(link: Path, exe: Path) -> None:
    link.parent.mkdir(parents=True, exist_ok=True)
    escape = str(link).replace("'", "''")
    target = str(exe).replace("'", "''")
    folder = str(exe.parent).replace("'", "''")
    script = (
        "$s = (New-Object -ComObject WScript.Shell).CreateShortcut("
        f"'{escape}'); $s.TargetPath = '{target}'; "
        f"$s.WorkingDirectory = '{folder}'; $s.IconLocation = '{target},0'; "
        "$s.Save()"
    )
    subprocess.run(
        ["powershell", "-NoProfile", "-NonInteractive", "-WindowStyle", "Hidden",
         "-Command", script],
        check=False,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )


def create_shortcuts(exe: Path) -> list[Path]:
    links = shortcut_paths()
    for link in links:
        make_shortcut(link, exe)
    return links


def launch(exe: Path) -> None:
    subprocess.Popen([str(exe)], cwd=str(exe.parent))


def register_uninstall(exe: Path, version: str = "") -> bool:
    """Add a Settings > Apps entry that runs the installed Uninstall.exe."""
    uninstaller = exe.parent / "Uninstall.exe"
    if not uninstaller.is_file():
        return False
    try:
        import winreg
    except ImportError:
        return False
    size = sum(path.stat().st_size for path in exe.parent.rglob("*") if path.is_file())
    values = {
        "DisplayName": APP_NAME,
        "DisplayVersion": version or bundled_version(),
        "DisplayIcon": f"{exe},0",
        "InstallLocation": str(exe.parent),
        "UninstallString": f'"{uninstaller}"',
        "QuietUninstallString": f'"{uninstaller}" --silent',
        "NoModify": 1,
        "NoRepair": 1,
        "EstimatedSize": max(1, size // 1024),
    }
    try:
        with winreg.CreateKey(winreg.HKEY_CURRENT_USER, UNINSTALL_KEY) as key:
            for name, value in values.items():
                kind = winreg.REG_SZ if isinstance(value, str) else winreg.REG_DWORD
                winreg.SetValueEx(key, name, 0, kind, value)
    except OSError:
        return False
    return True


# ------------------------------------------------------------------- setup
def run_wizard(target: Path) -> int:
    """A small install window: no console, no options to get wrong."""
    import tkinter as tk
    from tkinter import messagebox, ttk

    root = tk.Tk()
    root.title(f"{APP_NAME} Setup")
    root.resizable(False, False)
    frame = ttk.Frame(root, padding=20)
    frame.grid(row=0, column=0, sticky="nsew")

    ttk.Label(
        frame, text=f"Install {APP_NAME}", font=("Segoe UI", 14, "bold")
    ).grid(row=0, column=0, columnspan=2, sticky="w")
    ttk.Label(
        frame,
        text=(
            "A team of AI agents that argue your request into one plan and\n"
            "build it only when every agent agrees."
        ),
        justify="left",
    ).grid(row=1, column=0, columnspan=2, sticky="w", pady=(6, 10))
    detail = ttk.Label(frame, text=describe_target(target), foreground="#1a4f8a")
    detail.grid(row=2, column=0, columnspan=2, sticky="w", pady=(0, 12))
    ttk.Label(frame, text="Install for this user in:").grid(
        row=3, column=0, columnspan=2, sticky="w"
    )
    ttk.Label(frame, text=str(target), foreground="#444").grid(
        row=4, column=0, columnspan=2, sticky="w", pady=(0, 12)
    )

    desktop = tk.BooleanVar(value=True)
    ttk.Checkbutton(
        frame, text="Create a Desktop shortcut", variable=desktop
    ).grid(row=5, column=0, columnspan=2, sticky="w")

    status = ttk.Label(frame, text="", wraplength=420, justify="left")
    status.grid(row=6, column=0, columnspan=2, sticky="w", pady=(12, 8))

    buttons = ttk.Frame(frame)
    buttons.grid(row=7, column=0, columnspan=2, sticky="e")
    install_btn = ttk.Button(buttons, text="Install")
    install_btn.grid(row=0, column=0, padx=(0, 8))
    launch_btn = ttk.Button(
        buttons, text=f"Launch {APP_NAME}", state="disabled",
        command=lambda: (launch(installed[0]), root.destroy()),
    )
    launch_btn.grid(row=0, column=1, padx=(0, 8))
    ttk.Button(buttons, text="Close", command=root.destroy).grid(row=0, column=2)

    installed: list[Path] = []
    before = installed_version(target)
    version = bundled_version()

    def do_install() -> None:
        install_btn.state(["disabled"])
        status.configure(text="Installing…")
        root.update_idletasks()
        try:
            exe = install(target)
            if desktop.get():
                create_shortcuts(exe)
        except (InstallError, OSError, shutil.Error) as exc:
            status.configure(text="The install did not finish.")
            messagebox.showerror(f"{APP_NAME} Setup", str(exc), parent=root)
            install_btn.state(["!disabled"])
            detail.configure(text=describe_target(target))
            return
        register_uninstall(exe, version)
        installed.append(exe)
        if before:
            status.configure(
                text=f"Updated from {before} to {version}. Your settings and "
                     f"tasks were left alone."
            )
        else:
            status.configure(text=f"Installed {version}. {APP_NAME} is ready to start.")
        detail.configure(text=describe_target(target))
        install_btn.state(["disabled"])
        launch_btn.state(["!disabled"])

    install_btn.configure(command=do_install)
    root.bind("<Return>", lambda event: do_install())
    root.mainloop()
    return 0


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(prog=f"{APP_NAME} Setup")
    parser.add_argument("--silent", action="store_true",
                        help="install without showing the window")
    parser.add_argument("--dir", default="", help="install folder")
    parser.add_argument("--no-shortcuts", action="store_true",
                        help="do not create Desktop or Start Menu shortcuts")
    parser.add_argument("--launch", action="store_true",
                        help="start the app after installing")
    parser.add_argument("--allow-downgrade", action="store_true",
                        help="install even when it is older than the installed app")
    parser.add_argument("--rollback", action="store_true",
                        help="put back the version the last install replaced")
    parser.add_argument("--require-signature", action="store_true",
                        help="refuse an app that is not validly signed")
    parser.add_argument("--skip-verification", action="store_true",
                        help="install without checking hashes or signatures")
    args = parser.parse_args(argv)
    target = Path(args.dir).expanduser() if args.dir else default_install_dir()
    if args.rollback:
        try:
            exe = rollback(target)
        except (InstallError, OSError) as exc:
            log(f"rollback failed: {exc}")
            try:
                print(f"error: {exc}", file=sys.stderr)
            except Exception:
                pass
            return 1
        register_uninstall(exe)
        return 0
    if args.silent:
        try:
            exe = install(
                target,
                allow_downgrade=args.allow_downgrade,
                require_signature=args.require_signature or None,
                skip_verification=args.skip_verification,
            )
            if not args.no_shortcuts:
                create_shortcuts(exe)
            register_uninstall(exe)
        except (InstallError, OSError, shutil.Error) as exc:
            log(f"silent install failed: {exc}")
            try:
                print(f"error: {exc}", file=sys.stderr)
            except Exception:
                pass
            return 1
        if args.launch:
            launch(exe)
        return 0
    return run_wizard(target)


if __name__ == "__main__":
    sys.exit(main())
