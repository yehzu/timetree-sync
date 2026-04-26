"""Google Calendar adapter — OAuth + dedicated-calendar CRUD with batching/retries."""

from __future__ import annotations

import logging
import random
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable

from google.auth.transport.requests import Request
from google.oauth2.credentials import Credentials
from google_auth_oauthlib.flow import InstalledAppFlow
from googleapiclient.discovery import build
from googleapiclient.errors import HttpError

logger = logging.getLogger(__name__)

SCOPES = ["https://www.googleapis.com/auth/calendar"]

# Marker stored in extendedProperties.private so we can list "our" events
# without touching anything else in the calendar.
SOURCE_MARKER = "timetree"

# Google Calendar API: max 50 calls per BatchHttpRequest.
_BATCH_SIZE = 50

# HTTP statuses we treat as transient and worth retrying.
_TRANSIENT_STATUSES = {408, 429, 500, 502, 503, 504}


def load_credentials(credentials_path: Path, token_path: Path) -> Credentials:
    creds: Credentials | None = None
    if token_path.exists():
        creds = Credentials.from_authorized_user_file(str(token_path), SCOPES)

    if creds and creds.valid:
        return creds

    if creds and creds.expired and creds.refresh_token:
        creds.refresh(Request())
        token_path.write_text(creds.to_json())
        return creds

    if not credentials_path.exists():
        raise RuntimeError(
            f"Google OAuth client file not found at {credentials_path}. "
            "Download an OAuth Desktop client from Google Cloud Console "
            "(APIs & Services → Credentials) and save it there."
        )

    flow = InstalledAppFlow.from_client_secrets_file(str(credentials_path), SCOPES)
    creds = flow.run_local_server(port=0)
    token_path.write_text(creds.to_json())
    return creds


def _is_transient(exc: BaseException) -> bool:
    if isinstance(exc, HttpError):
        return exc.resp.status in _TRANSIENT_STATUSES
    return isinstance(exc, (ConnectionResetError, ConnectionError, TimeoutError, OSError))


def with_retry(
    fn: Callable[[], Any],
    *,
    max_attempts: int = 5,
    base_delay: float = 1.0,
    max_delay: float = 30.0,
    label: str = "request",
) -> Any:
    """Run `fn` with exponential backoff on transient errors."""
    last: BaseException | None = None
    for attempt in range(max_attempts):
        try:
            return fn()
        except Exception as exc:
            last = exc
            if not _is_transient(exc) or attempt == max_attempts - 1:
                raise
            delay = min(max_delay, base_delay * (2**attempt)) + random.uniform(0, base_delay)
            logger.warning(
                "%s transient error (%s); retrying in %.1fs (attempt %d/%d)",
                label,
                type(exc).__name__,
                delay,
                attempt + 1,
                max_attempts,
            )
            time.sleep(delay)
    if last is not None:
        raise last
    raise RuntimeError("with_retry: unreachable")


@dataclass
class Op:
    """A single deferred Google Calendar operation, suitable for batching."""

    kind: str  # "insert" | "update" | "patch" | "delete"
    body: dict[str, Any] | None = None
    event_id: str | None = None
    tag: Any = None  # caller-provided handle (e.g. TimeTree UUID, event title)


@dataclass
class OpResult:
    op: Op
    response: dict[str, Any] | None
    exception: BaseException | None


class GoogleCalendarClient:
    def __init__(self, creds: Credentials):
        self.service = build("calendar", "v3", credentials=creds, cache_discovery=False)
        self._event_colors: dict[str, str] | None = None

    # ---------- color palette ----------------------------------------------

    def get_event_colors(self) -> dict[str, str]:
        """Return Google's event color palette as {colorId: '#rrggbb'}. Cached."""
        if self._event_colors is None:
            resp = with_retry(
                lambda: self.service.colors().get().execute(), label="colors.get"
            )
            self._event_colors = {
                cid: info.get("background", "")
                for cid, info in (resp.get("event") or {}).items()
                if info.get("background")
            }
        return self._event_colors

    # ---------- calendars --------------------------------------------------

    def find_or_create_calendar(self, name: str, timezone: str = "UTC") -> str:
        page_token = None
        while True:
            resp = with_retry(
                lambda: self.service.calendarList().list(pageToken=page_token).execute(),
                label="calendarList.list",
            )
            for entry in resp.get("items", []):
                if entry.get("summary") == name:
                    return entry["id"]
            page_token = resp.get("nextPageToken")
            if not page_token:
                break

        body = {"summary": name, "timeZone": timezone, "description": "Synced from TimeTree."}
        created = with_retry(
            lambda: self.service.calendars().insert(body=body).execute(),
            label="calendars.insert",
        )
        logger.info("Created Google Calendar %r (id=%s)", name, created["id"])
        return created["id"]

    # ---------- events listing --------------------------------------------

    def list_synced_events(self, calendar_id: str) -> dict[str, dict[str, Any]]:
        """Return synced events keyed by TimeTree UUID."""
        results: dict[str, dict[str, Any]] = {}
        page_token = None
        while True:
            resp = with_retry(
                lambda: self.service.events()
                .list(
                    calendarId=calendar_id,
                    privateExtendedProperty=f"source={SOURCE_MARKER}",
                    showDeleted=False,
                    singleEvents=False,
                    maxResults=2500,
                    pageToken=page_token,
                )
                .execute(),
                label="events.list",
            )
            for ev in resp.get("items", []):
                props = (ev.get("extendedProperties") or {}).get("private") or {}
                tt_uuid = props.get("timetree_uuid")
                if tt_uuid:
                    results[tt_uuid] = ev
            page_token = resp.get("nextPageToken")
            if not page_token:
                break
        return results

    # ---------- batched ops -----------------------------------------------

    def batch_apply(self, calendar_id: str, ops: list[Op]) -> list[OpResult]:
        """Apply many operations in batches of 50 with retries.

        Per-operation results (success or exception) are returned in order.
        Transient per-op failures are retried individually after the batch.
        """
        if not ops:
            return []

        results: list[OpResult | None] = [None] * len(ops)

        for chunk_start in range(0, len(ops), _BATCH_SIZE):
            chunk = ops[chunk_start : chunk_start + _BATCH_SIZE]
            self._execute_chunk(calendar_id, chunk, results, chunk_start)

        # Retry transient per-op failures one more time, individually.
        for i, res in enumerate(results):
            if res is None:
                continue
            if res.exception is not None and _is_transient(res.exception):
                try:
                    response = with_retry(
                        lambda op=res.op: self._direct_call(calendar_id, op),
                        label=f"retry-{res.op.kind}",
                    )
                    results[i] = OpResult(op=res.op, response=response, exception=None)
                except Exception as exc:
                    results[i] = OpResult(op=res.op, response=None, exception=exc)

        return [r for r in results if r is not None]

    def _execute_chunk(
        self,
        calendar_id: str,
        chunk: list[Op],
        results: list[OpResult | None],
        chunk_start: int,
    ) -> None:
        batch = self.service.new_batch_http_request()

        def make_callback(idx: int, op: Op):
            def cb(_request_id, response, exception):
                results[chunk_start + idx] = OpResult(
                    op=op, response=response, exception=exception
                )

            return cb

        for i, op in enumerate(chunk):
            req = self._build_request(calendar_id, op)
            batch.add(req, callback=make_callback(i, op), request_id=str(i))

        with_retry(lambda: batch.execute(), label="batch.execute")

    def _build_request(self, calendar_id: str, op: Op):
        if op.kind == "insert":
            return self.service.events().insert(calendarId=calendar_id, body=op.body)
        if op.kind == "update":
            return self.service.events().update(
                calendarId=calendar_id, eventId=op.event_id, body=op.body
            )
        if op.kind == "patch":
            return self.service.events().patch(
                calendarId=calendar_id, eventId=op.event_id, body=op.body
            )
        if op.kind == "delete":
            return self.service.events().delete(calendarId=calendar_id, eventId=op.event_id)
        raise ValueError(f"unknown op kind: {op.kind!r}")

    def _direct_call(self, calendar_id: str, op: Op) -> dict[str, Any] | None:
        try:
            return self._build_request(calendar_id, op).execute()
        except HttpError as exc:
            # Tolerate 404/410 on delete (already gone).
            if op.kind == "delete" and exc.resp.status in (404, 410):
                return None
            raise
