---
name: meetings
description: Use the local "meetings" MCP server (the user's Meetings dashboard) to answer questions about their meetings, action items, projects, decisions, weekly status, related emails and documents, and calendar — e.g. "what did we decide about X", "what do I owe this week", "prep me for my next meeting", "mark that action done".
---

# Meetings

The `meetings` MCP server exposes the user's Meetings dashboard: meeting notes and summaries, action items, projects,
decisions, prep briefs, related email/Drive/Jira context and the calendar. Dashboard: http://localhost:8765

Install this skill by copying this folder to `~/.claude/skills/meetings/`, and add the server with the command shown
in Meetings → Settings → AI apps (MCP).

## Tools
- Context (start here): `get_context` (one meeting, event or project as a single Markdown document, with action keys)
- Read: `list_meetings`, `search_meetings`, `get_meeting`, `get_transcript`, `get_references`, `upcoming`,
  `calendar`, `get_prep`, `list_actions`, `list_projects`, `get_project`, `list_annotations`, `weekly_summary`,
  `job_status`, `health`
- Write (append-only, nothing is deleted): `add_actions`, `update_action`, `set_action_done`, `set_action_owner`,
  `pin_action`, `set_project`, `set_project_brief`
- Paid AI work, only when asked: `refresh`, `prepare_meeting`

## How to use
- Status / "what's going on": `weekly_summary` (workstreams with on track / at risk / blocked, decisions, risks, what
  needs the user).
- "What do I owe": `list_actions` (mine=true). Group answers by project.
- A specific topic: `search_meetings`, then `get_context` for the top hits; cite meeting title and date.
- Meeting prep: `upcoming` for the next event, then `get_context` (kind=event) for the brief, last time's decisions
  and open actions; `prepare_meeting` only if the user asks for a fresh brief.
- Only call `set_action_done` when the user clearly says an item is done; use the exact `key` from the context.
