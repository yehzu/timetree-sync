"""TimeTree session — wraps the unofficial web API exposed by timetree-exporter."""

from __future__ import annotations

import logging
from dataclasses import dataclass

from timetree_exporter.api.auth import login
from timetree_exporter.api.calendar import TimeTreeCalendar
from timetree_exporter.event import (
    TimeTreeEvent,
    TimeTreeEventCategory,
    TimeTreeEventType,
)

logger = logging.getLogger(__name__)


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
        session_id = login(email, password)
        if not session_id:
            raise RuntimeError("TimeTree login returned no session id.")
        self._api = TimeTreeCalendar(session_id)
        self._metadata_cache: list[dict] | None = None

    def _metadata(self) -> list[dict]:
        if self._metadata_cache is None:
            self._metadata_cache = [
                m for m in self._api.get_metadata() if m.get("deactivated_at") is None
            ]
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
