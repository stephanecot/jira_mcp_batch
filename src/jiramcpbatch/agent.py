from __future__ import annotations

import asyncio
import re
from argparse import Namespace

from copilot import CopilotClient, PermissionHandler

from jiramcpbatch.prompts import DISCOVERY_PROMPT, TICKET_PROCESSING_PROMPT


async def create_client(codebase_path: str) -> CopilotClient:
    client = CopilotClient({
        "cwd": str(codebase_path),
        "use_logged_in_user": True,
        "auto_start": True,
        "log_level": "warning",
    })
    await client.start()
    return client


def build_mcp_config(jira_url: str, jira_username: str, jira_token: str) -> dict:
    return {
        "jira": {
            "type": "local",
            "command": "uvx",
            "args": ["mcp-atlassian"],
            "env": {
                "JIRA_URL": jira_url,
                "JIRA_USERNAME": jira_username,
                "JIRA_API_TOKEN": jira_token,
            },
            "tools": ["jira_search", "jira_get_issue"],
            "timeout": 30000,
        }
    }


def make_event_handler():
    done = asyncio.Event()

    def on_event(event):
        etype = event.type.value
        if etype == "assistant.message_delta":
            delta = event.data.delta_content or ""
            print(delta, end="", flush=True)
        elif etype == "assistant.message":
            print(event.data.content)
        elif etype == "session.idle":
            done.set()
        elif etype == "session.error":
            print(f"\n  [ERROR] {event.data}", flush=True)
            done.set()

    return on_event, done


def parse_ticket_keys(text: str) -> list[str]:
    keys = re.findall(r"[A-Z][A-Z0-9]+-\d+", text)
    return list(dict.fromkeys(keys))


async def discover_tickets(
    client: CopilotClient,
    mcp_config: dict,
    model: str,
    jql: str,
    max_tickets: int,
) -> list[str]:
    on_event, done = make_event_handler()
    collected: list[str] = []

    def collect_event(event):
        on_event(event)
        etype = event.type.value
        if etype == "assistant.message":
            collected.append(event.data.content)
        elif etype == "assistant.message_delta":
            delta = event.data.delta_content or ""
            collected.append(delta)

    session = await client.create_session({
        "model": model,
        "streaming": True,
        "mcp_servers": mcp_config,
        "on_permission_request": PermissionHandler.approve_all,
    })
    session.on(collect_event)

    prompt = DISCOVERY_PROMPT.format(jql=jql, max_tickets=max_tickets)
    await session.send({"prompt": prompt})
    await done.wait()
    await session.destroy()

    full_text = "".join(collected)
    return parse_ticket_keys(full_text)[:max_tickets]


async def process_ticket(
    client: CopilotClient,
    mcp_config: dict,
    model: str,
    ticket_key: str,
    dry_run: bool,
) -> None:
    on_event, done = make_event_handler()

    session = await client.create_session({
        "model": model,
        "streaming": True,
        "mcp_servers": mcp_config,
        "on_permission_request": PermissionHandler.approve_all,
    })
    session.on(on_event)

    dry_run_instruction = (
        "IMPORTANT: This is a DRY RUN. Only describe what you would change, "
        "do NOT edit any files."
        if dry_run
        else ""
    )
    prompt = TICKET_PROCESSING_PROMPT.format(
        ticket_key=ticket_key,
        dry_run_instruction=dry_run_instruction,
    )
    await session.send({"prompt": prompt})
    await done.wait()
    await session.destroy()


async def _run_once(client, mcp_config, args, jql, processed: set[str]) -> set[str]:
    """Run a single discovery + processing pass. Returns updated processed set."""
    print(f"=== Discovering tickets (JQL: {jql}) ===\n")
    ticket_keys = await discover_tickets(
        client, mcp_config, args.model, jql, args.max_tickets
    )
    # In auto mode, skip already processed tickets
    new_keys = [k for k in ticket_keys if k not in processed]
    print(f"\n\n=== Found {len(ticket_keys)} ticket(s), {len(new_keys)} new: {', '.join(new_keys) or 'none'} ===\n")

    if not new_keys:
        return processed

    for i, key in enumerate(new_keys, 1):
        print(f"\n{'='*60}")
        print(f"=== Processing ticket {i}/{len(new_keys)}: {key} ===")
        print(f"{'='*60}\n")
        await process_ticket(client, mcp_config, args.model, key, args.dry_run)
        print(f"\n=== Completed: {key} ===")
        processed.add(key)

    return processed


async def run_agent(args: Namespace) -> None:
    mcp_config = build_mcp_config(args.jira_url, args.jira_username, args.jira_token)
    client = await create_client(args.codebase_path)

    try:
        jql = args.jql or "status = 'To Do' ORDER BY created DESC"
        auto = getattr(args, "auto", False)
        interval = getattr(args, "auto_interval", 60)
        processed: set[str] = set()

        if auto:
            print(f"=== Auto mode enabled (interval: {interval}s) ===\n")
            while True:
                processed = await _run_once(client, mcp_config, args, jql, processed)
                print(f"\n=== Next poll in {interval}s (Ctrl+C to stop) ===\n")
                await asyncio.sleep(interval)
        else:
            await _run_once(client, mcp_config, args, jql, processed)

    finally:
        await client.stop()
