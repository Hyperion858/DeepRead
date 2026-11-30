"""Per-platform cookie store + admin API.

The store must never leak cookie values through the status endpoint, must
reject a file for the wrong platform, and must hand yt-dlp the matching
Netscape file.
"""
from __future__ import annotations

import os
import stat

import pytest

from pipeline import cookies


BILI = (
    "# Netscape HTTP Cookie File\n"
    ".bilibili.com\tTRUE\t/\tTRUE\t1893456000\tSESSDATA\tsess-secret-123\n"
    ".bilibili.com\tTRUE\t/\tFALSE\t1893456000\tbili_jct\tcsrf-secret-456\n"
)


@pytest.fixture(autouse=True)
def _store(tmp_path):
    cookies.configure(tmp_path)


def test_netscape_round_trip_and_header(tmp_path):
    st = cookies.save("bilibili", BILI)
    assert st["configured"] is True
    assert st["count"] == 2
    assert st["has_login"] is True
    assert st["domains"] == ["bilibili.com"]

    stored = (tmp_path / "cookies" / "bilibili.txt").read_text(encoding="utf-8")
    assert stored.startswith("# Netscape HTTP Cookie File")
    assert "SESSDATA\tsess-secret-123" in stored
    assert cookies.header_for("bilibili") == (
        "SESSDATA=sess-secret-123; bili_jct=csrf-secret-456")
    if os.name == "posix":
        assert stat.S_IMODE((tmp_path / "cookies" / "bilibili.txt").stat().st_mode) == 0o600


def test_httponly_netscape_prefix_is_kept():
    """Chrome exports SESSDATA as `#HttpOnly_.bilibili.com` — it must not be
    mistaken for a comment line."""
    text = (
        "# Netscape HTTP Cookie File\n"
        "#HttpOnly_.bilibili.com\tTRUE\t/\tTRUE\t0\tSESSDATA\thttp-only-secret\n"
        ".bilibili.com\tTRUE\t/\tFALSE\t0\tbili_jct\tcsrf\n"
    )
    st = cookies.save("bilibili", text)
    assert st["count"] == 2
    assert st["has_login"] is True
    assert "SESSDATA=http-only-secret" in cookies.header_for("bilibili")


def test_json_import_filters_to_platform_domains():
    payload = """[
      {"domain": ".youtube.com", "name": "SID", "value": "sid-1",
       "path": "/", "secure": true, "expirationDate": 1893456000},
      {"domain": ".google.com", "name": "SAPISID", "value": "sap-1",
       "path": "/", "secure": true},
      {"domain": ".example.com", "name": "NOPE", "value": "x", "path": "/"}
    ]"""
    st = cookies.save("youtube", payload)
    assert st["count"] == 2
    assert st["has_login"] is True
    assert "example.com" not in st["domains"]
    args = cookies.ytdlp_cookie_args("https://youtu.be/abcdef")
    assert args[0] == "--cookies"
    assert args[1].endswith("youtube.txt")


def test_raw_header_import_and_warning():
    st = cookies.save("bilibili", "bili_jct=only-csrf; DedeUserID=42")
    assert st["count"] == 2
    assert st["has_login"] is False
    assert st["warnings"] and "SESSDATA" in st["warnings"][0]


def test_wrong_platform_is_rejected():
    wrong = '[{"domain": ".youtube.com", "name": "SID", "value": "abc", "path": "/"}]'
    with pytest.raises(ValueError):
        cookies.save("bilibili", wrong)
    assert cookies.status("bilibili")["configured"] is False


def test_platform_detection_and_legacy_fallback(tmp_path):
    assert cookies.platform_for_url("https://www.bilibili.com/video/BV1xx") == "bilibili"
    assert cookies.platform_for_url("https://b23.tv/abc") == "bilibili"
    assert cookies.platform_for_url("https://v.douyin.com/abc") == "douyin"
    assert cookies.platform_for_url("https://www.youtube.com/watch?v=x") == "youtube"
    assert cookies.platform_for_url("https://example.com/a.mp4") == ""

    legacy = tmp_path / "cookies.txt"
    legacy.write_text(BILI, encoding="utf-8")
    assert cookies.ytdlp_cookie_args("https://example.com/a.mp4") == [
        "--cookies", str(legacy)]


def test_delete_removes_only_that_platform():
    cookies.save("bilibili", BILI)
    cookies.save("youtube", "SID=sid-1; SAPISID=sap-1")
    assert cookies.delete("bilibili") is True
    assert cookies.status("bilibili")["configured"] is False
    assert cookies.status("youtube")["configured"] is True


# ------------------------------------------------------------------ API

def test_cookie_api_never_returns_values(app_api):
    client, _server = app_api
    resp = client.put("/api/cookies/bilibili", json={"text": BILI})
    assert resp.status_code == 200, resp.text
    assert "sess-secret-123" not in resp.text

    listing = client.get("/api/cookies")
    assert listing.status_code == 200, listing.text
    assert "sess-secret-123" not in listing.text
    bili = next(p for p in listing.json()["platforms"] if p["platform"] == "bilibili")
    assert bili["configured"] is True and bili["count"] == 2

    assert client.delete("/api/cookies/bilibili").status_code == 200
    listing = client.get("/api/cookies").json()["platforms"]
    assert next(p for p in listing if p["platform"] == "bilibili")["configured"] is False


def test_cookie_api_rejects_unknown_platform_and_bad_payload(app_api):
    client, _server = app_api
    assert client.put("/api/cookies/nope", json={"text": "a=b"}).status_code == 404
    assert client.put("/api/cookies/bilibili", json={"text": ""}).status_code == 400
    assert client.put("/api/cookies/bilibili", json={
        "text": '[{"domain": ".youtube.com", "name": "SID", "value": "x", "path": "/"}]',
    }).status_code == 400
