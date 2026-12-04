<!-- mcp-name: io.github.es617/cc-tap -->

# cc-tap

[![MCP](https://img.shields.io/badge/MCP-compatible-blue)](https://modelcontextprotocol.io)
[![License: MIT](https://img.shields.io/badge/License-MIT-yellow.svg)](https://opensource.org/licenses/MIT)
[![Python 3.11+](https://img.shields.io/badge/python-3.11+-blue.svg)](https://www.python.org/downloads/)

Experimental MCP server that lets Claude Desktop see into and interact with Claude Code [Remote Control](https://code.claude.com/docs/en/remote-control) sessions.

> **Example:** Ask Claude Desktop *"what's my Code session working on?"* and get a real answer.

![cc-tap demo](https://raw.githubusercontent.com/es617/cc-tap/main/docs/demo.gif)


## Why this exists

Claude Desktop and Claude Code are separate worlds. Both build up rich context on your project, but neither can see what the other is doing. A design idea on Desktop that should drive an implementation in Code, or an implementation detail in Code that the Desktop conversation needs; both require you to copy-paste between windows and re-explain context that already exists.

Claude Code's [Remote Control](https://code.claude.com/docs/en/remote-control) lets you drive a session from another device, but that's still you driving the same session. cc-tap is for the other axis: letting a different agent (Claude Desktop, or another Claude Code instance) read and interact with a running CC session through MCP.

## Who is this for

- Developers who use both Claude Desktop and Claude Code
- Anyone who wants to monitor or interact with CC sessions programmatically
- Multi-agent workflows where one Claude instance needs to coordinate with another

## Quickstart

```bash
pip install cc-tap
```

Requires an active Claude Code login (`claude /login`) and [Remote Control](https://code.claude.com/docs/en/remote-control) enabled.

### Claude Code

```bash
claude mcp add cc-tap -- cc_tap
```

### Claude Desktop

Add to `claude_desktop_config.json`:

```json
{
  "mcpServers": {
    "cc-tap": {
      "command": "cc_tap",
      "args": []
    }
  }
}
```

## Tools

| Tool | Description |
|------|-------------|
| `list_sessions` | Sessions as JSON objects: `sid`, `title`, `origin`, `status`, `cwd`, `branch`, `worktree`, `last_activity_at`, `pending`, `meta`. Filters: `status`, `cwd_prefix`, `jira_key`, `query`, `updated_after`, `origin`; paging with `limit` and `cursor` |
| `board` | Compact overview, one row per session, grouped by Jira key |
| `get_session` | One session object plus model, token usage and its local transcript |
| `set_meta` | Set `jira_key`, `stage`, `mr_url` of a session (stored locally, audited) |
| `read_session` | Conversation as JSON events (`event_id`, `role`, `text`, `ts`); `since_event_id` follows a session incrementally, `before` reaches older parts, `roles` selects user/assistant/tool/interrupted/error, `max_chars` bounds the size |
| `send_message` | Send a message; with `wait` returns the reply, or `waiting_permission` / `waiting_question` with `pending`. Refuses a running session unless `queue` is set |
| `wait_any` | Wait for the first of one or several sessions to end its turn or start waiting for the user |
| `tick` | What changed in the open sessions since the last call: ended turns with their report, sessions waiting for the user, errors |
| `interrupt_session` | Ask a session to stop its current turn (experimental) |
| `close_session` | Stop an idle, offline or failed session's process (one or several), archive it, and drop messages it never picked up |
| `handoff_session` | Close a session and start a fresh one in the same directory, optionally after a handoff note |
| `guide` | How to use the tools, for the orchestrating model |
| `start_session` | Start a background Claude Code session with Remote Control in an allowed directory |
| `get_session_events`, `list_sessions_raw`, `probe_events` | Diagnostics: raw events and raw API objects; offered only with `debug_tools: true` |

The session ID parameter is `sid`; it takes a short handle (`s7`), a Jira key or the full ID.
Results are shortened for a reading model (handles, no empty fields, tables as `cols`/`rows`);
`compact_results: false` in the configuration returns the full objects.

Worker sessions are started with a generated set-up (`cc_tap setup`, in `~/.cc-tap/worker/`):
the guard's settings, a terse reply style ending in a report line, the user's standing rules
(`~/.cc-tap/rules.md`) and macros (`~/.cc-tap/macros/`), and no MCP servers. See `docs/spec-v3.md`. Recognisable secrets in results are masked as `***REDACTED***`;
this is pattern matching, not a guarantee.

Working directory and branch of a local session come from Claude Code's transcript in
`~/.claude/projects`, because the session API does not report them. cc-tap keeps its own state
(read positions, transcript links, meta, audit log) in `~/.cc-tap`, or in `CC_TAP_STATE_DIR`.

Optional `~/.cc-tap/config.json`:

```json
{
  "allowed_dirs": ["~/workspace/infra", "~/workspace/fb", "~/workspace/simple-rag"],
  "max_running": 5,
  "session_settings_file": "",
  "allow_auto_mode": false,
  "sender_tag": "[orchestrator]",
  "claude_bin": "claude",
  "start_with_remote_control": true,
  "max_wait_s": 110,
  "pickup_timeout_s": 25
}
```

`session_settings_file` is passed to every started session with `--settings`; use it for rules
that must hold in orchestrated sessions.

### Guard hook

`cc_tap_guard` is a Claude Code `PreToolUse` hook for those sessions. It parses each Bash command
line and judges every command in it, including those inside `sh -c`, `eval`, `xargs` and subshells.

- **Denied:** production deploy jobs (`guard_production_jobs`), merging, playing jobs or creating
  pipelines through the GitLab API, GraphQL mutations.
- **Allowed without a prompt:** reads through `glab api`, comments on merge requests, read-only
  `glab ci` commands, `glab ci trigger` of the QA and staging jobs (`guard_allowed_jobs`), routine
  `glab mr` commands, `--help`, and `snapshot/` tags.
- **Asks the user:** other `glab ci`, `glab api` and `glab mr` commands and writes to the GitLab API
  through `curl`.

Every decision is written to the audit log with the rule that matched. Generate the settings file,
which also carries allow and deny rules and gives sessions a scratch directory under
`~/.cc-tap/scratch`:

```bash
cc_tap_guard --print-settings > ~/.cc-tap/session-settings.json
```

The hook reads the text of a command; it cannot see what a script does. Treat it as a safety net
and give sessions a GitLab token that cannot deploy to production. cc-tap has no tool to approve a permission request, to merge,
or to delete a session.

## How it works

cc-tap reads your Claude Code OAuth credentials (from macOS Keychain or `~/.claude/.credentials.json`) and talks to the same API that Claude Code's [Remote Control](https://code.claude.com/docs/en/remote-control) web UI uses. No additional authentication needed.

Sessions are accessed via HTTP polling (~1.5s latency). Messages you send appear in the target CC session as if typed by the user.

## Limitations

- **Tool approval** — the session runtime only picks up approvals via WebSocket (behind Cloudflare bot protection). You can see pending tool requests via `send_and_wait`, but must approve them in the CC terminal or claude.ai/code web UI.
- **Not real-time** — uses HTTP polling, not WebSocket streaming. ~1.5s latency.
- **Undocumented API** — uses internal Anthropic endpoints that may change without notice.
- **Local only** — reads credentials from the local machine. Can't be deployed as a remote service.

## Protocol

See [PROTOCOL.md](https://github.com/es617/cc-tap/blob/main/PROTOCOL.md) for the reverse-engineered Claude Code Remote session API documentation.

## Development

```bash
git clone https://github.com/es617/cc-tap.git
cd cc-tap
pip install -e ".[dev,test]"
pre-commit install
pytest
```

## Disclaimer

This project is an **experimental research tool** for personal and educational use. It interacts with undocumented, internal Anthropic APIs that are not part of any public or supported API surface. These endpoints may change, break, or be removed at any time without notice.

This project is **not affiliated with, endorsed by, or supported by Anthropic**. Use it at your own risk. The authors assume no responsibility for any consequences of using this tool, including but not limited to account restrictions, data loss, or service disruption.

By using this tool you acknowledge that you are responsible for compliance with Anthropic's [Terms of Service](https://www.anthropic.com/terms) and [Acceptable Use Policy](https://www.anthropic.com/aup).

## License

[MIT](https://github.com/es617/cc-tap/blob/main/LICENSE)
