"""TimeTree session — wraps the unofficial web API exposed by timetree-exporter."""

from __future__ import annotations

import logging
import os
import uuid
from dataclasses import dataclass
from pathlib import Path

import requests
from timetree_exporter.api import auth as _auth
from timetree_exporter.api.const import API_BASEURI, API_USER_AGENT
from timetree_exporter.api.calendar import TimeTreeCalendar
from timetree_exporter.event import (
    TimeTreeEvent,
    TimeTreeEventCategory,
    TimeTreeEventType,
)

logger = logging.getLogger(__name__)


DEVICE_ID_PATH = Path(
    os.environ.get("TIMETREE_DEVICE_ID_PATH", "~/.config/timetree-sync/device-id")
).expanduser()


def _device_id() -> str:
    """One device id per machine, kept on disk.

    timetree-exporter's login() sends a fresh random uuid on every call, so each
    15-minute run signs in as a new device and TimeTree emails a "new sign-in"
    notice every time. Reusing one id makes every run the same device.
    """
    try:
        existing = DEVICE_ID_PATH.read_text().strip()
        if existing:
            return existing
    except FileNotFoundError:
        pass
    new_id = uuid.uuid4().hex
    DEVICE_ID_PATH.parent.mkdir(parents=True, exist_ok=True)
    DEVICE_ID_PATH.write_text(new_id + "\n")
    return new_id


SESSION_PATH = Path(
    os.environ.get("TIMETREE_SESSION_PATH", "~/.config/timetree-sync/session")
).expanduser()


def _load_session() -> str | None:
    """The session id saved by an earlier run, if there is one."""
    try:
        return SESSION_PATH.read_text().strip() or None
    except OSError:
        return None


def _save_session(session_id: str) -> None:
    """Keep the session id for the next run. It is a credential: owner-only."""
    SESSION_PATH.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(SESSION_PATH, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        f.write(session_id + "\n")
    os.chmod(SESSION_PATH, 0o600)


def _forget_session() -> None:
    try:
        SESSION_PATH.unlink()
    except FileNotFoundError:
        pass


def login(email: str, password: str) -> str | None:
    """Same request as timetree_exporter.api.auth.login, with a stable device id."""
    response = requests.put(
        f"{API_BASEURI}/auth/email/signin",
        json={"uid": email, "password": password, "uuid": _device_id()},
        headers={"Content-Type": "application/json", "X-Timetreea": API_USER_AGENT},
        timeout=10,
    )
    if response.status_code != 200:
        logger.error("Login failed: %s", response.text)
        code = _auth._extract_error_code(response)
        if code == -702:
            raise _auth.InvalidCredentialsError("Wrong email or password")
        if code == -495:
            raise _auth.RateLimitAuthenticationError("Rate limited, please try again later")
        raise _auth.AuthenticationError("Login failed")
    return response.cookies.get("_session_id")


@dataclass
class CalendarInfo:
    id: int
    name: str
    code: str


@dataclass
class FetchResult:
    calendar: CalendarInfo
    events: list[TimeTreeEvent]
    labels: dict[int, dict]


class TimeTreeSession:
    """One TimeTree login, reusable for multiple calendar fetches."""

    def __init__(self, email: str, password: str):
        """Reuse the saved session when it still works; sign in only when it does not.

        Signing in on every 15-minute run is about 96 sign-ins a day, and TimeTree
        has answered that with multi-day login refusals (error -496). A saved
        session is tried first, and one metadata request tells whether it is alive.
        """
        self._metadata_cache: list[dict] | None = None
        saved = _load_session()
        if saved:
            api = TimeTreeCalendar(saved)
            try:
                self._metadata_cache = self._active(api.get_metadata())
                self._api = api
                logger.info("TimeTree: reused saved session")
                return
            except requests.exceptions.HTTPError:
                logger.info("TimeTree: saved session no longer works, signing in")
                _forget_session()

        session_id = login(email, password)
        if not session_id:
            raise RuntimeError("TimeTree login returned no session id.")
        _save_session(session_id)
        self._api = TimeTreeCalendar(session_id)

    @staticmethod
    def _active(meta: list[dict]) -> list[dict]:
        return [m for m in meta if m.get("deactivated_at") is None]

    def _metadata(self) -> list[dict]:
        if self._metadata_cache is None:
            self._metadata_cache = self._active(self._api.get_metadata())
        return self._metadata_cache

    def list_calendars(self) -> list[CalendarInfo]:
        """All active calendars on this TimeTree account."""
        return [
            CalendarInfo(
                id=m["id"],
                name=m.get("name") or "Unnamed",
                code=m.get("alias_code") or "",
            )
            for m in self._metadata()
        ]

    def _resolve(self, code: str) -> dict:
        meta = self._metadata()
        if not meta:
            raise RuntimeError("No active TimeTree calendars on this account.")

        if code:
            match = next((m for m in meta if m.get("alias_code") == code), None)
            if match is None:
                available = ", ".join(m.get("alias_code") or "?" for m in meta)
                raise RuntimeError(
                    f"TimeTree calendar code {code!r} not found. Available codes: {available}"
                )
            return match

        if len(meta) > 1:
            available = ", ".join(
                f"{m.get('name') or 'Unnamed'} ({m.get('alias_code')})" for m in meta
            )
            raise RuntimeError(
                "Multiple TimeTree calendars on this account; specify a code. "
                f"Available: {available}"
            )
        return meta[0]

    def fetch(self, code: str) -> FetchResult:
        """Fetch syncable events for one calendar, identified by its alias_code."""
        metadata = self._resolve(code)
        cal_id = metadata["id"]
        cal_name = metadata.get("name") or "Unnamed"
        cal_code = metadata.get("alias_code") or ""

        raw_events = self._api.get_events(cal_id, cal_name)
        labels = self._api.get_labels(cal_id) or {}

        parsed: list[TimeTreeEvent] = []
        skipped_birthday = skipped_memo = exception_count = 0
        for raw in raw_events:
            ev = TimeTreeEvent.from_dict(raw)
            if ev.event_type == TimeTreeEventType.BIRTHDAY:
                skipped_birthday += 1
                continue
            if ev.category == TimeTreeEventCategory.MEMO:
                skipped_memo += 1
                continue
            if ev.parent_id:
                # Recurrence override — TimeTree doesn't expose enough metadata to
                # reconstruct a proper Google RECURRENCE-ID override, so we sync it
                # as a standalone event (the master series may also display the
                # original instance unless TimeTree added an EXDATE).
                exception_count += 1
            parsed.append(ev)

        logger.info(
            "TimeTree fetch: calendar=%s code=%s events=%d "
            "(skipped birthday=%d memo=%d, recurrence-overrides synced as standalone=%d)",
            cal_name,
            cal_code,
            len(parsed),
            skipped_birthday,
            skipped_memo,
            exception_count,
        )

        return FetchResult(
            calendar=CalendarInfo(id=cal_id, name=cal_name, code=cal_code),
            events=parsed,
            labels=labels,
        )
