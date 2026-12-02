"""Tests for linking API sessions to local transcripts."""

import json
import os

import pytest
import requests

from cc_tap import local
from cc_tap.local import LinkStore, find_transcript, local_info, read_local_info
from cc_tap.tail import CursorStore

SID = "session_01KfYqc1hzxuRoQ3rp4b4aGm"
LOCAL_ID = "8180b87d-6e7b-4579-b302-6b5ad7e766eb"
ENCODED = "-Users-me-workspace-infra"


def line(uuid, cwd="/Users/me/workspace/infra", branch="main"):
    return json.dumps(
        {"type": "assistant", "uuid": uuid, "cwd": cwd, "gitBranch": branch, "sessionId": LOCAL_ID}
    )


def write(root, encoded, name, lines, mtime=None):
    path = root / encoded / f"{name}.jsonl"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("\n".join(lines) + "\n")
    if mtime:
        os.utime(path, (mtime, mtime))
    return path


@pytest.fixture
def root(tmp_path):
    projects = tmp_path / "projects"
    write(
        projects, "-Users-me-workspace-fb", "aaaaaaaa-0000-0000-0000-000000000000", [line("other-1", "/x/fb")]
    )
    return projects


def test_finds_transcript_by_event_id(root):
    target = write(root, ENCODED, LOCAL_ID, [line("ev-1"), line("ev-2")])
    assert find_transcript(["nope", "ev-2"], root=root) == (target, "event_id")


TASK_PATH = f'"output_file": "/private/tmp/claude-501/{ENCODED}/{LOCAL_ID}/tasks/b1.output"'


def test_task_path_counts_when_the_file_also_holds_an_event_id(root):
    target = write(root, ENCODED, LOCAL_ID, [line("ev-1")])
    assert find_transcript(["ev-1"], TASK_PATH, root=root) == (target, "task_path")


def test_event_id_match_wins_over_a_task_path_from_replayed_history(root):
    write(root, ENCODED, LOCAL_ID, [line("someone-else")])
    own = write(root, ENCODED, "bbbbbbbb-0000-0000-0000-000000000000", [line("ev-1")])
    assert find_transcript(["ev-1"], TASK_PATH, root=root) == (own, "event_id")


def test_task_path_alone_is_reported_as_unverified(root):
    target = write(root, ENCODED, LOCAL_ID, [line("someone-else")])
    assert find_transcript(["ev-1"], TASK_PATH, root=root) == (target, "task_path_unverified")


def test_transcripts_older_than_the_session_are_skipped(root):
    write(root, ENCODED, LOCAL_ID, [line("ev-1")], mtime=1_000)
    assert find_transcript(["ev-1"], root=root, not_before=2_000) == (None, "not_found")
    assert find_transcript(["ev-1"], root=root, not_before=500)[1] == "event_id"


def test_event_id_in_the_middle_of_a_large_file_needs_the_full_scan(root, monkeypatch):
    monkeypatch.setattr(local, "EDGE_BYTES", 64)
    filler = [line(f"filler-{i}") for i in range(20)]
    target = write(root, ENCODED, LOCAL_ID, [*filler, line("ev-mid"), *filler])
    assert find_transcript(["ev-mid"], root=root) == (target, "event_id_full_scan")


def test_full_scan_respects_its_time_budget(root, monkeypatch):
    monkeypatch.setattr(local, "EDGE_BYTES", 64)
    filler = [line(f"filler-{i}") for i in range(20)]
    write(root, ENCODED, LOCAL_ID, [*filler, line("ev-mid"), *filler])
    ticks = iter(range(100))
    assert find_transcript(["ev-mid"], root=root, budget_s=0, clock=lambda: next(ticks)) == (
        None,
        "search_timed_out",
    )


def test_unknown_event_is_not_found(root):
    assert find_transcript(["missing"], root=root) == (None, "not_found")


def test_reads_latest_cwd_and_branch(root):
    path = write(
        root, ENCODED, LOCAL_ID, [line("a", branch="main"), line("b", branch="feature/PC-866"), "{broken"]
    )
    info = read_local_info(path)
    assert info["cwd"] == "/Users/me/workspace/infra"
    assert info["branch"] == "feature/PC-866"
    assert info["local_session_id"] == LOCAL_ID
    assert info["worktree"] is None


def test_detects_a_git_worktree(root, tmp_path):
    worktree = tmp_path / "wt"
    worktree.mkdir()
    (worktree / ".git").write_text("gitdir: /repo/.git/worktrees/wt\n")
    path = write(root, ENCODED, LOCAL_ID, [line("a", cwd=str(worktree))])
    assert read_local_info(path)["worktree"] == str(worktree)


class OnePage:
    def __init__(self, uuids):
        self.uuids = uuids
        self.calls = 0

    def get_events_page(self, session_id, params=None):
        self.calls += 1
        return {"data": [{"uuid": u, "type": "user"} for u in self.uuids]}


def test_local_info_links_once_and_then_uses_the_saved_link(root, tmp_path):
    target = write(root, ENCODED, LOCAL_ID, [line("ev-1", branch="docs/plan")])
    links, cursors = LinkStore(tmp_path / "links.json"), CursorStore(tmp_path / "cursors.json")
    api = OnePage(["ev-1"])

    first = local_info(api, SID, links, cursors, root)
    assert first["linked_by"] == "event_id"
    assert first["branch"] == "docs/plan"
    assert first["transcript"] == str(target)

    second = local_info(api, SID, links, cursors, root)
    assert second["linked_by"] == "saved"
    assert second["cwd"] == "/Users/me/workspace/infra"
    assert api.calls == 1


def test_local_info_uses_the_saved_cursor_when_early_events_are_gone(root, tmp_path):
    write(root, ENCODED, LOCAL_ID, [line("recent")])
    links, cursors = LinkStore(tmp_path / "links.json"), CursorStore(tmp_path / "cursors.json")
    cursors.set(SID, "recent")
    assert local_info(OnePage(["rotated-away"]), SID, links, cursors, root)["linked_by"] == "event_id"


def test_local_info_reports_when_nothing_matches(root, tmp_path):
    links, cursors = LinkStore(tmp_path / "links.json"), CursorStore(tmp_path / "cursors.json")
    info = local_info(OnePage(["missing"]), SID, links, cursors, root)
    assert info == {
        "cwd": None,
        "branch": None,
        "worktree": None,
        "transcript": None,
        "linked_by": "not_found",
    }


def test_unverified_link_is_not_saved(root, tmp_path):
    write(root, ENCODED, LOCAL_ID, [line("someone-else")])
    links, cursors = LinkStore(tmp_path / "links.json"), CursorStore(tmp_path / "cursors.json")

    class Page:
        def get_events_page(self, session_id, params=None):
            return {
                "data": [{"uuid": "ev-1", "output_file": f"/tmp/claude-501/{ENCODED}/{LOCAL_ID}/tasks/x"}]
            }

    assert local_info(Page(), SID, links, cursors, root)["linked_by"] == "task_path_unverified"
    assert links.get(SID) == ""


class Pages:
    """Events endpoint returning a fixed first page per session."""

    def __init__(self, pages):
        self.pages = pages
        self.calls = []

    def get_events_page(self, session_id, params=None):
        self.calls.append(session_id)
        return {"data": [{"uuid": u, "type": "user"} for u in self.pages[session_id]]}


def uuid_line(uuid, cwd, branch="main"):
    return json.dumps({"type": "user", "uuid": uuid, "cwd": cwd, "gitBranch": branch}, separators=(",", ":"))


U1 = "11111111-1111-1111-1111-111111111111"
U2 = "22222222-2222-2222-2222-222222222222"
U3 = "33333333-3333-3333-3333-333333333333"


@pytest.fixture
def stores(tmp_path):
    return LinkStore(tmp_path / "links.json"), CursorStore(tmp_path / "cursors.json")


def test_link_many_links_several_sessions_in_one_pass(root, stores):
    write(root, ENCODED, "t1", [uuid_line(U1, "/w/infra", "a")])
    write(root, "-w-fb", "t2", [uuid_line(U2, "/w/fb", "b")])
    sessions = [{"id": "session_A"}, {"id": "session_B"}, {"id": "session_C"}]
    api = Pages({"session_A": [U1], "session_B": [U2], "session_C": [U3]})

    result, pending = local.link_many(api, sessions, *stores, root)
    assert pending == 0
    assert result["session_A"]["cwd"] == "/w/infra"
    assert result["session_B"]["branch"] == "b"
    assert "session_C" not in result

    api.calls.clear()
    again, pending = local.link_many(api, sessions, *stores, root)
    assert api.calls == []
    assert again["session_A"]["linked_by"] == "saved"
    assert pending == 0


def test_link_many_shares_one_transcript_between_sessions(root, stores):
    write(root, ENCODED, "t1", [uuid_line(U1, "/w/infra"), uuid_line(U2, "/w/infra")])
    api = Pages({"session_A": [U1], "session_B": [U2]})
    result, _ = local.link_many(api, [{"id": "session_A"}, {"id": "session_B"}], *stores, root)
    assert result["session_A"]["transcript"] == result["session_B"]["transcript"]


def test_link_many_leaves_the_rest_for_the_next_call_when_out_of_time(root, stores):
    write(root, ENCODED, "t1", [uuid_line(U1, "/w/infra")])
    write(root, "-w-fb", "t2", [uuid_line(U2, "/w/fb")])
    sessions = [{"id": "session_A"}, {"id": "session_B"}]
    api = Pages({"session_A": [U1], "session_B": [U2]})
    ticks = iter(range(1000))

    result, pending = local.link_many(api, sessions, *stores, root, api_budget_s=1, clock=lambda: next(ticks))
    assert list(result) == ["session_A"]
    assert pending == 1

    result, pending = local.link_many(api, sessions, *stores, root)
    assert set(result) == {"session_A", "session_B"}
    assert pending == 0


def test_link_many_gives_up_on_sessions_whose_events_cannot_be_read(root, stores):
    write(root, ENCODED, "t1", [uuid_line(U1, "/w/infra")])

    class Flaky(Pages):
        def get_events_page(self, session_id, params=None):
            if session_id == "session_B":
                self.calls.append(session_id)
                response = requests.Response()
                response.status_code = 404
                raise requests.HTTPError(response=response)
            return super().get_events_page(session_id, params)

    api = Flaky({"session_A": [U1]})
    sessions = [{"id": "session_A"}, {"id": "session_B"}]
    result, pending = local.link_many(api, sessions, *stores, root)
    assert list(result) == ["session_A"]
    assert pending == 0

    api.calls.clear()
    assert local.link_many(api, sessions, *stores, root)[1] == 0
    assert api.calls == []


def make_repo(path, branch="main"):
    (path / ".git").mkdir(parents=True)
    (path / ".git" / "HEAD").write_text(f"ref: refs/heads/{branch}\n")
    return path


def make_worktree(main, path, branch):
    admin = main / ".git" / "worktrees" / path.name
    admin.mkdir(parents=True)
    (admin / "HEAD").write_text(f"ref: refs/heads/{branch}\n")
    path.mkdir(parents=True)
    (path / ".git").write_text(f"gitdir: {admin}\n")
    return path


def bash(command):
    block = {"type": "tool_use", "name": "Bash", "input": {"command": command}}
    return {"type": "assistant", "message": {"content": [block]}}


def edit(file_path):
    block = {"type": "tool_use", "name": "Edit", "input": {"file_path": file_path}}
    return {"type": "assistant", "message": {"content": [block]}}


def test_git_info_for_a_checkout_a_worktree_and_a_plain_folder(tmp_path):
    main = make_repo(tmp_path / "brainstorm", "main")
    linked = make_worktree(main, main / ".worktrees" / "PC-1001", "fix/PC-1001")
    (main / "app").mkdir()
    assert local.git_info(str(main / "app")) == {"path": str(main), "branch": "main", "worktree": False}
    assert local.git_info(str(linked)) == {"path": str(linked), "branch": "fix/PC-1001", "worktree": True}
    assert local.git_info(str(tmp_path)) is None
    (main / ".git" / "HEAD").write_text("8001e31aa\n")
    assert local.git_info(str(main))["branch"] == "HEAD"


def test_session_in_an_umbrella_folder_reports_the_repository_it_edits(root, tmp_path):
    infra = make_repo(tmp_path / "infra", "docs/plan")
    brainstorm = make_repo(tmp_path / "infra" / "brainstorm", "main")
    linked = make_worktree(brainstorm, brainstorm / ".worktrees" / "PC-1001", "fix/PC-1001")
    lines = [
        {"type": "user", "cwd": str(infra), "gitBranch": "docs/plan"},
        bash(f"cd {brainstorm} && git fetch origin"),
        edit(str(linked / "app" / "chat.py")),
        bash(f"cd {brainstorm} && glab ci status"),
    ]
    path = write(root, ENCODED, LOCAL_ID, [json.dumps(entry) for entry in lines])
    info = read_local_info(path)
    assert info["cwd"] == str(infra)
    assert info["repo"] == str(linked)
    assert info["branch"] == "fix/PC-1001"
    assert info["worktree"] == str(linked)
    assert [(r["path"], r["branch"], r["worktree"], r["edited"]) for r in info["repos"]] == [
        (str(linked), "fix/PC-1001", True, True),
        (str(brainstorm), "main", False, False),
        (str(infra), "docs/plan", False, False),
    ]


def test_session_that_only_reads_reports_the_repository_it_last_used(root, tmp_path):
    infra = make_repo(tmp_path / "infra", "docs/plan")
    brainstorm = make_repo(tmp_path / "infra" / "brainstorm", "main")
    lines = [{"type": "user", "cwd": str(infra)}, bash(f'cd "{brainstorm}" && git log -3')]
    info = read_local_info(write(root, ENCODED, LOCAL_ID, [json.dumps(entry) for entry in lines]))
    assert info["repo"] == str(brainstorm)
    assert info["branch"] == "main"
    assert info["worktree"] is None


def test_edited_worktree_wins_over_an_edited_umbrella_folder(root, tmp_path):
    infra = make_repo(tmp_path / "infra", "docs/plan")
    brainstorm = make_repo(tmp_path / "infra" / "brainstorm", "main")
    linked = make_worktree(brainstorm, brainstorm / ".worktrees" / "PC-1001", "PC-1001-rx-notice")
    lines = [
        {"type": "user", "cwd": str(infra)},
        edit(str(linked / "app" / "chat.py")),
        edit(str(infra / "docs" / "notes.md")),
        {"type": "user", "cwd": str(infra)},
    ]
    info = read_local_info(write(root, ENCODED, LOCAL_ID, [json.dumps(entry) for entry in lines]))
    assert [r["path"] for r in info["repos"]] == [str(infra), str(linked)]
    assert info["repo"] == str(linked)
    assert info["branch"] == "PC-1001-rx-notice"
    assert info["worktree"] == str(linked)


def test_primary_repo_follows_the_published_branch():
    repos = [
        {"path": "/w/infra", "branch": "docs/plan", "worktree": False, "edited": True},
        {"path": "/w/brainstorm", "branch": "PC-1001-rx-notice", "worktree": False, "edited": False},
    ]
    assert local.primary_repo(repos, "PC-1001-rx-notice")["path"] == "/w/brainstorm"
    assert local.primary_repo(repos)["path"] == "/w/infra"
    assert local.primary_repo([]) is None
