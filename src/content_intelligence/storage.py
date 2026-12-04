"""Small, synchronous persistence backends for committed ContentItems."""
from __future__ import annotations

import json
import os
import sqlite3
import tempfile
import threading
from pathlib import Path
from typing import Any, Protocol

from content_intelligence.content_item import content_identity, content_revision_hash


class StorageError(RuntimeError):
    pass


class Storage(Protocol):
    def put(self, dataset: str, item: dict[str, Any]) -> str: ...
    def get(self, identity: str, revision: int | None = None) -> dict[str, Any] | None: ...
    def query(self, dataset: str, item_type: str | None = None, limit: int = 100) -> list[dict[str, Any]]: ...
    def checkpoint(self, source_id: str, value: str) -> None: ...
    def get_checkpoint(self, source_id: str) -> str | None: ...
    def export(self, dataset: str) -> list[dict[str, Any]]: ...
    def close(self) -> None: ...


class _SingleWriter:
    def __init__(self, path: Path):
        self.path = path
        self.path.parent.mkdir(parents=True, exist_ok=True)
        try:
            self.fd = os.open(self.path, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
            os.write(self.fd, str(os.getpid()).encode("ascii"))
        except FileExistsError as exc:
            raise StorageError(f"another writer holds lock: {self.path}") from exc

    def close(self) -> None:
        if getattr(self, "fd", None) is not None:
            os.close(self.fd)
            self.fd = None
            self.path.unlink(missing_ok=True)


class FileStorage:
    def __init__(self, root: str | Path):
        self.root = Path(root).resolve()
        self.root.mkdir(parents=True, exist_ok=True)
        self._lock = _SingleWriter(self.root / ".file-writer.lock")
        self._mutex = threading.Lock()

    def put(self, dataset: str, item: dict[str, Any]) -> str:
        identity = content_identity(item)
        digest = content_revision_hash(item)
        with self._mutex:
            existing = self._latest(identity)
            if existing and existing["content_hash"] == digest:
                return "unchanged"
            revision = existing["revision"] + 1 if existing else 1
            stored = {**item, "id": identity, "revision": revision, "content_hash": digest}
            _atomic_json(self._item_path(dataset, identity, revision), stored)
            _atomic_json(self.root / "datasets" / dataset / "items" / identity / "latest.json",
                         {"revision": revision, "content_hash": digest})
            return "inserted" if revision == 1 else "updated"

    def get(self, identity: str, revision: int | None = None) -> dict[str, Any] | None:
        item_dir = self.root / "datasets"
        for dataset_dir in item_dir.iterdir() if item_dir.exists() else []:
            base = dataset_dir / "items" / identity
            item_revision = revision
            if revision is None:
                latest = base / "latest.json"
                if latest.is_file():
                    item_revision = json.loads(latest.read_text(encoding="utf-8"))["revision"]
            path = self._item_path(dataset_dir.name, identity, item_revision) if item_revision else None
            if path and path.is_file():
                return json.loads(path.read_text(encoding="utf-8"))
        return None

    def query(self, dataset: str, item_type: str | None = None, limit: int = 100) -> list[dict[str, Any]]:
        if limit <= 0:
            raise ValueError("limit must be positive")
        base = self.root / "datasets" / dataset / "items"
        items = []
        if base.exists():
            for latest_path in base.glob("*/latest.json"):
                record = json.loads(latest_path.read_text(encoding="utf-8"))
                path = latest_path.parent / str(record["revision"]) / "item.json"
                if path.is_file():
                    item = json.loads(path.read_text(encoding="utf-8"))
                    if item_type is None or item.get("type") == item_type:
                        items.append(item)
        return items[:limit]

    def checkpoint(self, source_id: str, value: str) -> None:
        path = self.root / "checkpoints" / f"{source_id}.json"
        _atomic_json(path, {"cursor": value})

    def get_checkpoint(self, source_id: str) -> str | None:
        path = self.root / "checkpoints" / f"{source_id}.json"
        return json.loads(path.read_text(encoding="utf-8")).get("cursor") if path.is_file() else None

    def export(self, dataset: str) -> list[dict[str, Any]]:
        return self.query(dataset, limit=1_000_000)

    def close(self) -> None:
        self._lock.close()

    def _latest(self, identity: str) -> dict[str, Any] | None:
        base = self.root / "datasets"
        if not base.exists():
            return None
        candidates = []
        for dataset_dir in base.iterdir():
            latest = dataset_dir / "items" / identity / "latest.json"
            if latest.is_file():
                candidates.append(json.loads(latest.read_text(encoding="utf-8")))
        return max(candidates, key=lambda value: value["revision"], default=None)

    def _item_path(self, dataset: str, identity: str, revision: int) -> Path:
        return self.root / "datasets" / dataset / "items" / identity / str(revision) / "item.json"


class SQLiteStorage:
    def __init__(self, path: str | Path):
        self.path = Path(path).resolve()
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = _SingleWriter(self.path.with_name(self.path.name + ".writer.lock"))
        self.db = sqlite3.connect(self.path)
        self.db.row_factory = sqlite3.Row
        self.db.execute("PRAGMA foreign_keys=ON")
        self.db.executescript("""
            CREATE TABLE IF NOT EXISTS items (
              identity TEXT NOT NULL, revision INTEGER NOT NULL, content_hash TEXT NOT NULL,
              payload TEXT NOT NULL, created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
              PRIMARY KEY(identity, revision));
            CREATE TABLE IF NOT EXISTS dataset_items (
              dataset TEXT NOT NULL, identity TEXT NOT NULL,
              PRIMARY KEY(dataset, identity));
            CREATE TABLE IF NOT EXISTS checkpoints (
              source_id TEXT PRIMARY KEY, cursor TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS change_outbox (
              sequence INTEGER PRIMARY KEY AUTOINCREMENT, identity TEXT NOT NULL,
              revision INTEGER NOT NULL, operation TEXT NOT NULL DEFAULT 'upsert');
            CREATE VIEW IF NOT EXISTS v_content_items_v1 AS
              SELECT i.identity AS id, i.revision, json_extract(i.payload,'$.type') AS type,
                     json_extract(i.payload,'$.title') AS title,
                     json_extract(i.payload,'$.source.url') AS source_url,
                     json_extract(i.payload,'$.source.published_at') AS published_at,
                     json_extract(i.payload,'$.fetched_at') AS fetched_at,
                     json_extract(i.payload,'$.rights.status') AS rights,
                     json_extract(i.payload,'$.status') AS status
              FROM items i WHERE i.revision=(SELECT MAX(j.revision) FROM items j WHERE j.identity=i.identity);
        """)
        self.db.commit()
        self._mutex = threading.Lock()

    def put(self, dataset: str, item: dict[str, Any]) -> str:
        identity = content_identity(item)
        digest = content_revision_hash(item)
        with self._mutex, self.db:
            row = self.db.execute("SELECT revision,content_hash FROM items WHERE identity=? ORDER BY revision DESC LIMIT 1", (identity,)).fetchone()
            if row and row["content_hash"] == digest:
                self.db.execute("INSERT OR IGNORE INTO dataset_items(dataset,identity) VALUES(?,?)", (dataset, identity))
                return "unchanged"
            revision = row["revision"] + 1 if row else 1
            payload = json.dumps({**item, "id": identity, "revision": revision, "content_hash": digest}, ensure_ascii=False)
            self.db.execute("INSERT INTO items(identity,revision,content_hash,payload) VALUES(?,?,?,?)", (identity, revision, digest, payload))
            self.db.execute("INSERT OR IGNORE INTO dataset_items(dataset,identity) VALUES(?,?)", (dataset, identity))
            self.db.execute("INSERT INTO change_outbox(identity,revision) VALUES(?,?)", (identity, revision))
            return "inserted" if revision == 1 else "updated"

    def get(self, identity: str, revision: int | None = None) -> dict[str, Any] | None:
        if revision is None:
            row = self.db.execute("SELECT payload FROM items WHERE identity=? ORDER BY revision DESC LIMIT 1", (identity,)).fetchone()
        else:
            row = self.db.execute("SELECT payload FROM items WHERE identity=? AND revision=?", (identity, revision)).fetchone()
        return json.loads(row[0]) if row else None

    def query(self, dataset: str, item_type: str | None = None, limit: int = 100) -> list[dict[str, Any]]:
        if limit <= 0:
            raise ValueError("limit must be positive")
        rows = self.db.execute("""SELECT i.payload FROM dataset_items d JOIN items i ON i.identity=d.identity
            WHERE d.dataset=? AND i.revision=(SELECT MAX(j.revision) FROM items j WHERE j.identity=i.identity)
            ORDER BY i.created_at DESC LIMIT ?""", (dataset, limit)).fetchall()
        values = [json.loads(row[0]) for row in rows]
        return [item for item in values if item_type is None or item.get("type") == item_type]

    def checkpoint(self, source_id: str, value: str) -> None:
        with self.db:
            self.db.execute("INSERT INTO checkpoints(source_id,cursor) VALUES(?,?) ON CONFLICT(source_id) DO UPDATE SET cursor=excluded.cursor", (source_id, value))

    def get_checkpoint(self, source_id: str) -> str | None:
        row = self.db.execute("SELECT cursor FROM checkpoints WHERE source_id=?", (source_id,)).fetchone()
        return row[0] if row else None

    def export(self, dataset: str) -> list[dict[str, Any]]:
        return self.query(dataset, limit=1_000_000)

    def close(self) -> None:
        self.db.close()
        self._lock.close()


class HybridStorage:
    """Write immutable files first, then publish their index transactionally."""
    def __init__(self, root: str | Path, sqlite_path: str | Path | None = None):
        self.root = Path(root).resolve()
        self.files = FileStorage(self.root)
        db_path = Path(sqlite_path) if sqlite_path else self.root / "index.sqlite"
        self.index = SQLiteStorage(db_path)

    def put(self, dataset: str, item: dict[str, Any]) -> str:
        status = self.files.put(dataset, item)
        self.index.put(dataset, item)
        return status

    def get(self, identity: str, revision: int | None = None) -> dict[str, Any] | None:
        return self.index.get(identity, revision)

    def query(self, dataset: str, item_type: str | None = None, limit: int = 100) -> list[dict[str, Any]]:
        return self.index.query(dataset, item_type, limit)

    def checkpoint(self, source_id: str, value: str) -> None:
        self.index.checkpoint(source_id, value)

    def get_checkpoint(self, source_id: str) -> str | None:
        return self.index.get_checkpoint(source_id)

    def export(self, dataset: str) -> list[dict[str, Any]]:
        return self.index.export(dataset)

    def close(self) -> None:
        self.index.close()
        self.files.close()


def open_storage(mode: str, root: str | Path, sqlite_path: str | Path | None = None) -> Storage:
    if mode == "file":
        return FileStorage(root)
    if mode == "sqlite":
        return SQLiteStorage(sqlite_path or Path(root) / "index.sqlite")
    if mode == "hybrid":
        return HybridStorage(root, sqlite_path)
    raise ValueError(f"unsupported storage mode: {mode}")


def _atomic_json(path: Path, value: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temp_name = tempfile.mkstemp(prefix=".staging-", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as stream:
            json.dump(value, stream, ensure_ascii=False, sort_keys=True)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temp_name, path)
    except Exception:
        Path(temp_name).unlink(missing_ok=True)
        raise





