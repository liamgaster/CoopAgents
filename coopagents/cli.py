"""`python -m coopagents ...` command line entry point."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from .client import ApiClient, ApiError
from .config import Registry, Settings, VERSION
from .providers import describe_check
from .server import RuntimeLocked, serve_forever, start_server

TERMINAL = {"done", "failed", "cancelled", "no_consensus", "rejected"}


def _format_event(event: dict) -> str:
    ts = str(event.get("ts") or "")[11:19]
    agent = str(event.get("agent") or "-")
    kind = str(event.get("kind") or "")
    text = " ".join(str(event.get("text") or "").split())
    return f"{ts}  {agent:<12} {kind:<20} {text[:300]}"


class ClientContext:
    """Talks to a remote server, or to a local one started on a free port."""

    def __init__(self, args):
        self.handle = None
        if getattr(args, "server", None):
            if not getattr(args, "key", None):
                raise SystemExit("--key is required together with --server")
            self.client = ApiClient(args.server, args.key)
        else:
            self.handle = start_server(Settings.load())
            self.client = ApiClient(self.handle.url, self.handle.operator_key)

    def close(self) -> None:
        if self.handle is not None:
            self.handle.shutdown()


def _handle_approval(client: ApiClient, topic: str, event: dict) -> None:
    # Re-read first: replayed events can point at a request that already ended.
    try:
        task = client.task(topic)
    except ApiError as exc:
        print(f"approval check failed: {exc}", file=sys.stderr)
        return
    state = task.get("approval") or {}
    if task.get("status") in TERMINAL:
        print(f"\ntask already finished ({task.get('status')}); not asking for approval")
        return
    if state.get("status") != "pending":
        settled = state.get("status") or "none"
        print(f"\napproval already settled ({settled}); not asking")
        return
    data = event.get("data") or state
    actions = data.get("actions") or state.get("actions") or []
    print(f"\nTool actions waiting for approval in {data.get('workspace') or 'the task workspace'}:")
    for action in actions:
        if action.get("tool") == "write_file":
            print(f"  write  {action.get('path')}")
            diff = str(action.get("diff") or "")
            if diff:
                for line in diff.splitlines():
                    print("      " + line[:220])
        elif action.get("tool") == "read_file":
            print(f"  read   {action.get('path')}")
        else:
            print(f"  run    {' '.join(str(part) for part in action.get('argv') or [])}")
    if not sys.stdin.isatty():
        print(f"not a terminal: approve with POST /v1/tasks/{topic}/approval")
        return
    try:
        answer = input("Approve these actions? [y/N] ").strip().lower()
    except EOFError:
        return
    decision = "approve" if answer in ("y", "yes") else "reject"
    try:
        client.approve(topic, decision)
        print(f"approval sent: {decision}")
    except ApiError as exc:
        if exc.status == 409:
            print(f"approval not applied: {exc}", file=sys.stderr)
        else:
            print(f"approval failed: {exc}", file=sys.stderr)


def _stream(client: ApiClient, topic: str) -> None:
    since = 0
    while True:
        result = client.events(topic, since, timeout=10)
        for event in result["events"]:
            print(_format_event(event))
            if event.get("kind") == "approval.requested":
                _handle_approval(client, topic, event)
        since = result["next"]
        if result["done"] and not result["events"]:
            return


def _print_outcome(task: dict) -> int:
    consensus = task.get("consensus") or {}
    print(f"\nstatus: {task['status']}  phase: {task['phase']}")
    print(f"consensus: {'reached' if consensus.get('reached') else 'not reached'}"
          f"  approved: {', '.join(consensus.get('approved') or []) or '-'}"
          f"  rejected: {', '.join(consensus.get('rejected') or []) or '-'}")
    if consensus.get("text"):
        print(f"  {consensus['text']}")
    for name, reason in (consensus.get("dropout_reasons") or {}).items():
        print(f"  dropped: {name} — {reason}")
    result = task.get("result") or {}
    if task.get("project"):
        print(f"project: {task['project']}")
    if result.get("workspace"):
        print(f"workspace: {result['workspace']}")
    git = result.get("git") or {}
    if git and git.get("changed"):
        print(f"git: branch {git.get('branch')} commit {str(git.get('commit') or '')[:8]}"
              f"{'  pushed' if git.get('pushed') else ''}")
        if git.get("pr_url"):
            print(f"  pull request: {git['pr_url']}")
        if git.get("patch"):
            print(f"  patch: {git['patch']}")
    if git.get("error"):
        print(f"git: {git['error']}")
    execution = result.get("execution") or []
    if execution:
        ok = sum(1 for record in execution if record.get("ok"))
        print(f"sandbox: {ok}/{len(execution)} actions ok")
    verification = result.get("verification") or []
    if verification:
        ok = sum(1 for record in verification if record.get("ok"))
        print(f"checks: {ok}/{len(verification)} passed")
        for record in verification:
            print("  " + describe_check(record))
    usage = result.get("usage") or {}
    if usage.get("calls") or usage.get("total_tokens"):
        print(
            f"usage: {usage.get('total_tokens', 0):,} tokens "
            f"({usage.get('prompt_tokens', 0):,} prompt, "
            f"{usage.get('completion_tokens', 0):,} completion) in "
            f"{usage.get('calls', 0)} model call(s)"
        )
        for agent, bucket in (usage.get("by_agent") or {}).items():
            print(
                f"  {agent:<12} {bucket.get('calls', 0)} call(s)  "
                f"{bucket.get('total_tokens', 0):,} tokens"
            )
    if task.get("error"):
        print(f"error: {task['error']}")
    if result.get("summary"):
        print("\n" + result["summary"])
    if task.get("delivery"):
        delivery = task["delivery"]
        print(f"\ndelivery: {'ok' if delivery.get('ok') else 'failed'}"
              f"  {delivery.get('url') or delivery.get('error') or ''}")
    return 0 if task["status"] == "done" else 1


def cmd_init(args) -> int:
    settings = Settings.load()
    registry = Registry(settings.data_dir / "registry.json")
    print(f"data dir: {settings.data_dir}")
    print(f"operator (client) key: {registry.operator_key}")
    for agent in registry.agents():
        print(f"{agent.id:<12} {agent.role:<10} {agent.access_key}")
    return 0


def cmd_keys(args) -> int:
    settings = Settings.load()
    registry = Registry(settings.data_dir / "registry.json")
    print(f"operator (client) key: {registry.operator_key}")
    for agent in registry.agents():
        print(f"{agent.id:<12} {agent.role:<10} {agent.access_key}")
    return 0


def cmd_serve(args) -> int:
    settings = Settings.load()
    if args.host:
        settings.host = args.host
    if args.port is not None:
        settings.port = args.port
    serve_forever(settings, public_url=args.public_url or "")
    return 0


def cmd_gui(args) -> int:
    """The installed app: the JS UI in a native window, server stops with it."""
    from .window import run_window

    return run_window(
        Settings.load(), port=args.port, prefer_browser=args.browser,
        keep_alive=False,
    )


def cmd_window(args) -> int:
    """The browser UI in its own window, no tab bar or address bar."""
    from .window import run_window

    return run_window(Settings.load(), port=args.port, prefer_browser=args.browser)


def cmd_agents(args) -> int:
    ctx = ClientContext(args)
    try:
        for agent in ctx.client.agents():
            print(f"{agent['id']:<12} {agent['role']:<10} {agent['provider']:<8} "
                  f"{'on' if agent['enabled'] else 'off':<4} {agent['model']}")
        return 0
    except ApiError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    finally:
        ctx.close()


def cmd_run(args) -> int:
    if args.wait and args.approve != "auto":
        print("--wait cannot answer the approval prompt; pass --approve auto",
              file=sys.stderr)
        return 2
    ctx = ClientContext(args)
    try:
        task = ctx.client.create_task(
            args.prompt, agents=args.agents or None, rounds=args.rounds,
            strategy=args.strategy, wait=args.wait, approval=args.approve,
            project=args.project or "",
            max_tokens=args.max_tokens, max_calls=args.max_calls,
            git=getattr(args, "git", False),
        )
        print(f"task {task['id']}  {task['status']}")
        if not args.wait:
            _stream(ctx.client, task["id"])
        return _print_outcome(ctx.client.task(task["id"]))
    except ApiError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    finally:
        ctx.close()


def cmd_tasks(args) -> int:
    """List past tasks; `attach <id>` opens one and streams its events."""
    ctx = ClientContext(args)
    try:
        tasks = [
            task for task in ctx.client.tasks(limit=args.limit)
            if task.get("type") != "build"
        ]
        if not tasks:
            print("no past tasks")
            return 0
        width = max(len(task["id"]) for task in tasks)
        print(f"{'ID':<{width}}  {'STATUS':<16} {'CONSENSUS':<16} PROMPT")
        for task in tasks:
            consensus = task.get("consensus") or {}
            if not consensus:
                label = "-"
            elif consensus.get("reached"):
                label = f"reached round {consensus.get('rounds')}"
            else:
                label = "not reached"
            prompt = " ".join(str(task.get("prompt") or "").split())
            print(
                f"{task['id']:<{width}}  {task.get('status') or '':<16} "
                f"{label:<16} {prompt[:60]}"
            )
        print("\nopen one with: python -m coopagents attach <id>")
        return 0
    except ApiError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    finally:
        ctx.close()


def _print_message(message: dict) -> None:
    ts = str(message.get("ts") or "")[11:19]
    head = f"[{ts}] {message.get('author')} | {message.get('kind')}"
    if message.get("proposal_id"):
        head += f" | {message['proposal_id']}"
    print(head)
    for line in str(message.get("text") or "").splitlines():
        print("    " + line)
    print()


def _print_event(kind: str, event: dict) -> None:
    if kind in ("agent.read", "message"):
        return
    agent = event.get("agent") or ""
    text = " ".join(str(event.get("text") or "").split())
    if kind == "phase":
        print(f"\n-- {text} --")
    elif kind in ("consensus.reached", "consensus.failed", "task.done",
                  "task.no_consensus", "task.failed", "task.cancelled"):
        print(f"\n== {kind}: {text}")
    elif kind == "agent.token":
        # Live model text: no prefix and no newline, so it reads as one stream.
        sys.stdout.write(str(event.get("text") or ""))
        sys.stdout.flush()
    elif text:
        print(f"   {agent + ' ' if agent else ''}{kind}: {text[:240]}")


def cmd_attach(args) -> int:
    """Attach to a session on a remote server and stream it (SSE)."""
    ctx = ClientContext(args)
    try:
        task = ctx.client.task(args.task_id)
        print(f"task {task['id']}  {task['status']}  phase {task['phase']}")
        print("request: " + " ".join(str(task["prompt"]).split())[:300])
        print()
        room = ctx.client.room(task["id"])
        for message in room.get("messages") or []:
            _print_message(message)
        cursor = room.get("next") or 0
        history = ctx.client.events(task["id"], 0, timeout=0)
        if task["status"] in TERMINAL:
            return _print_outcome(task)
        print(f"attached; the team is working (stream resumes at event {history['next']})\n")
        for frame in ctx.client.stream(task["id"], since=history["next"]):
            data = frame["data"]
            kind = data.get("kind") or frame.get("event") or ""
            if kind == "done":
                print(f"\n== stream closed: {data.get('status')}")
                break
            if kind in ("message", "vote"):
                room = ctx.client.room(task["id"], since=cursor)
                for message in room.get("messages") or []:
                    _print_message(message)
                cursor = room.get("next") or cursor
                if kind == "vote":
                    print(f"    vote by {data.get('agent')}: {data.get('text')}")
                continue
            if kind == "approval.requested":
                _handle_approval(ctx.client, task["id"], data)
            _print_event(kind, data)
        return _print_outcome(ctx.client.task(task["id"]))
    except ApiError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    finally:
        ctx.close()


def _payload(text: str) -> dict:
    if text.startswith("@"):
        try:
            text = Path(text[1:]).read_text(encoding="utf-8")
        except OSError as exc:
            raise SystemExit(f"cannot read payload file: {exc}")
    try:
        data = json.loads(text or "{}")
    except ValueError as exc:
        raise SystemExit(f"payload is not valid JSON: {exc}")
    if not isinstance(data, dict):
        raise SystemExit("payload must be a JSON object")
    return data


def cmd_build(args) -> int:
    if args.wait and args.approve != "auto":
        print("--wait cannot answer the approval prompt; pass --approve auto",
              file=sys.stderr)
        return 2
    ctx = ClientContext(args)
    try:
        build = ctx.client.create_build(
            name=args.name,
            target=args.target,
            payload=_payload(args.payload),
            deliver=args.deliver,
            rounds=args.rounds,
            strategy=args.strategy,
            wait=args.wait,
            approval=args.approve,
            max_tokens=args.max_tokens,
            max_calls=args.max_calls,
        )
        print(f"build {build['id']}  {build['status']}")
        if not args.wait:
            _stream(ctx.client, build["id"])
        return _print_outcome(ctx.client.build(build["id"]))
    except ApiError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    finally:
        ctx.close()


def cmd_deliver(args) -> int:
    ctx = ClientContext(args)
    try:
        delivery = ctx.client.deliver_build(args.build_id)
        print(json.dumps(delivery, indent=2))
        return 0 if delivery.get("ok") else 1
    except ApiError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    finally:
        ctx.close()


def cmd_doctor(args) -> int:
    """A secret-free description of this install, for a bug report."""
    from . import doctor

    settings = Settings.load()
    if args.bundle:
        path = doctor.bundle(settings)
        print(f"diagnostics written to {path}")
        return 0
    print(doctor.report(settings, log_lines=args.log_lines), end="")
    return 0


def cmd_update(args) -> int:
    """Ask GitHub Releases whether a newer build exists."""
    from . import update

    result = update.check(
        Settings.load().data_dir, repo=args.repo or "", force=args.force
    )
    status = result.get("status")
    if status == "update":
        print(f"update available: {result.get('latest')} "
              f"(running {result.get('current')})")
        if result.get("url"):
            print(result["url"])
        if result.get("notes"):
            print()
            print(result["notes"])
        if getattr(args, "install", False):
            try:
                setup = update.install(result)
            except update.UpdateError as exc:
                print(f"error: {exc}", file=sys.stderr)
                return 1
            print()
            print(f"setup saved to {setup}")
            print("close CoopAgents, then finish the install in the setup window")
        return 0
    if status == "current":
        print(f"up to date: {result.get('current')} is the newest release")
        return 0
    if status == "unconfigured":
        print("the update check is turned off; "
              "unset COOPAGENTS_UPDATE_REPO=none to turn it back on")
        return 2
    print(f"could not check for updates: {result.get('error') or 'unknown error'}",
          file=sys.stderr)
    return 1


def _server_args(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--server", help="URL of a running CoopAgents API")
    parser.add_argument("--key", help="client API key for that server")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="coopagents",
        description="Cooperating AI agents that must agree before they build.",
    )
    parser.add_argument("--version", action="version", version=VERSION)
    sub = parser.add_subparsers(dest="command", required=True)

    init = sub.add_parser("init", help="create the registry and print every API key")
    init.set_defaults(func=cmd_init)

    serve = sub.add_parser("serve", help="run the API server (game server / cloud)")
    serve.add_argument("--host", help="bind address, e.g. 0.0.0.0")
    serve.add_argument("--port", type=int, help="bind port")
    serve.add_argument("--public-url", help="URL clients should use, e.g. https://agents.example.com")
    serve.set_defaults(func=cmd_serve)

    keys = sub.add_parser("keys", help="print the local API keys")
    keys.set_defaults(func=cmd_keys)

    gui = sub.add_parser("gui", help="open the webview desktop window")
    gui.add_argument("--port", type=int, help="bind port (default: 8765)")
    gui.add_argument("--browser", action="store_true",
                     help="use your default browser instead of an app window")
    gui.set_defaults(func=cmd_gui)

    window = sub.add_parser(
        "window", help="open the browser UI in a window of its own (no tab bar)"
    )
    window.add_argument("--port", type=int, help="bind port (default: 8765)")
    window.add_argument("--browser", action="store_true",
                        help="use your default browser instead of an app window")
    window.set_defaults(func=cmd_window)

    agents = sub.add_parser("agents", help="list the registered agents")
    _server_args(agents)
    agents.set_defaults(func=cmd_agents)

    tasks = sub.add_parser("tasks", help="list past tasks with status and consensus")
    tasks.add_argument("--limit", type=int, default=50)
    _server_args(tasks)
    tasks.set_defaults(func=cmd_tasks)

    run = sub.add_parser("run", help="submit a task and follow the debate")
    run.add_argument("prompt")
    run.add_argument("--rounds", type=int, default=2)
    run.add_argument("--strategy", choices=["split", "focus"], default="split",
                     help="agreed work: split (share the plan's steps between the "
                          "builders) or focus (every builder takes the whole task)")
    run.add_argument("--agents", nargs="*", help="agent ids; default: all enabled")
    run.add_argument("--wait", action="store_true", help="run synchronously")
    run.add_argument("--approve", choices=["ask", "policy", "auto"], default="ask",
                     help="sandbox actions: ask (prompt for all), policy (reads "
                          "and test/lint runs run unattended), or auto (all)")
    run.add_argument("--project", default="",
                     help="folder to copy into the task workspace first")
    run.add_argument("--max-tokens", type=int, default=0,
                     help="fail the task after this many model tokens (0: no ceiling)")
    run.add_argument("--max-calls", type=int, default=0,
                     help="fail the task after this many model calls (0: no ceiling)")
    run.add_argument("--git", action="store_true",
                     help="commit the checked result on a coopagents/ branch "
                          "(and push / open a PR when COOPAGENTS_GIT_PUSH is set)")
    _server_args(run)
    run.set_defaults(func=cmd_run)

    build = sub.add_parser("build", help="consensus-gated build, optionally delivered")
    build.add_argument("--name", default="build")
    build.add_argument("--target", default="game-server")
    build.add_argument("--payload", default="{}", help="JSON object, or @file.json")
    build.add_argument("--deliver", action="store_true")
    build.add_argument("--rounds", type=int, default=2)
    build.add_argument("--strategy", choices=["split", "focus"], default="split",
                       help="agreed work: split (share the plan's steps between the "
                            "builders) or focus (every builder takes the whole task)")
    build.add_argument("--wait", action="store_true")
    build.add_argument("--approve", choices=["ask", "policy", "auto"], default="ask",
                       help="sandbox actions: ask (prompt for all), policy (reads "
                            "and test/lint runs run unattended), or auto (all)")
    build.add_argument("--max-tokens", type=int, default=0,
                       help="fail the build after this many model tokens")
    build.add_argument("--max-calls", type=int, default=0,
                       help="fail the build after this many model calls")
    _server_args(build)
    build.set_defaults(func=cmd_build)

    deliver = sub.add_parser("deliver", help="deliver a finished build to the game server")
    deliver.add_argument("build_id")
    _server_args(deliver)
    deliver.set_defaults(func=cmd_deliver)

    doctor = sub.add_parser(
        "doctor", help="describe this install for a bug report, with no keys in it"
    )
    doctor.add_argument("--bundle", action="store_true",
                        help="write a redacted diagnostics zip instead of printing")
    doctor.add_argument("--log-lines", type=int, default=60,
                        help="how many recent log lines to include")
    doctor.set_defaults(func=cmd_doctor)

    update = sub.add_parser("update", help="check GitHub for a newer release")
    update.add_argument("--repo", default="",
                        help="owner/name to check (default: the app's own release page)")
    update.add_argument("--force", action="store_true",
                        help="ask GitHub even if it was checked today")
    update.add_argument("--install", action="store_true",
                        help="download the newer setup, verify it and open it")
    update.set_defaults(func=cmd_update)

    attach = sub.add_parser(
        "attach", help="attach to a session on a remote server and stream it"
    )
    attach.add_argument("task_id")
    _server_args(attach)
    attach.set_defaults(func=cmd_attach)
    return parser


def main(argv=None) -> int:
    args = build_parser().parse_args(argv)
    try:
        return args.func(args)
    except KeyboardInterrupt:
        return 130
    except RuntimeLocked as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    except SystemExit as exc:
        print(str(exc), file=sys.stderr)
        return 2
