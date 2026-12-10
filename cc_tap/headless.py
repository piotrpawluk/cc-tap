"""Sessions run turn by turn with `claude -p`, for accounts where Remote Control is off.

A session here is a Claude Code conversation that cc-tap gave an ID to. Every message is
one process: the first starts the conversation under that ID, each later one resumes it.
Between turns nothing runs. What cc-tap knows about a session is a record on disk, the
result each process printed, and the conversation's own transcript.

Such a session cannot ask for approval: nobody is attached to answer. A tool call that
needs one is denied and the turn goes on, so what the session may do is settled by its
permission mode, its allow rules and the guard.
"""

import contextlib
import json
import os
import re
import signal
import subprocess
import time
import uuid
from pathlib import Path

from cc_tap import model
from cc_tap.redact import redact_text
from cc_tap.tail import state_path

PREFIX = "local_"
MODES = ("remote", "local")
PREVIEW_CHARS = 300
INTERRUPT_WAIT_S = 10.0
_LIMIT_RE = re.compile(r"(?i)hit your [a-z ]*limit|usage limit|limit (?:reached|will reset)|rate.?limit")


def root() -> Path:
    return state_path("headless")


def is_local(sid: str) -> bool:
    return str(sid).startswith(PREFIX)


def key(sid: str) -> str:
    """The conversation's own ID: what Claude Code, its transcript and its hooks call it."""
    return str(sid)[len(PREFIX) :]


def sid_for(local_id: str) -> str:
    """The cc-tap ID of the session with this conversation ID, or '' if it is not one of these."""
    return f"{PREFIX}{local_id}" if local_id and (root() / f"{local_id}.json").is_file() else ""


def accounts(config: dict) -> dict[str, dict]:
    """The configured accounts as {name: {config_dir, mode}}; empty when none are set."""
    found = {}
    for name, spec in (config.get("accounts") or {}).items():
        spec = spec if isinstance(spec, dict) else {}
        mode = str(spec.get("mode") or "remote")
        if mode not in MODES:
            raise ValueError(f"account {name}: mode must be one of {list(MODES)}")
        config_dir = os.path.expanduser(str(spec.get("config_dir") or ""))
        if mode == "remote" and config_dir:
            raise ValueError(
                f"account {name}: Remote Control sessions are only read from the default "
                "configuration directory; use mode 'local' for an account with config_dir"
            )
        found[str(name)] = {"config_dir": config_dir, "mode": mode}
    return found


def pick_account(config: dict, name: str) -> tuple[str, dict]:
    """The account a start is meant for: the named one, the default one, or none configured."""
    known = accounts(config)
    name = name or str(config.get("default_account") or "")
    if not known:
        if name:
            raise ValueError("no accounts are configured; leave account out")
        return "", {"config_dir": "", "mode": "remote"}
    if not name:
        raise ValueError(f"account is needed, one of {sorted(known)} (no default_account is set)")
    if name not in known:
        raise ValueError(f"unknown account {name!r}; configured: {sorted(known)}")
    return name, known[name]


def remote_account(config: dict) -> str:
    """The name of the account Remote Control sessions belong to, if accounts are configured."""
    return next((name for name, spec in accounts(config).items() if spec["mode"] == "remote"), "")


def load(sid: str) -> dict | None:
    try:
        record = json.loads((root() / f"{key(sid)}.json").read_text())
    except (OSError, ValueError):
        return None
    return record if isinstance(record, dict) else None


def save(record: dict) -> None:
    root().mkdir(parents=True, exist_ok=True)
    path = root() / f"{record['key']}.json"
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(record))
    tmp.replace(path)


def records() -> list[dict]:
    found = []
    for path in sorted(root().glob("*.json")) if root().is_dir() else []:
        record = load(f"{PREFIX}{path.stem}")
        if record and record.get("key") == path.stem:
            found.append(record)
    return found


def new_record(
    account: str, spec: dict, cwd: str, title: str, permission_mode: str, flags: list[str]
) -> dict:
    conversation = str(uuid.uuid4())
    return {
        "key": conversation,
        "sid": f"{PREFIX}{conversation}",
        "account": account,
        "config_dir": spec.get("config_dir") or "",
        "cwd": cwd,
        "title": title,
        "permission_mode": permission_mode,
        "flags": flags,
        "created_at": model._iso(time.time()),
        "turn": 0,
    }


def _turn_file(record: dict, suffix: str) -> Path:
    return root() / record["key"] / f"turn-{record['turn']}.{suffix}"


def command(claude_bin: str, record: dict) -> list[str]:
    """One turn: the prompt comes on standard input, the result leaves as one JSON object."""
    how = ["--session-id", record["key"]] if record["turn"] == 1 else ["--resume", record["key"]]
    mode = ["--permission-mode", record["permission_mode"]] if record.get("permission_mode") else []
    return [claude_bin, "-p", *how, "--output-format", "json", *mode, *record.get("flags", [])]


def spawn(claude_bin: str, record: dict, text: str) -> dict:
    """Start the process of the next turn and note it in the record."""
    record["turn"] = int(record.get("turn") or 0) + 1
    _turn_file(record, "in").parent.mkdir(parents=True, exist_ok=True)
    _turn_file(record, "in").write_text(text)
    env = dict(os.environ)
    if record.get("config_dir"):
        env["CLAUDE_CONFIG_DIR"] = record["config_dir"]
    with (
        _turn_file(record, "in").open("rb") as stdin,
        _turn_file(record, "out").open("wb") as stdout,
        _turn_file(record, "err").open("wb") as stderr,
    ):
        process = subprocess.Popen(
            command(claude_bin, record),
            cwd=record["cwd"],
            env=env,
            stdin=stdin,
            stdout=stdout,
            stderr=stderr,
            start_new_session=True,  # its own group: an interrupt reaches the tools it started too
        )
    record.update(pid=process.pid, turn_started_at=model._iso(time.time()))
    record.pop("last", None)
    save(record)
    return record


def _alive(pid: int) -> bool:
    try:
        done, _ = os.waitpid(pid, os.WNOHANG)  # reaps it if it was started by this process
        return done == 0
    except ChildProcessError:
        pass
    except OSError:
        return False
    try:
        os.kill(pid, 0)
    except OSError:
        return False
    return True


def _result(record: dict) -> dict:
    """How the last process ended, from what it printed."""
    out, err = "", ""
    with contextlib.suppress(OSError):
        out = _turn_file(record, "out").read_text(errors="replace").strip()
    with contextlib.suppress(OSError):
        err = _turn_file(record, "err").read_text(errors="replace").strip()
    try:
        at = _turn_file(record, "out").stat().st_mtime
    except OSError:
        at = time.time()
    data: dict = {}
    with contextlib.suppress(ValueError):
        parsed = json.loads(out) if out else {}
        if isinstance(parsed, list):  # a stream of messages: the result is the last of them
            parsed = next(
                (m for m in reversed(parsed) if isinstance(m, dict) and m.get("type") == "result"), {}
            )
        data = parsed if isinstance(parsed, dict) else {}
    text = str(data.get("result") or "")
    failed = not data or bool(data.get("is_error")) or data.get("subtype") not in (None, "success")
    if failed and not text:
        text = (err or out)[-600:] or "The process ended without a result."
    last = {
        "at": model._iso(at),
        "ok": not failed,
        "text": redact_text(text),
        "subtype": data.get("subtype") or ("" if data else "no_result"),
    }
    if failed and _LIMIT_RE.search(f"{text}\n{err[-600:]}"):
        last["limit"] = True
    denied = [
        str(d.get("tool_name") or "?") for d in data.get("permission_denials") or [] if isinstance(d, dict)
    ]
    if denied:
        last["denied"] = denied
    if isinstance(data.get("total_cost_usd"), int | float):
        last["cost_usd"] = round(float(data["total_cost_usd"]), 4)
    return last


def refresh(record: dict) -> dict:
    """The record with what its process has done since it was last looked at."""
    pid = record.get("pid")
    if pid and not _alive(int(pid)):
        record.pop("pid")
        record["last"] = _result(record)
        if record.pop("interrupted", False):
            record["last"].update(ok=True, interrupted=True)
        save(record)
    return record


def status(record: dict) -> str:
    if record.get("closed"):
        return "archived"
    if record.get("pid"):
        return "running"
    last = record.get("last")
    return "error" if last and not last.get("ok") else "idle"


def interrupt(record: dict) -> bool:
    """Ask the running turn to stop; True once its process is gone."""
    pid = record.get("pid")
    if not pid:
        return False
    record["interrupted"] = True
    save(record)
    with contextlib.suppress(OSError):
        os.killpg(int(pid), signal.SIGINT)
    deadline = time.monotonic() + INTERRUPT_WAIT_S
    while time.monotonic() < deadline and _alive(int(pid)):
        time.sleep(0.3)
    refresh(record)
    return not record.get("pid")


def wait(record: dict, timeout_s: float) -> dict:
    deadline = time.monotonic() + timeout_s
    while refresh(record).get("pid") and time.monotonic() < deadline:
        time.sleep(1.0)
    return record


def turn_result(record: dict) -> dict:
    """The outcome of the current turn in the shape send_message and wait_any return."""
    state = status(record)
    if state == "running":
        return {"status": "running", "timed_out": True}
    last = record.get("last") or {}
    out: dict = {"status": state, "response": last.get("text") or ""}
    for name in ("limit", "interrupted", "cost_usd"):
        if last.get(name):
            out[name] = last[name]
    if last.get("denied"):
        # Nobody could be asked: these calls were refused and the turn went on without them.
        out["permission_denied"] = last["denied"]
    if last.get("limit"):
        out["note"] = (
            "The account's usage limit ended this turn. Tell Peter; on his word, continue with "
            "handoff_session(account=<another account>, note=false)."
        )
    return out


def session_object(record: dict, meta: dict, repo: dict | None) -> dict:
    """The same shape model.build gives a Remote Control session."""
    last = record.get("last") or {}
    state = status(record)
    activity = last.get("at") or record.get("turn_started_at") or record.get("created_at")
    out = {
        "sid": record["sid"],
        "title": record.get("title") or "Untitled",
        "origin": "local",
        "account": record.get("account") or None,
        "status": state,
        "worker_alive": state == "running",
        "permission_mode": record.get("permission_mode"),
        "cwd": record.get("cwd"),
        "repo": (repo or {}).get("path"),
        "branch": (repo or {}).get("branch"),
        "worktree": (repo or {}).get("path") if (repo or {}).get("worktree") else None,
        "repos": [{**repo, "edited": False}] if repo else [],
        "created_at": record.get("created_at"),
        "last_activity_at": activity,
        "last_assistant_at": last.get("at"),
        "last_message_preview": (last.get("text") or "")[-PREVIEW_CHARS:],
        "pending": None,
        "meta": {
            "jira_key": meta.get("jira_key"),
            "stage": meta.get("stage"),
            "mr_url": meta.get("mr_url"),
            "mr_urls": [meta["mr_url"]] if meta.get("mr_url") else [],
            "started_by": meta.get("started_by"),
            "scratch": meta.get("scratch"),
            **{k: meta[k] for k in ("model", "effort") if meta.get(k)},
        },
    }
    if last.get("limit"):
        out["limit"] = True
    return out


def transcript(record: dict) -> Path | None:
    base = Path(record.get("config_dir") or os.path.expanduser("~/.claude")) / "projects"
    return next(iter(base.glob(f"*/{record['key']}.jsonl")), None)


def _text(content) -> str:
    if isinstance(content, str):
        return content
    parts = [b.get("text", "") for b in content or [] if isinstance(b, dict) and b.get("type") == "text"]
    return "\n".join(p for p in parts if p)


def conversation(
    record: dict, last_n: int, roles: tuple[str, ...], max_chars: int
) -> tuple[list[dict], bool]:
    """The last messages of the transcript as {event_id, role, text, ts}, and whether more were cut."""
    path = transcript(record)
    entries: list[dict] = []
    if path is None:
        return entries, False
    with path.open(errors="replace") as lines:
        for line in lines:
            try:
                event = json.loads(line)
            except ValueError:
                continue
            role = event.get("type") if isinstance(event, dict) else None
            if role not in ("user", "assistant") or event.get("isSidechain"):
                continue
            text = _text((event.get("message") or {}).get("content"))
            if role == "user" and text.strip().startswith("[Request interrupted"):
                role, text = "interrupted", "the turn was interrupted (by the user or by interrupt_session)"
            elif role == "assistant" and text.strip() == "No response requested.":
                continue  # what Claude Code writes after an interrupt; it is not a reply
            if role in roles and text.strip():
                entries.append(
                    {
                        "event_id": event.get("uuid"),
                        "role": role,
                        "text": redact_text(text),
                        "ts": event.get("timestamp"),
                    }
                )
    entries = entries[-max(1, last_n) :]
    kept: list[dict] = []
    used = 0
    for entry in reversed(entries):
        room = max_chars - used
        if room <= 0:
            break
        if len(entry["text"]) > room:
            entry = {**entry, "text": entry["text"][-room:], "cut": True}
        used += len(entry["text"])
        kept.append(entry)
    kept.reverse()
    return kept, len(kept) < len(entries) or any(e.get("cut") for e in kept)
