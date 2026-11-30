"""Backup & restore: zip course data (everything except media files) and
restore from such an archive. Media files are listed in a manifest so a
restored deployment can prompt for re-upload and match by name."""
from __future__ import annotations

import json
import os
import re
import shutil
import time
import uuid
import zipfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

COURSE_FILES = ("meta.json", "source.json", "lesson.json",
                "embedded.srt", "deleted_sentences.json")
COURSE_GLOB_FILES = ("progress_*.json", "calibration_*.json")
MATERIAL_FILES = ("material.json", "embedded.srt")

STALE_PART_SECONDS = 6 * 3600


def _sweep_stale_parts(backups_dir: Path) -> None:
    """Delete leftover .part archives from a crashed or killed backup.

    They are invisible to list_backups (the glob only matches *.zip) but they
    hold a full copy of the data on disk. Only old ones go: a .part touched in
    the last few hours may belong to a backup that is still being written.
    """
    cutoff = time.time() - STALE_PART_SECONDS
    try:
        for f in backups_dir.glob("*.part"):
            try:
                if f.stat().st_mtime < cutoff:
                    f.unlink()
            except OSError:
                continue  # locked or already gone — next run will retry
    except OSError:
        pass


def create_backup(data_dir: Path, backups_dir: Path, note: str = "",
                  include_media: bool = True) -> Path:
    """Zip config + course data (+ optionally media files) into backups_dir."""
    backups_dir.mkdir(parents=True, exist_ok=True)
    _sweep_stale_parts(backups_dir)
    ts = datetime.now().astimezone().strftime("%Y%m%d-%H%M%S")
    out = backups_dir / f"deepread-backup-{ts}.zip"
    # Write to "<name>.zip.<rand>.part" and rename at the end: a half-written
    # archive must never be visible as a real backup (list_backups used to pick
    # it up mid-write and report "(损坏的备份) 0MB"). The glob only matches
    # *.zip, so ".part" files stay invisible; the random suffix keeps two
    # same-second backups from clobbering each other's part file.
    part = out.with_name(f"{out.name}.{uuid.uuid4().hex[:8]}.part")
    media_manifest = []
    zf = zipfile.ZipFile(part, "w", zipfile.ZIP_DEFLATED)
    try:
        config = data_dir / "config.json"
        if config.exists():
            zf.write(config, "config.json")
        # auth database (users / grants / settings) as a JSON snapshot
        try:
            from db import export_for_backup
            zf.writestr("deepread_users.json", json.dumps(export_for_backup(), ensure_ascii=False, indent=2))
        except Exception:
            pass
        # courses
        for cdir in sorted((data_dir / "courses").iterdir()):
            if not cdir.is_dir():
                continue
            for name in COURSE_FILES:
                f = cdir / name
                if f.exists():
                    zf.write(f, f"courses/{cdir.name}/{name}")
            for pattern in COURSE_GLOB_FILES:
                for f in cdir.glob(pattern):
                    zf.write(f, f"courses/{cdir.name}/{f.name}")
        # materials (raw media library)
        materials_root = data_dir / "materials"
        if materials_root.exists():
            for mdir in sorted(materials_root.iterdir()):
                if not mdir.is_dir():
                    continue
                for name in MATERIAL_FILES:
                    f = mdir / name
                    if f.exists():
                        zf.write(f, f"materials/{mdir.name}/{name}")
                mat_path = mdir / "material.json"
                if mat_path.exists():
                    try:
                        mat = json.loads(mat_path.read_text(encoding="utf-8"))
                        mp = Path(mat.get("media_path", ""))
                        media_manifest.append({
                            "kind": "material",
                            "id": mdir.name,
                            "title": mat.get("title", ""),
                            "media_file": mp.name if mp else "",
                            "media_size": mp.stat().st_size if mp.exists() else 0,
                            "in_archive": bool(include_media and mp.exists()),
                        })
                        if include_media and mp.exists():
                            zf.write(mp, f"media/{mdir.name}/{mp.name}")
                    except Exception:
                        pass
        zf.writestr("media_manifest.json", json.dumps(media_manifest, ensure_ascii=False, indent=2))
        info = {
            "created_at": datetime.now().astimezone().isoformat(),
            "note": note,
            "include_media": bool(include_media),
            "app": "DeepRead",
            "version": 2,
        }
        zf.writestr("backup_info.json", json.dumps(info, ensure_ascii=False, indent=2))
        zf.close()
        _publish(part, out)  # atomic publish: readers see it complete or not at all
    finally:
        zf.close()  # no-op when already closed
        part.unlink(missing_ok=True)
    return out


def _publish(part: Path, out: Path, tries: int = 40, delay: float = 0.05) -> None:
    """os.replace with a short Windows retry: a concurrent list_backups() read
    handle on the target can make replace fail with PermissionError."""
    for i in range(tries):
        try:
            os.replace(part, out)
            return
        except PermissionError:
            if i == tries - 1:
                raise
            time.sleep(delay)


def _read_backup_info(f: Path, attempts: int = 4, delay: float = 0.03) -> dict[str, Any] | None:
    """Read backup_info.json, retrying briefly before giving up.

    Publishing a backup is an os.replace() onto the final name; on Windows a
    reader that opened the old file at that instant can fail with
    FileNotFoundError/PermissionError. Retrying keeps a perfectly good backup
    from being labelled "(损坏的备份)"; a truly broken archive fails every try."""
    for i in range(attempts):
        try:
            with zipfile.ZipFile(f) as zf:
                return json.loads(zf.read("backup_info.json"))
        except Exception:
            if i == attempts - 1:
                return None
            time.sleep(delay)
    return None


def list_backups(backups_dir: Path) -> list[dict[str, Any]]:
    backups_dir.mkdir(parents=True, exist_ok=True)
    items = []
    # only real archives: a half-written "*.zip.<rand>.part" never matches
    for f in sorted(backups_dir.glob("deepread-backup-*.zip"), reverse=True):
        info = _read_backup_info(f)
        if info is None:
            items.append({"file": f.name, "created_at": "", "note": "(损坏的备份)",
                          "size_mb": 0, "auto": False, "has_media": False})
            continue
        try:
            size_mb = f.stat().st_size / 1024 / 1024
        except OSError:
            size_mb = 0
        items.append({
            "file": f.name,
            "created_at": info.get("created_at", ""),
            "note": info.get("note", ""),
            "size_mb": round(size_mb, 1),
            "auto": bool(info.get("note") == "auto"),
            "has_media": bool(info.get("include_media")),
        })
    return items


def restore_backup(data_dir: Path, archive: Path) -> dict[str, Any]:
    """Restore config, users, course/material JSON and archived media.

    Media entries are written back into ``materials/<mid>/`` and the
    material's ``media_path`` is updated; a missing file is reported in
    ``missing_media`` so the UI can ask for a re-upload."""
    result = {"courses": 0, "config": False, "missing_media": []}
    with zipfile.ZipFile(archive) as zf:
        names = zf.namelist()
        if "backup_info.json" not in names:
            raise ValueError("不是有效的 DeepRead 备份文件")
        # security: reject path traversal / absolute paths before any write
        _NAME_RE = re.compile(r"^(config\.json|backup_info\.json|media_manifest\.json|deepread_users\.json|"
                              r"(courses|materials|media)/[A-Za-z0-9_-]+/[\w.-]+)$")
        for n in names:
            if n.endswith("/") or ".." in n or n.startswith("/") or "\\" in n or not _NAME_RE.match(n):
                raise ValueError(f"备份包含非法路径: {n[:80]}")
        # config
        if "config.json" in names:
            tmp = data_dir / "config.json.tmp"
            tmp.write_bytes(zf.read("config.json"))
            tmp.replace(data_dir / "config.json")
            result["config"] = True
        # users / grants / settings
        if "deepread_users.json" in names:
            try:
                from db import import_from_backup
                import_from_backup(json.loads(zf.read("deepread_users.json")))
                result["users"] = True
            except Exception:
                pass
        # courses
        course_dirs = set()
        for n in names:
            if n.startswith("courses/") and n.endswith(".json"):
                course_dirs.add(n.split("/")[1])
        for cid in course_dirs:
            cdir = data_dir / "courses" / cid
            cdir.mkdir(parents=True, exist_ok=True)
            for name in COURSE_FILES:
                arc = f"courses/{cid}/{name}"
                if arc in names:
                    (cdir / name).write_bytes(zf.read(arc))
            prefix = f"courses/{cid}/"
            for arc in names:
                fname = arc[len(prefix):] if arc.startswith(prefix) else ""
                if fname.startswith(("progress_", "calibration_")) and fname.endswith(".json"):
                    (cdir / fname).write_bytes(zf.read(arc))
            result["courses"] += 1
        # materials
        material_dirs = set()
        for n in names:
            if n.startswith("materials/") and n.endswith(".json"):
                material_dirs.add(n.split("/")[1])
        for mid in material_dirs:
            mdir = data_dir / "materials" / mid
            mdir.mkdir(parents=True, exist_ok=True)
            for name in MATERIAL_FILES:
                arc = f"materials/{mid}/{name}"
                if arc in names:
                    (mdir / name).write_bytes(zf.read(arc))
        result["materials"] = len(material_dirs)
        # media files (present when the archive was created with media included)
        media_by_material: dict[str, list[str]] = {}
        for n in names:
            if n.startswith("media/") and n.count("/") == 2:
                media_by_material.setdefault(n.split("/")[1], []).append(n)
        for mid in material_dirs:
            mdir = data_dir / "materials" / mid
            for arc in media_by_material.get(mid, []):
                filename = Path(arc).name
                dest = mdir / filename
                tmp = dest.with_suffix(dest.suffix + ".tmp")
                tmp.write_bytes(zf.read(arc))
                tmp.replace(dest)
                result["media_restored"] = result.get("media_restored", 0) + 1
            mat_path = mdir / "material.json"
            if not mat_path.exists():
                continue
            try:
                mat = json.loads(mat_path.read_text(encoding="utf-8"))
                expected = Path(mat.get("media_path", "")).name
                candidate = mdir / expected
                if expected and candidate.exists():
                    mat["media_path"] = str(candidate)
                    mat_path.write_text(json.dumps(mat, ensure_ascii=False, indent=2),
                                        encoding="utf-8")
            except Exception:
                pass
        # check media presence for every course + material
        for cid in course_dirs:
            meta_path = data_dir / "courses" / cid / "meta.json"
            if meta_path.exists():
                try:
                    meta = json.loads(meta_path.read_text(encoding="utf-8"))
                    mp = Path(meta.get("media_path", ""))
                    if not mp.exists():
                        result["missing_media"].append({
                            "course_id": cid,
                            "title": meta.get("title", ""),
                            "media_file": mp.name if mp else "",
                        })
                except Exception:
                    pass
        # media manifest for reference
        if "media_manifest.json" in names:
            (data_dir / "backups" / "last_restore_manifest.json").write_bytes(zf.read("media_manifest.json"))
    return result


def attach_media(cid: str, data_dir: Path, media_file: Path) -> dict[str, Any]:
    """Re-link a re-uploaded media file to a restored course or material.

    Tries course data/courses/<cid>/meta.json first, then material
    data/materials/<cid>/material.json — matched by expected filename."""
    for kind, rel in (("course", "courses"), ("material", "materials")):
        info_path = data_dir / rel / cid / ("meta.json" if kind == "course" else "material.json")
        if not info_path.exists():
            continue
        info = json.loads(info_path.read_text(encoding="utf-8"))
        expected = Path(info.get("media_path", "")).name
        if media_file.name != expected:
            return {"ok": False, "detail": f"文件名不匹配：需要 {expected}"}
        if kind == "course" and info.get("material_id"):
            dest_dir = data_dir / "materials" / str(info["material_id"])
        else:
            dest_dir = data_dir / rel / cid
        dest = dest_dir / media_file.name
        dest.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(media_file, dest)
        info["media_path"] = str(dest)
        info_path.write_text(json.dumps(info, ensure_ascii=False, indent=2), encoding="utf-8")
        return {"ok": True}
    raise FileNotFoundError("课程或素材不存在")
