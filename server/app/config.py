# SPDX-License-Identifier: Apache-2.0
"""Server settings, read from environment variables."""

import os
from dataclasses import dataclass


@dataclass(frozen=True)
class Settings:
    database_url: str
    # Shared secret the Windows agent must send in the X-Agent-Token header.
    agent_token: str
    online_window_seconds: int
    # A running scan with no progress for this long is treated as abandoned.
    stale_scan_seconds: int
    # Web UI login: "pbkdf2_sha256:<iterations>:<salt hex>:<hash hex>" (made by setup.cmd).
    # Empty = no login (only acceptable while the server is bound to 127.0.0.1).
    ui_password_hash: str
    # Signs the login cookie.
    session_secret: str
    # e.g. http://192.168.1.20:8080 when other PCs may connect (setup.cmd -AllowNetwork).
    lan_url: str


def _unless_placeholder(value: str) -> str:
    return "" if value in ("generated-by-setup", "change-me") else value


def get_settings() -> Settings:
    return Settings(
        database_url=os.environ.get(
            "DATABASE_URL", "postgresql+psycopg://dupfinder:dupfinder@db:5432/dupfinder"
        ),
        # API_KEY is the pre-0.1 name, still accepted so old .env files keep working.
        agent_token=os.environ.get("AGENT_TOKEN") or os.environ.get("API_KEY") or "",
        online_window_seconds=int(os.environ.get("ONLINE_WINDOW_SECONDS", "30")),
        stale_scan_seconds=int(os.environ.get("STALE_SCAN_SECONDS", "600")),
        ui_password_hash=os.environ.get("UI_PASSWORD_HASH", ""),
        session_secret=_unless_placeholder(os.environ.get("SESSION_SECRET", "")),
        lan_url=os.environ.get("DUPFINDER_LAN_URL", "").rstrip("/"),
    )
