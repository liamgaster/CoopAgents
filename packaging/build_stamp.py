"""Build provenance for the Windows package: what was built, from which source.

Commands, run from the repository root (``build-windows.bat`` does):

``stamp``      write ``dist/CoopAgents/build-info.json`` — version, tool
               versions, the hash of every source file the build used, the hash
               of each exe in the app folder, and the signing record. The setup
               bundles that file, and the installed copy keeps it, so an
               install can say exactly which source it came from.
``finalize``   after the setup exe exists: add its hash and write the release
               record ``dist/build-info.json``.
``check``      recompute the source hashes and say whether ``dist`` is still
               built from what is on disk, naming the files that changed. Exit
               code 1 means stale, so a packaging step or CI job can refuse to
               ship an exe that does not match the source.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import sys
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
APP_NAME = "CoopAgents"
APP_EXE = "CoopAgents.exe"
UNINSTALL_EXE = "Uninstall.exe"
SETUP_EXE = "CoopAgents-Setup.exe"
INFO_NAME = "build-info.json"

# Everything whose bytes decide what the exes contain. A spec change is a build
# change, and a requirements change can be a dependency change. release.py is
# left out: it publishes a build but is not part of one, so fixing the gate must
# not make a finished build look stale.
IGNORED_FILES = {"packaging/release.py"}
SOURCE_GROUPS = (
    ("coopagents",),
    ("packaging",),
    ("CoopAgents.spec", "Uninstall.spec", "CoopAgents-Setup.spec", "requirements.txt"),
)
IGNORED_PARTS = {"__pycache__", ".pytest_cache"}
IGNORED_SUFFIXES = {".pyc", ".pyo"}


# -------------------------------------------------------------------- source
def _walk(name: str) -> list[Path]:
    path = ROOT / name
    if path.is_file():
        return [path]
    if not path.is_dir():
        return []
    found = []
    for item in sorted(path.rglob("*")):
        if not item.is_file():
            continue
        if IGNORED_PARTS.intersection(item.parts):
            continue
        if item.suffix in IGNORED_SUFFIXES:
            continue
        if item.relative_to(ROOT).as_posix() in IGNORED_FILES:
            continue
        found.append(item)
    return found


def file_sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with Path(path).open("rb") as handle:
        for chunk in iter(lambda: handle.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


def sources() -> dict[str, str]:
    """Relative path -> sha256, for every file that goes into the build."""
    found: dict[str, str] = {}
    for group in SOURCE_GROUPS:
        for name in group:
            for path in _walk(name):
                found[path.relative_to(ROOT).as_posix()] = file_sha256(path)
    return dict(sorted(found.items()))


def digest(entries: dict[str, str]) -> str:
    """One hash for the whole source tree, so a manifest line can name it."""
    combined = hashlib.sha256()
    for name, sha in sorted(entries.items()):
        combined.update(f"{name}\0{sha}\n".encode("utf-8"))
    return combined.hexdigest()


def _version() -> str:
    if str(ROOT) not in sys.path:
        sys.path.insert(0, str(ROOT))
    try:
        from coopagents.config import VERSION

        return str(VERSION)
    except Exception:
        return ""


def _tool_versions() -> dict[str, str]:
    versions = {"python": sys.version.split()[0]}
    try:
        from PyInstaller import __version__ as pyinstaller

        versions["pyinstaller"] = str(pyinstaller)
    except Exception:
        versions["pyinstaller"] = ""
    return versions


# ------------------------------------------------------------------- signing
def signing_record(dist: Path) -> dict:
    path = Path(dist) / "signing.json"
    empty = {"status": "unsigned", "files": {}, "signer": "", "thumbprint": ""}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return empty
    if not isinstance(data, dict):
        return empty
    files = data.get("files") if isinstance(data.get("files"), dict) else {}
    signed = [item for item in files.values() if item.get("status") == "signed"]
    status = "signed" if files and len(signed) == len(files) else "unsigned"
    first = signed[0] if signed else {}
    return {
        "status": status,
        "files": files,
        "signer": str(data.get("signer") or first.get("signer") or ""),
        "thumbprint": str(data.get("thumbprint") or first.get("thumbprint") or ""),
        "timestamp_url": str(data.get("timestamp_url") or ""),
    }


# ----------------------------------------------------------------- manifest
def _base_info(dist: Path) -> dict:
    current = sources()
    return {
        "app": APP_NAME,
        "version": _version(),
        "built_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "source_sha256": digest(current),
        "source_files": len(current),
        "sources": current,
        "tools": _tool_versions(),
        "signing": signing_record(dist),
    }


def _artifacts(folder: Path) -> dict:
    found = {}
    for name in (APP_EXE, UNINSTALL_EXE):
        path = folder / name
        if path.is_file():
            found[name] = {"size": path.stat().st_size, "sha256": file_sha256(path)}
    return found


def stamp(dist: Path) -> int:
    folder = Path(dist) / APP_NAME
    if not (folder / APP_EXE).is_file():
        print(f"stamp: no {folder / APP_EXE}; build the app first")
        return 1
    info = _base_info(Path(dist))
    info["artifacts"] = _artifacts(folder)
    target = folder / INFO_NAME
    target.write_text(json.dumps(info, indent=2) + "\n", encoding="utf-8")
    print(
        f"stamp: {APP_NAME} {info['version']} from {info['source_files']} source "
        f"files, source {info['source_sha256'][:12]}"
    )
    return 0


def finalize(dist: Path) -> int:
    dist = Path(dist)
    folder = dist / APP_NAME
    try:
        info = json.loads((folder / INFO_NAME).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        print(f"finalize: no {folder / INFO_NAME}; run stamp first")
        return 1
    setup = dist / SETUP_EXE
    if not setup.is_file():
        print(f"finalize: no {setup}")
        return 1
    info["setup"] = {"file": SETUP_EXE, "size": setup.stat().st_size,
                     "sha256": file_sha256(setup)}
    info["signing"] = signing_record(dist)
    (dist / INFO_NAME).write_text(json.dumps(info, indent=2) + "\n", encoding="utf-8")
    print(
        f"finalize: {SETUP_EXE} {info['setup']['sha256'][:12]}, "
        f"signing {info['signing']['status']}"
    )
    return 0


# -------------------------------------------------------------------- check
def _read_info(dist: Path) -> tuple[dict, Path]:
    for path in (Path(dist) / INFO_NAME, Path(dist) / APP_NAME / INFO_NAME):
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if isinstance(data, dict) and data.get("sources"):
            return data, path
    return {}, Path(dist) / INFO_NAME


def _artifact_problems(dist: Path, info: dict) -> list[str]:
    problems = []
    checks = [(Path(dist) / APP_NAME / name, record)
              for name, record in (info.get("artifacts") or {}).items()]
    setup = info.get("setup") or {}
    if setup.get("file"):
        checks.append((Path(dist) / str(setup["file"]), setup))
    for path, record in checks:
        if not path.is_file():
            problems.append(f"missing artifact: {path}")
            continue
        actual = file_sha256(path)
        if actual != record.get("sha256"):
            problems.append(f"artifact changed: {path} ({actual[:12]})")
    return problems


def check(dist: Path) -> int:
    dist = Path(dist)
    info, info_path = _read_info(dist)
    if not info:
        print(f"check: no build provenance in {dist}; run packaging\\build-windows.bat")
        return 1
    current = sources()
    recorded = info.get("sources") or {}
    changed = sorted(
        name for name in current
        if name in recorded and recorded[name] != current[name]
    )
    added = sorted(name for name in current if name not in recorded)
    removed = sorted(name for name in recorded if name not in current)
    problems = _artifact_problems(dist, info)
    signing = info.get("signing") or {}
    label = (
        f"{info.get('version') or '?'} built {info.get('built_at') or '?'} "
        f"from {info.get('source_files') or len(recorded)} files, "
        f"source {str(info.get('source_sha256') or '')[:12]}, "
        f"signing {signing.get('status') or 'unsigned'}"
    )
    stale = bool(changed or added or removed)
    if not stale:
        print(f"check: current - {label}")
    else:
        print(f"check: STALE - {label}")
        for name in changed:
            print(f"  changed since the build: {name}")
        for name in added:
            print(f"  added since the build:   {name}")
        for name in removed:
            print(f"  removed since the build: {name}")
    for problem in problems:
        print(f"  {problem}")
    if stale or problems:
        print(f"  rebuild with packaging\\build-windows.bat "
              f"(record: {info_path})")
        return 1
    return 0


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(prog="build_stamp")
    parser.add_argument("command", choices=("stamp", "finalize", "check"))
    parser.add_argument("--dist", default="dist", help="build output folder")
    args = parser.parse_args(argv)
    dist = Path(args.dist)
    if args.command == "stamp":
        return stamp(dist)
    if args.command == "finalize":
        return finalize(dist)
    return check(dist)


if __name__ == "__main__":
    sys.exit(main())
