"""Convert TimeTreeEvent → Google Calendar API event body."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Any

from timetree_exporter.event import TimeTreeEvent

from timetree_sync.gcal import SOURCE_MARKER

# Bump whenever the shape of the body produced by `to_google_event` changes in a
# way that needs synced events to be re-pushed. Stamped into each Google event's
# extendedProperties so `has_drift` can tell when a stored event was produced by
# an older version of this tool and needs an update — even if TimeTree's
# `updated_at` hasn't moved.
#
# Versions:
#   "2" — EXDATE injection on masters with overrides; overrides drop `recurrence`.
#   "3" — EXDATE format fixed for all-day masters (VALUE=DATE instead of TZID time).
#   "4" — All-day end_at treated as inclusive last-day midnight (+1 day for Google's
#         exclusive end.date), fixing multi-day all-day events losing their last day.
BODY_SCHEMA_VERSION = "4"


def _ms_to_datetime(ms: int) -> datetime:
    """Convert TimeTree's millisecond UNIX timestamp into a UTC datetime."""
    return datetime.fromtimestamp(ms / 1000, tz=timezone.utc)


def _format_date_in_tz(ms: int, tz_name: str) -> str:
    """Render the wall-clock date (YYYY-MM-DD) for an instant, in `tz_name`."""
    from zoneinfo import ZoneInfo

    return _ms_to_datetime(ms).astimezone(ZoneInfo(tz_name or "UTC")).strftime("%Y-%m-%d")


def _hex_to_rgb(s: str) -> tuple[int, int, int] | None:
    s = (s or "").strip().lstrip("#")
    if len(s) != 6:
        return None
    try:
        return int(s[0:2], 16), int(s[2:4], 16), int(s[4:6], 16)
    except ValueError:
        return None


def closest_color_id(target_hex: str, palette: dict[str, str]) -> str | None:
    """Pick the Google colorId whose RGB is closest to `target_hex` (Euclidean distance)."""
    target = _hex_to_rgb(target_hex)
    if target is None or not palette:
        return None
    best_id: str | None = None
    best_dist = float("inf")
    for cid, hex_color in palette.items():
        rgb = _hex_to_rgb(hex_color)
        if rgb is None:
            continue
        dist = sum((a - b) ** 2 for a, b in zip(target, rgb))
        if dist < best_dist:
            best_dist = dist
            best_id = cid
    return best_id


def _description(ev: TimeTreeEvent, label_name: str | None) -> str | None:
    parts = []
    if ev.note:
        parts.append(ev.note)
    footer = []
    if label_name:
        footer.append(f"Label: {label_name}")
    if ev.url:
        footer.append(f"URL: {ev.url}")
    if ev.parent_id:
        footer.append("(Modified occurrence of a recurring event in TimeTree.)")
    if footer:
        parts.append("\n".join(footer))
    return "\n\n".join(parts) if parts else None


def _reminders(ev: TimeTreeEvent) -> dict[str, Any]:
    if not ev.alerts:
        return {"useDefault": False}
    overrides = [{"method": "popup", "minutes": int(m)} for m in ev.alerts]
    return {"useDefault": False, "overrides": overrides}


def to_google_event(
    ev: TimeTreeEvent,
    label_name: str | None,
    color_id: str | None = None,
) -> dict[str, Any]:
    """Build the Google Calendar API event body for one TimeTreeEvent."""
    body: dict[str, Any] = {
        "summary": ev.title or "(untitled)",
        "extendedProperties": {
            "private": {
                "source": SOURCE_MARKER,
                "schema_version": BODY_SCHEMA_VERSION,
                "timetree_uuid": ev.uuid,
                "timetree_updated_at": str(ev.updated_at),
            }
        },
        "reminders": _reminders(ev),
    }

    desc = _description(ev, label_name)
    if desc:
        body["description"] = desc
    if ev.location:
        body["location"] = ev.location
    if color_id:
        body["colorId"] = color_id

    if ev.all_day:
        # Google all-day uses inclusive start, exclusive end (YYYY-MM-DD).
        # TimeTree's all-day end_at is the INCLUSIVE last-day midnight (a single-day
        # event has start_at == end_at), so advance one day to get Google's exclusive
        # end. Without this, multi-day all-day events lose their final day.
        from datetime import date

        start_date = _format_date_in_tz(ev.start_at, ev.start_timezone or "UTC")
        end_incl = _format_date_in_tz(ev.end_at, ev.end_timezone or ev.start_timezone or "UTC")
        # Guard against malformed events where end_at predates start_at.
        last_day = date.fromisoformat(max(end_incl, start_date))
        body["start"] = {"date": start_date}
        body["end"] = {"date": (last_day + timedelta(days=1)).isoformat()}
    else:
        start_tz = ev.start_timezone or "UTC"
        end_tz = ev.end_timezone or start_tz
        body["start"] = {
            "dateTime": _ms_to_datetime(ev.start_at).isoformat().replace("+00:00", "Z"),
            "timeZone": start_tz,
        }
        body["end"] = {
            "dateTime": _ms_to_datetime(ev.end_at).isoformat().replace("+00:00", "Z"),
            "timeZone": end_tz,
        }

    if ev.recurrences and not ev.parent_id:
        # TimeTree returns RFC 5545 lines (RRULE:..., EXDATE:..., RDATE:...).
        # Google's recurrence field accepts the same lines verbatim.
        # Skip for overrides — they're single occurrences, not recurring series.
        body["recurrence"] = list(ev.recurrences)

    return body


def google_event_id(timetree_uuid: str) -> str:
    """Derive a deterministic Google event ID from a TimeTree UUID.

    Google's event-ID character set is base32hex (0-9, a-v); hex digits (0-9, a-f)
    are a strict subset, so stripping dashes and lowercasing the UUID is always
    valid. Deterministic IDs let us retry inserts/updates idempotently.
    """
    return timetree_uuid.replace("-", "").lower()


def has_drift(google_event: dict[str, Any], time_tree_event: TimeTreeEvent) -> bool:
    """Return True if the Google copy is stale relative to the TimeTree event.

    Drift is true when EITHER:
      - The Google event was produced by a different body-schema version than
        the current code (forces a one-time re-sync after the converter
        changes shape — e.g. EXDATE injection logic was added).
      - TimeTree's `updated_at` is newer than what we stored.
    """
    props = (google_event.get("extendedProperties") or {}).get("private") or {}
    if props.get("schema_version") != BODY_SCHEMA_VERSION:
        return True
    stored = props.get("timetree_updated_at")
    if not stored:
        return True
    try:
        return int(stored) != int(time_tree_event.updated_at)
    except (TypeError, ValueError):
        return True
