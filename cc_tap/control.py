"""Actions that change a session: sending a message and waiting for the reply, starting a session."""

import hashlib
import json
import os
import re
import subprocess
import time
from collections.abc import Callable

from cc_tap import model
from cc_tap.tail import state_path

DEFAULT_CONFIG = {
    # start_session accepts these directories and anything below them.
    "allowed_dirs": ["~/workspace/infra", "~/workspace/fb", "~/workspace/simple-rag"],
    # Most sessions started by the orchestrator that may be running at once.
    "max_running": 5,
    "claude_bin": "claude",
    # Optional settings file (e.g. deny rules) passed to every started session with --settings.
    "session_settings_file": "",
    # 'auto' lets a classifier approve actions using the user's own allow rules, which may be
    # broad; start_session offers it only if this is set.
    "allow_auto_mode": False,
    # Put in front of every message and prompt sent by cc-tap, so it is not mistaken for the user's.
    "sender_tag": "[orchestrator]",
    # Jobs the guard hook never lets a session run, and jobs it lets through without asking.
    "guard_production_jobs": ["prod_aoa_deploy"],
    "guard_allowed_jobs": ["qa_aoa_deploy", "stg_aoa_deploy"],
    # Longest wait of one tool call. The bridge cuts calls off at about 140 s; staying below it
    # lets cc-tap return its own result instead of an error that says nothing.
    "max_wait_s": 110,
    # How long a sent message may go unnoticed before the session is taken to have no process.
    "pickup_timeout_s": 25,
    # Pass --remote-control to started sessions; without Remote Control cc-tap cannot see them.
    "start_with_remote_control": True,
    # Results shortened for a reading model (handles, no empty fields, tables). See wire.py.
    "compact_results": True,
    # Offer the diagnostic tools too (list_sessions_raw, get_session_events, probe_events).
    "debug_tools": False,
    # Start sessions with the generated worker set-up (settings, reply style, macros, MCP
    # servers) from the worker directory; off, only session_settings_file is passed.
    "worker_setup": True,
    # The two knobs of start_session, and what they may be set to.
    "models": ["haiku", "sonnet", "opus", "fable"],
    "efforts": ["low", "medium", "high", "xhigh"],
    "default_model": "opus",
    "default_effort": "medium",
    "subagent_model": "haiku",
    # How long the prompt cache of an idle session lasts; after that its next turn is costly.
    "cache_ttl_s": 3600,
    # A message to an idle session past that lifetime gets a note when its context is larger.
    "cold_ctx_warn_k": 60,
    # Claude accounts sessions may run under: {name: {"config_dir": "~/.claude-work", "mode": "local"}}.
    # mode "remote" (the default configuration directory, Remote Control) or "local" (turn by
    # turn with `claude -p`, for an account whose organisation has Remote Control switched off).
    "accounts": {},
    "default_account": "",
    # Base URL of the Jira site the cc_tap_jira command talks to, e.g. https://example.atlassian.net.
    "jira_base_url": "",
    # Facts about the environment every worker session is told at its start ('' = notes/env.md
    # in the state directory), and how large that file may get.
    "env_notes_file": "",
    "env_notes_max_bytes": 8192,
    # Memory files (CLAUDE.md, rules) worker sessions do not load: paths or globs, ~ allowed.
    "worker_memory_excludes": [],
    # Above this many tokens a worker session compacts its context; 0 leaves Claude Code's default.
    "worker_compact_window": 200000,
}
# bypassPermissions and dontAsk are deliberately not offered.
PERMISSION_MODES = ("default", "acceptEdits", "plan")


def permission_modes(config: dict) -> tuple[str, ...]:
    return (*PERMISSION_MODES, "auto") if config.get("allow_auto_mode") else PERMISSION_MODES


def turn_has_ended(events: list[dict]) -> bool:
    """Whether the newest conversation event is the end of a turn.

    The session list keeps reporting 'running' for a few seconds after a turn ends.
    """
    for event in reversed(events):
        if event.get("type") in ("user", "assistant", "result"):
            return event.get("type") == "result"
    return False


RESPONSE_MAX_CHARS = 8000
STARTED_BY = "orchestrator"


def load_config() -> dict:
    """Defaults overridden by ~/.cc-tap/config.json (or CC_TAP_STATE_DIR/config.json)."""
    config = dict(DEFAULT_CONFIG)
    try:
        stored = json.loads(state_path("config.json").read_text())
    except (OSError, json.JSONDecodeError):
        stored = {}
    if isinstance(stored, dict):
        config.update({k: v for k, v in stored.items() if k in DEFAULT_CONFIG})
    return config


def digest(text: str) -> str:
    """A fingerprint of a message for the audit log, without its content."""
    return f"sha256:{hashlib.sha256(text.encode()).hexdigest()[:16]} chars={len(text)}"


def tagged(config: dict, text: str) -> str:
    tag = str(config.get("sender_tag") or "").strip()
    if text.lstrip().startswith("/"):
        # A slash command is only recognised at the very start of a message.
        return text.lstrip()
    return f"{tag} {text}" if tag else text


def resolve_allowed_dir(config: dict, cwd: str) -> str | None:
    """The real path of cwd if it is an allowed directory or below one, else None."""
    path = os.path.realpath(os.path.expanduser(cwd))
    for allowed in config["allowed_dirs"]:
        root = os.path.realpath(os.path.expanduser(allowed))
        if path == root or path.startswith(root.rstrip("/") + "/"):
            return path
    return None


def _request_id(event: dict) -> str:
    return event.get("request_id") or (event.get("response") or {}).get("request_id") or ""


def unanswered_requests(events: list[dict]) -> list[dict]:
    """Requests to use a tool that have had no response or cancellation yet, oldest first."""
    waiting: dict[str, dict] = {}
    for event in events:
        kind = event.get("type")
        if kind == "control_request" and (event.get("request") or {}).get("subtype") == "can_use_tool":
            waiting[_request_id(event)] = event
        elif kind in ("control_response", "control_cancel_request"):
            waiting.pop(_request_id(event), None)
        elif kind == "result":
            waiting.clear()
    return list(waiting.values())


def describe_pending(event: dict) -> dict:
    request = event.get("request") or {}
    return model.describe_action(
        request.get("tool_name") or request.get("display_name") or "",
        request.get("input"),
        request.get("description") or "",
        _request_id(event),
    )


def _assistant_text(event: dict) -> str:
    if event.get("type") != "assistant" or event.get("parent_tool_use_id"):
        return ""  # text of a subagent is not the session's answer
    content = (event.get("message") or {}).get("content", [])
    if isinstance(content, str):
        return content
    return "\n".join(b.get("text", "") for b in content if isinstance(b, dict) and b.get("type") == "text")


def _tools_used(event: dict) -> list[str]:
    if event.get("type") != "assistant" or event.get("parent_tool_use_id"):
        return []
    content = (event.get("message") or {}).get("content", [])
    if not isinstance(content, list):
        return []
    return [str(b.get("name")) for b in content if isinstance(b, dict) and b.get("type") == "tool_use"]


def denials(events: list[dict]) -> list[dict]:
    """Permission requests the user answered with 'deny', as {text, message}."""
    requests_by_id = {
        _request_id(e): e
        for e in events
        if e.get("type") == "control_request" and (e.get("request") or {}).get("subtype") == "can_use_tool"
    }
    out = []
    for event in events:
        if event.get("type") != "control_response":
            continue
        answer = (event.get("response") or {}).get("response")
        if isinstance(answer, dict) and answer.get("behavior") == "deny":
            asked = requests_by_id.get(_request_id(event))
            text = describe_pending(asked)["text"] if asked else str(answer.get("tool_name") or "?")
            out.append({"text": text, "message": str(answer.get("message") or "")})
    return out


def _outcome(events: list[dict], tools: list[str]) -> dict:
    """What happened during the turn besides the text: tools called and requests denied.

    A session can also decline on its own (for instance, to repeat something the user just
    denied). That shows only in its reply; an empty tools_used is the hint to read it closely.
    """
    out: dict = {"tools_used": list(dict.fromkeys(tools))}
    blocked = blocked_tools(events)
    if blocked:
        out["tools_blocked"] = blocked
    denied = denials(events)
    if denied:
        out["permission_denied"] = denied
    return out


_DENIED_RESULT_RE = re.compile(r"(?i)permission\b.{0,80}\bdenied|\bdenied by\b|\bblocked by\b|was blocked")


def _result_text(block: dict) -> str:
    inner = block.get("content", "")
    return inner if isinstance(inner, str) else json.dumps(inner, default=str, ensure_ascii=False)


def tool_verdicts(events: list[dict]) -> dict[str, dict]:
    """How each tool call ended, by tool_use id: {outcome, by, text}.

    outcome is ok, error, blocked (a rule or hook refused the call) or denied (the user did);
    `by` names what refused it when the API says so ('hook', 'rule', 'user').

    The API states the permission decision for each tool result in `tool_result_meta`; that is
    used when present. Otherwise the decision is read from the user's answers to permission
    requests and, as a last resort, from the wording of the result.
    """
    refused_by_user = set()
    for event in events:
        if event.get("type") == "control_response":
            answer = (event.get("response") or {}).get("response")
            if isinstance(answer, dict) and answer.get("behavior") == "deny":
                refused_by_user.add(str(answer.get("toolUseID") or answer.get("tool_use_id") or ""))
    verdicts: dict[str, dict] = {}
    for event in events:
        stated: dict[str, dict] = {}
        for meta in event.get("tool_result_meta") or []:
            decision = meta.get("permission_decision") if isinstance(meta, dict) else None
            if isinstance(decision, dict) and decision.get("decision"):
                stated[str(meta.get("id"))] = meta
        content = (event.get("message") or {}).get("content", [])
        for block in content if isinstance(content, list) else []:
            if not isinstance(block, dict) or block.get("type") != "tool_result":
                continue
            tool_id = str(block.get("tool_use_id"))
            text = _result_text(block)
            meta = stated.get(tool_id)
            by = None
            if meta is not None:
                decision = meta["permission_decision"]
                if decision.get("decision") != "reject":
                    outcome = "error" if block.get("is_error") else "ok"
                elif (
                    meta.get("non_execution_kind") == "user-rejected"
                    or decision.get("source") == "user_reject"
                ):
                    outcome, by = "denied", "user"
                else:
                    by = str(
                        meta.get("refused_by") or decision.get("reason_type") or decision.get("source") or ""
                    )
                    outcome = "blocked"
            elif tool_id in refused_by_user or "user doesn't want to proceed" in text:
                outcome, by = "denied", "user"
            elif _DENIED_RESULT_RE.search(text):
                outcome = "blocked"
            else:
                outcome = "error" if block.get("is_error") else "ok"
            verdicts[tool_id] = {"outcome": outcome, "by": by or None, "text": text}
    return verdicts


def tool_outcomes(events: list[dict]) -> dict[str, str]:
    """How each tool call ended, by tool_use id: ok, error, blocked or denied."""
    return {tool_id: verdict["outcome"] for tool_id, verdict in tool_verdicts(events).items()}


def _short(text: str, limit: int = 300) -> str:
    """Text cut at a word boundary, without the prefix Claude Code puts before a hook's reason."""
    text = re.sub(r"^PreToolUse:\w+ hook error:\s*", "", text.strip())
    if len(text) <= limit:
        return text
    return text[:limit].rsplit(" ", 1)[0] + " …"


def blocked_tools(events: list[dict]) -> list[dict]:
    """Tool calls stopped by a permission rule or a hook, as {text, message, by}.

    A rule or hook raises no permission request, so these are found in the tool results the
    session received. Calls the user refused are not listed here: they are in
    `permission_denied`, so a policy block and the user's own decision stay apart.
    """
    calls: dict[str, dict] = {}
    for event in events:
        content = (event.get("message") or {}).get("content", [])
        if event.get("parent_tool_use_id") or not isinstance(content, list):
            continue
        for block in content:
            if isinstance(block, dict) and block.get("type") == "tool_use":
                calls[str(block.get("id"))] = block
    out = []
    for tool_id, verdict in tool_verdicts(events).items():
        if verdict["outcome"] != "blocked":
            continue
        call = calls.get(tool_id, {})
        described = model.describe_action(str(call.get("name") or "?"), call.get("input"))
        item = {"text": described["text"], "message": _short(verdict["text"])}
        if verdict["by"]:
            item["by"] = verdict["by"]
        out.append(item)
    return out


def _joined(texts: list[str]) -> str:
    text = "\n\n".join(t for t in texts if t.strip())
    return text if len(text) <= RESPONSE_MAX_CHARS else "… " + text[-(RESPONSE_MAX_CHARS - 2) :]


WORKER_EVENT_TYPES = ("assistant", "system", "result")
# After a turn ends with background tasks, and those finish without starting a new turn,
# wait this long for one before calling the session idle.
AFTER_TASKS_GRACE_S = 12.0


def is_typed_message(event: dict) -> bool:
    """Whether an event is a message someone typed (not a tool result or an interrupt marker)."""
    if event.get("type") != "user":
        return False
    content = (event.get("message") or {}).get("content", "")
    if isinstance(content, str):
        return bool(content.strip()) and not content.strip().startswith("[Request interrupted")
    return any(isinstance(b, dict) and b.get("type") == "text" for b in content)


def background_tasks(event: dict) -> list[dict] | None:
    """The session's running background tasks, if this event states them (else None).

    Tasks marked ambient (such as a watcher for an artifact) run for the life of the
    session and say nothing about whether a turn is still in progress.
    """
    if event.get("type") != "system" or event.get("subtype") != "background_tasks_changed":
        return None
    return [t for t in event.get("tasks") or [] if isinstance(t, dict) and not t.get("ambient")]


def from_worker(event: dict) -> bool:
    """Whether an event was produced by the session's own process (a sign that it is running)."""
    kind = event.get("type")
    if kind in WORKER_EVENT_TYPES:
        return True
    if kind == "user":
        return not is_typed_message(event)  # tool results come from the worker
    return kind == "control_request" and (event.get("request") or {}).get("subtype") == "can_use_tool"


def _task_names(tasks: list[dict]) -> list[str]:
    return [str(t.get("description") or t.get("task_id") or "?")[:120] for t in tasks]


class TurnWatcher:
    """Follows one session's events and tells when its turn is over or it waits for the user.

    A turn that ends while the session still has background tasks is not over: the session
    resumes by itself when a task finishes, so the watcher keeps going until a turn ends with
    no task left, or the tasks finish and nothing follows.
    """

    def __init__(
        self,
        cursor: str,
        initial_events: list[dict] | None = None,
        stop_on_pending: bool = True,
        grace_s: float = 4.0,
        clock: Callable[[], float] = time.monotonic,
    ):
        self.cursor = cursor
        self.seen = {cursor}
        self.stop_on_pending = stop_on_pending
        self.grace_s = grace_s
        self.clock = clock
        self.events: list[dict] = []
        self.texts: list[str] = []
        self.tools: list[str] = []
        self.tasks: list[dict] = []
        self.activity = False
        self.waiting_since: float | None = None
        self.ended_with_tasks: dict | None = None
        self.tasks_done_at: float | None = None
        self.done: dict | None = None
        for event in initial_events or []:
            self._take(event)

    def _final(self, event: dict) -> dict:
        status = "error" if event.get("is_error") else "idle"
        return {"status": status, "response": _joined(self.texts), **_outcome(self.events, self.tools)}

    def _take(self, event: dict) -> None:
        if self.done:
            return
        self.events.append(event)
        if from_worker(event):
            self.activity = True
        stated = background_tasks(event)
        if stated is not None:
            self.tasks = stated
            if not stated and self.ended_with_tasks is not None:
                self.tasks_done_at = self.clock()
        text = _assistant_text(event)
        if text:
            self.texts.append(text)
        self.tools.extend(_tools_used(event))
        if event.get("type") == "assistant" and self.ended_with_tasks is not None:
            # The session resumed after a background task: a new turn is under way.
            self.ended_with_tasks, self.tasks_done_at = None, None
        if event.get("type") == "result":
            if self.tasks:
                self.ended_with_tasks = event
            else:
                self.done = self._final(event)

    def feed(self, events: list[dict]) -> None:
        for event in events:
            if event.get("uuid") in self.seen:
                continue
            self.seen.add(event.get("uuid"))
            self.cursor = event.get("uuid") or self.cursor
            self._take(event)

    def poll(self, client, session_id: str) -> dict | None:
        """Read the session's new events; the turn's result once it is over, else None."""
        more = True
        while more and not self.done:
            page = client.get_events_page(session_id, {"after_id": self.cursor} if self.cursor else None)
            before = len(self.events)
            self.feed(page.get("data", []))
            more = bool(page.get("has_more")) and len(self.events) > before
        if self.done:
            return self.done
        waited = self.clock() - self.tasks_done_at if self.tasks_done_at is not None else 0
        if self.ended_with_tasks is not None and waited >= AFTER_TASKS_GRACE_S:
            self.done = self._final(self.ended_with_tasks)
            return self.done
        waiting = unanswered_requests(self.events) if self.stop_on_pending else []
        if not waiting:
            self.waiting_since = None
        elif self.waiting_since is None:
            self.waiting_since = self.clock()
        elif self.clock() - self.waiting_since >= self.grace_s:
            pending = describe_pending(waiting[0])
            self.done = {
                "status": f"waiting_{pending['kind']}",
                "pending": pending,
                "response_so_far": _joined(self.texts),
                **_outcome(self.events, self.tools),
            }
        return self.done

    def unfinished(self) -> dict:
        """What is known when the wait is given up before the turn ended."""
        out = {
            "status": "running",
            "timed_out": True,
            "response_so_far": _joined(self.texts),
            **_outcome(self.events, self.tools),
        }
        still_waiting = unanswered_requests(self.events)
        if still_waiting:
            pending = describe_pending(still_waiting[0])
            out.update({"status": f"waiting_{pending['kind']}", "pending": pending})
        if self.tasks:
            out["background_tasks"] = _task_names(self.tasks)
        if not self.activity:
            # Nothing came from the session's process at all: it is probably not running.
            out["no_worker_activity"] = True
        return out


def wait_for_reply(
    client,
    session_id: str,
    cursor: str,
    timeout_s: float,
    poll_s: float = 1.5,
    grace_s: float = 4.0,
    sleep: Callable[[float], None] = time.sleep,
    clock: Callable[[], float] = time.monotonic,
    initial_events: list[dict] | None = None,
    stop_on_pending: bool = True,
    pickup_timeout_s: float | None = None,
    is_working: Callable[[], bool] | None = None,
) -> dict:
    """Follow a session from `cursor` until its turn ends, it waits for the user, or time runs out.

    A tool request counts as waiting only after it has stayed unanswered for `grace_s`:
    requests allowed automatically are answered within moments. `initial_events` are events
    of the current turn that were already read; with `stop_on_pending` false a request
    waiting for the user does not end the wait. With `pickup_timeout_s`, the wait is given
    up early if the session shows no sign of life within that time. Events are not enough
    for that: while a session writes one long answer it emits nothing until the answer is
    complete, so `is_working` (the session's own status) is asked before giving up.
    """
    watcher = TurnWatcher(cursor, initial_events, stop_on_pending, grace_s, clock)
    if watcher.done:
        return watcher.done
    started = clock()
    deadline = started + timeout_s
    while clock() < deadline:
        sleep(poll_s)
        done = watcher.poll(client, session_id)
        if done:
            return done
        if pickup_timeout_s is not None and not watcher.activity and clock() - started >= pickup_timeout_s:
            if is_working is None or not is_working():
                break
            watcher.activity = True
    return watcher.unfinished()


def wait_for_any(
    client,
    watchers: dict[str, TurnWatcher],
    timeout_s: float,
    poll_s: float = 2.0,
    sleep: Callable[[float], None] = time.sleep,
    clock: Callable[[], float] = time.monotonic,
) -> tuple[str | None, dict | None]:
    """Wait until the first of several sessions ends its turn or starts waiting for the user."""
    for session_id, watcher in watchers.items():
        if watcher.done:
            return session_id, watcher.done
    deadline = clock() + timeout_s
    while clock() < deadline:
        sleep(poll_s)
        for session_id, watcher in watchers.items():
            done = watcher.poll(client, session_id)
            if done:
                return session_id, done
    return None, None


_MR_URL_RE = re.compile(r"https?://[^\s\"'<>)\]]+?/(?:-/merge_requests|pull)/\d+")


def observe(events: list[dict]) -> dict:
    """Facts about a session read from a stretch of its events, newest winning.

    Only keys that the events actually establish are returned, so the result can be merged
    over what was observed earlier.
    """
    seen: dict = {}
    published: list[str] = []
    mentioned: list[str] = []
    for event in events:
        kind = event.get("type")
        if kind == "system" and event.get("permissionMode"):
            seen["permission_mode"] = event["permissionMode"]
        stated = background_tasks(event)
        if stated is not None:
            seen["background_tasks"] = _task_names(stated)
        if is_typed_message(event):
            seen["last_user_at"] = event.get("created_at")
        text = _assistant_text(event)
        if text.strip():
            seen["last_assistant_at"] = event.get("created_at")
            seen["preview"] = " ".join(text.split())[: model.PREVIEW_CHARS]
            mentioned.extend(_MR_URL_RE.findall(text))
        if "code_change" in str(kind) or "code_change" in str(event.get("subtype")):
            url = str(event.get("url") or "")
            published.extend([url] if url else _MR_URL_RE.findall(json.dumps(event, default=str)))
            if event.get("branch"):
                seen["published_branch"] = event["branch"]
                seen["published_repo"] = event.get("repo")
        if kind in ("user", "assistant", "result"):
            seen["turn_open"] = kind != "result"
    # Links the session itself published are certain; links it merely mentioned are a fallback.
    urls = list(dict.fromkeys(published or mentioned))
    if urls:
        seen["mr_urls"] = urls
    return seen


def current_turn(events: list[dict]) -> list[dict]:
    """The events after the newest message a person or the orchestrator typed."""
    for index in range(len(events) - 1, -1, -1):
        if is_typed_message(events[index]):
            return events[index + 1 :]
    return events


def start_command(
    config: dict, prompt: str, title: str, permission_mode: str, worker_flags: list[str] | None = None
) -> list[str]:
    """The command that starts a background Claude Code session with Remote Control.

    `worker_flags` are the flags of the generated worker set-up (model, effort, settings,
    plugin, MCP servers); without them only the configured settings file is passed.
    """
    command = [config["claude_bin"], "--bg", "--name", title]
    if config.get("start_with_remote_control"):
        command += ["--remote-control", title]
    command += ["--permission-mode", permission_mode]
    settings = os.path.expanduser(str(config.get("session_settings_file") or ""))
    if worker_flags:
        command += worker_flags
    elif settings:
        command += ["--settings", settings]
    return [*command, "--", tagged(config, prompt)]


REPORT_STATES = ("done", "partial", "blocked", "need_peter", "failed")
_REPORT_KEY_RE = re.compile(r"^([a-z_]{1,12})=(.+)$", re.DOTALL)
_REPORT_IN_TEXT_RE = re.compile(
    r"(?<!\S)(R: (?:done|partial|blocked|need_peter|failed)(?: \| .*|$))", re.DOTALL
)


def parse_report(text: str, loose: bool = False) -> dict | None:
    """The report line a worker session ends its turn with, as {state, <keys>, text}.

    The line is the last non-empty line of the reply: `R: STATE | key=value | ... | sentence`;
    the sentence is whatever is not a key, in any position.
    Returns None if the reply does not end with such a line or names an unknown state.
    `loose` also finds the line at the end of a text whose line breaks were removed.
    """
    lines = [line.strip() for line in (text or "").splitlines() if line.strip()]
    if not lines:
        return None
    line = lines[-1]
    if not line.startswith("R:"):
        # A preview has its line breaks squeezed out, so the report line follows the prose.
        found = _REPORT_IN_TEXT_RE.findall(line) if loose else []
        if not found:
            return None
        line = found[-1]
    parts = [part.strip() for part in line[2:].split(" | ")]
    if not parts or parts[0] not in REPORT_STATES:
        return None
    report: dict = {"state": parts[0]}
    prose = []
    for part in parts[1:]:
        pair = _REPORT_KEY_RE.match(part)
        if pair and pair.group(1) not in ("state", "text"):
            report[pair.group(1)] = pair.group(2).strip()
        elif part:
            prose.append(part)  # the sentence, wherever the session put it
    if prose:
        report["text"] = " | ".join(prose)
    return report


def not_applied(init: dict, model: str, effort: str, permission_mode: str) -> dict:
    """What a started session runs with where that differs from what was asked for.

    `init` is the session's init event. A model is asked for by its short name and reported
    by its full ID, so the short name only has to occur in it. Values the event does not
    state are not compared.
    """
    out = {}
    seen_model = str(init.get("model") or "")
    if seen_model and model.lower() not in seen_model.lower():
        out["model"] = seen_model
    seen_effort = str(init.get("effort") or "")
    if seen_effort and seen_effort != effort:
        out["effort"] = seen_effort
    seen_mode = str(init.get("permissionMode") or "")
    if seen_mode and seen_mode != permission_mode:
        out["permission_mode"] = seen_mode
    return out


def launch(command: list[str], cwd: str) -> subprocess.CompletedProcess:
    return subprocess.run(
        command, cwd=cwd, capture_output=True, text=True, timeout=90, stdin=subprocess.DEVNULL, check=False
    )


def undelivered_messages(events: list[dict], config: dict) -> list[dict]:
    """Orchestrator messages the session's process never reacted to, oldest first.

    These are the typed messages carrying the sender tag that stand after the last event
    produced by the process. Each is {message_id, text}: the full text as it was sent.
    """
    tag = str(config.get("sender_tag") or "").strip()
    waiting: list[dict] = []
    for event in events:
        if from_worker(event):
            waiting = []
        elif is_typed_message(event):
            content = (event.get("message") or {}).get("content", "")
            if isinstance(content, list):
                content = "\n".join(b.get("text", "") for b in content if isinstance(b, dict))
            if tag and str(content).strip().startswith(tag):
                waiting.append({"message_id": event.get("uuid"), "text": str(content).strip()})
    return waiting


_BG_ID_RE = re.compile(r"backgrounded\s*\S?\s*([0-9a-f]{6,16})\b")


def background_id(output: str) -> str:
    """The short ID that `claude --bg` prints for the session it started, or ''."""
    found = _BG_ID_RE.search(output or "")
    return found.group(1) if found else ""


def _strings(value) -> list[str]:
    if isinstance(value, str):
        return [value]
    if isinstance(value, dict):
        return [s for v in value.values() for s in _strings(v)]
    if isinstance(value, list):
        return [s for v in value for s in _strings(v)]
    return []


def find_background_id(config: dict, local_id: str, title: str) -> str:
    """Look a session up in `claude agents --json` and return the ID `claude stop` takes.

    `claude stop` knows a background session by its short ID, not by the ID of its
    transcript. A session matches if the listing names its transcript ID anywhere, or,
    failing that, if exactly one listed session carries its title. Returns '' when the
    listing cannot be read or nothing matches without doubt.
    """
    try:
        done = subprocess.run(
            [config["claude_bin"], "agents", "--json", "--all"],
            capture_output=True,
            text=True,
            timeout=30,
            stdin=subprocess.DEVNULL,
            check=False,
        )
        listed = json.loads(done.stdout)
    except (OSError, subprocess.SubprocessError, ValueError):
        return ""
    if isinstance(listed, dict):
        listed = next((v for v in listed.values() if isinstance(v, list)), [])
    entries = [e for e in listed if isinstance(e, dict)] if isinstance(listed, list) else []

    def short(entry: dict) -> str:
        for key in ("id", "shortId", "short_id", "jobId", "job_id"):
            if isinstance(entry.get(key), str) and entry[key]:
                return entry[key]
        return ""

    by_local = [e for e in entries if local_id and local_id in _strings(e)]
    if len(by_local) == 1:
        return short(by_local[0])
    by_title = [e for e in entries if title and title in _strings(e)]
    if len(by_title) == 1:
        return short(by_title[0])
    return ""


def stop_process(config: dict, local_id: str) -> str:
    """Stop a background session's process with `claude stop`; returns what happened.

    `local_id` is the ID `claude stop` takes: the short ID printed by `claude --bg`.
    """
    try:
        done = subprocess.run(
            [config["claude_bin"], "stop", local_id],
            capture_output=True,
            text=True,
            timeout=60,
            stdin=subprocess.DEVNULL,
            check=False,
        )
    except (OSError, subprocess.SubprocessError) as e:
        return f"stop_failed: {e}"
    if done.returncode != 0:
        detail = (done.stderr or done.stdout or "").strip().splitlines()
        return f"stop_failed: {detail[-1][:200] if detail else 'exit ' + str(done.returncode)}"
    return "stopped"


def interrupt_evidence(events: list[dict]) -> bool:
    """Whether events that followed an interrupt request show a turn being cut short."""
    for event in events:
        if event.get("type") == "control_request":
            continue  # the interrupt request itself
        if event.get("type") == "result":
            reason = f"{event.get('subtype', '')} {event.get('terminal_reason', '')}".lower()
            if "interrupt" in reason or "abort" in reason:
                return True
        if "[Request interrupted" in json.dumps(event.get("message", ""), default=str):
            return True
    return False


def find_started(raws: list[dict], title: str, started_at: float) -> dict | None:
    """The local API session with this title created since the launch, newest first."""
    matches = [
        r
        for r in raws
        if model.origin(r) == "local"
        and (r.get("title") or "") == title
        and model.epoch(r.get("created_at", "")) >= started_at - 10
    ]
    return max(matches, key=lambda r: r.get("created_at", ""), default=None)
