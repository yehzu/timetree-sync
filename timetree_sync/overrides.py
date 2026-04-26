"""Inject EXDATEs onto recurring masters so overridden instances don't duplicate.

TimeTree models a "modified occurrence" of a recurring event as a *separate*
event whose ``parent_id`` points back to the master. Their UI hides the master's
original instance at render time, but the API doesn't add an EXDATE for us. If
we sync naively, Google renders both the original instance (from the master's
RRULE) AND the override (as a standalone event) → duplicate.

Fix: for each master that has overrides, find the master instance closest to
each override's ``start_at`` and append an ``EXDATE`` to the master's
``recurrences``. The override is then synced as a single-occurrence event.
"""

from __future__ import annotations

import logging
from datetime import datetime, timedelta, timezone as dt_tz
from zoneinfo import ZoneInfo

from dateutil.rrule import rrulestr
from timetree_exporter.event import TimeTreeEvent

logger = logging.getLogger(__name__)

# How wide a window around the override start to search for the original
# instance. 60 days handles "moved by a few weeks" without scanning forever.
_SEARCH_WINDOW = timedelta(days=60)


def _wallclock_in_tz(ms: int, tz_name: str | None) -> datetime:
    """Wall-clock datetime in `tz_name` as a *naive* datetime.

    We do all rruleset matching in naive wall-clock time so that:
      - dateutil doesn't reject TimeTree RRULEs whose UNTIL lacks a Z suffix
        (TimeTree often emits non-UTC UNTIL values, which RFC 5545 disallows
        when DTSTART is timezone-aware — a naive DTSTART sidesteps the check).
      - Recurrence math is done in the same frame the user sees, avoiding
        DST/timezone surprises.
    """
    tz = ZoneInfo(tz_name) if tz_name and tz_name != "UTC" else dt_tz.utc
    return datetime.fromtimestamp(ms / 1000, tz=tz).replace(tzinfo=None)


def _format_exdate(naive_dt: datetime, tz_name: str | None, *, all_day: bool) -> str:
    """Emit an EXDATE line. All-day events use `VALUE=DATE` (date-only) format,
    otherwise tag with the master's TZID (or UTC if none)."""
    if all_day:
        return f"EXDATE;VALUE=DATE:{naive_dt.strftime('%Y%m%d')}"
    if tz_name and tz_name != "UTC":
        return f"EXDATE;TZID={tz_name}:{naive_dt.strftime('%Y%m%dT%H%M%S')}"
    return f"EXDATE:{naive_dt.strftime('%Y%m%dT%H%M%SZ')}"


def _build_rruleset(master: TimeTreeEvent):
    """Return a naive-time dateutil rruleset for matching overrides.

    EXDATEs are deliberately stripped: on re-runs we want closest-match to
    consider the *unfiltered* schedule so a previously-injected EXDATE doesn't
    push us onto the next week and create a second EXDATE per override.

    For all-day masters we use a date-only DTSTART so dateutil produces
    midnight datetimes that match override midnights cleanly.
    """
    if not master.recurrences:
        return None

    rules_for_search = [
        r for r in master.recurrences if not r.strip().upper().startswith("EXDATE")
    ]
    if not rules_for_search:
        return None

    dtstart_naive = _wallclock_in_tz(master.start_at, master.start_timezone)
    if master.all_day:
        dtstart_line = f"DTSTART;VALUE=DATE:{dtstart_naive.strftime('%Y%m%d')}"
    else:
        dtstart_line = f"DTSTART:{dtstart_naive.strftime('%Y%m%dT%H%M%S')}"

    block = "\n".join([dtstart_line] + rules_for_search)
    try:
        return rrulestr(block, forceset=True)
    except Exception as exc:
        logger.warning(
            "Could not parse RRULE for master %s (%r): %s", master.uuid, master.title, exc
        )
        return None


def _closest_instance(rruleset, target: datetime) -> datetime | None:
    """Find the rruleset instance closest to `target` time-wise."""
    instances = list(rruleset.between(target - _SEARCH_WINDOW, target + _SEARCH_WINDOW, inc=True))
    if not instances:
        return None
    return min(instances, key=lambda d: abs((d - target).total_seconds()))


def inject_exdates_for_overrides(events: list[TimeTreeEvent]) -> tuple[int, int]:
    """Mutate `events` in place: for each master with overrides, append EXDATEs.

    Returns (overrides_handled, masters_modified).
    """
    masters: dict[str, TimeTreeEvent] = {ev.uuid: ev for ev in events if not ev.parent_id}
    overrides_by_parent: dict[str, list[TimeTreeEvent]] = {}
    for ev in events:
        if ev.parent_id and ev.parent_id in masters:
            overrides_by_parent.setdefault(ev.parent_id, []).append(ev)

    overrides_handled = 0
    masters_modified = 0

    for parent_uuid, overrides in overrides_by_parent.items():
        master = masters[parent_uuid]
        rruleset = _build_rruleset(master)
        if rruleset is None:
            # Master has no RRULE we can parse — leave overrides as standalone.
            continue

        new_recurrences = list(master.recurrences or [])
        existing_exdates_norm = {
            line.strip().upper() for line in new_recurrences if line.strip().upper().startswith("EXDATE")
        }
        added = False

        for ov in overrides:
            # Match in master's timezone (the override's "original" instance is
            # defined by the master's schedule, not the override's new tz). For
            # all-day masters we already built a date-typed rruleset, so its
            # instances arrive at midnight — match against override midnight.
            target = _wallclock_in_tz(ov.start_at, master.start_timezone)
            if master.all_day:
                target = target.replace(hour=0, minute=0, second=0, microsecond=0)
            original = _closest_instance(rruleset, target)
            if original is None:
                logger.warning(
                    "No master instance near override %s (%r); leaving as standalone duplicate.",
                    ov.uuid,
                    ov.title,
                )
                continue
            exdate_line = _format_exdate(
                original, master.start_timezone, all_day=master.all_day
            )
            if exdate_line.upper() not in existing_exdates_norm:
                new_recurrences.append(exdate_line)
                existing_exdates_norm.add(exdate_line.upper())
                added = True
            overrides_handled += 1

        if added:
            master.recurrences = new_recurrences
            masters_modified += 1

    if overrides_handled:
        logger.info(
            "Override handling: %d override(s) matched against %d master(s) via EXDATE injection.",
            overrides_handled,
            masters_modified,
        )

    return overrides_handled, masters_modified
