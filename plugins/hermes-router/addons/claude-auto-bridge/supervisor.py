#!/usr/bin/env python3
"""Explicitly launch a native Claude session and detect failures for manual review."""
import argparse
import getpass
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import uuid

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "scripts"))
import hermes_bridge
sys.path.insert(0, str(Path(__file__).resolve().parent))
import local_router

MAX_EVENT_BYTES = 16 * 1024
EVENT_DIR = "HERMES_CLAUDE_SUPERVISOR_DIR"
SESSION_ID = "HERMES_CLAUDE_SUPERVISOR_SESSION"
WORK_DIR = "HERMES_CLAUDE_SUPERVISOR_CWD"
GENERATION = "HERMES_CLAUDE_SUPERVISOR_GENERATION"


def record_event(raw, env):
    """Reduce a bounded, session-specific hook input to a manual review marker."""
    if len(raw) > MAX_EVENT_BYTES:
        return
    try:
        event = json.loads(raw)
        if (not isinstance(event, dict) or event.get("hook_event_name") != "StopFailure"
                or event.get("error") != "rate_limit"
                or event.get("session_id") != env[SESSION_ID]
                or not isinstance(event.get("cwd"), str)
                or not Path(event["cwd"]).is_absolute()
                or os.path.normcase(event["cwd"]) != os.path.normcase(env[WORK_DIR])):
            return
        if str(uuid.UUID(event["session_id"])) != event["session_id"]:
            return
        path = Path(env[EVENT_DIR]) / "rate-limit"
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        os.close(fd)
    except (ValueError, RecursionError, KeyError, RuntimeError, OSError):
        return


def check_native_login(env):
    command = hermes_bridge.executable_argv(["claude", "auth", "status"])
    try:
        status = subprocess.run(command, env=env, stdin=subprocess.DEVNULL,
                                stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=15)
        info = json.loads(status.stdout) if status.returncode == 0 and len(status.stdout) <= 16384 else None
    except (subprocess.TimeoutExpired, ValueError):
        info = None
    if not isinstance(info, dict) or info.get("authMethod") != "claude.ai":
        raise ValueError("Claude Code must report a native claude.ai login. Check 'claude auth status'.")


def supervise():
    cwd = Path.cwd()
    session_id = str(uuid.uuid4())
    generation = enabled_generation()
    if generation is None:
        raise ValueError("The supervisor was disabled")
    env = os.environ.copy()
    env.pop(hermes_bridge.KEY_ENV, None)
    check_native_login(env)
    print("Starting native Claude Code with your claude.ai login.", flush=True)
    with tempfile.TemporaryDirectory(prefix="hermes-claude-supervisor-") as work:
        env.update({EVENT_DIR: work, SESSION_ID: session_id, WORK_DIR: str(cwd), GENERATION: generation})
        settings = {"hooks": {"StopFailure": [{"matcher": "rate_limit", "hooks": [{
            "type": "command", "command": sys.executable,
            "args": ["-I", str(Path(__file__).resolve()), "hook"], "timeout": 3,
        }]}]}}
        code = hermes_bridge.launch(["claude", "--session-id", session_id], env, settings)
        if enabled_generation() == generation and (Path(work) / "rate-limit").is_file():
            print("Claude reported a rate limit. Review the failed turn and any tool effects before resuming.", file=sys.stderr)
            print(f"To reopen this exact native session from the same directory: claude --resume {session_id}", file=sys.stderr)
    return code


def enabled_marker():
    return hermes_bridge.config_path().with_name("claude-supervisor.enabled")


def enabled_generation():
    try:
        with enabled_marker().open(encoding="ascii") as handle:
            return handle.read(64)
    except FileNotFoundError:
        return None


def check_route(start_local):
    path = hermes_bridge.config_path()
    config = hermes_bridge.read_config(path)
    url = config["url"]
    # Only literal loopback for plaintext. A remote endpoint must authenticate
    # with TLS; credentials are never sent on the public health probe.
    if url.startswith("http://"):
        port = local_router.local_port(url)
    key = os.environ.get(hermes_bridge.KEY_ENV, "")
    if not key and sys.stdin.isatty():
        key = getpass.getpass("Hermes application key: ")
    if not key or not key.isascii() or any(ord(c) < 33 or ord(c) == 127 for c in key):
        raise ValueError("Set HERMES_ROUTER_API_KEY to an application key")
    if start_local:
        state = local_router.ensure_local(url, path.parent)
        print(f"Local router {state}.")
    elif url.startswith("http://") and not local_router.listening(port):
        raise ValueError("Local router is stopped. Use check-route --start-local for a native installation.")
    limits = hermes_bridge.preflight(config, key, "claude")
    if (limits.get("id") != config["model"] or not isinstance(limits.get("capabilities"), dict)
            or limits["capabilities"].get("tool_calling") is not True):
        raise ValueError("The configured model must match the scoped Claude route and have confirmed tool support")
    print(f"Claude route available for {config['model']} "
          f"({limits['max_input_tokens']} input / {limits['max_output_tokens']} output tokens).")
    print("Manual review required. Hermes does not attest the selected provider and enforceable spending "
          "limit to this application key. Paid session launch is disabled.")
    return 3


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    for name in ("enable", "disable", "status", "uninstall", "launch", "hook"):
        commands.add_parser(name)
    commands.add_parser("check-route").add_argument("--start-local", action="store_true",
        help="Start this checkout's installed router if its configured loopback port is free")
    args = parser.parse_args(argv)
    marker = enabled_marker()
    try:
        if args.command == "enable":
            marker.parent.mkdir(parents=True, exist_ok=True)
            try:
                fd = os.open(marker, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
            except FileExistsError:
                return 0
            with os.fdopen(fd, "w", encoding="ascii") as handle:
                handle.write(uuid.uuid4().hex)
            return 0
        if args.command in ("disable", "uninstall"):
            marker.unlink(missing_ok=True)
            return 0
        if args.command == "status":
            print("enabled" if marker.is_file() else "disabled")
            return 0
        if args.command == "hook":
            if GENERATION in os.environ and enabled_generation() == os.environ[GENERATION]:
                record_event(sys.stdin.buffer.read(MAX_EVENT_BYTES + 1), os.environ)
            return 0
        if not marker.is_file():
            raise ValueError("Claude supervisor is disabled. Run the supervisor with 'enable' first.")
        if args.command == "check-route":
            return check_route(args.start_local)
        return supervise()
    except KeyboardInterrupt:
        return 130
    except (OSError, ValueError) as exc:
        detail = str(exc) if isinstance(exc, ValueError) else "Could not launch Claude Code"
        print(f"Hermes: {detail}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
