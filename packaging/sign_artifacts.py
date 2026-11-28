"""Authenticode signing for the Windows build, and the record of it.

A certificate turns "Windows does not recognise this app" into a publisher name
in SmartScreen and UAC, and it lets an update prove it came from the same
publisher. The build signs every exe it produces when a certificate is
configured:

    set COOPAGENTS_SIGN_PFX=C:\\keys\\coopagents.pfx
    set COOPAGENTS_SIGN_PASSWORD=...        (omit to let signtool ask)
    set COOPAGENTS_SIGN_THUMBPRINT=<sha1>   (a certificate already in the store)

    packaging\\build-windows.bat

Without either variable the build still works and records itself as unsigned.
With one set, a signing failure fails the build, so a release never silently
loses its signature. The result lands in ``dist/signing.json`` and is folded
into ``dist/build-info.json`` by ``build_stamp.py``.

``verify`` checks an exe that is already built:

    python packaging\\sign_artifacts.py verify dist\\CoopAgents-Setup.exe
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

DEFAULT_TIMESTAMP = "http://timestamp.digicert.com"
CREATE_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)


def find_signtool() -> str | None:
    found = shutil.which("signtool")
    if found:
        return found
    candidates: list[tuple[str, str]] = []
    for root in (os.environ.get("ProgramFiles(x86)"), os.environ.get("ProgramFiles")):
        if not root:
            continue
        kits = Path(root) / "Windows Kits" / "10" / "bin"
        if not kits.is_dir():
            continue
        for version in kits.iterdir():
            for arch in ("x64", "x86"):
                exe = version / arch / "signtool.exe"
                if exe.is_file():
                    candidates.append((version.name, str(exe)))
    if not candidates:
        return None
    return sorted(candidates)[-1][1]


def config() -> dict | None:
    """The signing settings, or None when this build ships unsigned."""
    pfx = os.environ.get("COOPAGENTS_SIGN_PFX", "").strip()
    thumbprint = os.environ.get("COOPAGENTS_SIGN_THUMBPRINT", "").strip()
    if not pfx and not thumbprint:
        return None
    timestamp = os.environ.get("COOPAGENTS_SIGN_TIMESTAMP", DEFAULT_TIMESTAMP).strip()
    if timestamp.lower() in {"0", "none", "off"}:
        timestamp = ""
    return {
        "pfx": pfx,
        "password": os.environ.get("COOPAGENTS_SIGN_PASSWORD", ""),
        "thumbprint": thumbprint,
        "timestamp": timestamp,
    }


def _run(command: list[str]) -> subprocess.CompletedProcess:
    return subprocess.run(
        command,
        check=False,
        capture_output=True,
        text=True,
        creationflags=CREATE_NO_WINDOW,
    )


def signature_state(path: Path) -> dict:
    """Read the signature with PowerShell, so no locale parsing is involved."""
    escaped = str(Path(path)).replace("'", "''")
    script = (
        f"$s = Get-AuthenticodeSignature -LiteralPath '{escaped}'; "
        "Write-Output ('{0}|{1}|{2}' -f $s.Status, "
        "$(if ($s.SignerCertificate) { $s.SignerCertificate.Subject } else { '' }), "
        "$(if ($s.SignerCertificate) { $s.SignerCertificate.Thumbprint } else { '' }))"
    )
    result = _run(["powershell", "-NoProfile", "-NonInteractive", "-Command", script])
    if result.returncode != 0:
        return {"status": "unknown", "signer": "", "thumbprint": "",
                "error": (result.stderr or "").strip()}
    line = (result.stdout or "").strip().splitlines()[-1] if result.stdout else ""
    status, _, rest = line.partition("|")
    signer, _, thumbprint = rest.partition("|")
    return {
        "status": status.strip() or "unknown",
        "signer": signer.strip(),
        "thumbprint": thumbprint.strip(),
    }


def sign_file(signtool: str, path: Path, settings: dict) -> dict:
    command = [signtool, "sign", "/fd", "SHA256"]
    if settings["timestamp"]:
        command += ["/tr", settings["timestamp"], "/td", "SHA256"]
    if settings["pfx"]:
        command += ["/f", settings["pfx"]]
        if settings["password"]:
            command += ["/p", settings["password"]]
    else:
        command += ["/sha1", settings["thumbprint"]]
    command.append(str(path))
    result = _run(command)
    if result.returncode != 0:
        raise RuntimeError(
            f"signtool could not sign {path}:\n"
            f"{(result.stderr or result.stdout or '').strip()}"
        )
    verify = _run([signtool, "verify", "/pa", str(path)])
    if verify.returncode != 0:
        raise RuntimeError(
            f"{path} was signed but does not verify:\n"
            f"{(verify.stderr or verify.stdout or '').strip()}"
        )
    state = signature_state(Path(path))
    return {
        "status": "signed",
        "signer": state.get("signer", ""),
        "thumbprint": state.get("thumbprint", ""),
        "timestamp_url": settings["timestamp"],
        "verified": state.get("status", ""),
    }


def write_record(dist: Path, files: dict) -> None:
    path = Path(dist) / "signing.json"
    data: dict = {"files": {}}
    if path.is_file():
        try:
            loaded = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(loaded, dict) and isinstance(loaded.get("files"), dict):
                data = loaded
        except ValueError:
            data = {"files": {}}
    data.setdefault("files", {}).update(files)
    signed = [item for item in data["files"].values() if item.get("status") == "signed"]
    data["status"] = (
        "signed" if signed and len(signed) == len(data["files"]) else "unsigned"
    )
    if signed:
        data["signer"] = signed[-1].get("signer", "")
        data["thumbprint"] = signed[-1].get("thumbprint", "")
        data["timestamp_url"] = signed[-1].get("timestamp_url", "")
    path.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")


def sign(paths: list[Path], dist: Path) -> int:
    settings = config()
    if settings is None:
        print(
            "sign: skipped - set COOPAGENTS_SIGN_PFX (+ COOPAGENTS_SIGN_PASSWORD) "
            "or COOPAGENTS_SIGN_THUMBPRINT to sign this build"
        )
        return 0
    signtool = find_signtool()
    if not signtool:
        print("sign: signtool.exe was not found (install the Windows SDK)")
        return 1
    try:
        record = {}
        for path in paths:
            if not Path(path).is_file():
                print(f"sign: no such file: {path}")
                return 1
            record[Path(path).name] = sign_file(signtool, Path(path), settings)
            state = record[Path(path).name]
            print(f"sign: {path} - {state['signer'] or state['thumbprint']}")
    except RuntimeError as exc:
        print(f"sign: {exc}")
        return 1
    write_record(Path(dist), record)
    return 0


def verify(paths: list[Path]) -> int:
    signtool = find_signtool()
    failed = False
    for path in paths:
        path = Path(path)
        if not path.is_file():
            print(f"verify: no such file: {path}")
            failed = True
            continue
        state = signature_state(path)
        ok = state.get("status") == "Valid"
        if ok and signtool:
            ok = _run([signtool, "verify", "/pa", str(path)]).returncode == 0
        print(
            f"verify: {path.name}: {state.get('status')} "
            f"{state.get('signer') or ''}".rstrip()
        )
        failed = failed or not ok
    return 1 if failed else 0


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(prog="sign_artifacts")
    parser.add_argument("command", choices=("sign", "verify"))
    parser.add_argument("files", nargs="+")
    parser.add_argument("--dist", default="dist", help="where signing.json goes")
    args = parser.parse_args(argv)
    if args.command == "sign":
        return sign([Path(name) for name in args.files], Path(args.dist))
    return verify([Path(name) for name in args.files])


if __name__ == "__main__":
    sys.exit(main())
