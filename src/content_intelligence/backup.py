"""Validated, reference-safe data-root backups and restores."""
from __future__ import annotations

import hashlib
import json
import os
import shutil
import sqlite3
import tempfile
import zipfile
from datetime import datetime, timezone
from pathlib import Path, PurePosixPath
from typing import Any
from urllib.parse import quote

from content_intelligence.storage import _SingleWriter

MANIFEST = "ci-backup-manifest.json"


class BackupError(RuntimeError):
    pass


def create_backup(config: dict[str, Any], output: str | Path) -> dict[str, Any]:
    root = Path(config["storage"]["root"]).expanduser()
    if not root.is_absolute():
        root = Path(config["_config_dir"]) / root
    root = root.resolve()
    target = Path(output).expanduser().resolve()
    if target == root or target.is_relative_to(root):
        raise BackupError("backup output cannot be inside the live data root")
    mode = config["storage"]["mode"]
    database = root / config["storage"].get("sqlite", "index.sqlite")
    if mode in {"sqlite", "hybrid"} and not database.resolve().is_relative_to(root):
        raise BackupError("SQLite index must resolve inside storage.root for a complete backup")
    if target.exists() or target.is_symlink():
        raise BackupError("backup output already exists")
    target.parent.mkdir(parents=True, exist_ok=True)
    jobs = root / "jobs"
    scheduler_lock = _SingleWriter(jobs / ".scheduler.lock")
    storage_locks = []
    temporary = target.with_name(target.name + f".{os.urandom(4).hex()}.tmp")
    try:
        if mode in {"file", "hybrid"}:
            storage_locks.append(_SingleWriter(root / ".file-writer.lock"))
        if mode in {"sqlite", "hybrid"}:
            storage_locks.append(_SingleWriter(database.with_name(database.name + ".writer.lock")))
        entries = []
        with zipfile.ZipFile(temporary, "x", compression=zipfile.ZIP_DEFLATED, allowZip64=True) as archive:
            for path in sorted(root.rglob("*")):
                if path.is_symlink():
                    raise BackupError(f"data root contains a symbolic link: {path.relative_to(root)}")
                if not path.is_file() or path.name.endswith((".writer.lock", ".lock")):
                    continue
                relative = path.relative_to(root).as_posix()
                if relative.endswith(("-wal", "-shm")):
                    continue
                content = _sqlite_snapshot(path) if path.suffix == ".sqlite" else path.read_bytes()
                archive.writestr(relative, content)
                entries.append({"path": relative, "size_bytes": len(content),
                                "sha256": hashlib.sha256(content).hexdigest()})
            manifest = {"schema_version": "1.0", "app_version": "0.1.0",
                        "created_at": datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"),
                        "components": ["database", "assets", "checkpoints", "jobs", "requests", "exports"],
                        "entries": entries}
            archive.writestr(MANIFEST, json.dumps(manifest, ensure_ascii=False, sort_keys=True, indent=2) + "\n")
        os.replace(temporary, target)
        return {**manifest, "archive": str(target), "archive_sha256": _sha256(target)}
    except Exception:
        temporary.unlink(missing_ok=True)
        raise
    finally:
        for lock in reversed(storage_locks):
            lock.close()
        scheduler_lock.close()


def restore_backup(archive_path: str | Path, target: str | Path) -> dict[str, Any]:
    source = Path(archive_path).expanduser().resolve()
    destination = Path(target).expanduser().resolve()
    if not source.is_file():
        raise BackupError("backup archive does not exist")
    if destination.exists() or destination.is_symlink():
        raise BackupError("restore target already exists; restore requires a new directory")
    destination.parent.mkdir(parents=True, exist_ok=True)
    staging = Path(tempfile.mkdtemp(prefix=f".{destination.name}.restore-", dir=destination.parent))
    try:
        with zipfile.ZipFile(source, "r") as archive:
            names = archive.namelist()
            if len(names) != len(set(names)) or MANIFEST not in names:
                raise BackupError("archive has duplicate paths or no manifest")
            manifest = json.loads(archive.read(MANIFEST))
            expected = {entry["path"]: entry for entry in manifest.get("entries", [])}
            if set(names) - {MANIFEST} != set(expected):
                raise BackupError("archive entries do not match manifest")
            for name in names:
                if name == MANIFEST:
                    continue
                relative = PurePosixPath(name)
                if (relative.is_absolute() or any(part in {"", ".", ".."} for part in name.split("/"))
                        or "\\" in name or ":" in name):
                    raise BackupError("archive contains an unsafe path")
                entry = expected[name]
                content = archive.read(name)
                if len(content) != entry["size_bytes"] or hashlib.sha256(content).hexdigest() != entry["sha256"]:
                    raise BackupError(f"archive digest mismatch: {name}")
                output = staging.joinpath(*relative.parts)
                output.parent.mkdir(parents=True, exist_ok=True)
                output.write_bytes(content)
        _verify_sqlite(staging)
        _verify_file_assets(staging)
        staging.rename(destination)
        return {"restored_to": str(destination), "entries": len(expected),
                "manifest": manifest, "archive_sha256": _sha256(source)}
    except Exception as exc:
        shutil.rmtree(staging, ignore_errors=True)
        if isinstance(exc, BackupError):
            raise
        raise BackupError("backup restore failed validation") from exc


def _sqlite_snapshot(path: Path) -> bytes:
    fd, name = tempfile.mkstemp(prefix=".ci-backup-", suffix=".sqlite")
    os.close(fd)
    try:
        source = sqlite3.connect(path)
        target = sqlite3.connect(name)
        try:
            source.backup(target)
            result = target.execute("PRAGMA integrity_check").fetchone()[0]
            if result != "ok":
                raise BackupError(f"SQLite integrity check failed: {path.name}")
        finally:
            target.close()
            source.close()
        return Path(name).read_bytes()
    finally:
        Path(name).unlink(missing_ok=True)


def _verify_sqlite(root: Path) -> None:
    for path in root.rglob("*.sqlite"):
        db = sqlite3.connect(f"file:{quote(path.as_posix(), safe='/:')}?mode=ro", uri=True)
        try:
            if db.execute("PRAGMA integrity_check").fetchone()[0] != "ok":
                raise BackupError(f"restored SQLite integrity check failed: {path.name}")
            tables = {row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            if "content_assets" in tables:
                for content, digest, size in db.execute("SELECT content,sha256,size_bytes FROM content_assets"):
                    if content is None or len(content) != size or hashlib.sha256(content).hexdigest() != digest:
                        raise BackupError(f"restored SQLite asset integrity check failed: {path.name}")
        finally:
            db.close()


def _verify_file_assets(root: Path) -> None:
    for item_path in root.glob("datasets/*/items/*/*/item.json"):
        try:
            item = json.loads(item_path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            raise BackupError("backup contains an invalid ContentItem") from exc
        for asset in item.get("assets", []):
            rel = PurePosixPath(asset.get("path", ""))
            if rel.is_absolute() or any(part in {"", ".", ".."} for part in rel.parts):
                raise BackupError("ContentItem contains an unsafe asset path")
            path = root.joinpath(*rel.parts).resolve()
            if not path.is_relative_to(root.resolve()) or not path.is_file():
                raise BackupError(f"backup is missing an asset referenced by {item.get('id')}")
            if path.stat().st_size != asset.get("size_bytes") or _sha256(path) != asset.get("sha256"):
                raise BackupError(f"restored asset integrity check failed: {asset.get('sha256')}")


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()
