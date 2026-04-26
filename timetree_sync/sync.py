"""Sync engine: TimeTree → Google Calendar (one-way, idempotent, multi-calendar)."""

from __future__ import annotations

import logging
from dataclasses import dataclass, field

from googleapiclient.errors import HttpError

from timetree_sync.config import Config
from timetree_sync.convert import (
    closest_color_id,
    google_event_id,
    has_drift,
    to_google_event,
)
from timetree_sync.gcal import GoogleCalendarClient, Op, OpResult, load_credentials
from timetree_sync.mappings import CalendarMapping, load_mappings
from timetree_sync.overrides import inject_exdates_for_overrides
from timetree_sync.timetree import FetchResult, TimeTreeSession

logger = logging.getLogger(__name__)


@dataclass
class PairStats:
    timetree_code: str
    google_calendar: str
    inserted: int = 0
    updated: int = 0
    deleted: int = 0
    unchanged: int = 0
    failed: int = 0


@dataclass
class SyncStats:
    pairs: list[PairStats] = field(default_factory=list)

    @property
    def failed(self) -> int:
        return sum(p.failed for p in self.pairs)


def run_sync(
    cfg: Config,
    *,
    dry_run: bool = False,
    only_code: str | None = None,
) -> SyncStats:
    mappings = load_mappings(cfg.home)
    if only_code:
        filtered = [m for m in mappings if m.timetree_code == only_code]
        if not filtered:
            raise RuntimeError(
                f"No configured mapping for TimeTree code {only_code!r}. "
                f"Configured codes: {', '.join(m.timetree_code or '(auto)' for m in mappings)}"
            )
        mappings = filtered

    logger.info(
        "Syncing %d calendar mapping(s): %s",
        len(mappings),
        ", ".join(f"{m.timetree_code or '(auto)'} -> {m.google_calendar}" for m in mappings),
    )

    tt = TimeTreeSession(cfg.timetree_email, cfg.timetree_password)
    creds = load_credentials(cfg.credentials_path, cfg.token_path)
    gcal = GoogleCalendarClient(creds)

    stats = SyncStats()
    for mapping in mappings:
        pair = PairStats(
            timetree_code=mapping.timetree_code or "(auto)",
            google_calendar=mapping.google_calendar,
        )
        try:
            fetched = tt.fetch(mapping.timetree_code)
            _sync_one(gcal, fetched, mapping, pair, dry_run=dry_run)
        except Exception:
            logger.exception(
                "Mapping failed: %s -> %s", mapping.timetree_code, mapping.google_calendar
            )
            pair.failed += 1
        stats.pairs.append(pair)

    _log_summary(stats)
    return stats


def _sync_one(
    gcal: GoogleCalendarClient,
    fetched: FetchResult,
    mapping: CalendarMapping,
    pair: PairStats,
    *,
    dry_run: bool,
) -> None:
    label_name_by_id = {lid: info.get("name") for lid, info in fetched.labels.items()}

    palette = gcal.get_event_colors()
    label_color_by_id: dict[int, str] = {}
    for lid, info in fetched.labels.items():
        cid = closest_color_id(info.get("color") or "", palette)
        if cid:
            label_color_by_id[lid] = cid

    # Inject EXDATEs onto masters for any overrides we plan to sync, so the
    # original instances don't double-render in Google.
    inject_exdates_for_overrides(fetched.events)

    gcal_id = gcal.find_or_create_calendar(mapping.google_calendar)
    logger.info(
        "Mapping: TimeTree %r (code=%s) -> Google %r (id=%s)",
        fetched.calendar.name,
        fetched.calendar.code,
        mapping.google_calendar,
        gcal_id,
    )

    existing = gcal.list_synced_events(gcal_id)
    logger.info("  Found %d existing synced events on Google side.", len(existing))

    ops: list[Op] = []
    seen: set[str] = set()
    insert_count = update_count = unchanged_count = 0

    for ev in fetched.events:
        if not ev.uuid:
            logger.warning("  Skipping TimeTree event with no uuid: title=%r", ev.title)
            continue
        seen.add(ev.uuid)

        body = to_google_event(
            ev,
            label_name_by_id.get(ev.label_id),
            label_color_by_id.get(ev.label_id),
        )
        gid = google_event_id(ev.uuid)
        body["id"] = gid

        prior = existing.get(ev.uuid)
        if prior is None:
            ops.append(Op(kind="insert", body=body, tag=ev))
            insert_count += 1
        elif has_drift(prior, ev):
            # Use prior['id'] in case an old event lacked a deterministic id.
            ops.append(Op(kind="update", body=body, event_id=prior["id"], tag=ev))
            update_count += 1
        else:
            unchanged_count += 1

    delete_count = 0
    for tt_uuid, gevent in existing.items():
        if tt_uuid in seen:
            continue
        ops.append(Op(kind="delete", event_id=gevent["id"], tag=tt_uuid))
        delete_count += 1

    pair.unchanged = unchanged_count

    if dry_run:
        logger.info(
            "  [dry-run] would insert=%d update=%d delete=%d unchanged=%d",
            insert_count,
            update_count,
            delete_count,
            unchanged_count,
        )
        pair.inserted = insert_count
        pair.updated = update_count
        pair.deleted = delete_count
        return

    if not ops:
        logger.info("  Nothing to do (already in sync).")
        return

    logger.info(
        "  Applying %d operation(s) (insert=%d update=%d delete=%d) in batches...",
        len(ops),
        insert_count,
        update_count,
        delete_count,
    )
    results = gcal.batch_apply(gcal_id, ops)
    _tally_results(results, pair, existing)


def _tally_results(
    results: list[OpResult],
    pair: PairStats,
    existing: dict[str, dict],
) -> None:
    """Count successes/failures, handling 409 (already exists) and 404/410 (already gone)."""
    for r in results:
        if r.exception is None:
            if r.op.kind == "insert":
                pair.inserted += 1
            elif r.op.kind == "update":
                pair.updated += 1
            elif r.op.kind == "patch":
                pair.updated += 1
            elif r.op.kind == "delete":
                pair.deleted += 1
            continue

        # Tolerate idempotent-retry quirks.
        if isinstance(r.exception, HttpError):
            status = r.exception.resp.status
            if r.op.kind == "delete" and status in (404, 410):
                pair.deleted += 1
                continue
            if r.op.kind == "insert" and status == 409:
                # Already inserted (likely a previous interrupted run); count as unchanged.
                logger.info("  insert returned 409 (already exists); treating as unchanged.")
                pair.unchanged += 1
                continue

        pair.failed += 1
        logger.error(
            "  %s failed for %s: %s",
            r.op.kind,
            getattr(r.op.tag, "uuid", r.op.tag),
            r.exception,
        )


def _log_summary(stats: SyncStats) -> None:
    if not stats.pairs:
        logger.info("Sync complete: no mappings processed.")
        return
    logger.info("Sync complete:")
    for p in stats.pairs:
        logger.info(
            "  %s -> %s : inserted=%d updated=%d deleted=%d unchanged=%d failed=%d",
            p.timetree_code,
            p.google_calendar,
            p.inserted,
            p.updated,
            p.deleted,
            p.unchanged,
            p.failed,
        )


# ---------------------------------------------------------------------------
# refresh-colors: patch only colorId on existing synced events without
# re-importing or recomputing time/recurrence/etc. Useful after relabeling
# events in TimeTree or when you want the color sync to take effect on
# events that haven't changed since the last full sync.
# ---------------------------------------------------------------------------


def run_refresh_colors(
    cfg: Config,
    *,
    dry_run: bool = False,
    only_code: str | None = None,
) -> SyncStats:
    mappings = load_mappings(cfg.home)
    if only_code:
        mappings = [m for m in mappings if m.timetree_code == only_code]
        if not mappings:
            raise RuntimeError(f"No mapping for TimeTree code {only_code!r}.")

    tt = TimeTreeSession(cfg.timetree_email, cfg.timetree_password)
    creds = load_credentials(cfg.credentials_path, cfg.token_path)
    gcal = GoogleCalendarClient(creds)
    palette = gcal.get_event_colors()

    stats = SyncStats()
    for mapping in mappings:
        pair = PairStats(
            timetree_code=mapping.timetree_code or "(auto)",
            google_calendar=mapping.google_calendar,
        )
        try:
            fetched = tt.fetch(mapping.timetree_code)
            _refresh_colors_one(gcal, fetched, mapping, pair, palette, dry_run=dry_run)
        except Exception:
            logger.exception(
                "Color refresh failed: %s -> %s",
                mapping.timetree_code,
                mapping.google_calendar,
            )
            pair.failed += 1
        stats.pairs.append(pair)

    _log_summary(stats)
    return stats


def _refresh_colors_one(
    gcal: GoogleCalendarClient,
    fetched: FetchResult,
    mapping: CalendarMapping,
    pair: PairStats,
    palette: dict[str, str],
    *,
    dry_run: bool,
) -> None:
    label_color_by_id: dict[int, str] = {}
    for lid, info in fetched.labels.items():
        cid = closest_color_id(info.get("color") or "", palette)
        if cid:
            label_color_by_id[lid] = cid

    desired_color_by_uuid: dict[str, str | None] = {}
    for ev in fetched.events:
        if not ev.uuid:
            continue
        desired_color_by_uuid[ev.uuid] = (
            label_color_by_id.get(ev.label_id) if ev.label_id is not None else None
        )

    gcal_id = gcal.find_or_create_calendar(mapping.google_calendar)
    existing = gcal.list_synced_events(gcal_id)
    logger.info(
        "  Color refresh: %d events on Google, %d in TimeTree.",
        len(existing),
        len(desired_color_by_uuid),
    )

    ops: list[Op] = []
    unchanged = 0
    for tt_uuid, gevent in existing.items():
        if tt_uuid not in desired_color_by_uuid:
            # Orphan on Google side — ignore here; full sync handles deletes.
            continue
        desired = desired_color_by_uuid[tt_uuid]
        current = gevent.get("colorId")
        if desired == current:
            unchanged += 1
            continue
        # `colorId: None` means "remove the override and use calendar default".
        # The Google API expects an explicit null in the body to clear it.
        body: dict = {"colorId": desired} if desired else {"colorId": None}
        ops.append(Op(kind="patch", body=body, event_id=gevent["id"], tag=tt_uuid))

    pair.unchanged = unchanged

    if dry_run:
        logger.info("  [dry-run] would patch colorId on %d event(s).", len(ops))
        pair.updated = len(ops)
        return

    if not ops:
        logger.info("  All colors already match.")
        return

    logger.info("  Patching colorId on %d event(s) in batches...", len(ops))
    results = gcal.batch_apply(gcal_id, ops)
    _tally_results(results, pair, existing)
