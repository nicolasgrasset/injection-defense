#!/usr/bin/env python3
"""
audit_log.py — Append auditable action records to a daily markdown log.

Agents call this when taking any sensitive external action:
  - Sending a message (any channel)
  - git push to any repo
  - Any exec that writes/sends data outside the workspace
  - Any web request that sends data

Usage (shell):
  python3 audit_log.py --action "git push brain" --detail "Committed 3 files"
  python3 audit_log.py --action "email send" --detail "Sent to user@example.com"
  python3 audit_log.py --read

Usage (import):
  from audit_log import log_action
  log_action("git push", "Committed 3 context files", log_dir="/path/to/memory")
"""

import argparse
import os
from datetime import datetime, timezone
from pathlib import Path


def log_action(
    action: str,
    detail: str = "",
    session: str = "main",
    log_dir: str | None = None,
) -> Path:
    """Append an action entry to today's audit log.

    Args:
        action:  Short description of the action (e.g. "git push brain")
        detail:  Optional extra context (destination, file count, etc.)
        session: Identifier for the calling session/agent
        log_dir: Directory to write log files. Defaults to ./memory/
    """
    if log_dir is None:
        log_dir = os.path.join(os.path.dirname(__file__), "..", "..", "memory")
    log_path = Path(log_dir).expanduser().resolve()
    log_path.mkdir(parents=True, exist_ok=True)

    today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    audit_file = log_path / f"audit-{today}.md"
    timestamp = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")

    entry = f"- `{timestamp}` | **{action}**"
    if detail:
        entry += f" — {detail}"
    entry += f" *(session: {session})*\n"

    if not audit_file.exists():
        audit_file.write_text(
            f"# Agent Action Audit — {today}\n\n"
            f"*All external actions are logged here for review.*\n\n"
            f"## Actions\n\n"
        )

    with open(audit_file, "a") as f:
        f.write(entry)

    return audit_file


def get_today_log(log_dir: str | None = None) -> str:
    if log_dir is None:
        log_dir = os.path.join(os.path.dirname(__file__), "..", "..", "memory")
    today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    audit_file = Path(log_dir).expanduser().resolve() / f"audit-{today}.md"
    return audit_file.read_text() if audit_file.exists() else f"No audit log for {today}."


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Log an action to the audit trail")
    parser.add_argument("--action", help="Short action name")
    parser.add_argument("--detail", default="", help="Additional detail")
    parser.add_argument("--session", default="main", help="Session identifier")
    parser.add_argument("--log-dir", default=None, help="Directory for log files")
    parser.add_argument("--read", action="store_true", help="Print today's log and exit")
    args = parser.parse_args()

    if args.read:
        print(get_today_log(args.log_dir))
    elif args.action:
        path = log_action(args.action, args.detail, args.session, args.log_dir)
        print(f"Logged to {path}")
    else:
        parser.print_help()
