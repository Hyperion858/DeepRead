"""Subtitle track for the material player.

`/api/materials/{mid}/subtitles.vtt` powers the <track> inside the material
player dialog. It prefers downloaded CC sidecars (English timing + Chinese
translation) and falls back to the linked course's lesson timeline, so an
already-generated course still shows captions while the raw material plays.
"""
from __future__ import annotations

import json


def _write_material(server, tmp_path, monkeypatch, *, course_id=""):
    mids = tmp_path / "materials"
    monkeypatch.setattr(server, "MATERIALS_DIR", mids)
    monkeypatch.setattr(server, "COURSES_DIR", tmp_path / "courses")
    mid = "mat0001"
    mdir = mids / mid
    mdir.mkdir(parents=True)
    media = mdir / "media.mp4"
    media.write_bytes(b"")
    (mdir / "material.json").write_text(json.dumps({
        "id": mid,
        "title": "测试素材",
        "media_path": str(media),
        "course_id": course_id,
        "status": "ready",
    }), encoding="utf-8")
    return mid, mdir


def _write_sidecars(mdir):
    (mdir / "media.en.srt").write_text(
        "1\n00:00:01,000 --> 00:00:02,000\nHello there.\n\n"
        "2\n00:00:02,100 --> 00:00:03,400\nHow are you today?\n\n",
        encoding="utf-8")
    (mdir / "media.zh.srt").write_text(
        "1\n00:00:01,000 --> 00:00:03,400\n你好，你今天怎么样？\n\n"
        "2\n00:00:04,000 --> 00:00:05,000\n很高兴见到你。\n\n",
        encoding="utf-8")


def test_material_vtt_prefers_cc_sidecars(app_api, tmp_path, monkeypatch):
    client, server = app_api
    mid, mdir = _write_material(server, tmp_path, monkeypatch)
    _write_sidecars(mdir)

    resp = client.get(f"/api/materials/{mid}/subtitles.vtt")
    assert resp.status_code == 200, resp.text
    body = resp.text
    assert body.startswith("WEBVTT")
    # English timing owns the cue, Chinese rides along as the second line
    assert "00:00:01.000 --> 00:00:02.000" in body
    assert "Hello there.\n你好，你今天怎么样？" in body


def test_material_vtt_falls_back_to_the_course_lesson(app_api, tmp_path, monkeypatch):
    client, server = app_api
    cid = "crs0001"
    mid, _ = _write_material(server, tmp_path, monkeypatch, course_id=cid)
    cdir = tmp_path / "courses" / cid
    cdir.mkdir(parents=True)
    (cdir / "lesson.json").write_text(json.dumps({
        "sentences": [
            {"start": 5.0, "end": 7.2, "text": "Good morning.", "translation": "早上好。"},
            {"start": 7.5, "end": 9.0, "text": "", "translation": ""},   # skipped
        ],
    }), encoding="utf-8")

    resp = client.get(f"/api/materials/{mid}/subtitles.vtt")
    assert resp.status_code == 200, resp.text
    assert "00:00:05.000 --> 00:00:07.200" in resp.text
    assert "Good morning.\n早上好。" in resp.text


def test_material_vtt_404_without_any_source(app_api, tmp_path, monkeypatch):
    client, server = app_api
    mid, _ = _write_material(server, tmp_path, monkeypatch)
    resp = client.get(f"/api/materials/{mid}/subtitles.vtt")
    assert resp.status_code == 404
