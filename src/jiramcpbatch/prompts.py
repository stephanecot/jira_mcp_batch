DISCOVERY_PROMPT = """\
Use the Jira search tool to find tickets matching this JQL query:

{jql}

Return at most {max_tickets} tickets. For each ticket, list:
- Ticket key (e.g. PROJ-123)
- Summary
- Status
- Priority
- Created date (format: YYYY-MM-DD)

Format the results as a numbered list. Include the ticket key at the start of each line.
Do NOT read the full details of each ticket yet — just list them.
"""

TICKET_PROCESSING_PROMPT = """\
{dry_run_instruction}

Process the Jira ticket {ticket_key}:

1. Use the Jira get issue tool to read the full details of ticket {ticket_key}.
   - The ticket **title** describes the goal/purpose of the task.
   - The ticket **description** contains the instructions on what to do.

2. Examine the current codebase by reading relevant files to understand the existing
   code structure and conventions.

3. Implement the changes following the instructions from the ticket description:
   - Create new files if needed
   - Edit existing files to implement the feature or fix
   - Follow existing code style and conventions
   - Add a comment referencing the ticket key ({ticket_key}) near the changes

4. After making changes, provide a brief summary of what was modified and why.
"""
