# SPDX-License-Identifier: Apache-2.0
"""Agent configuration, stored as TOML in %APPDATA%\\DupFinder\\config.toml.

Which folders to scan is NOT stored here any more: it is chosen per drive in the web UI and
kept on the server, so it follows a USB drive to whichever letter it gets.
"""

from __future__ import annotations

import json
import os
import secrets
import sys
from dataclasses import asdict, dataclass, field
from pathlib import Path

if sys.version_info >= (3, 11):
    import tomllib
else:  # pragma: no cover
    import tomli as tomllib

DEFAULT_EXCLUDES = [
    "$RECYCLE.BIN",
    "System Volume Information",
    ".dupfinder",
    "node_modules",
    ".git",
]

TOKEN_PLACEHOLDERS = {"", "change-me", "replace-with-a-long-random-string", "generated-by-setup"}


def config_dir() -> Path:
    override = os.environ.get("DUPFINDER_HOME")
    if override:
        return Path(override)
    if os.name == "nt":
        return Path(os.environ.get("APPDATA", Path.home())) / "DupFinder"
    return Path(os.environ.get("XDG_CONFIG_HOME", Path.home() / ".config")) / "dupfinder"


def config_path() -> Path:
    return Path(os.environ.get("DUPFINDER_CONFIG", config_dir() / "config.toml"))


@dataclass
class Config:
    server_url: str = "http://localhost:8080"
    # Shared secret; must equal AGENT_TOKEN in the server's .env (`dupfinder-agent init` copies it).
    agent_token: str = ""
    # Folder names skipped everywhere (case-insensitive).
    exclude_dirs: list[str] = field(default_factory=lambda: list(DEFAULT_EXCLUDES))
    # Files smaller than this (bytes) are ignored. 1 = skip empty files only.
    min_size: int = 1
    # How often the watcher checks for newly attached drives (seconds).
    poll_seconds: float = 3.0
    # Show a Windows notification when a USB drive is attached.
    notify: bool = True
    # Pre-0.2 setting, migrated to the server automatically. Not written back.
    folders: list[str] = field(default_factory=list)

    def apply_env(self) -> Config:
        self.server_url = os.environ.get("DUPFINDER_SERVER", self.server_url).rstrip("/")
        self.agent_token = os.environ.get("DUPFINDER_AGENT_TOKEN", self.agent_token)
        return self


def load_config() -> Config:
    path = config_path()
    cfg = Config()
    if path.exists():
        data = tomllib.loads(path.read_text(encoding="utf-8"))
        if "api_key" in data and "agent_token" not in data:  # old name
            data["agent_token"] = data["api_key"]
        known = set(asdict(cfg))
        for key, value in data.items():
            if key in known:
                setattr(cfg, key, value)
    return cfg.apply_env()


def _toml_value(value) -> str:
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, (int, float)):
        return str(value)
    if isinstance(value, list):
        if not value:
            return "[]"
        return "[\n" + "".join(f"  {_toml_value(v)},\n" for v in value) + "]"
    # JSON strings are valid TOML basic strings (escapes backslashes in Windows paths).
    return json.dumps(str(value), ensure_ascii=False)


COMMENTS = {
    "server_url": "Where the DupFinder server (Docker) is running",
    "agent_token": "Must equal AGENT_TOKEN in the server's .env file (dupfinder-agent init copies it)",
    "exclude_dirs": "Folder names to skip everywhere",
    "min_size": "Ignore files smaller than this many bytes",
    "poll_seconds": "How often to check for new USB drives",
    "notify": "Show a Windows notification when a USB drive is plugged in",
}


def save_config(cfg: Config) -> Path:
    path = config_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    lines = [
        "# DupFinder agent configuration",
        "# Folders to scan are chosen per drive in the web UI.",
        "",
    ]
    for key, value in asdict(cfg).items():
        if key == "folders" and not value:
            continue
        if key in COMMENTS:
            lines.append(f"# {COMMENTS[key]}")
        lines.append(f"{key} = {_toml_value(value)}")
        lines.append("")
    path.write_text("\n".join(lines), encoding="utf-8")
    return path


# ------------------------------------------------------------------ .env handling
def find_env_file(start: Path | None = None) -> Path | None:
    """Look for the repo's .env in the current folder and its parents."""
    here = (start or Path.cwd()).resolve()
    for folder in [here, *here.parents][:5]:
        candidate = folder / ".env"
        if candidate.is_file():
            return candidate
        if (folder / "docker-compose.yml").is_file() and (folder / ".env.example").is_file():
            return candidate  # repo found but .env not created yet
    return None


def read_env(path: Path) -> dict[str, str]:
    values: dict[str, str] = {}
    if not path.is_file():
        return values
    for line in path.read_text(encoding="utf-8-sig").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        values[key.strip()] = value.strip().strip('"').strip("'")
    return values


def set_env_value(path: Path, key: str, value: str, rename_from: str | None = None) -> None:
    """Set KEY=value in a .env file, keeping comments and other lines."""
    if path.is_file():
        lines = path.read_text(encoding="utf-8-sig").splitlines()
    elif (path.parent / ".env.example").is_file():
        lines = (path.parent / ".env.example").read_text(encoding="utf-8-sig").splitlines()
    else:
        lines = []
    out, done = [], False
    for line in lines:
        name = line.split("=", 1)[0].strip() if "=" in line and not line.lstrip().startswith("#") else None
        if name == key or (rename_from and name == rename_from):
            if not done:
                out.append(f"{key}={value}")
                done = True
            continue
        out.append(line)
    if not done:
        out.append(f"{key}={value}")
    path.write_text("\n".join(out) + "\n", encoding="utf-8")


def hash_password(password: str, iterations: int = 600_000) -> str:
    """Same format the server checks: pbkdf2_sha256:<iterations>:<salt hex>:<hash hex>."""
    import hashlib

    salt = secrets.token_bytes(16)
    digest = hashlib.pbkdf2_hmac("sha256", password.encode(), salt, iterations)
    return f"pbkdf2_sha256:{iterations}:{salt.hex()}:{digest.hex()}"


def new_token() -> str:
    return secrets.token_urlsafe(32)


def token_from_env(env_path: Path) -> tuple[str, bool]:
    """Return (token, env_changed). Creates or migrates AGENT_TOKEN in .env when needed."""
    values = read_env(env_path)
    token = values.get("AGENT_TOKEN", "")
    if token not in TOKEN_PLACEHOLDERS:
        return token, False
    legacy = values.get("API_KEY", "")
    if legacy not in TOKEN_PLACEHOLDERS:
        set_env_value(env_path, "AGENT_TOKEN", legacy, rename_from="API_KEY")
        return legacy, True
    token = new_token()
    set_env_value(env_path, "AGENT_TOKEN", token, rename_from="API_KEY")
    return token, True
