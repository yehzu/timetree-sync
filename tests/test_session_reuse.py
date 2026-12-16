"""TimeTreeSession signs in only when the saved session does not work."""

import stat

import pytest
import requests

from timetree_sync import timetree as tt


class FakeCalendar:
    """Stands in for TimeTreeCalendar: only the sessions in `alive` are accepted."""

    alive: set[str] = set()
    metadata_calls: list[str] = []

    def __init__(self, session_id):
        self.session_id = session_id

    def get_metadata(self):
        FakeCalendar.metadata_calls.append(self.session_id)
        if self.session_id not in FakeCalendar.alive:
            raise requests.exceptions.HTTPError("Failed to get calendar metadata")
        return [
            {"id": 1, "name": "A", "alias_code": "aaa", "deactivated_at": None},
            {"id": 2, "name": "Old", "alias_code": "old", "deactivated_at": 123},
        ]


@pytest.fixture
def env(tmp_path, monkeypatch):
    logins: list[tuple[str, str]] = []

    def fake_login(email, password):
        logins.append((email, password))
        return "fresh"

    FakeCalendar.alive = {"fresh"}
    FakeCalendar.metadata_calls = []
    monkeypatch.setattr(tt, "SESSION_PATH", tmp_path / "cfg" / "session")
    monkeypatch.setattr(tt, "TimeTreeCalendar", FakeCalendar)
    monkeypatch.setattr(tt, "login", fake_login)
    return logins


def test_first_run_signs_in_and_saves_the_session(env):
    session = tt.TimeTreeSession("me@example.com", "pw")

    assert env == [("me@example.com", "pw")]
    assert tt.SESSION_PATH.read_text().strip() == "fresh"
    assert stat.S_IMODE(tt.SESSION_PATH.stat().st_mode) == 0o600
    assert [c.code for c in session.list_calendars()] == ["aaa"]


def test_second_run_reuses_the_saved_session_without_signing_in(env):
    tt.TimeTreeSession("me@example.com", "pw")
    env.clear()
    FakeCalendar.metadata_calls = []

    session = tt.TimeTreeSession("me@example.com", "pw")

    assert env == []
    assert [c.code for c in session.list_calendars()] == ["aaa"]
    # the liveness check doubles as the metadata fetch: one request, not two
    assert FakeCalendar.metadata_calls == ["fresh"]


def test_dead_saved_session_is_dropped_and_replaced(env):
    tt.SESSION_PATH.parent.mkdir(parents=True)
    tt.SESSION_PATH.write_text("stale\n")

    session = tt.TimeTreeSession("me@example.com", "pw")

    assert env == [("me@example.com", "pw")]
    assert tt.SESSION_PATH.read_text().strip() == "fresh"
    assert [c.code for c in session.list_calendars()] == ["aaa"]


def test_failed_sign_in_leaves_no_session_file(env, monkeypatch):
    tt.SESSION_PATH.parent.mkdir(parents=True)
    tt.SESSION_PATH.write_text("stale\n")

    def refused(email, password):
        raise tt._auth.AuthenticationError("Login failed")

    monkeypatch.setattr(tt, "login", refused)

    with pytest.raises(tt._auth.AuthenticationError):
        tt.TimeTreeSession("me@example.com", "pw")
    assert not tt.SESSION_PATH.exists()
