# cc-tap

[![MCP](https://img.shields.io/badge/MCP-compatible-blue)](https://modelcontextprotocol.io)
[![License: MIT](https://img.shields.io/badge/License-MIT-yellow.svg)](https://opensource.org/licenses/MIT)
[![Python 3.11+](https://img.shields.io/badge/python-3.11+-blue.svg)](https://www.python.org/downloads/)

An experimental MCP server through which one Claude (the orchestrator, for example in the Claude
app) starts, reads, steers and closes several Claude Code sessions running on your machine with
[Remote Control](https://code.claude.com/docs/en/remote-control).

This is a fork of [es617/cc-tap](https://github.com/es617/cc-tap), which lets Claude Desktop look
into a Claude Code session. The fork turns it into an orchestration layer: session objects with
repository, branch and status, a guard against dangerous commands, and a communication format
built for a model on both ends, where every token of a tool result is paid for.

## What it does

- **Sees sessions as work items:** repository, branch, worktree, status, Jira key, merge request,
  context size, and what a session is waiting for.
- **Drives them:** start in an allowed directory with a chosen model and effort, send messages,
  wait for one or several turns, interrupt, hand work over to a fresh session, close.
- **Keeps results small:** short handles instead of long IDs, no empty fields, tables instead of
  repeated keys, and a one-line report from the worker instead of its prose.
- **Keeps the user in charge:** cc-tap has no tool to approve a permission prompt, to merge or to
  deploy to production, and a hook in every worker session denies such commands.

## Install

Requires Python 3.11+, an active Claude Code login (`claude /login`) and Remote Control enabled.

```bash
git clone https://github.com/piotrpawluk/cc-tap.git
cd cc-tap
python3 -m venv .venv
.venv/bin/pip install -e .
```

Add the server to `claude_desktop_config.json` with the full path of the installed command:

```json
{
  "mcpServers": {
    "cc-tap": {
      "command": "/path/to/cc-tap/.venv/bin/cc_tap",
      "args": []
    }
  }
}
```

Or in Claude Code:

```bash
claude mcp add cc-tap -- /path/to/cc-tap/.venv/bin/cc_tap
```

Then generate what worker sessions are started with (see [Worker sessions](#worker-sessions)):

```bash
/path/to/cc-tap/.venv/bin/cc_tap setup
```

Restart the Claude app after every update of cc-tap: the server keeps running the old code until
the app is quit.

## Tools

| Tool | Description |
|------|-------------|
| `guide` | How to use the tools; the orchestrating model reads it once per conversation |
| `tick` | What changed in the open sessions since the last call: ended turns with their report, sessions waiting for the user, errors, and the running and cold sets when they change |
| `board` | Overview, one row per open session, grouped by Jira key |
| `list_sessions` | Sessions as a table. Filters: `status`, `cwd_prefix`, `jira_key`, `query`, `updated_after`, `origin`; `fields` picks columns; paging with `limit` and `cursor` |
| `get_session` | Everything about one session: full ID, model, context size, last report, transcript |
| `set_meta` | Set `jira_key`, `stage`, `mr_url` of a session (stored locally, audited) |
| `read_session` | The conversation as events (`event_id`, `role`, `text`, `ts`); `since_event_id` follows a session incrementally, `before` reaches older parts, `roles` filters, `max_chars` bounds the size |
| `start_session` | Start a background session with Remote Control in an allowed directory, with `model` and `effort` |
| `send_message` | Send a message; with `wait` returns the turn's result, or `waiting_permission` / `waiting_question` with what is pending. Refuses a running session unless `queue` is set |
| `wait_any` | Wait for the first of one or several sessions to end its turn or start waiting for the user |
| `interrupt_session` | Ask a session to stop its current turn (experimental; does not clear a permission prompt) |
| `handoff_session` | Close a session and start a fresh one in the same directory, by default after the old one wrote a handoff note: the way to clear context or change model |
| `note_env` | Set one section of the environment notes that every new worker session is told |
| `close_session` | Stop the process of one or several idle, offline or failed sessions, archive them, and return the messages they never read |

Three diagnostic tools (`get_session_events`, `list_sessions_raw`, `probe_events`) are offered only
with `debug_tools: true`.

Every tool takes the session as `sid`: a handle (`s7`), a Jira key (if exactly one open session
works on it) or the full ID.

## Result format

Results are written for a reading model:

- sessions are named by a short handle in `id`; handles are stable and stored in `~/.cc-tap`;
- empty and default fields are left out, paths start at `~` or at the repository, times are UTC to
  the minute;
- lists of like objects come as `{"cols": [...], "rows": [[...], ...]}`;
- a worker session ends each turn with one line, `R: STATE | key=value | sentence`, and the turn's
  result carries it parsed as `report` (`state` is `done`, `partial`, `blocked`, `need_peter` or
  `failed`; keys such as `mr`, `branch`, `pipeline`, `file`, `next`). The prose is left out unless
  `detail: "full"` is passed.

`compact_results: false` returns the full objects instead. Recognisable secrets in every result
are masked as `***REDACTED***`; this is pattern matching, not a guarantee.

## Worker sessions

`cc_tap setup` writes `~/.cc-tap/worker/`, and `start_session` passes it to every session it
starts. It rebuilds itself when cc-tap, the configuration, the rules or a macro change.

| Part | What it is |
|------|------------|
| `settings.json` | The guard hook and its allow and deny rules, `Stop` and `Notification` hooks that tell cc-tap when a turn ends or waits for approval, the reply style, auto memory and prompt suggestions off, a cheaper model for subagents, optional memory-file exclusions and compact window |
| Reply style | A terse style for a reader that is a model, with the report line as its contract, followed by your standing rules |
| Standing rules | `~/.cc-tap/rules.md`: rules that hold in every worker session, given once at its start instead of in every message. Created from a template on first run; yours to edit |
| Environment notes | `~/.cc-tap/notes/env.md`: facts a fresh session would otherwise have to find out again (where QA, logs and credentials are reached), at most `env_notes_max_bytes`. They name where a secret is kept, never its value; the orchestrator updates them with `note_env` |
| Macros | `~/.cc-tap/macros/<name>.md` (or `<name>/SKILL.md`): repeatable procedures, loaded as skills and called with a message `/cc-tap-worker:<name> <arguments>` |
| `mcp.json` | The MCP servers worker sessions get. Empty by default: every server's tool descriptions cost context in every session |

Rules, notes and macros describe your own process and may name hosts, projects and accounts, so they
live in `~/.cc-tap/`, not in this repository.

### Jira

`cc_tap_jira` gives worker sessions one way into Jira that needs no approval and no MCP server:
`get KEY`, `comment KEY --file f`, `label KEY --add x`, `transition KEY "Status" --field "Name=value"`.
It reads `JIRA_USERNAME` and `JIRA_API_TOKEN` from the environment or from `~/.zshrc`, so the
token never appears on a command line. Set `jira_base_url` in the configuration to enable it.

### Secrets and helper scripts

Files under `~/.cc-tap/secrets/` hold `NAME=value` lines that sessions may use but not show.
A session uses one as `source <file> && <command>`. The guard denies any other command that
names the directory, and any command that sources a file and prints its variables, dumps the
environment or turns tracing on; `Read` and `Edit` are denied there too. The values are masked
in everything cc-tap passes on. Scripts under `~/.cc-tap/bin/` run without approval; a session
may read them, and any command that would change them is denied. Files under `~/.cc-tap/run/` are signed-in state left by helper scripts
(browser cookies): a session hands their path to a program, commands that show or copy them
are denied, and their values are masked too. The guard reads command text, so this is a barrier
against accidents, not a sandbox.

### Accounts and sessions without Remote Control

cc-tap reads sessions through Remote Control. For a Claude account whose organisation has
Remote Control switched off, sessions can run turn by turn with `claude -p` instead:

```json
"accounts": {
  "work":    {"config_dir": "~/.claude-work", "mode": "local"},
  "private": {"mode": "remote"}
},
"default_account": "work"
```

`start_session(account=...)` picks the account. A `local` session is one `claude -p` process per
message (`--session-id` for the first, `--resume` after), run with the account's
`CLAUDE_CONFIG_DIR` and the same settings, style and macros; its ID is `local_<uuid>` and every
tool takes it. It cannot ask for approval (a call that needs one is refused and reported in
`permission_denied`), takes one message at a time, and shows a usage limit as `limit: true`.
`handoff_session(account=...)` moves the work to a session of another account.

### Model and effort

`start_session` takes `model` (`haiku`, `sonnet`, `opus`, `fable`) and `effort` (`low`, `medium`,
`high`, `xhigh`); the defaults are `opus` and `medium`. Both hold for the life of the session:
slash commands such as `/model`, `/effort`, `/compact` and `/clear` do not run when sent through
the session API. To change either, or to clear the context, use `handoff_session`. If a session
starts with something else than was asked for, the result says so in `not_applied`.

### Context and cost

- `ctx` (thousands of tokens) and `ctx_pct` show how full a session's context is; `cold` marks an
  idle session whose prompt cache has run out (`cache_ttl_s`), so that its next message re-reads
  the whole context at full price. `send_message` to such a session adds a note with the cost.
- `worker_compact_window` (default 200000) makes worker sessions compact their context earlier
  than Claude Code would.
- `worker_memory_excludes` lists memory files (`CLAUDE.md`, `.claude/rules/*.md`) that worker
  sessions should not load, as paths or globs. Rules without a `paths:` header load into every
  session of a repository and can make up most of its starting context; check with `/context`.

## Guard

`cc_tap_guard` is the hook behind worker sessions. As a `PreToolUse` hook it parses each Bash
command line and judges every command in it, including those inside `sh -c`, `eval`, `xargs` and
subshells.

- **Denied:** production deploy jobs (`guard_production_jobs`), merging, playing jobs or creating
  pipelines through the GitLab API, GraphQL mutations.
- **Allowed without a prompt:** reads through `glab api`, comments on merge requests, read-only
  `glab ci` commands, `glab ci trigger` of the jobs in `guard_allowed_jobs`, routine `glab mr`
  commands, `--help`, and `snapshot/` tags.
- **Asks the user:** other `glab ci`, `glab api` and `glab mr` commands and writes to the GitLab
  API through `curl`.

Deny rules win over allow rules, also in chained commands. Every decision goes to the audit log
(`~/.cc-tap/audit.jsonl`) with the rule that matched. The same program blocks messages that were
dropped when a session was closed, should that session be resumed.

The hook reads the text of a command; it cannot see what a script does. Treat it as a safety net
and give sessions a GitLab token that cannot deploy to production.

## Configuration

Optional `~/.cc-tap/config.json`; every key has a default.

| Key | Default | Meaning |
|-----|---------|---------|
| `allowed_dirs` | three example directories | `start_session` works only in these and below |
| `max_running` | `5` | Sessions started by the orchestrator that may run at once |
| `allow_auto_mode` | `false` | Offer permission mode `auto` in `start_session` |
| `sender_tag` | `[orchestrator]` | Put in front of every message cc-tap sends, except slash commands |
| `guard_production_jobs`, `guard_allowed_jobs` | | Job names the guard denies, and those it lets through |
| `max_wait_s` | `110` | Longest wait of one tool call |
| `pickup_timeout_s` | `25` | How long a message may go unnoticed before the session counts as offline |
| `compact_results` | `true` | The shortened result format |
| `debug_tools` | `false` | Offer the diagnostic tools |
| `worker_setup` | `true` | Start sessions with the generated worker set-up; off, only `session_settings_file` is passed |
| `default_model`, `default_effort` | `opus`, `medium` | What `start_session` uses when not told |
| `subagent_model` | `haiku` | Model for the workers' subagents |
| `cache_ttl_s` | `3600` | After this idle time a session is `cold` |
| `cold_ctx_warn_k` | `60` | Context size above which a message to a cold session gets a cost note |
| `accounts`, `default_account` | none | Claude accounts sessions may run under, each with `config_dir` and `mode` (`remote` or `local`) |
| `jira_base_url` | empty | Jira site for `cc_tap_jira`; empty leaves the command off |
| `env_notes_file`, `env_notes_max_bytes` | `~/.cc-tap/notes/env.md`, `8192` | The environment notes and their size limit |
| `worker_memory_excludes` | `[]` | Memory files worker sessions do not load |
| `worker_compact_window` | `200000` | Tokens at which worker sessions compact; `0` leaves the default |
| `claude_bin`, `start_with_remote_control`, `session_settings_file` | | How sessions are launched |

State (handles, read positions, transcript links, meta, the audit log, scratch directories of
sessions, turn files written by the hooks) is kept in `~/.cc-tap`, or in `CC_TAP_STATE_DIR`.

## How it works

cc-tap reads your Claude Code OAuth credentials (from the macOS Keychain or
`~/.claude/.credentials.json`) and talks to the API that the Remote Control web UI uses; see
[PROTOCOL.md](PROTOCOL.md). Working directory and branch of a local session come from Claude
Code's transcript in `~/.claude/projects`, because the session API does not report them. Sessions
are started with `claude --bg` and stopped with `claude stop`.

The design and the reasons behind it are in [docs/spec-v2.md](docs/spec-v2.md) (orchestration,
safety) and [docs/spec-v3.md](docs/spec-v3.md) (token economy); both are in Polish.

## Limitations

- **No approvals:** a permission prompt or a question is answered by the user in Claude Code.
  cc-tap reports it and waits; it cannot answer or dismiss it.
- **Polling:** turns are followed over HTTP with about 1.5 s latency.
- **Undocumented API:** the session endpoints are internal and may change without notice.
- **Local only:** credentials and transcripts are read from the machine cc-tap runs on.

## Development

```bash
pip install -e ".[dev,test]"
ruff check . && ruff format --check . && pytest
```

## Disclaimer

This project is an **experimental research tool** for personal and educational use. It interacts with undocumented, internal Anthropic APIs that are not part of any public or supported API surface. These endpoints may change, break, or be removed at any time without notice.

This project is **not affiliated with, endorsed by, or supported by Anthropic**. Use it at your own risk. The authors assume no responsibility for any consequences of using this tool, including but not limited to account restrictions, data loss, or service disruption.

By using this tool you acknowledge that you are responsible for compliance with Anthropic's [Terms of Service](https://www.anthropic.com/terms) and [Acceptable Use Policy](https://www.anthropic.com/aup).

## License

[MIT](https://github.com/es617/cc-tap/blob/main/LICENSE)
