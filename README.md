# timetree-sync

One-way sync from **TimeTree** → **Google Calendar**, with multi-calendar support.

TimeTree has no official export API, so this tool uses TimeTree's reverse-engineered
web API (via the [`timetree-exporter`](https://github.com/eoleedi/TimeTree-Exporter)
library) to pull events, then mirrors them into one or more dedicated Google
Calendars via Google's official API. Each Google calendar is owned by this tool —
it inserts, updates, and deletes events to match its TimeTree source.

## How it works

```
                       ┌──▶ Google Calendar "TimeTree - Family"
TimeTree (Family) ─────┤
                       │
TimeTree (Work) ───────┼──▶ Google Calendar "TimeTree - Work"
                       │
TimeTree (Personal) ───┴──▶ Google Calendar "TimeTree - Personal"
```

- One TimeTree calendar maps to **exactly one** dedicated Google Calendar.
- Each Google event carries `extendedProperties.private.timetree_uuid` and
  `timetree_updated_at`, so re-runs are **idempotent**: only changed events are
  patched, only removed events are deleted.
- Don't put unrelated events into a synced calendar — this tool will delete
  anything in it that wasn't created from a TimeTree event.

## What's synced

- Title, description (note), location, URL.
- Start / end times, timezones, all-day flag.
- Recurrence rules (RRULE / EXDATE / RDATE) — passed through to Google.
- **Recurrence exceptions** — when you "edit only this occurrence" of a
  recurring TimeTree event, the override is synced as a single-occurrence
  event AND an `EXDATE` is computed and injected onto the master series so
  the original time slot disappears (no duplicate). The match is done by
  finding the master instance closest in time to the override's new start.
  Idempotent across re-runs.
- **Color** — TimeTree label color is mapped to the closest of Google's 11
  predefined event colors (`colorId`).
- **Alerts** — synced as Google popup reminders.

## Limitations

- TimeTree **birthday** events and **memos** are skipped (no meaningful
  start/end times).
- This is **one-way** (TimeTree → Google). Edits made directly in Google
  Calendar will be overwritten on the next sync.
- Drift detection uses TimeTree's `updated_at`, so renaming a label *without*
  touching the events on it won't re-color those events until they next
  change. If you need an immediate re-color, delete the Google calendar and
  let the next run rebuild it.

## Setup

### 1. Install dependencies

```bash
cd ~/github/timetree-sync
python3 -m venv .venv
source .venv/bin/activate
pip install -e .
```

Requires Python 3.10+.

### 2. Configure TimeTree credentials

```bash
cp .env.example .env
$EDITOR .env
```

Set `TIMETREE_EMAIL` and `TIMETREE_PASSWORD`.

### 3. Create a Google OAuth client

1. Go to <https://console.cloud.google.com/>.
2. Create a project (or pick an existing one).
3. **APIs & Services → Library**: enable **Google Calendar API**.
4. **APIs & Services → OAuth consent screen**: configure (External, just add
   yourself as a test user — you don't need to publish).
5. **APIs & Services → Credentials**: *Create Credentials → OAuth client ID →
   Desktop app*.
6. Download the JSON. Save it as:

   ```
   ~/.config/timetree-sync/credentials.json
   ```

   (or wherever `TIMETREE_SYNC_HOME` points)

### 4. Authorize Google

```bash
timetree-sync-auth
```

This opens a browser, you grant calendar access, and `token.json` is saved
next to `credentials.json`. After this, runs are non-interactive.

### 5. Pick which TimeTree calendars to sync

List the TimeTree calendars on your account and see their codes:

```bash
timetree-sync list
```

Example output:

```
TimeTree calendars on this account:
  abc1234567  Family
  def8901234  Work
  ghi5678901  Personal

Current mapping config:
  (none configured: ...)

To set up multi-calendar sync, create /Users/you/.config/timetree-sync/calendars.json:
{
  "mappings": [
    {"timetree_code": "REPLACE_ME_CODE_1", "google_calendar": "TimeTree - Family"},
    {"timetree_code": "REPLACE_ME_CODE_2", "google_calendar": "TimeTree - Work"}
  ]
}
```

Now create that file with the codes you actually want:

```bash
$EDITOR ~/.config/timetree-sync/calendars.json
```

```json
{
  "mappings": [
    {"timetree_code": "abc1234567", "google_calendar": "TimeTree - Family"},
    {"timetree_code": "def8901234", "google_calendar": "TimeTree - Work"}
  ]
}
```

Each `google_calendar` is created automatically on first sync if it doesn't
already exist. Pick names that make it obvious they're owned by this tool.

(If you only need to sync one calendar, you can skip `calendars.json` and set
`TIMETREE_CALENDAR_CODE` + `GOOGLE_CALENDAR_NAME` in `.env` instead.)

### 6. Test a sync

```bash
timetree-sync --dry-run -v   # preview, hits TimeTree but writes nothing
timetree-sync                # actually push
```

To run only one mapping:

```bash
timetree-sync sync --code abc1234567
```

## CLI reference

```text
timetree-sync                                    # = timetree-sync sync
timetree-sync sync [--dry-run] [--code CODE]
timetree-sync refresh-colors [--dry-run] [--code CODE]
                                                 # patch only colorId on existing
                                                 # synced events; no re-import.
                                                 # Run after relabeling in TimeTree.
timetree-sync list                               # TimeTree calendars + mapping
timetree-sync-auth                               # one-time Google OAuth bootstrap
```

## Performance

Each sync run sends Google Calendar API calls in **batches of 50** via
`BatchHttpRequest`. Transient errors (`ConnectionResetError`, HTTP 408 / 429
/ 5xx) are retried with exponential backoff. Google event IDs are derived
deterministically from TimeTree UUIDs, so a partially-completed batch can be
retried safely without creating duplicates.

## Run periodically (macOS launchd)

Edit the two `__EDIT__` paths in `scripts/com.timetree-sync.plist`, then:

```bash
cp scripts/com.timetree-sync.plist ~/Library/LaunchAgents/
launchctl load -w ~/Library/LaunchAgents/com.timetree-sync.plist
tail -f /tmp/timetree-sync.log
```

The default cadence is every 15 minutes (`StartInterval=900`). All configured
mappings are synced on each run.

To stop:

```bash
launchctl unload -w ~/Library/LaunchAgents/com.timetree-sync.plist
```

## Run periodically (Linux / WSL — cron)

```cron
*/15 * * * *  cd /home/you/timetree-sync && /home/you/timetree-sync/.venv/bin/python -m timetree_sync >> /var/log/timetree-sync.log 2>&1
```

## Files

```
timetree_sync/
├── __main__.py     # CLI (sync / list)
├── auth_cli.py     # `timetree-sync-auth` — one-off OAuth bootstrap
├── config.py       # Env-based config (creds, paths)
├── mappings.py     # calendars.json — TimeTree code -> Google calendar name
├── timetree.py     # Reusable session: login once, fetch many calendars
├── gcal.py         # OAuth + Google Calendar CRUD
├── convert.py      # TimeTreeEvent -> Google event body
└── sync.py         # Multi-mapping diff & apply
scripts/
└── com.timetree-sync.plist   # macOS launchd template
examples/
└── calendars.json            # sample mapping file
```

## Troubleshooting

- **`Login failed: Wrong email or password`** — credentials are wrong, or
  TimeTree's app version detection is rejecting old User-Agent strings. Check
  `timetree-exporter`'s upstream issues if so.
- **`HttpError 403: ... Calendar usage limits exceeded`** — Google quota.
  Lower the sync cadence.
- **`Google calendar 'X' is targeted by two mappings`** — each Google calendar
  must have exactly one TimeTree source; rename one of the targets.
- **Events disappear from Google** but still exist in TimeTree — likely the
  `extendedProperties.private.source=timetree` marker was lost (manual edit?).
  Delete the orphan, the next sync will re-create it.

## License

This is a personal tool. Use at your own risk — TimeTree's web API is
unofficial and may break without notice.
