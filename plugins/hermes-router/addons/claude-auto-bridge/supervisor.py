#!/usr/bin/env python3
"""Explicitly launch a native Claude session and detect failures for manual review."""
import argparse
import json
import os
from pathlib import Path
import sys
import tempfile
import uuid

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "scripts"))
import hermes_bridge

MAX_EVENT_BYTES = 16 * 1024
EVENT_DIR = "HERMES_CLAUDE_SUPERVISOR_DIR"
SESSION_ID = "HERMES_CLAUDE_SUPERVISOR_SESSION"
WORK_DIR = "HERMES_CLAUDE_SUPERVISOR_CWD"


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
                or Path(event["cwd"]).resolve() != Path(env[WORK_DIR])):
            return
        path = Path(env[EVENT_DIR]) / "rate-limit"
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        os.close(fd)
    except (ValueError, RecursionError, KeyError, RuntimeError, OSError):
        return


def supervise():
    cwd = Path.cwd().resolve()
    session_id = str(uuid.uuid4())
    env = os.environ.copy()
    env.pop(hermes_bridge.KEY_ENV, None)
    with tempfile.TemporaryDirectory(prefix="hermes-claude-supervisor-") as work:
        env.update({EVENT_DIR: work, SESSION_ID: session_id, WORK_DIR: str(cwd)})
        settings = {"hooks": {"StopFailure": [{"matcher": "rate_limit", "hooks": [{
            "type": "command", "command": sys.executable,
            "args": [str(Path(__file__).resolve()), "hook"], "timeout": 3,
        }]}]}}
        code = hermes_bridge.launch(["claude", "--session-id", session_id], env, settings)
        if (Path(work) / "rate-limit").is_file():
            print("Claude reported a rate limit. Review the failed turn and any tool effects before resuming.", file=sys.stderr)
            print(f"Session UUID: {session_id}", file=sys.stderr)
    return code


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=("enable", "disable", "status", "uninstall", "launch", "hook"))
    args = parser.parse_args(argv)
    marker = hermes_bridge.config_path().with_name("claude-supervisor.enabled")
    try:
        if args.command == "enable":
            marker.parent.mkdir(parents=True, exist_ok=True)
            marker.touch(mode=0o600, exist_ok=True)
            return 0
        if args.command in ("disable", "uninstall"):
            marker.unlink(missing_ok=True)
            return 0
        if args.command == "status":
            print("enabled" if marker.is_file() else "disabled")
            return 0
        if args.command == "hook":
            if marker.is_file():
                record_event(sys.stdin.buffer.read(MAX_EVENT_BYTES + 1), os.environ)
            return 0
        if not marker.is_file():
            raise ValueError("Claude supervisor is disabled. Run the supervisor with 'enable' first.")
        return supervise()
    except KeyboardInterrupt:
        return 130
    except (OSError, ValueError) as exc:
        detail = str(exc) if isinstance(exc, ValueError) else "Could not launch Claude Code"
        print(f"Hermes: {detail}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
