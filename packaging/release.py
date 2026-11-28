"""The gate between a build and a download.

``python packaging\\release.py publish --tag v0.1.0`` refuses to touch the
release unless every one of these is true:

* ``dist\\build-info.json`` exists and ``build_stamp check`` says it is current,
  so the source on disk is the source the exe was built from;
* the setup exists and still hashes to the sha256 the build recorded;
* the tag names the build's version (``v0.1.0`` -> ``0.1.0``), points at HEAD,
  and has been pushed, so the release's source matches its binary;
* the release is published, not a draft or prerelease;
* the build is signed, unless ``--allow-unsigned`` is passed - which is what an
  unsigned build needs until a code-signing certificate exists.

After uploading it reads the asset back from GitHub and refuses to call it done
unless the digest GitHub computed matches the local file and ``/releases/latest``
- the endpoint the app's update checker reads - names that tag.

``check`` runs the same tests without uploading anything, which is what a CI
job or a nervous release should call first.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

PACKAGING = Path(__file__).resolve().parent
ROOT = PACKAGING.parent
for _path in (str(ROOT), str(PACKAGING)):
    if _path not in sys.path:
        sys.path.insert(0, _path)

import build_stamp  # noqa: E402 - path is set up above
from coopagents.config import UPDATE_REPO  # noqa: E402

SETUP_NAME = build_stamp.SETUP_EXE


class ReleaseError(Exception):
    """A gate refused, or a publishing step failed."""


def gh_path() -> str:
    """The gh CLI, which a fresh Git Bash on Windows does not put on PATH."""
    found = os.environ.get("COOPAGENTS_GH", "").strip() or shutil.which("gh") or ""
    if found:
        return found
    for candidate in (
        Path(os.environ.get("ProgramFiles") or r"C:\Program Files")
        / "GitHub CLI" / "gh.exe",
        Path(os.environ.get("ProgramFiles(x86)") or r"C:\Program Files (x86)")
        / "GitHub CLI" / "gh.exe",
    ):
        if candidate.is_file():
            return str(candidate)
    return ""


def _run(command, cwd=ROOT) -> str:
    argv = [str(part) for part in command]
    if argv and argv[0] == "gh":
        argv[0] = gh_path() or "gh"
    try:
        result = subprocess.run(
            argv,
            cwd=str(cwd),
            check=False,
            capture_output=True,
            text=True,
        )
    except OSError as exc:
        raise ReleaseError(f"cannot run {argv[0]}: {exc}") from exc
    if result.returncode != 0:
        detail = (result.stderr or result.stdout or "").strip()[:400]
        raise ReleaseError(f"{' '.join(argv)} failed: {detail}")
    return (result.stdout or "").strip()


def sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with Path(path).open("rb") as handle:
        for chunk in iter(lambda: handle.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _info(dist: Path) -> dict:
    try:
        data = json.loads((Path(dist) / build_stamp.INFO_NAME).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _remote_tag_commit(tag: str, runner) -> str:
    """The commit the pushed tag names, peeled past an annotated tag object."""
    output = runner(
        ["git", "ls-remote", "origin", f"refs/tags/{tag}", f"refs/tags/{tag}^{{}}"]
    )
    direct = peeled = ""
    for line in (output or "").splitlines():
        sha, _, name = line.partition("\t")
        if not sha.strip() or not name:
            continue
        if name.endswith("^{}"):
            peeled = sha.strip()
        else:
            direct = sha.strip()
    return peeled or direct


def inspect(
    dist=ROOT / "dist",
    tag: str = "",
    allow_unsigned: bool = False,
    runner=_run,
    stamp: bool = True,
) -> dict:
    """Everything the upload depends on, and every reason not to upload."""
    dist = Path(dist)
    problems: list[str] = []
    info = _info(dist)
    setup = dist / SETUP_NAME
    recorded = info.get("setup") if isinstance(info.get("setup"), dict) else {}
    report = {
        "dist": str(dist),
        "setup": "",
        "size": 0,
        "sha256": "",
        "version": str(info.get("version") or ""),
        "tag": tag,
        "signed": False,
    }

    if not info:
        problems.append(f"no {dist / build_stamp.INFO_NAME}: build the app first")
    if not setup.is_file():
        problems.append(f"no {setup}: build the app first")
    else:
        report["setup"] = str(setup)
        report["size"] = setup.stat().st_size
        report["sha256"] = sha256(setup)
        if not recorded:
            problems.append("the build record has no setup hash: run the full build")
        elif str(recorded.get("sha256") or "") != report["sha256"]:
            problems.append("the setup on disk is not the one the build recorded")
        if recorded.get("size") and int(recorded["size"]) != report["size"]:
            problems.append("the setup on disk is not the size the build recorded")

    version = report["version"]
    if not tag:
        tag = f"v{version}" if version else ""
    report["tag"] = tag
    if not tag:
        problems.append("the build records no version, so there is no tag to publish")
    elif version and tag.lstrip("vV") != version:
        problems.append(f"the tag {tag} does not name version {version}")

    signing = info.get("signing") if isinstance(info.get("signing"), dict) else {}
    report["signed"] = str(signing.get("status") or "") == "signed"
    if not report["signed"] and not allow_unsigned:
        problems.append("the build is unsigned: sign it, or pass --allow-unsigned")
    if report["signed"]:
        report["signer"] = str(signing.get("signer") or signing.get("thumbprint") or "")

    if stamp and build_stamp.check(dist) != 0:
        problems.append("build_stamp check says dist is not built from this source")

    if info and not problems:
        head = runner(["git", "rev-parse", "HEAD"])
        try:
            tagged = runner(["git", "rev-list", "-n1", tag])
        except ReleaseError:
            tagged = ""
            problems.append(f"there is no local tag {tag}")
        if tagged and tagged != head:
            problems.append(
                f"{tag} points at {tagged[:12]}, not at HEAD {head[:12]}: retag it"
            )
        remote = _remote_tag_commit(tag, runner)
        if tagged and remote != tagged:
            problems.append(
                f"{tag} on origin is {remote[:12] or 'missing'}, "
                f"not {tagged[:12]}: push the tag"
            )
        try:
            state = json.loads(
                runner(["gh", "release", "view", tag, "--json", "isDraft,isPrerelease"])
            )
        except ReleaseError:
            state = {}
            problems.append(f"there is no GitHub release for {tag}")
        if state.get("isDraft") or state.get("isPrerelease"):
            problems.append(f"the release for {tag} is a draft or a prerelease")

    report["problems"] = problems
    report["ok"] = not problems
    return report


def publish(
    dist=ROOT / "dist",
    tag: str = "",
    allow_unsigned: bool = False,
    repo: str = UPDATE_REPO,
    runner=_run,
    upload: bool = True,
) -> dict:
    """Upload the verified setup and prove GitHub stored exactly those bytes."""
    report = inspect(dist=dist, tag=tag, allow_unsigned=allow_unsigned, runner=runner)
    if not report["ok"]:
        raise ReleaseError("\n".join(report["problems"]))
    if not upload:
        return report

    runner(["gh", "release", "upload", report["tag"], report["setup"], "--clobber"])
    view = json.loads(
        runner(["gh", "release", "view", report["tag"], "--json", "assets,publishedAt"])
    )
    found = next(
        (asset for asset in view.get("assets") or []
         if str(asset.get("name") or "") == SETUP_NAME),
        None,
    )
    if found is None:
        raise ReleaseError(f"GitHub has no {SETUP_NAME} on {report['tag']} after the upload")
    expected = f"sha256:{report['sha256']}"
    digest = str(found.get("digest") or "")
    if digest != expected:
        raise ReleaseError(
            f"GitHub stored {digest or 'no digest'}, but the local setup is {expected}"
        )
    if int(found.get("size") or 0) != int(report["size"]):
        raise ReleaseError(
            f"GitHub stored {found.get('size')} bytes, not {report['size']}"
        )
    latest = json.loads(runner(["gh", "api", f"repos/{repo}/releases/latest"]))
    if str(latest.get("tag_name") or "") != report["tag"]:
        raise ReleaseError(
            f"/releases/latest answers {latest.get('tag_name') or 'nothing'}, "
            f"not {report['tag']}"
        )
    report["digest"] = digest
    return report


def describe(report: dict) -> str:
    lines = [
        f"version {report.get('version') or '?'}  tag {report.get('tag') or '?'}",
        f"setup   {report.get('setup') or '?'}  {report.get('size')} bytes",
        f"sha256  {report.get('sha256') or '?'}",
        f"signing {'signed by ' + str(report.get('signer') or '?') if report.get('signed') else 'unsigned'}",
    ]
    return "\n".join(lines)


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(prog="release")
    sub = parser.add_subparsers(dest="command", required=True)
    for name, help_text in (
        ("check", "run every release gate without uploading"),
        ("publish", "upload the setup and verify what GitHub stored"),
    ):
        command = sub.add_parser(name, help=help_text)
        command.add_argument("--dist", default=str(ROOT / "dist"))
        command.add_argument("--tag", default="", help="defaults to v<version>")
        command.add_argument("--allow-unsigned", action="store_true",
                             help="publish even though the build is not signed")
        command.add_argument("--repo", default=UPDATE_REPO,
                             help="owner/name whose /releases/latest is checked")
    args = parser.parse_args(argv)
    try:
        if args.command == "check":
            report = inspect(
                dist=Path(args.dist), tag=args.tag, allow_unsigned=args.allow_unsigned
            )
            print(describe(report))
            for problem in report["problems"]:
                print(f"  refused: {problem}")
            if report["ok"]:
                print("check: ready to publish")
            return 0 if report["ok"] else 1
        report = publish(
            dist=Path(args.dist),
            tag=args.tag,
            allow_unsigned=args.allow_unsigned,
            repo=args.repo,
        )
        print(describe(report))
        print(f"published: {report['tag']} {report['digest']}")
        return 0
    except ReleaseError as exc:
        print(f"release: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
