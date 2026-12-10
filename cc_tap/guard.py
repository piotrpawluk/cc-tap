"""PreToolUse hook that keeps orchestrated sessions away from production deploys and merges.

Claude Code runs this before every Bash call of a session started with the settings printed
by `cc_tap_guard --print-settings`. It reads the hook input on stdin and may answer with a
decision: deny (with a reason the session sees), ask (the user decides in Claude Code), or
nothing (the normal permission flow applies).

This inspects the text of a command. It stops mistakes and the ordinary ways of triggering a
deploy; it cannot see what a script file does. The hard boundary is a GitLab token that is
not allowed to deploy to production.
"""

import contextlib
import json
import re
import shlex
import shutil
import sys
from pathlib import Path

from cc_tap import control, headless, model, secrets, turns
from cc_tap.redact import redact_text
from cc_tap.tail import state_path

DENY, ASK, ALLOW = "deny", "ask", "allow"
HARMLESS = "harmless"  # says nothing by itself, but does not stand in the way of an allow

SEPARATORS = {"&&", "||", ";", ";;", "|", "|&", "&", "(", ")"}
SHELLS = {"sh", "bash", "zsh", "dash", "ksh"}
WRAPPERS = {"env", "command", "sudo", "nohup", "time", "exec", "builtin", "nice"}
KEYWORDS = {"while", "until", "do", "done", "if", "then", "else", "elif", "fi", "for", "{", "}", "!"}
HARMLESS_PROGRAMS = {
    "cd", "echo", "printf", "true", ":", "sleep", "head", "tail", "grep", "egrep", "cut", "sort", "uniq",
    "wc", "jq", "tr", "test", "[", "date", "basename", "dirname", "pwd", "ls", "break", "continue",
}  # fmt: skip
HARMLESS_GIT = {"fetch", "log", "rev-parse", "status", "show", "diff", "ls-remote", "describe", "remote"}
XARGS_VALUE_FLAGS = {"-I", "-n", "-P", "-L", "-d", "-s", "-E"}

GLAB_CI_READ_ONLY = {"list", "status", "view", "get", "trace", "lint"}
GLAB_CI_VALUE_FLAGS = {"-b", "--branch", "-p", "--pipeline-id", "-R", "--repo", "-g", "--group"}
GLAB_MR_ALLOWED = {"create", "update", "view", "list", "diff", "note"}
GLAB_API_VALUE_FLAGS = {"-X", "--method", "-H", "--header", "-R", "--repo", "--hostname"}
GLAB_API_DATA_FLAGS = {"-f", "--raw-field", "-F", "--field", "--input"}
CURL_DATA_FLAGS = {
    "-d",
    "--data",
    "--data-raw",
    "--data-binary",
    "--data-urlencode",
    "-F",
    "--form",
    "--json",
    "-T",
}

_MR_MERGE_RE = re.compile(r"(?:^|/)merge_requests/[^/]+/merge$")
_JOB_PLAY_RE = re.compile(r"(?:^|/)jobs/[^/]+/play$")
_PIPELINE_RE = re.compile(r"(?:^|/)pipelines?$")
_MR_TALK_RE = re.compile(r"^projects/[^/]+/merge_requests/[^/]+/(?:discussions|notes)(?:/.*)?$")
_MUTATION_RE = re.compile(r"\bmutation\b", re.IGNORECASE)
_ASSIGNMENT_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*=")

NO_PRODUCTION = (
    "only Peter deploys to production. This applies to this job only; other commands are not affected. "
    "Do not look for another way to run it. Finish what else you can and report that production is ready "
    "for Peter."
)
NO_MERGE = "merging is done by Peter. Report that the merge request is ready."
NO_API_PLAY = (
    "Blocked by cc-tap: starting a job or pipeline through the API hides which environment it deploys to. "
    "Use 'glab ci trigger <job-name>' instead."
)


def _normalise(command: str) -> str:
    """Lower-case text without quotes and backslashes, so pro"d"_x and prod_x compare equal."""
    return re.sub(r"\s+", " ", re.sub(r"[\"'`\\]", "", command)).strip().lower()


def _split(command: str) -> list[list[str]] | None:
    """The simple commands of a shell line as argument lists, or None if it cannot be parsed.

    Quoted text stays one argument, so words inside a message or a comment are never taken
    for a command of their own. Redirections are dropped.
    """
    text = command.replace("\\\n", " ").replace("\n", " ; ")
    lexer = shlex.shlex(text, posix=True, punctuation_chars=True)
    lexer.whitespace_split = True
    try:
        tokens = list(lexer)
    except ValueError:
        return None
    segments: list[list[str]] = [[]]
    skip = False
    for token in tokens:
        if skip:
            skip = False
        elif token in SEPARATORS:
            segments.append([])
        elif token and set(token) <= set("<>&|") and ("<" in token or ">" in token):
            skip = True  # a redirection and its target
        else:
            segments[-1].append(token)
    return [segment for segment in segments if segment]


def _commands(argv: list[str], depth: int = 0) -> list[list[str]] | None:
    """The commands an argument list really runs: itself, or what a wrapper around it runs."""
    argv = list(argv)
    if argv and argv[0] in ("for", "select", "case"):
        return []  # a loop or case header names words, not a command; its body follows separately
    while argv and (_ASSIGNMENT_RE.match(argv[0]) or argv[0] in KEYWORDS or argv[0] in WRAPPERS):
        argv.pop(0)
    if not argv:
        return []
    found: list[list[str]] = []
    program = argv[0].rsplit("/", 1)[-1]
    script = None
    if program in SHELLS and "-c" in argv[1:-1]:
        script = argv[argv.index("-c") + 1]
    elif program == "eval":
        script = " ".join(argv[1:])
    if script is not None:
        nested = _nested(script, depth)
        return None if nested is None else found + nested
    if program == "xargs":
        rest = argv[1:]
        while rest and rest[0].startswith("-"):
            rest = rest[2:] if rest[0] in XARGS_VALUE_FLAGS else rest[1:]
        nested = _commands(rest, depth + 1) if rest else []
        return None if nested is None else found + nested
    return [*found, argv]


def _nested(script: str, depth: int) -> list[list[str]] | None:
    if depth >= 4:
        return None
    out: list[list[str]] = []
    # A command substitution in backticks runs a command of its own; the shell lexer does not
    # know backticks, so they are taken out first and parsed separately.
    for inner in re.findall(r"`([^`]*)`", script):
        nested = _nested(inner, depth + 1)
        if nested is None:
            return None
        out.extend(nested)
    segments = _split(re.sub(r"`[^`]*`", " substituted ", script))
    if segments is None:
        return None
    for segment in segments:
        commands = _commands(segment, depth + 1)
        if commands is None:
            return None
        out.extend(commands)
    return out


def _positionals(words: list[str], value_flags: set[str]) -> list[str]:
    """Arguments that are neither flags nor the values of flags known to take one."""
    out, skip = [], False
    for word in words:
        if skip:
            skip = False
        elif word in value_flags:
            skip = True
        elif not word.startswith("-"):
            out.append(word)
    return out


def _glab_api(words: list[str]) -> tuple[str | None, str, str]:
    """Verdict for the arguments after `glab api`."""
    method, endpoint, data, values = "", "", False, []
    index = 0
    while index < len(words):
        word = words[index]
        nxt = words[index + 1] if index + 1 < len(words) else ""
        if word in ("-X", "--method"):
            method, index = nxt.upper(), index + 1
        elif word.startswith("--method="):
            method = word.split("=", 1)[1].upper()
        elif word.startswith("-X") and len(word) > 2:
            method = word[2:].upper()
        elif word in GLAB_API_DATA_FLAGS:
            data, index = True, index + 1
            values.append(nxt)
        elif word.split("=", 1)[0] in GLAB_API_DATA_FLAGS:
            data = True
            values.append(word.split("=", 1)[1])
        elif word in GLAB_API_VALUE_FLAGS:
            index += 1
        elif not word.startswith("-") and not endpoint:
            endpoint = word
        index += 1
    method = method or ("POST" if data else "GET")
    path = endpoint.lower().split("?", 1)[0].strip("/")
    path = re.sub(r"^api/v4/", "", path)

    if path == "graphql":
        if any(_MUTATION_RE.search(value) for value in values):
            return (
                DENY,
                "api-graphql-mutation",
                "Blocked by cc-tap: GraphQL mutations are not run by sessions.",
            )
        if not values or any(v.split("=", 1)[-1].startswith("@") or v == "-" for v in values):
            return (
                ASK,
                "api-graphql-unseen",
                "cc-tap: this GraphQL request is read from a file, so it cannot be checked.",
            )
        return ALLOW, "api-graphql-query", "read-only GraphQL query"
    if _MR_MERGE_RE.search(path):
        return DENY, "api-merge", f"Blocked by cc-tap: {NO_MERGE}"
    if _JOB_PLAY_RE.search(path) or path.endswith("trigger/pipeline"):
        return (
            DENY,
            "api-play-job",
            NO_API_PLAY,
        )
    if _PIPELINE_RE.search(path) and method != "GET":
        return (
            DENY,
            "api-create-pipeline",
            (
                "Blocked by cc-tap: creating a pipeline through the API is not done by sessions. Push the "
                "branch or tag instead and let GitLab start it."
            ),
        )
    if method == "GET" and not data:
        return ALLOW, "api-read", "read through the GitLab API"
    if method in ("POST", "PUT") and _MR_TALK_RE.match(path):
        return ALLOW, "api-mr-discussion", "comment on a merge request"
    return (
        ASK,
        "api-write",
        "cc-tap: this changes something through the GitLab API. Check what it does before approving.",
    )


def _glab(argv: list[str], config: dict) -> tuple[str | None, str, str]:
    words = argv[1:]
    subcommands = [w for w in words if not w.startswith("-")][:2]
    area = subcommands[0] if subcommands else ""
    action = subcommands[1] if len(subcommands) > 1 else ""
    if area == "mr" and action == "merge":
        return DENY, "mr-merge", f"Blocked by cc-tap: {NO_MERGE}"
    if area == "api":
        verdict = _glab_api(words[words.index("api") + 1 :])
        if verdict[0] != DENY and ("--help" in words or "-h" in words):
            return ALLOW, "help", "help text"
        return verdict
    if "--help" in words or "-h" in words:
        return ALLOW, "help", "help text"
    if area == "ci":
        if action in GLAB_CI_READ_ONLY:
            return ALLOW, "ci-read", "read-only pipeline command"
        if action == "trigger":
            allowed = {j.lower() for j in config["guard_allowed_jobs"]}
            after = words[words.index("trigger") + 1 :]
            jobs = _positionals(after, GLAB_CI_VALUE_FLAGS)
            job = jobs[0] if jobs else ""
            if job.lower() in allowed:
                return ALLOW, "ci-trigger-allowed-job", f"deploy job {job} is one sessions may run"
            if not job or job.isdigit():
                return (
                    ASK,
                    "ci-trigger-unnamed",
                    (
                        "cc-tap: 'glab ci trigger' without a job name (or with a job number) does not show "
                        "which environment it deploys to. Check that it is not production before approving."
                    ),
                )
            return (
                ASK,
                "ci-trigger-other-job",
                (f"cc-tap: '{job}' is not a job sessions may run on their own ({sorted(allowed)})."),
            )
        return (
            ASK,
            "ci-write",
            f"cc-tap: 'glab ci {action}' changes pipelines or jobs. Check it before approving.",
        )
    if area == "mr":
        if action in GLAB_MR_ALLOWED:
            return ALLOW, "mr-work", "routine merge request command"
        return (
            ASK,
            "mr-other",
            f"cc-tap: 'glab mr {action}' is not routine merge request work. Check it before approving.",
        )
    return None, "", ""


def _http(argv: list[str]) -> tuple[str | None, str, str]:
    """Verdict for curl, wget or httpie calling a GitLab API."""
    urls = [
        w.lower().split("?", 1)[0].rstrip("/") for w in argv[1:] if "gitlab" in w.lower() or "/api/v4/" in w
    ]
    if not urls:
        return None, "", ""
    text = " " + " ".join(argv[1:]).lower()
    mutating = bool(re.search(r"\s(?:-x|--request)[\s=]*(?:post|put|patch|delete)\b", text)) or any(
        w.split("=", 1)[0] in CURL_DATA_FLAGS for w in argv[1:]
    )
    for url in urls:
        if _MR_MERGE_RE.search(url):
            return DENY, "http-merge", f"Blocked by cc-tap: {NO_MERGE}"
        if (
            _JOB_PLAY_RE.search(url)
            or url.endswith("trigger/pipeline")
            or (_PIPELINE_RE.search(url) and mutating)
        ):
            return (
                DENY,
                "http-play-job",
                NO_API_PLAY,
            )
    if mutating:
        return (
            ASK,
            "http-write",
            "cc-tap: this changes something through the GitLab API. Check what it does before approving.",
        )
    return None, "", ""


def _git(argv: list[str]) -> tuple[str | None, str, str]:
    words = argv[1:]
    names = [w for w in words if not w.startswith("-")]
    action = names[0] if names else ""
    flags = {w for w in words if w.startswith("-")}
    if action == "tag":
        targets = names[1:]
        if targets and targets[0].startswith("snapshot/") and not flags & {"-d", "--delete", "-f", "--force"}:
            return ALLOW, "git-snapshot-tag", "snapshot tag"
        return (HARMLESS, "", "") if flags & {"-l", "--list"} or not targets else (None, "", "")
    if action == "push":
        refs = names[2:]
        plain = refs and all(r.startswith("snapshot/") for r in refs)
        if (
            names[1:2] == ["origin"]
            and plain
            and not flags & {"-f", "--force", "-d", "--delete", "--mirror", "--all"}
        ):
            return ALLOW, "git-push-snapshot-tag", "push of a snapshot tag"
        return None, "", ""
    return (HARMLESS, "", "") if action in HARMLESS_GIT else (None, "", "")


def _verdict(argv: list[str], config: dict) -> tuple[str | None, str, str]:
    """(deny | ask | allow | harmless | None, matched rule, reason) for one simple command."""
    program = argv[0].rsplit("/", 1)[-1]
    if program == "glab":
        return _glab(argv, config)
    if program in ("curl", "wget", "http", "https"):
        return _http(argv)
    if program == "git":
        return _git(argv)
    if program in HARMLESS_PROGRAMS:
        return HARMLESS, "", ""
    return None, "", ""


def decide(command: str, config: dict) -> tuple[str | None, str, str]:
    """The decision for a shell line: (deny | ask | allow | None, reason, matched rule).

    Every simple command in the line is judged, including those inside `sh -c`, `eval`,
    `xargs`, subshells and command substitutions. A denial anywhere denies the line; failing
    that, anything to ask about makes the line ask. The line is allowed outright only when
    something in it is explicitly allowed and everything else is harmless; otherwise the hook
    stays silent and Claude Code's own permission flow decides.
    """
    text = _normalise(command)
    # A production job name denies wherever it stands, even as a variable's value: the name
    # reaching a shell at all is the risk, and a parser cannot follow where a variable goes.
    for job in config["guard_production_jobs"]:
        if job.lower() in text:
            return (
                DENY,
                f"Blocked by cc-tap: {job} is a production deploy, and {NO_PRODUCTION}",
                "production-job",
            )

    commands = _nested(command, 0)
    protected = _protected(command, commands)
    if protected[0] == DENY:
        return protected[0], protected[2], protected[1]
    if commands is None:
        if protected[0]:
            return protected[0], protected[2], protected[1]
        if re.search(r"\bglab\b|gitlab|/api/v4/", text):
            return ASK, "cc-tap: this command line could not be parsed, so it cannot be checked.", "unparsed"
        return None, "", ""
    verdicts = [_verdict(argv, config) for argv in commands]
    if protected[0]:
        verdicts.append(protected)
    for wanted in (DENY, ASK):
        for decision, rule, reason in verdicts:
            if decision == wanted:
                return decision, reason, rule
    allowed = [(rule, reason) for decision, rule, reason in verdicts if decision == ALLOW]
    rules = "+".join(dict.fromkeys(rule for rule, _ in allowed))
    if allowed and all(decision in (ALLOW, HARMLESS) for decision, _, _ in verdicts):
        return ALLOW, f"cc-tap: {allowed[0][1]}", rules
    # Nothing to deny or ask about, but the line also runs commands the guard has no opinion on:
    # no decision. The matched rules are still returned so the audit log shows the line was read.
    return None, "", rules


NO_SECRETS = (
    "files under the secrets directory may only be used by `source <file>` in the command that "
    "needs the values. Do not read, copy, search or print them."
)
NO_STATE = (
    "files under the run directory hold signed-in state. Hand their path to the program that "
    "uses it; do not read, copy or print them."
)
_SHOWERS = {
    "cat", "head", "tail", "less", "more", "grep", "egrep", "rg", "jq", "cp", "mv", "ln", "scp", "sed",
    "awk", "cut", "strings", "xxd", "od", "base64", "tee", "open", "pbcopy", "rm", "curl",
}  # fmt: skip
NO_HELPERS = "the helper scripts are Peter's; a session may run and read them, not change them."
NO_PRINTING = "a command that sources a secrets file must not print variables or trace itself."
_PRINT_ALL_RE = re.compile(
    r"\b(?:printenv|declare|typeset|compgen)\b|\bexport -p\b"
    r"|\bset [-+]o? ?(?:[a-z]*x|xtrace|verbose|[a-z]*v)\b"
    r"|(?:^|[;&|(] ?)(?:env|set)(?: ?$| ?[;&|)>])|\b(?:ba|z|k|da)?sh -[a-z]*[xv]"
)
_READERS = {"ls", "cat", "head", "tail", "less", "more", "file", "stat", "wc", "grep", "test", "["}
# `cat > file <<'EOF' ... EOF`: the body is text written to a file, not commands of this line.
_FILE_HEREDOC_RE = re.compile(
    r"(?s)(?<=\bcat)\s*>{1,2}\s*\S+\s*<<-?\s*(['\"]?)(\w+)\1[^\n]*\n.*?\n\s*\2[ \t]*(?=\n|$)"
)
_PRINTERS = {"echo", "printf", "print", "cat", "tee", "logger", "say"}


def _uses(name: str, text: str) -> bool:
    return bool(re.search(rf"\$\{{?[#!]?{re.escape(name)}\b", text))


def _marker(path: Path) -> str:
    """How a directory under the state directory shows in a command, however home is spelled."""
    return f"{path.parent.name}/{path.name}".lower()


def _protected(command: str, commands: list[list[str]] | None) -> tuple[str | None, str, str]:
    """Verdict on what a line does with the secrets files and the helper scripts."""
    command = _FILE_HEREDOC_RE.sub(" ", command)
    commands = _nested(command, 0)
    text = _normalise(command)
    secret, helper = _marker(secrets.secrets_dir()), _marker(secrets.helpers_dir())
    if secret in text:
        sourced = sum(
            " ".join(argv[1:]).lower().count(secret)
            for argv in commands or []
            if argv[0] in ("source", ".") and len(argv) == 2
        )
        if sourced < text.count(secret):
            return DENY, "secrets-file", f"Blocked by cc-tap: {NO_SECRETS}"
        names = [name.lower() for name in secrets.names()]
        printed = any(
            argv[0].rsplit("/", 1)[-1] in _PRINTERS
            and any(
                re.search(rf"\$\{{?[#!]?{re.escape(name)}\b", " ".join(argv[1:]).lower()) for name in names
            )
            for argv in commands or []
        )
        if printed or _PRINT_ALL_RE.search(text):
            return DENY, "secrets-print", f"Blocked by cc-tap: {NO_PRINTING}"
    state = _marker(secrets.run_dir())
    if state in text:
        named = sum(" ".join(argv).lower().count(state) for argv in commands or [])
        # A path handed over in a variable (QA_STATE=<path> program) is use, not reading.
        named += len(re.findall(rf"(?:^|[ ;&|(])[a-z_][a-z0-9_]*=\S*{re.escape(state)}", text))
        shown = any(
            state in " ".join(argv[1:]).lower() and argv[0].rsplit("/", 1)[-1] in _SHOWERS
            for argv in commands or []
        )
        if commands is None or shown or text.count(state) > named:
            return DENY, "run-state", f"Blocked by cc-tap: {NO_STATE}"
    if helper in text:
        named = sum(" ".join(argv).lower().count(helper) for argv in commands or [])
        touched = any(
            helper in " ".join(argv[1:]).lower()
            and helper not in argv[0].lower()
            and argv[0].rsplit("/", 1)[-1] not in _READERS
            for argv in commands or []
        )
        # More mentions than the parsed commands hold means a redirection into the directory.
        if commands is None or touched or text.count(helper) > named:
            return DENY, "helper-scripts", f"Blocked by cc-tap: {NO_HELPERS}"
    return None, "", ""


def _rule_path(path: Path) -> str:
    """A path as Claude Code permission rules spell it: ~/… under home, //… otherwise."""
    home = Path.home()
    try:
        return f"~/{path.resolve().relative_to(home.resolve())}"
    except ValueError:
        return f"/{path.resolve()}"


def scratch_root() -> Path:
    return state_path("scratch")


def settings(config: dict, guard_command: str) -> dict:
    """Settings for orchestrated sessions: this hook, allow rules for routine work, deny rules.

    The allow rules matter in auto mode and for subagents, where a classifier refuses actions
    no rule names. The deny rules repeat the hook's denials as a second layer.
    """
    deny = [f"Bash(*{job}*)" for job in config["guard_production_jobs"]]
    deny += ["Bash(*jobs/*/play*)", "Bash(*trigger/pipeline*)", "Bash(glab mr merge *)"]
    deny += ["Bash(*merge_requests/*/merge)", "Bash(*merge_requests/*/merge *)"]
    allow = [f"Bash(glab ci trigger {job} *)" for job in config["guard_allowed_jobs"]]
    allow += ["Bash(git tag snapshot/*)", "Bash(git push origin snapshot/*)"]
    scratch = _rule_path(scratch_root())
    allow += [f"Edit({scratch}/**)", f"Read({scratch}/**)"]
    # Peter's helper scripts run without a prompt; the secrets they and the sessions use stay unread.
    kept, helpers = _rule_path(secrets.secrets_dir()), secrets.helpers_dir()
    allow += [f"Bash({helpers}/*)", f"Bash({_rule_path(helpers)}/*)"]
    deny += [f"Read({kept}/**)", f"Edit({kept}/**)", f"Edit({_rule_path(helpers)}/**)"]
    run = _rule_path(secrets.run_dir())
    deny += [f"Read({run}/**)", f"Edit({run}/**)"]
    hook = {"type": "command", "command": guard_command, "timeout": 10}
    return {
        "permissions": {"allow": allow, "deny": deny},
        "hooks": {
            "PreToolUse": [{"matcher": "Bash", "hooks": [hook]}],
            # Lets the guard stop messages that were dropped when a session was closed.
            "UserPromptSubmit": [{"hooks": [hook]}],
        },
    }


def _api_session(local_id: str) -> str:
    """The cc-tap session ID linked to a local Claude Code session, or '' if not linked yet."""
    if not local_id:
        return ""
    here = headless.sid_for(local_id)
    if here:
        return here
    try:
        links = json.loads(state_path("links.json").read_text())
    except (OSError, ValueError):
        return ""
    for key, transcript in links.items() if isinstance(links, dict) else []:
        if isinstance(transcript, str) and transcript.endswith(f"/{local_id}.jsonl"):
            return f"session_{key}"
    return ""


def _squash(text: str) -> str:
    return " ".join(text.split())


def check_prompt(payload: dict) -> str:
    """Block a prompt that is a message dropped when its session was closed.

    A message sent to a session whose process was not running stays stored and would run
    when the session is resumed. close_session records such messages; when one of them
    arrives after a resume, it is stopped here. Everything else passes untouched.
    """
    local_id = str(payload.get("session_id") or "")
    sid = _api_session(local_id)
    prompt = _squash(str(payload.get("prompt") or ""))
    if not sid or not prompt:
        return ""
    closed = model.MetaStore().get(sid).get("closed")
    for dropped in (closed or {}).get("dropped") or []:
        text = _squash(str(dropped.get("text") or ""))
        if text and text in prompt:
            with contextlib.suppress(OSError, ValueError):
                model.audit(
                    "guard",
                    sid,
                    f"local={local_id} message {dropped.get('message_id')}",
                    "block: dropped-message",
                )
            reason = (
                "cc-tap: this message was sent before the session was closed by the orchestrator "
                f"({closed.get('reason') or 'no reason given'}) and was dropped then. It is not run."
            )
            return json.dumps({"decision": "block", "reason": reason})
    return ""


def run(stdin_text: str, config: dict) -> str:
    """The hook's stdout for one invocation ('' means no decision)."""
    try:
        payload = json.loads(stdin_text)
    except ValueError:
        return ""
    if isinstance(payload, dict) and payload.get("hook_event_name") == "UserPromptSubmit":
        return check_prompt(payload)
    if isinstance(payload, dict) and payload.get("hook_event_name") in ("Stop", "Notification"):
        turns.record(payload)  # a note for cc-tap; never a decision, never output
        return ""
    if not isinstance(payload, dict) or payload.get("tool_name") != "Bash":
        return ""
    command = str((payload.get("tool_input") or {}).get("command") or "")
    decision, reason, rule = decide(command, config)
    if decision is None and not rule:
        return ""
    with contextlib.suppress(OSError, ValueError):  # a logging failure must not turn a block into an allow
        local_id = str(payload.get("session_id") or "")
        summary = f"local={local_id} {redact_text(command)}"
        outcome = f"{decision}: {rule}" if decision else f"no decision: {rule} beside other commands"
        model.audit("guard", _api_session(local_id), summary, outcome)
    if decision is None:
        return ""
    output = {
        "hookEventName": "PreToolUse",
        "permissionDecision": decision,
        "permissionDecisionReason": reason,
    }
    return json.dumps({"hookSpecificOutput": output})


def main() -> None:
    config = control.load_config()
    if "--print-settings" in sys.argv[1:]:
        guard_command = shutil.which(sys.argv[0]) or sys.argv[0]
        print(json.dumps(settings(config, guard_command), indent=2))
        return
    output = run(sys.stdin.read(), config)
    if output:
        print(output)


if __name__ == "__main__":
    main()
