from __future__ import annotations

import argparse
import asyncio
import os
import sys
from pathlib import Path

from jiramcpbatch.agent import run_agent


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Process Jira tickets and update a codebase using GitHub Copilot SDK",
    )
    parser.add_argument(
        "--codebase-path",
        type=Path,
        default=Path(os.environ.get("CODEBASE_PATH", "default_app")),
        help="Path to the codebase to modify (default: $CODEBASE_PATH or default_app)",
    )
    parser.add_argument(
        "--jira-url",
        default=os.environ.get("JIRA_URL"),
        help="Jira instance URL (default: $JIRA_URL)",
    )
    parser.add_argument(
        "--jira-username",
        default=os.environ.get("JIRA_USERNAME"),
        help="Jira username / email (default: $JIRA_USERNAME)",
    )
    parser.add_argument(
        "--jira-token",
        default=os.environ.get("JIRA_API_TOKEN"),
        help="Jira API token (default: $JIRA_API_TOKEN)",
    )
    parser.add_argument(
        "--jql",
        default=None,
        help="JQL query to find tickets (default: status = 'To Do' ORDER BY created DESC)",
    )
    parser.add_argument(
        "--max-tickets",
        type=int,
        default=5,
        help="Maximum number of tickets to process (default: 5)",
    )
    parser.add_argument(
        "--model",
        default="claude-sonnet-4-6",
        help="Model to use (default: claude-sonnet-4-6)",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Describe changes without editing files",
    )
    parser.add_argument(
        "--auto",
        action="store_true",
        default=False,
        help="Auto mode: poll Jira every --auto-interval seconds for new tickets",
    )
    parser.add_argument(
        "--auto-interval",
        type=int,
        default=60,
        help="Polling interval in seconds for auto mode (default: 60)",
    )
    return parser.parse_args()


def main():
    args = parse_args()

    if not args.jira_url:
        print(
            "Error: --jira-url or JIRA_URL env var is required",
            file=sys.stderr,
        )
        sys.exit(1)

    if not args.jira_token:
        print(
            "Error: --jira-token or JIRA_API_TOKEN env var is required",
            file=sys.stderr,
        )
        sys.exit(1)

    if not args.jira_username:
        print(
            "Error: --jira-username or JIRA_USERNAME env var is required",
            file=sys.stderr,
        )
        sys.exit(1)

    if not args.codebase_path.is_dir():
        print(f"Error: {args.codebase_path} is not a directory", file=sys.stderr)
        sys.exit(1)

    args.codebase_path = str(args.codebase_path.resolve())

    asyncio.run(run_agent(args))


if __name__ == "__main__":
    main()
