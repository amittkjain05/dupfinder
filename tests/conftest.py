# SPDX-License-Identifier: Apache-2.0
import os
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "server"))
sys.path.insert(0, str(ROOT / "agent"))

os.environ.setdefault("DATABASE_URL", "sqlite://")  # in-memory unless CI provides Postgres
os.environ["AGENT_TOKEN"] = "test-key"
os.environ.setdefault("SESSION_SECRET", "test-session-secret")
# Web UI password "test-pass" (few iterations to keep the tests fast).
os.environ["UI_PASSWORD_HASH"] = (
    "pbkdf2_sha256:1000:00112233445566778899aabbccddeeff:"
    + __import__("hashlib")
    .pbkdf2_hmac("sha256", b"test-pass", bytes.fromhex("00112233445566778899aabbccddeeff"), 1000)
    .hex()
)


@pytest.fixture()
def app_client(tmp_path, monkeypatch):
    from fastapi.testclient import TestClient

    from app.db import Base, init_engine
    from app.main import create_app

    monkeypatch.setenv("DUPFINDER_HOME", str(tmp_path / "agent-home"))
    from app import models  # noqa: F401

    Base.metadata.drop_all(init_engine(os.environ["DATABASE_URL"]))  # start from a clean database
    with TestClient(create_app()) as client:
        r = client.post("/login", data={"password": "test-pass", "next": "/"})
        assert r.status_code == 200, r.text
        yield client
    # Clean slate for the next test (matters when DATABASE_URL is a real Postgres).
    engine = init_engine(os.environ["DATABASE_URL"])
    Base.metadata.drop_all(engine)


@pytest.fixture()
def agent(app_client):
    from dupfinder_agent.client import ServerClient
    from dupfinder_agent.config import Config

    cfg = Config(server_url="http://testserver", agent_token="test-key", notify=False)
    return cfg, ServerClient(cfg, http=app_client)
