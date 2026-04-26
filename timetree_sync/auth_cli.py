"""One-off helper: run the Google OAuth flow and persist a refresh token.

Usage:
    timetree-sync-auth

Reads `credentials.json` (download from Google Cloud Console → Desktop client) from
$TIMETREE_SYNC_HOME (default ~/.config/timetree-sync/) and writes `token.json` there.
"""

from __future__ import annotations

import argparse
import logging
import os
import sys
from pathlib import Path

from timetree_sync.gcal import load_credentials


def _resolve_home() -> Path:
    home_env = os.environ.get("TIMETREE_SYNC_HOME")
    home = Path(home_env).expanduser() if home_env else Path.home() / ".config" / "timetree-sync"
    home.mkdir(parents=True, exist_ok=True)
    return home


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="timetree-sync-auth", description=__doc__)
    parser.parse_args(argv)

    logging.basicConfig(level=logging.INFO, format="%(levelname)s: %(message)s")

    home = _resolve_home()
    credentials_path = home / "credentials.json"
    token_path = home / "token.json"

    print(f"Using config dir: {home}")
    print(f"Looking for OAuth client at: {credentials_path}")

    if not credentials_path.exists():
        print(
            "ERROR: credentials.json not found.\n"
            "  1. Open https://console.cloud.google.com/apis/credentials\n"
            "  2. Create OAuth 2.0 Client ID -> Desktop application\n"
            "  3. Download the JSON and save it as the path above.",
            file=sys.stderr,
        )
        return 1

    load_credentials(credentials_path, token_path)
    print(f"OK. Refresh token saved to {token_path}.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
