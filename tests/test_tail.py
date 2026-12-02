"""Tests for reading the recent end of a session's history."""

import pytest
import requests

from cc_tap.tail import CursorStore, read_tail

SID = "session_01KfYqc1hzxuRoQ3rp4b4aGm"
PAGE = 3


class FakeAPI:
    """Events endpoint with after_id / before_id paging, oldest first."""

    def __init__(self, count):
        self.events = []
        self.calls = []
        self.add(count)

    def add(self, count):
        for _ in range(count):
            i = len(self.events)
            self.events.append(
                {"uuid": f"e{i}", "type": "user" if i % 2 else "system", "created_at": f"t{i}"}
            )

    def _index(self, uuid):
        for i, event in enumerate(self.events):
            if event["uuid"] == uuid:
                return i
        response = requests.Response()
        response.status_code = 404
        raise requests.HTTPError(response=response)

    def get_events_page(self, session_id, params=None):
        params = params or {}
        self.calls.append(dict(params))
        if "before_id" in params:
            end = self._index(params["before_id"])
            start = max(0, end - PAGE)
            return {"data": self.events[start:end], "has_more": start > 0}
        start = self._index(params["after_id"]) + 1 if "after_id" in params else 0
        data = self.events[start : start + PAGE]
        return {"data": data, "has_more": start + PAGE < len(self.events)}


@pytest.fixture
def store(tmp_path):
    return CursorStore(tmp_path / "cursors.json")


def uuids(events):
    return [e["uuid"] for e in events]


def test_first_read_walks_to_the_end_and_remembers_position(store):
    api = FakeAPI(10)
    events, info = read_tail(api, store, SID, n=2)
    assert uuids(events)[-2:] == ["e8", "e9"]
    assert info["complete"] is True
    assert info["resumed_from_saved_position"] is False
    assert info["newest_event_at"] == "t9"
    assert store.get(SID) == "e8"


def test_next_read_resumes_from_saved_position(store):
    api = FakeAPI(10)
    read_tail(api, store, SID, n=1)
    api.add(2)
    api.calls.clear()
    events, info = read_tail(api, store, SID, n=1)
    assert api.calls == [{"after_id": "e8"}]
    assert uuids(events) == ["e9", "e10", "e11"]
    assert info["resumed_from_saved_position"] is True
    assert store.get(SID) == "e10"


def test_pages_backwards_until_enough_matching_events(store):
    api = FakeAPI(10)
    read_tail(api, store, SID, n=1)
    events, info = read_tail(api, store, SID, want=lambda e: e["type"] == "user", n=3)
    assert uuids(events) == [f"e{i}" for i in range(3, 10)]
    assert info["back_pages"] == 2


def test_backward_paging_is_capped(store):
    api = FakeAPI(30)
    read_tail(api, store, SID, n=1)
    events, info = read_tail(api, store, SID, want=lambda e: False, n=1, max_back_pages=2)
    assert info["back_pages"] == 2
    assert uuids(events)[0] == "e23"


def test_budget_exhausted_saves_progress_and_next_call_finishes(store):
    api = FakeAPI(40)
    ticks = iter(range(1000))
    events, info = read_tail(api, store, SID, n=1, budget_s=3, keep=5, clock=lambda: next(ticks) * 2)
    assert info["complete"] is False
    assert info["stopped"] == "budget"
    assert uuids(events)[-1] != "e39"
    assert store.get(SID)

    events, info = read_tail(api, store, SID, n=1)
    assert info["complete"] is True
    assert info["resumed_from_saved_position"] is True
    assert uuids(events)[-1] == "e39"


def test_unknown_saved_position_restarts_from_the_beginning(store):
    api = FakeAPI(5)
    store.set(SID, "gone")
    events, info = read_tail(api, store, SID, n=1)
    assert info["complete"] is True
    assert info["resumed_from_saved_position"] is False
    assert uuids(events)[-1] == "e4"


def test_store_keys_ignore_id_prefix(store):
    store.set(SID, "x")
    assert store.get(SID.replace("session_", "cse_")) == "x"
