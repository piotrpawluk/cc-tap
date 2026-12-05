"""A small Jira command for worker sessions: read an issue, comment, label, change status.

Sessions need one way into Jira that is always there and needs no approval each time.
An allow rule for a bare `curl` with a token would allow far too much, so the rule names
this program instead: it can do the four things above and nothing else, and the token
never appears on a command line or in a transcript.

Credentials come from JIRA_USERNAME and JIRA_API_TOKEN: from the environment, or, in a
session started without the user's shell profile, from that profile.
"""

import argparse
import json
import os
import subprocess
import sys
from pathlib import Path

import requests

from cc_tap import control, model
from cc_tap.redact import redact_text

USER_ENV, TOKEN_ENV = "JIRA_USERNAME", "JIRA_API_TOKEN"
TIMEOUT_S = 30


class JiraError(Exception):
    pass


def credentials() -> tuple[str, str]:
    user, token = os.environ.get(USER_ENV, ""), os.environ.get(TOKEN_ENV, "")
    if not (user and token):
        # A background session does not inherit the variables an interactive shell sets.
        script = f'source ~/.zshrc >/dev/null 2>&1; printf "%s\\n%s" "${USER_ENV}" "${TOKEN_ENV}"'
        try:
            done = subprocess.run(
                ["zsh", "-c", script], capture_output=True, text=True, timeout=20, check=False
            )
            user, _, token = done.stdout.partition("\n")
        except (OSError, subprocess.SubprocessError):
            user, token = "", ""
    if not (user.strip() and token.strip()):
        raise JiraError(f"{USER_ENV} and {TOKEN_ENV} are not set, in the environment or in ~/.zshrc")
    return user.strip(), token.strip()


class Jira:
    def __init__(self, base_url: str, auth: tuple[str, str], session=None):
        self.base = base_url.rstrip("/") + "/rest/api/2"
        self.auth = auth
        self.http = session or requests.Session()

    def call(self, method: str, path: str, body: dict | None = None) -> dict:
        try:
            response = self.http.request(
                method, self.base + path, json=body, auth=self.auth, timeout=TIMEOUT_S
            )
        except requests.RequestException as e:
            raise JiraError(f"Jira could not be reached: {e}") from e
        if response.status_code >= 400:
            raise JiraError(f"Jira answered {response.status_code}: {redact_text(response.text[:400])}")
        return response.json() if response.content else {}

    def get(self, key: str) -> dict:
        issue = self.call("GET", f"/issue/{key}?fields=summary,status,labels,assignee,issuetype")
        fields = issue.get("fields") or {}
        return {
            "key": issue.get("key", key),
            "summary": fields.get("summary"),
            "type": (fields.get("issuetype") or {}).get("name"),
            "status": (fields.get("status") or {}).get("name"),
            "assignee": (fields.get("assignee") or {}).get("displayName"),
            "labels": fields.get("labels") or [],
            "transitions": [t["name"] for t in self.transitions(key)],
        }

    def transitions(self, key: str) -> list[dict]:
        found = self.call("GET", f"/issue/{key}/transitions?expand=transitions.fields")
        return found.get("transitions") or []

    def comment(self, key: str, text: str) -> dict:
        made = self.call("POST", f"/issue/{key}/comment", {"body": text})
        return {"key": key, "comment_id": made.get("id")}

    def label(self, key: str, add: list[str], remove: list[str]) -> dict:
        changes = [{"add": name} for name in add] + [{"remove": name} for name in remove]
        self.call("PUT", f"/issue/{key}", {"update": {"labels": changes}})
        return {"key": key, "added": add, "removed": remove}

    def transition(self, key: str, to: str, fields: dict[str, str], comment: str) -> dict:
        offered = self.transitions(key)
        chosen = next(
            (
                t
                for t in offered
                if to.lower() in (t["name"].lower(), (t.get("to") or {}).get("name", "").lower())
            ),
            None,
        )
        if chosen is None:
            raise JiraError(f"No transition to '{to}' from here. Available: {[t['name'] for t in offered]}")
        known = chosen.get("fields") or {}
        body: dict = {"transition": {"id": chosen["id"]}}
        if fields:
            body["fields"] = {}
            for name, value in fields.items():
                field_id = next(
                    (
                        fid
                        for fid, f in known.items()
                        if name.lower() in (fid.lower(), str(f.get("name")).lower())
                    ),
                    None,
                )
                if field_id is None:
                    names = [f.get("name") for f in known.values()]
                    raise JiraError(f"This transition has no field '{name}'. Its fields: {names}")
                body["fields"][field_id] = _field_value(known[field_id].get("schema") or {}, value)
        missing = [
            f.get("name")
            for fid, f in known.items()
            if f.get("required") and not f.get("hasDefaultValue") and fid not in body.get("fields", {})
        ]
        if missing:
            raise JiraError(
                f"This transition requires fields: {missing}. Pass them with --field 'Name=value'."
            )
        if comment:
            body["update"] = {"comment": [{"add": {"body": comment}}]}
        self.call("POST", f"/issue/{key}/transitions", body)
        return {"key": key, "transition": chosen["name"], "status": (chosen.get("to") or {}).get("name")}


def _field_value(schema: dict, value: str):
    """A field value in the shape its type takes: options by name, lists split at commas."""
    kind, items = schema.get("type"), schema.get("items")
    if kind == "option":
        return {"value": value}
    if kind == "array":
        parts = [part.strip() for part in value.split(",") if part.strip()]
        return [{"value": part} for part in parts] if items == "option" else parts
    if kind == "number":
        return float(value)
    return value


def _text(args) -> str:
    if getattr(args, "file", ""):
        return Path(args.file).expanduser().read_text().strip()
    return (getattr(args, "text", "") or "").strip()


def run(argv: list[str], config: dict, session=None) -> dict:
    parser = argparse.ArgumentParser(prog="cc_tap_jira", description=__doc__.split("\n")[0])
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("get", help="summary, status, labels and available transitions").add_argument("key")
    comment = sub.add_parser("comment", help="add a comment (wiki markup)")
    comment.add_argument("key")
    comment.add_argument("--file", default="", help="read the text from this file")
    comment.add_argument("--text", default="")
    label = sub.add_parser("label", help="add or remove labels")
    label.add_argument("key")
    label.add_argument("--add", action="append", default=[])
    label.add_argument("--remove", action="append", default=[])
    move = sub.add_parser("transition", help="change the status")
    move.add_argument("key")
    move.add_argument("to", help="name of the transition or of the target status")
    move.add_argument("--field", action="append", default=[], help="'Name=value', repeatable")
    move.add_argument("--file", default="", help="comment to add, read from this file")
    move.add_argument("--text", default="", help="comment to add")
    args = parser.parse_args(argv)

    base = str(config.get("jira_base_url") or "")
    if not base:
        raise JiraError("jira_base_url is not set in ~/.cc-tap/config.json")
    jira = Jira(base, credentials(), session)
    key = args.key.upper()
    if args.command == "get":
        return jira.get(key)
    if args.command == "comment":
        text = _text(args)
        if not text:
            raise JiraError("the comment is empty: pass --file or --text")
        out = jira.comment(key, text)
    elif args.command == "label":
        if not (args.add or args.remove):
            raise JiraError("nothing to do: pass --add or --remove")
        out = jira.label(key, args.add, args.remove)
    else:
        pairs = dict(pair.split("=", 1) for pair in args.field if "=" in pair)
        out = jira.transition(key, args.to, pairs, _text(args))
    model.audit("jira", "", f"{args.command} {key}", json.dumps(out, ensure_ascii=False)[:200])
    return out


def main() -> None:
    try:
        out = run(sys.argv[1:], control.load_config())
    except (JiraError, OSError) as e:
        print(json.dumps({"error": str(e)}, ensure_ascii=False))
        sys.exit(1)
    print(json.dumps(out, ensure_ascii=False, separators=(",", ":")))


if __name__ == "__main__":
    main()
