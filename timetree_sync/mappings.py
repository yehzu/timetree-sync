"""Calendar mapping config: which TimeTree calendar mirrors to which Google Calendar."""

from __future__ import annotations

import json
import logging
import os
from dataclasses import dataclass
from pathlib import Path

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class CalendarMapping:
    """One TimeTree calendar → one Google Calendar."""

    timetree_code: str  # TimeTree alias_code; empty string means "auto-pick the only one"
    google_calendar: str  # Google Calendar name (created if missing)


def _mappings_path(home: Path) -> Path:
    return home / "calendars.json"


def load_mappings(home: Path) -> list[CalendarMapping]:
    """Load mapping list from $TIMETREE_SYNC_HOME/calendars.json, falling back to env vars.

    File format:
        {
          "mappings": [
            {"timetree_code": "abc123", "google_calendar": "TimeTree - Family"},
            {"timetree_code": "def456", "google_calendar": "TimeTree - Work"}
          ]
        }
    """
    path = _mappings_path(home)
    if path.exists():
        return _from_file(path)
    return _from_env()


def _from_file(path: Path) -> list[CalendarMapping]:
    try:
        data = json.loads(path.read_text())
    except json.JSONDecodeError as exc:
        raise RuntimeError(f"{path} is not valid JSON: {exc}") from exc

    raw = data.get("mappings")
    if not isinstance(raw, list) or not raw:
        raise RuntimeError(f"{path} must contain a non-empty 'mappings' list.")

    mappings: list[CalendarMapping] = []
    for i, entry in enumerate(raw):
        if not isinstance(entry, dict):
            raise RuntimeError(f"{path}: mapping #{i + 1} is not an object.")
        code = (entry.get("timetree_code") or "").strip()
        name = (entry.get("google_calendar") or "").strip()
        if not name:
            raise RuntimeError(f"{path}: mapping #{i + 1} is missing 'google_calendar'.")
        mappings.append(CalendarMapping(timetree_code=code, google_calendar=name))

    _validate_unique(mappings, source=str(path))
    return mappings


def _from_env() -> list[CalendarMapping]:
    code = (os.environ.get("TIMETREE_CALENDAR_CODE") or "").strip()
    name = (os.environ.get("GOOGLE_CALENDAR_NAME") or "TimeTree").strip() or "TimeTree"
    return [CalendarMapping(timetree_code=code, google_calendar=name)]


def _validate_unique(mappings: list[CalendarMapping], *, source: str) -> None:
    seen_codes: dict[str, int] = {}
    seen_names: dict[str, int] = {}
    for i, m in enumerate(mappings, start=1):
        if m.timetree_code:
            if m.timetree_code in seen_codes:
                raise RuntimeError(
                    f"{source}: TimeTree code {m.timetree_code!r} is mapped twice "
                    f"(entries #{seen_codes[m.timetree_code]} and #{i})."
                )
            seen_codes[m.timetree_code] = i
        if m.google_calendar in seen_names:
            raise RuntimeError(
                f"{source}: Google calendar {m.google_calendar!r} is targeted by two "
                f"mappings (entries #{seen_names[m.google_calendar]} and #{i}). "
                "Each Google calendar must have exactly one TimeTree source."
            )
        seen_names[m.google_calendar] = i


def example_config() -> str:
    """Return a JSON string suitable for `calendars.json`."""
    sample = {
        "mappings": [
            {"timetree_code": "REPLACE_ME_CODE_1", "google_calendar": "TimeTree - Family"},
            {"timetree_code": "REPLACE_ME_CODE_2", "google_calendar": "TimeTree - Work"},
        ]
    }
    return json.dumps(sample, indent=2)
