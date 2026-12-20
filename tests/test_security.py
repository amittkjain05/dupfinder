# SPDX-License-Identifier: Apache-2.0
"""Security checks: path confinement on the agent, redirect and header hardening on the server."""

import pytest

from app.services import valid_trash_path
from app.web import _safe_next
from dupfinder_agent.trash import UnsafePath, to_abs, trash_abs


@pytest.mark.parametrize("rel", ["../x", "a/../../x", "..", "a/.."])
def test_to_abs_refuses_parent_dirs(tmp_path, rel):
    with pytest.raises(UnsafePath):
        to_abs(str(tmp_path), rel)


def test_to_abs_allows_normal_paths(tmp_path):
    assert to_abs(str(tmp_path), "Photos/2024/a.jpg").startswith(str(tmp_path))
    assert to_abs(str(tmp_path), "") == str(tmp_path)


def test_trash_abs_must_be_in_trash(tmp_path):
    assert trash_abs(str(tmp_path), ".dupfinder/trash/1/a.jpg")
    for bad in ["Documents/a.docx", ".dupfinder/trash/../../a", ".dupfinder/other/a"]:
        with pytest.raises(UnsafePath):
            trash_abs(str(tmp_path), bad)


def test_server_validates_trash_path():
    assert valid_trash_path(".dupfinder/trash/42/photo.jpg")
    assert valid_trash_path("recycle-bin:")
    for bad in ["Users/me/a.txt", ".dupfinder/trash/../../x", ".dupfinder/trash/1/..\\..\\x", "C:/x"]:
        assert not valid_trash_path(bad)


@pytest.mark.parametrize(
    "target", ["//evil.com", "/\\evil.com", "https://evil.com", "evil.com", "/\t/evil.com"]
)
def test_safe_next_blocks_open_redirects(target):
    assert _safe_next(target) == "/"


def test_safe_next_keeps_local_paths():
    assert _safe_next("/duplicates?scope=all") == "/duplicates?scope=all"


def test_security_headers(app_client):
    r = app_client.get("/healthz")
    assert r.headers["X-Frame-Options"] == "DENY"
    assert r.headers["X-Content-Type-Options"] == "nosniff"
    assert "frame-ancestors 'none'" in r.headers["Content-Security-Policy"]


def test_login_rejects_cross_site_post(app_client):
    r = app_client.post(
        "/login", data={"password": "x"}, headers={"Origin": "http://evil.example"}, follow_redirects=False
    )
    assert r.status_code == 403
