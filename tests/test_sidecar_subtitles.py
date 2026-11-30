"""Downloaded subtitle sidecars: parse English + Chinese tracks, attach the
translation to matching cues, and prefer sidecars over ffprobe."""
from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

from pipeline import cookies, fetcher
from pipeline.align import _prep_cues, fuse
from pipeline.subtitles import extract_subtitle_channel, sidecar_cues


def _srt(*cues: tuple[float, float, str]) -> str:
    def ts(sec: float) -> str:
        h, rem = divmod(sec, 3600)
        m, s = divmod(rem, 60)
        return f"{int(h):02d}:{int(m):02d}:{s:06.3f}".replace(".", ",")

    return "\n\n".join(
        f"{i + 1}\n{ts(start)} --> {ts(end)}\n{text}"
        for i, (start, end, text) in enumerate(cues)
    ) + "\n"


def _material(tmp_path, name="media"):
    media = tmp_path / f"{name}.mp4"
    media.write_bytes(b"not-a-real-video")
    return media


def test_sidecar_english_plus_chinese_translation(tmp_path):
    media = _material(tmp_path)
    (tmp_path / "media.en.srt").write_text(_srt(
        (0.0, 2.0, "Hello there."),
        (2.0, 4.0, "This is a test."),
        (4.0, 6.0, "Goodbye now."),
    ), encoding="utf-8")
    (tmp_path / "media.zh-Hans.srt").write_text(_srt(
        (0.0, 2.0, "你好。"),
        (2.0, 4.0, "这是一个测试。"),
        (4.0, 6.0, "再见。"),
    ), encoding="utf-8")

    cues = sidecar_cues(media)
    assert len(cues) == 3
    assert [c["text"] for c in cues] == ["Hello there.", "This is a test.", "Goodbye now."]
    assert [c["caption_translation"] for c in cues] == ["你好。", "这是一个测试。", "再见。"]
    assert all(c["source"] == "subtitle" and c["lang"] == "en" for c in cues)


def test_sidecar_is_used_without_probing(tmp_path, monkeypatch):
    media = _material(tmp_path)
    (tmp_path / "media.en.srt").write_text(_srt(
        (0.0, 1.0, "One two."),
        (1.0, 2.0, "Three four."),
        (2.0, 3.0, "Five six."),
    ), encoding="utf-8")

    def _boom(_path):
        raise AssertionError("ffprobe must not run when a sidecar exists")

    monkeypatch.setattr("pipeline.subtitles.probe_subtitle_streams", _boom)
    cues = extract_subtitle_channel(media, tmp_path)
    assert len(cues) == 3 and cues[0]["source"] == "subtitle"


def test_chinese_only_sidecar_is_not_promoted(tmp_path):
    media = _material(tmp_path)
    (tmp_path / "media.zh.srt").write_text(_srt(
        (0.0, 1.0, "第一句。"),
        (1.0, 2.0, "第二句。"),
        (2.0, 3.0, "第三句。"),
    ), encoding="utf-8")
    assert sidecar_cues(media) == []


def test_shared_chinese_cue_is_not_duplicated(tmp_path):
    """One Chinese cue spanning two English rows says neither row's translation;
    applying it to both would put the full sentence on the first half."""
    media = _material(tmp_path)
    (tmp_path / "media.en.srt").write_text(_srt(
        (0.0, 2.0, "First half."),
        (2.0, 4.0, "Second half."),
        (4.0, 6.0, "Last line."),
    ), encoding="utf-8")
    (tmp_path / "media.zh.srt").write_text(_srt(
        (0.0, 4.0, "两半合起来。"),
        (4.0, 6.0, "最后一句。"),
    ), encoding="utf-8")

    cues = sidecar_cues(media)
    assert "caption_translation" not in cues[0]
    assert "caption_translation" not in cues[1]
    assert cues[2]["caption_translation"] == "最后一句。"


def test_prep_cues_keeps_sidecar_translation():
    out = _prep_cues([{
        "start": 0.0, "end": 2.0, "text": "Hello there.",
        "caption_translation": "你好。", "source": "subtitle",
    }])
    assert out[0]["caption_translation"] == "你好。"


def test_fuse_keeps_sidecar_text_and_translation():
    cues = [
        {"start": 0.0, "end": 2.0, "text": "Hello there.",
         "caption_translation": "你好。", "source": "subtitle"},
        {"start": 2.0, "end": 4.0, "text": "This is a test.",
         "caption_translation": "这是一个测试。", "source": "subtitle"},
    ]
    asr = [
        {"start": 0.0, "end": 2.0, "text": "Hello there.", "lang": "en"},
        {"start": 2.0, "end": 4.0, "text": "This is a test.", "lang": "en"},
    ]
    out = fuse(asr, cues, None, cfg={})
    assert [s["text"] for s in out] == ["Hello there.", "This is a test."]
    assert [s["translation"] for s in out] == ["你好。", "这是一个测试。"]
    assert all(s["source"] == "subtitle" and not s["uncertain"] for s in out)


def test_subtitle_langs_from_filenames():
    assert fetcher._subtitle_langs(
        [Path("media.en.srt"), Path("media.zh.srt"), Path("media.srt")],
        "media",
    ) == ["en", "zh"]


def test_download_subtitles_uses_platform_cookie(tmp_path, monkeypatch):
    cookies.configure(tmp_path)
    cookies.save("bilibili", (
        "# Netscape HTTP Cookie File\n"
        ".bilibili.com\tTRUE\t/\tTRUE\t0\tSESSDATA\tsecret\n"
    ))
    media_dir = tmp_path / "mat"
    media_dir.mkdir()
    seen = {}

    def fake_run(cmd, **kwargs):
        seen["cmd"] = cmd
        template = Path(cmd[cmd.index("-o") + 1])
        template.parent.joinpath("media.en.srt").write_text(_srt(
            (0, 1, "a b."), (1, 2, "c d."), (2, 3, "e f.")), encoding="utf-8")
        template.parent.joinpath("media.zh.srt").write_text(_srt(
            (0, 1, "甲。"), (1, 2, "乙。"), (2, 3, "丙。")), encoding="utf-8")
        return SimpleNamespace(returncode=0, stderr=b"")

    monkeypatch.setattr(fetcher.subprocess, "run", fake_run)
    result = fetcher.download_subtitles(
        "https://www.bilibili.com/video/BV1xx", media_dir, "media")
    assert result["subtitles"] == ["media.en.srt", "media.zh.srt"]
    assert result["subtitle_langs"] == ["en", "zh"]
    assert (media_dir / "media.en.srt").exists()
    assert (media_dir / "media.zh.srt").exists()
    assert "--skip-download" in seen["cmd"]
    assert "--write-subs" in seen["cmd"]
    assert "--cookies" in seen["cmd"]
    assert str(tmp_path / "cookies" / "bilibili.txt") in seen["cmd"]


def test_download_subtitles_keeps_existing_when_no_tracks(tmp_path, monkeypatch):
    media_dir = tmp_path / "mat"
    media_dir.mkdir()
    old = media_dir / "media.en.srt"
    old.write_text(_srt((0, 1, "a b."), (1, 2, "c d.")), encoding="utf-8")
    called = {"run": False}

    def fake_run(cmd, **kwargs):
        called["run"] = True
        return SimpleNamespace(returncode=0, stderr=b"")

    monkeypatch.setattr(fetcher.subprocess, "run", fake_run)
    result = fetcher.download_subtitles(
        "https://www.bilibili.com/video/BV1xx", media_dir, "media")
    assert called["run"] is True
    assert result["subtitles"] == []
    assert old.exists()


def test_download_subtitles_keeps_existing_on_no_subtitle_error(tmp_path, monkeypatch):
    media_dir = tmp_path / "mat"
    media_dir.mkdir()
    old = media_dir / "media.en.srt"
    old.write_text(_srt((0, 1, "a b."), (1, 2, "c d.")), encoding="utf-8")

    def fake_run(cmd, **kwargs):
        return SimpleNamespace(
            returncode=1,
            stderr=b"ERROR: There are no subtitles for the requested languages",
        )

    monkeypatch.setattr(fetcher.subprocess, "run", fake_run)
    result = fetcher.download_subtitles(
        "https://www.bilibili.com/video/BV1xx", media_dir, "media")
    assert result["subtitles"] == []
    assert old.exists()
