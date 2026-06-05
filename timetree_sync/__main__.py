"""CLI entry: `python -m timetree_sync` or installed as `timetree-sync`.

Subcommands:
    timetree-sync sync [--dry-run] [--code CODE]   # default if omitted
    timetree-sync refresh-colors [--dry-run] [--code CODE]
    timetree-sync list                             # show available TimeTree calendars
"""

from __future__ import annotations

import argparse
import logging
import os
import signal
import socket
import sys

# Bound every blocking HTTP/socket call. httplib2 (Google API client) and
# requests-based TimeTree calls otherwise inherit no timeout, so a stalled
# TCP connection (e.g. CLOSE_WAIT) can hang the launchd-managed sync forever.
socket.setdefaulttimeout(120)

# Hard wall-clock backstop. socket.setdefaulttimeout above is necessary but NOT
# sufficient: an ESTABLISHED-but-dead TLS connection to Google can block a read
# below the socket-timeout layer, so the per-call timeout never fires. (Observed:
# a launchd run wedged for 6.5 days on two ESTABLISHED :443 sockets — because
# launchd won't start a new instance while the old one lives, the 15-min schedule
# stayed dead the whole time.) SIGALRM guarantees the run can't outlive this
# limit; it aborts non-zero and the next StartInterval restarts cleanly.
_WATCHDOG_DEFAULT_SECONDS = 1200

from timetree_sync.config import load_config
from timetree_sync.mappings import example_config, load_mappings
from timetree_sync.sync import run_refresh_colors, run_sync
from timetree_sync.timetree import TimeTreeSession


class WatchdogTimeout(Exception):
    """Raised by the SIGALRM handler when a run exceeds its wall-clock limit."""


def _install_watchdog(seconds: int) -> None:
    """Arm a SIGALRM that aborts the process if the run exceeds `seconds`.

    No-op where SIGALRM is unavailable (non-POSIX). On POSIX, the alarm
    interrupts even a blocked socket read: SIGALRM hits the syscall (EINTR),
    Python runs the handler, and because the handler raises, PEP 475 propagates
    the exception instead of retrying the read — unwedging a dead connection.
    """
    if seconds <= 0 or not hasattr(signal, "SIGALRM"):
        return

    def _handler(signum, frame):
        raise WatchdogTimeout(f"sync exceeded {seconds}s wall-clock limit; aborting")

    signal.signal(signal.SIGALRM, _handler)
    signal.alarm(seconds)


def _watchdog_seconds() -> int:
    raw = os.environ.get("TIMETREE_SYNC_WATCHDOG_SECONDS")
    if not raw:
        return _WATCHDOG_DEFAULT_SECONDS
    try:
        return max(0, int(raw))
    except ValueError:
        logging.warning(
            "Invalid TIMETREE_SYNC_WATCHDOG_SECONDS=%r; using default %ds.",
            raw,
            _WATCHDOG_DEFAULT_SECONDS,
        )
        return _WATCHDOG_DEFAULT_SECONDS


def _configure_logging(verbose: bool) -> None:
    level = logging.DEBUG if verbose else logging.INFO
    logging.basicConfig(
        level=level,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    if not verbose:
        logging.getLogger("timetree_exporter").setLevel(logging.WARNING)
        logging.getLogger("googleapiclient.discovery_cache").setLevel(logging.ERROR)


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="timetree-sync", description=__doc__)
    parser.add_argument("-v", "--verbose", action="store_true", help="Enable debug logging.")

    subs = parser.add_subparsers(dest="command")

    sync_p = subs.add_parser("sync", help="Sync configured calendar mappings (default).")
    sync_p.add_argument(
        "--dry-run",
        action="store_true",
        help="Compute the diff and log actions without writing to Google Calendar.",
    )
    sync_p.add_argument(
        "--code",
        default=None,
        help="Restrict the run to a single TimeTree alias_code (must already be in calendars.json).",
    )

    refresh_p = subs.add_parser(
        "refresh-colors",
        help="Patch only the color of synced events to match current TimeTree labels (no re-import).",
    )
    refresh_p.add_argument("--dry-run", action="store_true")
    refresh_p.add_argument("--code", default=None)

    subs.add_parser(
        "list",
        help="List TimeTree calendars on this account (codes + names) and the current mapping config.",
    )

    return parser


def _normalize_argv(argv: list[str]) -> list[str]:
    """Insert implicit `sync` subcommand for `timetree-sync [--flags...]` invocations.

    Leaves `-h/--help`, `-v/--verbose`, explicit subcommands, and unknown positionals alone.
    """
    if not argv:
        return ["sync"]
    if any(a in ("-h", "--help") for a in argv):
        return argv
    known_subcommands = {"sync", "list", "refresh-colors"}
    top_level_flags = {"-v", "--verbose"}
    for a in argv:
        if a in known_subcommands:
            return argv
        if a in top_level_flags:
            continue
        if not a.startswith("-"):
            # First positional is something unknown — let argparse fail loudly.
            return argv
        # Subcommand flag (e.g. --dry-run) — fall through to inject sync.
        break
    # Inject `sync` after any leading top-level flags so they stay top-level.
    out: list[str] = []
    rest = list(argv)
    while rest and rest[0] in top_level_flags:
        out.append(rest.pop(0))
    out.append("sync")
    out.extend(rest)
    return out


def _cmd_list(verbose: bool) -> int:
    cfg = load_config()
    session = TimeTreeSession(cfg.timetree_email, cfg.timetree_password)
    calendars = session.list_calendars()

    print("TimeTree calendars on this account:")
    if not calendars:
        print("  (none)")
    else:
        width = max(len(c.code or "") for c in calendars)
        for c in calendars:
            print(f"  {c.code:<{width}}  {c.name}")

    print()
    print("Current mapping config:")
    try:
        mappings = load_mappings(cfg.home)
        for m in mappings:
            print(f"  {m.timetree_code or '(auto)'}  ->  {m.google_calendar}")
    except RuntimeError as exc:
        print(f"  (none configured: {exc})")

    print()
    print(f"To set up multi-calendar sync, create {cfg.home / 'calendars.json'}:")
    print(example_config())
    return 0


def _cmd_sync(args: argparse.Namespace) -> int:
    cfg = load_config()
    stats = run_sync(cfg, dry_run=args.dry_run, only_code=args.code)
    return 0 if stats.failed == 0 else 2


def _cmd_refresh_colors(args: argparse.Namespace) -> int:
    cfg = load_config()
    stats = run_refresh_colors(cfg, dry_run=args.dry_run, only_code=args.code)
    return 0 if stats.failed == 0 else 2


def main(argv: list[str] | None = None) -> int:
    raw = list(argv) if argv is not None else sys.argv[1:]
    parser = _build_parser()
    args = parser.parse_args(_normalize_argv(raw))
    _configure_logging(args.verbose)

    _install_watchdog(_watchdog_seconds())

    try:
        if args.command == "list":
            return _cmd_list(args.verbose)
        if args.command == "refresh-colors":
            return _cmd_refresh_colors(args)
        return _cmd_sync(args)
    except WatchdogTimeout as exc:
        # Exit 124 (matching coreutils `timeout`) so a wedged run is greppable
        # in the log and distinct from ordinary failures. launchd restarts it.
        logging.error("Watchdog: %s", exc)
        return 124
    except Exception as exc:
        logging.error("%s", exc)
        if args.verbose:
            raise
        return 1
    finally:
        if hasattr(signal, "SIGALRM"):
            signal.alarm(0)


if __name__ == "__main__":
    sys.exit(main())
