"""Everything a worker session is started with, generated in one place.

`cc_tap setup` (and start_session, when what is on disk is stale) writes to the worker
directory: the settings file, a plugin with the reply style and the macros, and the MCP
configuration. Two inputs are the user's own and are never overwritten: the standing rules
and the macros. They stay out of the cc-tap repository, because they name hosts and accounts.
"""

import hashlib
import json
import os
import shutil
import sys
from pathlib import Path

from cc_tap import guard, secrets
from cc_tap._version import __version__
from cc_tap.redact import redact_text
from cc_tap.tail import state_path

PLUGIN = "cc-tap-worker"
STYLE = "worker"
# A style shipped by a plugin is only applied under its namespaced name.
OUTPUT_STYLE = f"{PLUGIN}:{STYLE}"

REPORT_STATES = ("done", "partial", "blocked", "need_peter", "failed")

STYLE_BODY = """You are a worker session driven by an orchestrator, which is another model. Peter, the
human owner, reads your output only when he opens the session.

How to write
- No greetings, no restating the request, no summaries of what you just did, no offers of
  further help, no formatting meant for a human reader.
- While working, do not narrate steps. Say only what the reader needs in order to decide.
- Anything long (a spec, an analysis, a log, a table) goes to a file in your scratch
  directory; give its path instead of the content.
- Messages from the orchestrator are in English; answer in English. Write artifacts
  (commits, merge request descriptions, Jira comments, specs) in the project's language.
- Permission prompts and questions that only Peter can answer work as always: ask them.

The report line
End every turn, however short and whatever the request says about the form of the reply,
with one last line of this form:

R: STATE | key=value | key=value | one sentence

STATE is one of: done (the request is carried out), partial (some of it; the sentence says
what is left), blocked (you cannot go on without the orchestrator), need_peter (a decision
or an action of Peter's is needed), failed (the attempt did not work).
The sentence is required. Keys are optional and stand before it; use only those that apply:
mr (full URL), branch, pipeline, qa, stg, file (path of a longer result), next (what should
happen next), stale (only for a fact written in the environment notes that you found to be
wrong, with what is true instead; never for anything else), jira (path of a file with a
ready Jira comment you could not post yourself).
Example:
R: need_peter | mr=https://gitlab.example.com/g/p/-/merge_requests/12 | next=merge | Tests pass.
"""

NOTES_INTRO = """# Environment notes

Facts about this environment, kept by the orchestrator. Use them instead of finding the
same things out again. They name where credentials are kept, never their values: read a
value where the notes point, use it, and never print or repeat it. A file under
{secrets} is used only as `source <file>` at the start of the command that needs its
variables; reading or printing it is blocked. Scripts under {helpers} run without
approval; do not change them. Files under {run} are signed-in state left by those
scripts: give their path to the program that uses it, never read or print them. If a
fact here turns out to be wrong, say so in the report line with stale=.
"""

NOTES_TEMPLATE = """## QA

## Logs

## Deployments

## Jira

## Branches
"""

RULES_TEMPLATE = """# Standing rules for worker sessions

These rules are added to every worker session's instructions once, at its start.
Edit this file to change them; run `cc_tap setup` (or start a session) to apply.

- Peter reviews and merges. Never merge.
- Never deploy to production.
- Do not use or modify other sessions' worktrees or uncommitted work.
- Temporary files and scripts go to the session's scratch directory, never to /tmp.
- If a command is blocked or needs approval, stop and report; do not look for another route.
- Do not start Claude Code (`claude ...`) from inside this session: nested sessions are not
  allowed.
- If something needs a decision only Peter can make: finish the analysis, state the options
  with a recommendation, and carry on with the rest.
"""


def worker_dir() -> Path:
    return state_path("worker")


def rules_path() -> Path:
    return state_path("rules.md")


def macros_dir() -> Path:
    return state_path("macros")


def notes_path(config: dict) -> Path:
    custom = str(config.get("env_notes_file") or "")
    return Path(os.path.expanduser(custom)) if custom else state_path("notes") / "env.md"


def notes_limit(config: dict) -> int:
    return int(config.get("env_notes_max_bytes") or 8192)


def notes_problems(text: str, config: dict) -> list[str]:
    """Why a text may not be the environment notes: too long, or it holds a secret's value."""
    problems = []
    size = len(text.encode())
    if size > notes_limit(config):
        problems.append(f"{size} bytes, over the limit of {notes_limit(config)}")
    if redact_text(text) != text:
        problems.append("holds what looks like a secret; notes say where a secret is kept, not its value")
    return problems


def read_notes(config: dict) -> tuple[str, list[str]]:
    """The notes as worker sessions get them, and what had to be done to them.

    A value that looks like a secret is masked and a file over the limit is cut at a line
    end: neither may reach a session, and neither may stop sessions from starting.
    """
    path = notes_path(config)
    try:
        text = path.read_text()
    except OSError:
        return "", []
    warnings = notes_problems(text, config)
    text = redact_text(text)
    limit = notes_limit(config)
    if len(text.encode()) > limit:
        text = text.encode()[:limit].decode(errors="ignore")
        text = text[: text.rfind("\n") + 1]
    return text.strip(), warnings


def set_note(config: dict, section: str, text: str) -> str:
    """Replace the body of one `## section` of the notes (created if missing; removed if
    the text is empty). Returns 'added', 'replaced' or 'removed'; raises ValueError if the
    result would be too long or hold a secret."""
    section = " ".join(section.split()).lstrip("# ")
    if not section:
        raise ValueError("section is empty")
    path = notes_path(config)
    current = path.read_text() if path.is_file() else ""
    lines = current.splitlines()
    start = next((i for i, line in enumerate(lines) if line.strip().lower() == f"## {section}".lower()), None)
    body = [f"## {section}", "", *text.strip().splitlines(), ""] if text.strip() else []
    if start is None:
        if not body:
            return "removed"
        outcome = "added"
        lines = [*lines, *([""] if lines and lines[-1].strip() else []), *body]
    else:
        end = next((i for i in range(start + 1, len(lines)) if lines[i].startswith("## ")), len(lines))
        outcome = "replaced" if body else "removed"
        lines = [*lines[:start], *body, *lines[end:]]
    result = "\n".join(lines).rstrip() + "\n"
    problems = notes_problems(result, config)
    if problems:
        raise ValueError("; ".join(problems))
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(result)
    tmp.replace(path)
    return outcome


def guard_command() -> str:
    """The guard program installed beside this interpreter, or whatever the PATH offers."""
    beside = Path(sys.executable).parent / "cc_tap_guard"
    return str(beside) if beside.exists() else (shutil.which("cc_tap_guard") or "cc_tap_guard")


def jira_command() -> str:
    return str(Path(guard_command()).with_name("cc_tap_jira"))


def settings(config: dict, command: str) -> dict:
    """The guard's rules and hooks plus what makes a session cheap to run and to read."""
    out = guard.settings(config, command)
    if config.get("jira_base_url"):
        # One way into Jira that needs no approval: read, comment, label, change status.
        out["permissions"]["allow"].append(f"Bash({jira_command()} *)")
    # The session's own hooks tell cc-tap when a turn ends and when it waits for approval.
    hook = {"type": "command", "command": command, "timeout": 10}
    out["hooks"]["Stop"] = [{"hooks": [hook]}]
    out["hooks"]["Notification"] = [{"matcher": "permission_prompt", "hooks": [hook]}]
    out["outputStyle"] = OUTPUT_STYLE
    out["autoMemoryEnabled"] = False
    out["promptSuggestionEnabled"] = False
    out["awaySummaryEnabled"] = False
    out["env"] = {"CLAUDE_CODE_SUBAGENT_MODEL": str(config.get("subagent_model") or "haiku")}
    excludes = [os.path.expanduser(str(p)) for p in config.get("worker_memory_excludes") or []]
    if excludes:
        out["claudeMdExcludes"] = excludes
    window = int(config.get("worker_compact_window") or 0)
    if window > 0:
        out["env"]["CLAUDE_CODE_AUTO_COMPACT_WINDOW"] = str(window)
    return out


def _macros() -> dict[str, str]:
    """The user's macros by name: <name>.md or <name>/SKILL.md under the macros directory."""
    found: dict[str, str] = {}
    root = macros_dir()
    if not root.is_dir():
        return found
    for entry in sorted(root.iterdir()):
        source = entry / "SKILL.md" if entry.is_dir() else entry
        name = entry.name if entry.is_dir() else entry.stem
        if name.startswith(("_", ".")) or source.suffix != ".md" or not source.is_file():
            continue
        found[name] = source.read_text()
    return found


def macro_names() -> list[str]:
    return list(_macros())


def _skill(name: str, body: str) -> str:
    """A macro as a skill file: given a header if its author wrote none."""
    if body.lstrip().startswith("---"):
        return body
    first = next((line.strip("# ").strip() for line in body.splitlines() if line.strip()), name)
    return f"---\nname: {name}\ndescription: {first[:120]}\n---\n{body}"


def _files(config: dict) -> dict[str, str]:
    """Every generated file, by path relative to the worker directory."""
    rules = rules_path().read_text() if rules_path().is_file() else RULES_TEMPLATE
    style = (
        f"---\nname: {STYLE}\n"
        "description: Terse replies for an orchestrating model, ending with a report line\n"
        f"keep-coding-instructions: true\n---\n{STYLE_BODY}\n{rules}"
    )
    notes, _ = read_notes(config)
    if notes:
        intro = NOTES_INTRO.format(
            secrets=secrets.secrets_dir(), helpers=secrets.helpers_dir(), run=secrets.run_dir()
        )
        style = f"{style.rstrip()}\n\n{intro}\n{notes}\n"
    files = {
        "settings.json": json.dumps(settings(config, guard_command()), indent=2) + "\n",
        "plugin/.claude-plugin/plugin.json": json.dumps({"name": PLUGIN, "version": __version__}) + "\n",
        f"plugin/output-styles/{STYLE}.md": style,
    }
    for name, body in _macros().items():
        files[f"plugin/skills/{name}/SKILL.md"] = _skill(name, body)
    return files


def build(config: dict) -> list[str]:
    """Write the worker directory; returns the files that were created or changed."""
    root = worker_dir()
    if not rules_path().is_file():
        rules_path().parent.mkdir(parents=True, exist_ok=True)
        rules_path().write_text(RULES_TEMPLATE)
    macros_dir().mkdir(parents=True, exist_ok=True)
    if not notes_path(config).is_file():
        notes_path(config).parent.mkdir(parents=True, exist_ok=True)
        notes_path(config).write_text(NOTES_TEMPLATE)
    files = _files(config)
    changed = []
    for relative, content in files.items():
        path = root / relative
        if not path.is_file() or path.read_text() != content:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(content)
            changed.append(relative)
    # A macro removed by the user must not live on as a skill.
    skills = root / "plugin" / "skills"
    for stale in [d for d in skills.iterdir() if d.is_dir()] if skills.is_dir() else []:
        if f"plugin/skills/{stale.name}/SKILL.md" not in files:
            shutil.rmtree(stale)
            changed.append(f"plugin/skills/{stale.name}/ (removed)")
    mcp = root / "mcp.json"
    if not mcp.is_file():  # the user's to edit: which MCP servers workers get; none by default
        mcp.write_text(json.dumps({"mcpServers": {}}, indent=2) + "\n")
        changed.append("mcp.json")
    (root / ".stamp").write_text(_stamp(files))
    return changed


def _stamp(files: dict[str, str]) -> str:
    return hashlib.sha256(json.dumps(files, sort_keys=True).encode()).hexdigest()


def ensure(config: dict) -> list[str]:
    """Rebuild the worker directory if cc-tap, the configuration, the rules or a macro changed."""
    stamp = worker_dir() / ".stamp"
    current = stamp.read_text() if stamp.is_file() else ""
    if current == _stamp(_files(config)) and (worker_dir() / "mcp.json").is_file():
        return []
    return build(config)


def start_flags(config: dict, model: str, effort: str) -> list[str]:
    """The flags that give a new session its model, effort, settings, plugin and MCP servers."""
    root = worker_dir()
    return [
        "--model",
        model,
        "--effort",
        effort,
        "--settings",
        str(root / "settings.json"),
        "--plugin-dir",
        str(root / "plugin"),
        "--strict-mcp-config",
        "--mcp-config",
        str(root / "mcp.json"),
    ]
