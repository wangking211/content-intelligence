"""Small, synchronous persistence backends for committed ContentItems."""
from __future__ import annotations

import json
import os
import sqlite3
import tempfile
import threading
import sys
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Protocol

from content_intelligence.content_item import content_identity, content_revision_hash
from content_intelligence.content_item import validate_content_item


class StorageError(RuntimeError):
    pass


class Storage(Protocol):
    def put(self, dataset: str, item: dict[str, Any]) -> str: ...
    def get(self, identity: str, revision: int | None = None) -> dict[str, Any] | None: ...
    def query(self, dataset: str, item_type: str | None = None, limit: int = 100, history: bool = False) -> list[dict[str, Any]]: ...
    def checkpoint(self, source_id: str, value: str) -> None: ...
    def get_checkpoint(self, source_id: str) -> str | None: ...
    def export(self, dataset: str, history: bool = False) -> list[dict[str, Any]]: ...
    def close(self) -> None: ...


class _SingleWriter:
    def __init__(self, path: Path):
        self.path = path
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.stream = self.path.open("a+b")
        try:
            if sys.platform == "win32":
                import msvcrt
                self.stream.seek(0)
                if self.path.stat().st_size == 0:
                    self.stream.write(b"\0"); self.stream.flush()
                self.stream.seek(0)
                msvcrt.locking(self.stream.fileno(), msvcrt.LK_NBLCK, 1)
                self._unlock = lambda: msvcrt.locking(self.stream.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                import fcntl
                fcntl.flock(self.stream.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                self._unlock = lambda: fcntl.flock(self.stream.fileno(), fcntl.LOCK_UN)
        except (OSError, BlockingIOError) as exc:
            self.stream.close()
            raise StorageError(f"another writer holds lock: {self.path}") from exc

    def close(self) -> None:
        if getattr(self, "stream", None) is not None:
            try:
                self._unlock()
            finally:
                self.stream.close()
                self.stream = None


class FileStorage:
    def __init__(self, root: str | Path, read_only: bool = False, indexed: bool = True):
        self.root = Path(root).resolve()
        self.indexed = indexed
        if not read_only:
            self.root.mkdir(parents=True, exist_ok=True)
        self._lock = None if read_only else _SingleWriter(self.root / ".file-writer.lock")
        self._mutex = threading.Lock()
        if self.indexed:
            catalog = self._catalog()
            if not read_only:
                self._publish_catalog(catalog)
                self._quarantine_orphans(catalog)
                self._sync_pointers(catalog)

    def put(self, dataset: str, item: dict[str, Any]) -> str:
        errors = validate_content_item(item)
        if errors:
            raise StorageError("invalid ContentItem: " + "; ".join(errors))
        identity = content_identity(item)
        digest = content_revision_hash(item)
        seen_at = _now()
        with self._mutex:
            catalog = self._catalog()
            existing = self._latest(identity, catalog)
            memberships = {dataset}
            for member, member_items in catalog["datasets"].items():
                if identity in member_items:
                    memberships.add(member)
            if existing and existing["content_hash"] == digest:
                shared = self.get(identity, existing["revision"])
                if shared is None:
                    raise StorageError("indexed content revision is missing")
                for member in memberships:
                    item_path = self._item_path(member, identity, existing["revision"])
                    if not item_path.exists():
                        _atomic_json(item_path, shared)
                for member in memberships:
                    catalog["datasets"].setdefault(member, {})[identity] = {
                        "revision": existing["revision"], "content_hash": digest, "last_seen": seen_at}
                self._commit_catalog(catalog)
                self._sync_pointers(catalog, memberships, identity)
                return "unchanged"
            revision = existing["revision"] + 1 if existing else 1
            stored, body = _storage_payload(item, identity, revision, digest)
            if body is not None:
                _atomic_bytes(self.root / stored["assets"][-1]["path"], body)
            for member in memberships:
                _atomic_json(self._item_path(member, identity, revision), stored)
                catalog["datasets"].setdefault(member, {})[identity] = {
                    "revision": revision, "content_hash": digest, "last_seen": seen_at}
            self._commit_catalog(catalog)
            self._sync_pointers(catalog, memberships, identity)
            return "inserted" if revision == 1 else "updated"

    def get(self, identity: str, revision: int | None = None) -> dict[str, Any] | None:
        if self.indexed:
            catalog = self._catalog()
            for dataset, records in catalog["datasets"].items():
                record = records.get(identity)
                if not record:
                    continue
                item_revision = revision or record["revision"]
                path = self._item_path(dataset, identity, item_revision)
                if path.is_file():
                    item = json.loads(path.read_text(encoding="utf-8"))
                    if item_revision == record["revision"]:
                        item["last_seen"] = record.get("last_seen")
                    return item
            return None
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
                item = json.loads(path.read_text(encoding="utf-8"))
                pointer = base / "latest.json"
                if pointer.is_file():
                    item["last_seen"] = json.loads(pointer.read_text(encoding="utf-8")).get("last_seen")
                return item
        return None

    def query(self, dataset: str, item_type: str | None = None, limit: int = 100, history: bool = False) -> list[dict[str, Any]]:
        if limit <= 0:
            raise ValueError("limit must be positive")
        base = self.root / "datasets" / dataset / "items"
        items = []
        if self.indexed:
            records = self._catalog()["datasets"].get(dataset, {})
            if history:
                for path in base.glob("*/*/item.json"):
                    identity = path.parents[1].name
                    revision = int(path.parent.name)
                    committed = records.get(identity)
                    if not committed or revision > committed["revision"]:
                        continue
                    item = json.loads(path.read_text(encoding="utf-8"))
                    if revision == committed["revision"]:
                        item["last_seen"] = committed.get("last_seen")
                    if item_type is None or item.get("type") == item_type:
                        items.append(item)
                items.sort(key=lambda value: (value.get("id", ""), value.get("revision", 0)))
                return items[:limit]
            for identity, record in records.items():
                path = self._item_path(dataset, identity, record["revision"])
                if path.is_file():
                    item = json.loads(path.read_text(encoding="utf-8"))
                    item["last_seen"] = record.get("last_seen")
                    if item_type is None or item.get("type") == item_type:
                        items.append(item)
            items.sort(key=lambda value: (value.get("id", ""), value.get("revision", 0)))
            return items[:limit]
        if base.exists():
            paths = base.glob("*/*/item.json") if history else base.glob("*/latest.json")
            for latest_path in paths:
                if history:
                    path = latest_path
                    record = {}
                else:
                    record = json.loads(latest_path.read_text(encoding="utf-8"))
                    path = latest_path.parent / str(record["revision"]) / "item.json"
                if path.is_file():
                    item = json.loads(path.read_text(encoding="utf-8"))
                    if not history:
                        item["last_seen"] = record.get("last_seen")
                    if item_type is None or item.get("type") == item_type:
                        items.append(item)
        items.sort(key=lambda value: (value.get("id", ""), value.get("revision", 0)))
        return items[:limit]

    def checkpoint(self, source_id: str, value: str) -> None:
        path = self.root / "checkpoints" / f"{source_id}.json"
        _atomic_json(path, {"cursor": value})

    def get_checkpoint(self, source_id: str) -> str | None:
        path = self.root / "checkpoints" / f"{source_id}.json"
        return json.loads(path.read_text(encoding="utf-8")).get("cursor") if path.is_file() else None

    def export(self, dataset: str, history: bool = False) -> list[dict[str, Any]]:
        return self.query(dataset, limit=1_000_000, history=history)

    def close(self) -> None:
        if self._lock:
            self._lock.close()

    def _latest(self, identity: str, catalog: dict[str, Any] | None = None) -> dict[str, Any] | None:
        if self.indexed:
            records = [dataset_items[identity] for dataset_items in (catalog or self._catalog())["datasets"].values() if identity in dataset_items]
            return max(records, key=lambda value: value["revision"], default=None)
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

    def _catalog(self) -> dict[str, Any]:
        path = self.root / "catalog.json"
        if path.is_file():
            return json.loads(path.read_text(encoding="utf-8"))
        datasets: dict[str, dict[str, Any]] = {}
        for pointer in (self.root / "datasets").glob("*/items/*/latest.json") if (self.root / "datasets").exists() else []:
            record = json.loads(pointer.read_text(encoding="utf-8"))
            datasets.setdefault(pointer.parents[2].name, {})[pointer.parents[0].name] = record
        return {"schema_version": "1.0", "generation": "legacy", "datasets": datasets}

    def _publish_catalog(self, catalog: dict[str, Any]) -> None:
        if not (self.root / "catalog.json").exists():
            self._commit_catalog(catalog)

    def _commit_catalog(self, catalog: dict[str, Any]) -> None:
        catalog["schema_version"] = "1.0"
        catalog["generation"] = str(uuid.uuid4())
        catalog["created_at"] = _now()
        _atomic_json(self.root / "catalog.json", catalog)

    def _sync_pointers(self, catalog: dict[str, Any], memberships=None, identity=None) -> None:
        memberships = memberships or catalog["datasets"].keys()
        for dataset in memberships:
            records = catalog["datasets"].get(dataset, {})
            identities = [identity] if identity else records.keys()
            for content_id in identities:
                record = records.get(content_id)
                if record:
                    pointer = self.root / "datasets" / dataset / "items" / content_id / "latest.json"
                    _atomic_json(pointer, record)

    def _quarantine_orphans(self, catalog: dict[str, Any]) -> None:
        datasets_root = self.root / "datasets"
        if not datasets_root.exists():
            return
        quarantine = self.root / "quarantine"
        for path in datasets_root.glob("*/items/*/*/item.json"):
            dataset, identity, revision = path.parents[3].name, path.parents[1].name, int(path.parent.name)
            committed = catalog["datasets"].get(dataset, {}).get(identity, {}).get("revision", 0)
            if revision > committed or committed == 0:
                quarantine.mkdir(parents=True, exist_ok=True)
                os.replace(path, quarantine / f"{dataset}-{identity}-{revision}-{os.urandom(4).hex()}.json")


class SQLiteStorage:
    def __init__(self, path: str | Path, read_only: bool = False):
        self.path = Path(path).resolve()
        self.read_only = read_only
        if not read_only:
            self.path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = None if read_only else _SingleWriter(self.path.with_name(self.path.name + ".writer.lock"))
        try:
            self.db = sqlite3.connect(self.path.resolve().as_uri() + "?mode=ro" if read_only else self.path,
                                      uri=read_only)
        except Exception:
            if self._lock:
                self._lock.close()
            raise
        self.db.row_factory = sqlite3.Row
        self.db.execute("PRAGMA foreign_keys=ON")
        if not read_only:
            has_migrations = self.db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='schema_migrations'").fetchone()
            if self.path.exists() and not has_migrations:
                backup = self.path.with_name(self.path.name + ".pre-migration.bak")
                if not backup.exists():
                    with sqlite3.connect(backup) as backup_db:
                        self.db.backup(backup_db)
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
            CREATE TABLE IF NOT EXISTS content_assets (
              identity TEXT NOT NULL, revision INTEGER NOT NULL, path TEXT NOT NULL, mime TEXT NOT NULL,
              sha256 TEXT NOT NULL, size_bytes INTEGER NOT NULL, rights_status TEXT NOT NULL, content BLOB NOT NULL,
              PRIMARY KEY(identity,revision,path));
            CREATE VIEW IF NOT EXISTS v_content_assets_v1 AS
              SELECT identity AS id, revision, path, mime, sha256, size_bytes, rights_status, content
              FROM content_assets;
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
            self.db.execute("CREATE TABLE IF NOT EXISTS schema_migrations(version INTEGER PRIMARY KEY, applied_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP)")
            self.db.execute("INSERT OR IGNORE INTO schema_migrations(version) VALUES(1)")
            foreign_keys = self.db.execute("PRAGMA foreign_key_list(dataset_items)").fetchall()
            if foreign_keys:
                self.db.execute("PRAGMA foreign_keys=OFF")
                self.db.executescript("""
                    BEGIN IMMEDIATE;
                    ALTER TABLE dataset_items RENAME TO dataset_items_old;
                    CREATE TABLE dataset_items(dataset TEXT NOT NULL, identity TEXT NOT NULL, PRIMARY KEY(dataset,identity));
                    INSERT OR IGNORE INTO dataset_items SELECT dataset,identity FROM dataset_items_old;
                    DROP TABLE dataset_items_old;
                    COMMIT;
                """)
                self.db.execute("PRAGMA foreign_keys=ON")
            columns = {row[1] for row in self.db.execute("PRAGMA table_info(items)")}
            if "last_seen" not in columns:
                self.db.execute("ALTER TABLE items ADD COLUMN last_seen TEXT")
            self.db.execute("INSERT OR IGNORE INTO schema_migrations(version) VALUES(2)")
            self.db.commit()
        self._mutex = threading.Lock()

    def put(self, dataset: str, item: dict[str, Any]) -> str:
        if self.read_only:
            raise StorageError("storage opened read-only")
        errors = validate_content_item(item)
        if errors:
            raise StorageError("invalid ContentItem: " + "; ".join(errors))
        identity = content_identity(item)
        digest = content_revision_hash(item)
        seen_at = _now()
        with self._mutex, self.db:
            row = self.db.execute("SELECT revision,content_hash FROM items WHERE identity=? ORDER BY revision DESC LIMIT 1", (identity,)).fetchone()
            if row and row["content_hash"] == digest:
                self.db.execute("INSERT OR IGNORE INTO dataset_items(dataset,identity) VALUES(?,?)", (dataset, identity))
                self.db.execute("UPDATE items SET last_seen=? WHERE identity=? AND revision=?", (seen_at, identity, row["revision"]))
                return "unchanged"
            revision = row["revision"] + 1 if row else 1
            stored, body = _storage_payload(item, identity, revision, digest)
            if body is not None and len(body) > 1_048_576:
                raise StorageError("SQLite storage limits permitted text assets to 1 MiB")
            payload = json.dumps(stored, ensure_ascii=False)
            self.db.execute("INSERT INTO items(identity,revision,content_hash,payload,last_seen) VALUES(?,?,?,?,?)", (identity, revision, digest, payload, seen_at))
            if body is not None:
                asset = stored["assets"][-1]
                self.db.execute("INSERT INTO content_assets(identity,revision,path,mime,sha256,size_bytes,rights_status,content) VALUES(?,?,?,?,?,?,?,?)",
                                (identity, revision, asset["path"], asset["mime"], asset["sha256"], asset["size_bytes"], asset["rights_status"], body))
            self.db.execute("INSERT OR IGNORE INTO dataset_items(dataset,identity) VALUES(?,?)", (dataset, identity))
            self.db.execute("INSERT INTO change_outbox(identity,revision) VALUES(?,?)", (identity, revision))
            return "inserted" if revision == 1 else "updated"

    def get(self, identity: str, revision: int | None = None) -> dict[str, Any] | None:
        if revision is None:
            row = self.db.execute("SELECT payload,last_seen FROM items WHERE identity=? ORDER BY revision DESC LIMIT 1", (identity,)).fetchone()
        else:
            row = self.db.execute("SELECT payload,last_seen FROM items WHERE identity=? AND revision=?", (identity, revision)).fetchone()
        return {**json.loads(row[0]), "last_seen": row[1]} if row else None

    def query(self, dataset: str, item_type: str | None = None, limit: int = 100, history: bool = False) -> list[dict[str, Any]]:
        if limit <= 0:
            raise ValueError("limit must be positive")
        filter_type = " AND json_extract(i.payload,'$.type')=?" if item_type else ""
        params = (dataset, item_type, limit) if item_type else (dataset, limit)
        latest_filter = "" if history else "AND i.revision=(SELECT MAX(j.revision) FROM items j WHERE j.identity=i.identity)"
        rows = self.db.execute(f"""SELECT i.payload,i.last_seen FROM dataset_items d JOIN items i ON i.identity=d.identity
            WHERE d.dataset=? {latest_filter} {filter_type} ORDER BY i.identity,i.revision LIMIT ?""", params).fetchall()
        return [{**json.loads(row[0]), "last_seen": row[1]} for row in rows]

    def checkpoint(self, source_id: str, value: str) -> None:
        with self.db:
            self.db.execute("INSERT INTO checkpoints(source_id,cursor) VALUES(?,?) ON CONFLICT(source_id) DO UPDATE SET cursor=excluded.cursor", (source_id, value))

    def get_checkpoint(self, source_id: str) -> str | None:
        row = self.db.execute("SELECT cursor FROM checkpoints WHERE source_id=?", (source_id,)).fetchone()
        return row[0] if row else None

    def export(self, dataset: str, history: bool = False) -> list[dict[str, Any]]:
        return self.query(dataset, limit=1_000_000, history=history)

    def close(self) -> None:
        self.db.close()
        if self._lock:
            self._lock.close()

    def __del__(self):
        try:
            if getattr(self, "db", None):
                self.db.close()
            if getattr(self, "_lock", None):
                self._lock.close()
        except Exception:
            pass


class HybridStorage:
    """Write immutable files first, then publish their index transactionally."""
    def __init__(self, root: str | Path, sqlite_path: str | Path | None = None, read_only: bool = False):
        self.root = Path(root).resolve()
        self.files = FileStorage(self.root, read_only=read_only, indexed=False)
        db_path = Path(sqlite_path) if sqlite_path else self.root / "index.sqlite"
        try:
            self.index = SQLiteStorage(db_path, read_only=read_only)
        except Exception:
            self.files.close()
            raise
        if not read_only:
            try:
                self._recover_mirrors()
            except Exception:
                self.index.close()
                self.files.close()
                raise

    def put(self, dataset: str, item: dict[str, Any]) -> str:
        identity = content_identity(item)
        digest = content_revision_hash(item)
        current = self.index.get(identity)
        revision = current["revision"] if current and current.get("content_hash") == digest else (current["revision"] + 1 if current else 1)
        stored, body = _storage_payload(item, identity, revision, digest)
        # Write an unreachable immutable revision before committing its public index row.
        staged_item = self.files._item_path(dataset, identity, revision)
        if not staged_item.exists():
            _atomic_json(staged_item, stored)
        if body is not None:
            _atomic_bytes(self.root / stored["assets"][-1]["path"], body)
        status = self.index.put(dataset, item)
        committed = self.index.get(identity, revision)
        if committed is None:
            raise StorageError("SQLite commit did not expose the staged revision")
        memberships = [row[0] for row in self.index.db.execute("SELECT dataset FROM dataset_items WHERE identity=?", (identity,))]
        for member in memberships:
            _atomic_json(self.files._item_path(member, identity, revision), committed)
            _atomic_json(self.files.root / "datasets" / member / "items" / identity / "latest.json",
                         {"revision": revision, "content_hash": digest, "last_seen": committed.get("last_seen")})
        return status

    def get(self, identity: str, revision: int | None = None) -> dict[str, Any] | None:
        return self.index.get(identity, revision)

    def query(self, dataset: str, item_type: str | None = None, limit: int = 100, history: bool = False) -> list[dict[str, Any]]:
        return self.index.query(dataset, item_type, limit, history)

    def checkpoint(self, source_id: str, value: str) -> None:
        self.index.checkpoint(source_id, value)

    def get_checkpoint(self, source_id: str) -> str | None:
        return self.index.get_checkpoint(source_id)

    def export(self, dataset: str, history: bool = False) -> list[dict[str, Any]]:
        return self.index.export(dataset, history)

    def close(self) -> None:
        self.index.close()
        self.files.close()

    def _recover_mirrors(self) -> None:
        committed = {(dataset, identity, revision)
                     for dataset, identity in self.index.db.execute("SELECT dataset,identity FROM dataset_items")
                     for revision, in self.index.db.execute("SELECT revision FROM items WHERE identity=?", (identity,))}
        items_root = self.root / "datasets"
        quarantine = self.root / "quarantine"
        if items_root.exists():
            for path in items_root.glob("*/items/*/*/item.json"):
                try:
                    item = json.loads(path.read_text(encoding="utf-8"))
                    key = (path.parents[3].name, path.parents[1].name, int(path.parent.name))
                    if key not in committed:
                        quarantine.mkdir(parents=True, exist_ok=True)
                        destination = quarantine / f"{key[0]}-{key[1]}-{key[2]}-{os.urandom(4).hex()}.json"
                        os.replace(path, destination)
                except (OSError, ValueError, KeyError, json.JSONDecodeError):
                    quarantine.mkdir(parents=True, exist_ok=True)
                    destination = quarantine / f"invalid-{os.urandom(4).hex()}.json"
                    os.replace(path, destination)
        memberships = self.index.db.execute("SELECT dataset,identity FROM dataset_items").fetchall()
        for dataset, identity in memberships:
            latest = self.index.get(identity)
            if latest is None:
                continue
            path = self.files._item_path(dataset, identity, latest["revision"])
            if not path.exists():
                _atomic_json(path, latest)
            _atomic_json(path.parent.parent / "latest.json",
                         {"revision": latest["revision"], "content_hash": latest["content_hash"], "last_seen": latest.get("last_seen")})


def open_storage(mode: str, root: str | Path, sqlite_path: str | Path | None = None, read_only: bool = False) -> Storage:
    if mode == "file":
        return FileStorage(root, read_only=read_only)
    if mode == "sqlite":
        return SQLiteStorage(sqlite_path or Path(root) / "index.sqlite", read_only=read_only)
    if mode == "hybrid":
        return HybridStorage(root, sqlite_path, read_only=read_only)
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


def _storage_payload(item: dict[str, Any], identity: str, revision: int, digest: str) -> tuple[dict[str, Any], bytes | None]:
    stored = {**item, "id": identity, "revision": revision, "content_hash": digest}
    stored["assets"] = [dict(asset) for asset in item.get("assets", [])]
    body_value = stored.pop("content_text", None)
    if body_value is None:
        return stored, None
    rights = stored.get("rights", {})
    if rights.get("status") != "permitted" or not rights.get("permission_basis"):
        raise StorageError("full text requires permitted rights and a permission_basis")
    body = body_value.encode("utf-8") if isinstance(body_value, str) else bytes(body_value)
    asset_path = f"assets/{identity}/{revision}/content.md"
    asset = {"type": "text", "path": asset_path, "mime": "text/markdown; charset=utf-8",
             "sha256": __import__("hashlib").sha256(body).hexdigest(), "size_bytes": len(body),
             "rights_status": "permitted"}
    stored.setdefault("assets", []).append(asset)
    return stored, body


def _atomic_bytes(path: Path, content: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temp_name = tempfile.mkstemp(prefix=".staging-", dir=path.parent)
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(content); stream.flush(); os.fsync(stream.fileno())
        os.replace(temp_name, path)
    except Exception:
        Path(temp_name).unlink(missing_ok=True)
        raise


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")





