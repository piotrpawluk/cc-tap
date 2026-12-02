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

from cc_tap import control, model
from cc_tap.redact import redact_text
from cc_tap.tail import state_path

DENY, ASK = "deny", "ask"

_SEGMENT_SPLIT_RE = re.compile(r"&&|\|\||[;|\n]")
_API_PLAY_RE = re.compile(r"jobs/[^/\s]+/play|trigger/pipeline")
_API_MERGE_RE = re.compile(r"merge_requests/[^/\s]+/merge\b")
_MUTATING_RE = re.compile(
    r"(?:-x|--request|--method)[\s=]*(?:post|put|patch|delete)\b"
    r"|\s(?:-d|--data\S*|-f|--field|--raw-field|--form|--input|--json)\b"
)
# glab ci flags that take a value, so the value is not mistaken for the job name.
_GLAB_VALUE_FLAGS = {"-b", "--branch", "-p", "--pipeline-id", "-r", "--repo", "-g", "--group"}


def _normalise(command: str) -> str:
    """Lower-case text without quotes and backslashes, so pro"d"_x and prod_x compare equal."""
    return re.sub(r"\s+", " ", re.sub(r"[\"'`\\]", "", command)).strip().lower()


def _glab_ci_job(segment: str, action: str) -> str | None:
    """The job named in `glab ci <action> …`, or None if none is given."""
    try:
        words = shlex.split(segment)
    except ValueError:
        words = segment.split()
    rest = words[words.index(action) + 1 :] if action in words else []
    skip = False
    for word in rest:
        if skip:
            skip = False
        elif word in _GLAB_VALUE_FLAGS:
            skip = True
        elif not word.startswith("-"):
            return word
    return None


def _decide_segment(segment: str, config: dict) -> tuple[str | None, str]:
    allowed = {j.lower() for j in config["guard_allowed_jobs"]}
    for job in config["guard_production_jobs"]:
        if job.lower() in segment:
            return DENY, (
                f"Blocked by cc-tap: {job} is a production deploy, and only Peter deploys to production. "
                "This applies to this job only; other commands are not affected. Do not look for another "
                "way to run it. Finish what else you can and report that production is ready for Peter."
            )
    if _API_PLAY_RE.search(segment):
        return DENY, (
            "Blocked by cc-tap: starting a job or pipeline through the API hides which environment it "
            f"deploys to. Use 'glab ci trigger <job-name>' instead; allowed jobs: {sorted(allowed)}."
        )
    if re.search(r"\bglab mr merge\b", segment) or _API_MERGE_RE.search(segment):
        return DENY, "Blocked by cc-tap: merging is done by Peter. Report that the merge request is ready."

    match = re.search(r"\bglab ci (trigger|retry|play)\b", segment)
    if match:
        job = _glab_ci_job(segment, match.group(1))
        if job and job in allowed:
            return None, ""
        if job is None or job.isdigit():
            return ASK, (
                f"cc-tap: 'glab ci {match.group(1)}' without a job name (or with a job number) does not show "
                "which environment it deploys to. Check that it is not production before approving."
            )
        return (
            ASK,
            f"cc-tap: '{job}' is not one of the jobs sessions may run on their own ({sorted(allowed)}).",
        )

    calls_gitlab_api = re.search(r"\bglab api\b", segment) or (
        re.search(r"\b(curl|wget|http|https)\b", segment) and ("gitlab" in segment or "/api/v4/" in segment)
    )
    if calls_gitlab_api and _MUTATING_RE.search(f" {segment}"):
        return (
            ASK,
            "cc-tap: this changes something through the GitLab API. Check what it does before approving.",
        )
    return None, ""


def decide(command: str, config: dict) -> tuple[str | None, str]:
    """The decision for a shell command: (deny | ask | None, reason). The strictest part wins."""
    text = _normalise(command)
    # The whole command first: a production job name counts wherever it stands.
    verdict = (
        _decide_segment(text, config)
        if any(j.lower() in text for j in config["guard_production_jobs"])
        else None
    )
    if verdict and verdict[0] == DENY:
        return verdict
    results = [_decide_segment(segment.strip(), config) for segment in _SEGMENT_SPLIT_RE.split(text)]
    for wanted in (DENY, ASK):
        for decision, reason in results:
            if decision == wanted:
                return decision, reason
    return None, ""


def settings(config: dict, guard_command: str) -> dict:
    """Settings for orchestrated sessions: this hook, plus deny rules as a second layer."""
    deny = [f"Bash(*{job}*)" for job in config["guard_production_jobs"]]
    deny += ["Bash(*jobs/*/play*)", "Bash(*trigger/pipeline*)", "Bash(glab mr merge *)"]
    deny += ["Bash(*merge_requests/*/merge*)"]
    hook = {"type": "command", "command": guard_command, "timeout": 10}
    return {"permissions": {"deny": deny}, "hooks": {"PreToolUse": [{"matcher": "Bash", "hooks": [hook]}]}}


def _api_session(local_id: str) -> str:
    """The cc-tap session ID linked to a local Claude Code session, or '' if not linked yet."""
    if not local_id:
        return ""
    try:
        links = json.loads(state_path("links.json").read_text())
    except (OSError, ValueError):
        return ""
    for key, transcript in links.items() if isinstance(links, dict) else []:
        if isinstance(transcript, str) and transcript.endswith(f"/{local_id}.jsonl"):
            return f"session_{key}"
    return ""


def run(stdin_text: str, config: dict) -> str:
    """The hook's stdout for one invocation ('' means no decision)."""
    try:
        payload = json.loads(stdin_text)
    except ValueError:
        return ""
    if not isinstance(payload, dict) or payload.get("tool_name") != "Bash":
        return ""
    command = str((payload.get("tool_input") or {}).get("command") or "")
    decision, reason = decide(command, config)
    if decision is None:
        return ""
    with contextlib.suppress(OSError, ValueError):  # a logging failure must not turn a block into an allow
        local_id = str(payload.get("session_id") or "")
        model.audit("guard", _api_session(local_id), f"local={local_id} {redact_text(command)}", decision)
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
