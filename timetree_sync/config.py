"""Runtime configuration loaded from environment variables."""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path

from dotenv import load_dotenv


@dataclass(frozen=True)
class Config:
    timetree_email: str
    timetree_password: str
    home: Path

    @property
    def credentials_path(self) -> Path:
        return self.home / "credentials.json"

    @property
    def token_path(self) -> Path:
        return self.home / "token.json"


def load_config() -> Config:
    load_dotenv()

    home_env = os.environ.get("TIMETREE_SYNC_HOME")
    home = Path(home_env).expanduser() if home_env else Path.home() / ".config" / "timetree-sync"
    home.mkdir(parents=True, exist_ok=True)

    email = os.environ.get("TIMETREE_EMAIL", "").strip()
    password = os.environ.get("TIMETREE_PASSWORD", "")
    if not email or not password:
        raise RuntimeError(
            "TIMETREE_EMAIL and TIMETREE_PASSWORD must be set (in env or .env file)."
        )

    return Config(timetree_email=email, timetree_password=password, home=home)
