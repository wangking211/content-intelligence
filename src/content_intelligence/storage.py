"""Small, synchronous persistence backends for committed ContentItems."""
from __future__ import annotations

import json
import os
import sqlite3
import tempfile
import threading
import sys
import uuid
import hashlib
import re
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Protocol

from content_intelligence.content_item import content_identity, content_revision_hash
from content_intelligence.content_item import validate_content_item


class StorageError(RuntimeError):
    pass


MAX_FILE_ASSET_BYTES = 25_000_000
_DATASET_ID = re.compile(r"^[a-z0-9][a-z0-9_-]{0,62}$")
_IDENTITY = re.compile(r"^[0-9a-f]{64}$")


def stable_store_id(root: str | Path) -> str:
    """Return the data-root identity shared by research and published exports."""
    root = Path(root).resolve()
    root.mkdir(parents=True, exist_ok=True)
    path = root / ".research-store-id"
    try:
        lock = _SingleWriter(root / ".research-store-id.lock")
    except StorageError as exc:
        raise StorageError("cannot establish stable store identity while another writer is active") from exc
    try:
        if path.is_file():
            value = path.read_text(encoding="ascii").strip()
            if re.fullmatch(r"[0-9a-f]{32}", value):
                return value
            raise StorageError("store identity is corrupt")
        value = uuid.uuid4().hex
        fd, temporary = tempfile.mkstemp(prefix=".store-id-", dir=root)
        try:
            with os.fdopen(fd, "w", encoding="ascii", newline="\n") as stream:
                stream.write(value + "\n")
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(temporary, path)
        finally:
            Path(temporary).unlink(missing_ok=True)
        return value
    finally:
        lock.close()


def _validate_dataset_id(dataset: str) -> None:
    if not isinstance(dataset, str) or not _DATASET_ID.fullmatch(dataset):
        raise ValueError("dataset must be a safe lowercase identifier")


def _valid_identity(identity: str) -> bool:
    return isinstance(identity, str) and bool(_IDENTITY.fullmatch(identity))


class Storage(Protocol):
    def put(self, dataset: str, item: dict[str, Any], asset_payloads: dict[str, Any] | None = None) -> str: ...
    def get(self, identity: str, revision: int | None = None) -> dict[str, Any] | None: ...
    def query(self, dataset: str, item_type: str | None = None, limit: int = 100, history: bool = False, offset: int = 0) -> list[dict[str, Any]]: ...
    def count(self, dataset: str, item_type: str | None = None, history: bool = False) -> int: ...
    def checkpoint(self, source_id: str, value: str) -> None: ...
    def get_checkpoint(self, source_id: str) -> str | None: ...
    def changes(self, after_sequence: int = 0, limit: int = 100) -> list[dict[str, Any]]: ...
    def change_page(self, after_sequence: int = 0, limit: int = 100) -> dict[str, Any]: ...
    def compact_changes(self, retain_after_sequence: int) -> int: ...
    def export(self, dataset: str, history: bool = False) -> list[dict[str, Any]]: ...
    def has_membership(self, dataset: str, identity: str) -> bool: ...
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
    def __init__(self, root: str | Path, read_only: bool = False, indexed: bool = True,
                 max_asset_bytes: int = MAX_FILE_ASSET_BYTES):
        self.root = Path(root).resolve()
        self.indexed = indexed
        self.max_asset_bytes = min(max_asset_bytes, MAX_FILE_ASSET_BYTES)
        if not read_only:
            self.root.mkdir(parents=True, exist_ok=True)
        self._lock = None if read_only else _SingleWriter(self.root / ".file-writer.lock")
        self._mutex = threading.Lock()
        if self.indexed:
            catalog = self._catalog()
            if not read_only:
                self._publish_catalog(catalog)
                self._quarantine_orphans(catalog)
                self._quarantine_unreferenced_assets(catalog)
                self._sync_pointers(catalog)

    def put(self, dataset: str, item: dict[str, Any], asset_payloads: dict[str, Any] | None = None) -> str:
        errors = validate_content_item(item)
        if errors:
            raise StorageError("invalid ContentItem: " + "; ".join(errors))
        identity = content_identity(item)
        digest = content_revision_hash(item)
        seen_at = _now()
        with self._mutex:
            catalog = self._catalog()
            _check_dataset_visibility(dataset, identity, item, catalog["datasets"])
            existing = self._latest(identity, catalog)
            if existing:
                previous = self.get(identity, existing["revision"])
                if previous and _assets_requiring_revocation(previous, item):
                    self._revoke_file_history(identity, catalog, item)
                    catalog = self._catalog()
                    self._quarantine_unreferenced_assets(catalog)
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
            stored, payloads = _storage_payload(item, identity, revision, digest, asset_payloads, self.max_asset_bytes)
            descriptors = {asset["path"]: asset for asset in stored["assets"]}
            for asset_path, payload in payloads.items():
                descriptor = descriptors[asset_path]
                _atomic_copy_payload(self.root, asset_path, payload, descriptor["sha256"], descriptor["size_bytes"])
            for member in memberships:
                _atomic_json(self._item_path(member, identity, revision), stored)
                catalog["datasets"].setdefault(member, {})[identity] = {
                    "revision": revision, "content_hash": digest, "last_seen": seen_at}
            self._commit_catalog(catalog)
            self._sync_pointers(catalog, memberships, identity)
            return "inserted" if revision == 1 else "updated"

    def get(self, identity: str, revision: int | None = None) -> dict[str, Any] | None:
        if not _valid_identity(identity):
            return None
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

    def query(self, dataset: str, item_type: str | None = None, limit: int = 100, history: bool = False, offset: int = 0) -> list[dict[str, Any]]:
        _validate_dataset_id(dataset)
        if limit <= 0:
            raise ValueError("limit must be positive")
        base = self.root / "datasets" / dataset / "items"
        items = []
        if self.indexed:
            records = self._catalog()["datasets"].get(dataset, {})
            if not history and item_type is None:
                identities = sorted(records)[offset:offset + limit]
                for identity in identities:
                    record = records[identity]
                    path = self._item_path(dataset, identity, record["revision"])
                    if path.is_file():
                        item = json.loads(path.read_text(encoding="utf-8"))
                        item["last_seen"] = record.get("last_seen")
                        items.append(item)
                return items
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
                return items[offset:offset + limit]
            for identity, record in records.items():
                path = self._item_path(dataset, identity, record["revision"])
                if path.is_file():
                    item = json.loads(path.read_text(encoding="utf-8"))
                    item["last_seen"] = record.get("last_seen")
                    if item_type is None or item.get("type") == item_type:
                        items.append(item)
            items.sort(key=lambda value: (value.get("id", ""), value.get("revision", 0)))
            return items[offset:offset + limit]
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
        return items[offset:offset + limit]

    def count(self, dataset: str, item_type: str | None = None, history: bool = False) -> int:
        _validate_dataset_id(dataset)
        if self.indexed and item_type is None and not history:
            return len(self._catalog()["datasets"].get(dataset, {}))
        if not self.indexed and item_type is None and not history:
            return sum(1 for _ in (self.root / "datasets" / dataset / "items").glob("*/latest.json"))
        return len(self.query(dataset, item_type, 1_000_000, history))

    def checkpoint(self, source_id: str, value: str) -> None:
        path = self.root / "checkpoints" / f"{source_id}.json"
        _atomic_json(path, {"cursor": value})

    def get_checkpoint(self, source_id: str) -> str | None:
        path = self.root / "checkpoints" / f"{source_id}.json"
        return json.loads(path.read_text(encoding="utf-8")).get("cursor") if path.is_file() else None

    def changes(self, after_sequence: int = 0, limit: int = 100) -> list[dict[str, Any]]:
        raise StorageError("file storage uses immutable full generations; incremental sequence changes are SQLite-only")

    def change_page(self, after_sequence: int = 0, limit: int = 100) -> dict[str, Any]:
        raise StorageError("file storage uses immutable full generations; incremental sequence changes are SQLite-only")

    def compact_changes(self, retain_after_sequence: int) -> int:
        raise StorageError("file storage uses immutable full generations; no change outbox exists")

    def export(self, dataset: str, history: bool = False) -> list[dict[str, Any]]:
        return self.query(dataset, limit=1_000_000, history=history)

    def has_membership(self, dataset: str, identity: str) -> bool:
        if self.indexed:
            return identity in self._catalog()["datasets"].get(dataset, {})
        return (self.root / "datasets" / dataset / "items" / identity / "latest.json").is_file()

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

    def _quarantine_unreferenced_assets(self, catalog: dict[str, Any]) -> None:
        referenced = self._referenced_assets(catalog)
        _quarantine_unreferenced_assets(self.root, referenced)

    def _referenced_assets(self, catalog: dict[str, Any] | None = None) -> set[str]:
        catalog = catalog or self._catalog()
        referenced = set()
        datasets_root = self.root / "datasets"
        for item_path in datasets_root.glob("*/items/*/*/item.json") if datasets_root.exists() else []:
            dataset, identity, revision = item_path.parents[3].name, item_path.parents[1].name, int(item_path.parent.name)
            latest = catalog["datasets"].get(dataset, {}).get(identity, {}).get("revision", 0)
            if 0 < revision <= latest:
                try:
                    referenced.update(asset["path"] for asset in json.loads(item_path.read_text(encoding="utf-8")).get("assets", []))
                except (OSError, ValueError, KeyError, json.JSONDecodeError):
                    continue
        return referenced

    def cleanup_unreferenced_assets(self, dry_run: bool = True) -> list[str]:
        lock = None
        if not dry_run and self._lock is None:
            lock = _SingleWriter(self.root / ".file-writer.lock")
        try:
            return _quarantine_unreferenced_assets(self.root, self._referenced_assets(), dry_run=dry_run)
        finally:
            if lock: lock.close()

    def _revoke_file_history(self, identity: str, catalog: dict[str, Any], incoming: dict[str, Any]) -> None:
        for dataset, records in catalog["datasets"].items():
            record = records.get(identity)
            if not record:
                continue
            base = self.root / "datasets" / dataset / "items" / identity
            for item_path in base.glob("*/item.json"):
                try:
                    historical = json.loads(item_path.read_text(encoding="utf-8"))
                except (OSError, ValueError, json.JSONDecodeError):
                    continue
                updated, revoked = _strip_revoked_assets(historical, incoming)
                if revoked:
                    _atomic_json(item_path, updated)


class SQLiteStorage:
    json_type_expression = "json_extract(i.payload,'$.type')"

    def __init__(self, path: str | Path, read_only: bool = False,
                 max_asset_bytes: int = 1_048_576, external_asset_root: str | Path | None = None):
        self.path = Path(path).resolve()
        self.read_only = read_only
        self.max_asset_bytes = min(max_asset_bytes, 1_048_576)
        self.external_asset_root = Path(external_asset_root).resolve() if external_asset_root else None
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
            outbox_columns = {row[1] for row in self.db.execute("PRAGMA table_info(change_outbox)")}
            for name, definition in (("schema_version", "TEXT NOT NULL DEFAULT '1.0'"),
                                     ("event_id", "TEXT"), ("event_type", "TEXT"),
                                     ("occurred_at", "TEXT"), ("entity_type", "TEXT NOT NULL DEFAULT 'content'"),
                                     ("entity_id", "TEXT"), ("dataset_id", "TEXT"),
                                     ("payload_json", "TEXT")):
                if name not in outbox_columns:
                    self.db.execute(f"ALTER TABLE change_outbox ADD COLUMN {name} {definition}")
            legacy = self.db.execute("SELECT sequence,identity,revision,operation FROM change_outbox WHERE event_id IS NULL").fetchall()
            for event in legacy:
                item_row = self.db.execute("SELECT payload FROM items WHERE identity=? AND revision=?",
                                           (event[1], event[2])).fetchone()
                payload = _safe_event_content(json.loads(item_row[0])) if item_row else {"id": event[1], "revision": event[2]}
                self.db.execute("UPDATE change_outbox SET event_id=?,event_type=?,occurred_at=?,entity_id=?,payload_json=? WHERE sequence=?",
                                (f"legacy-{event[0]}", "content.revised" if event[2] > 1 else "content.created",
                                 _now(), event[1], json.dumps(payload, ensure_ascii=False), event[0]))
            self.db.execute("INSERT OR IGNORE INTO schema_migrations(version) VALUES(3)")
            self.db.commit()
        self._mutex = threading.Lock()

    def put(self, dataset: str, item: dict[str, Any], asset_payloads: dict[str, Any] | None = None) -> str:
        if self.read_only:
            raise StorageError("storage opened read-only")
        errors = validate_content_item(item)
        if errors:
            raise StorageError("invalid ContentItem: " + "; ".join(errors))
        identity = content_identity(item)
        digest = content_revision_hash(item)
        seen_at = _now()
        with self._mutex, self.db:
            memberships = {row[0] for row in self.db.execute("SELECT dataset FROM dataset_items WHERE identity=?", (identity,))}
            _check_dataset_visibility(dataset, identity, item, {member: {identity: True} for member in memberships})
            row = self.db.execute("SELECT revision,content_hash,payload FROM items WHERE identity=? ORDER BY revision DESC LIMIT 1", (identity,)).fetchone()
            if row and row["content_hash"] == digest:
                added = self.db.execute("INSERT OR IGNORE INTO dataset_items(dataset,identity) VALUES(?,?)", (dataset, identity)).rowcount
                self.db.execute("UPDATE items SET last_seen=? WHERE identity=? AND revision=?", (seen_at, identity, row["revision"]))
                if added:
                    self._append_event("dataset.membership_added", identity, row["revision"],
                                       {"dataset_id": dataset, "content_id": identity})
                return "unchanged"
            if row:
                incoming = {**item, "assets": list(item.get("assets", []))}
                for old_row in self.db.execute("SELECT revision,payload FROM items WHERE identity=?", (identity,)).fetchall():
                    historical = json.loads(old_row["payload"])
                    updated, revoked = _strip_revoked_assets(historical, incoming)
                    if revoked:
                        self.db.execute("UPDATE items SET payload=? WHERE identity=? AND revision=?",
                                         (json.dumps(updated, ensure_ascii=False), identity, old_row["revision"]))
                        self.db.executemany("DELETE FROM content_assets WHERE identity=? AND revision=? AND path=?",
                                            [(identity, old_row["revision"], path) for path in revoked])
            revision = row["revision"] + 1 if row else 1
            stored, payloads = _storage_payload(item, identity, revision, digest, asset_payloads, MAX_FILE_ASSET_BYTES)
            payload = json.dumps(stored, ensure_ascii=False)
            self.db.execute("INSERT INTO items(identity,revision,content_hash,payload,last_seen) VALUES(?,?,?,?,?)", (identity, revision, digest, payload, seen_at))
            for asset in stored["assets"]:
                if asset["path"] not in payloads:
                    continue
                _, asset_size = _payload_digest(payloads[asset["path"]], MAX_FILE_ASSET_BYTES)
                if asset_size > self.max_asset_bytes:
                    if self.external_asset_root is None:
                        raise StorageError("SQLite storage limits individual assets to 1 MiB; use file or hybrid mode for larger assets")
                    continue
                body = _payload_to_bytes(payloads[asset["path"]], self.max_asset_bytes)
                if len(body) != asset["size_bytes"] or __import__("hashlib").sha256(body).hexdigest() != asset["sha256"]:
                    raise StorageError(f"asset changed while being stored: {asset['path']}")
                self.db.execute("INSERT INTO content_assets(identity,revision,path,mime,sha256,size_bytes,rights_status,content) VALUES(?,?,?,?,?,?,?,?)",
                                (identity, revision, asset["path"], asset["mime"], asset["sha256"], asset["size_bytes"], asset["rights_status"], body))
            self.db.execute("INSERT OR IGNORE INTO dataset_items(dataset,identity) VALUES(?,?)", (dataset, identity))
            event_type = "content.created" if revision == 1 else "content.revised"
            safe_payload = _safe_event_content(stored)
            self._append_event(event_type, identity, revision, safe_payload)
            if dataset not in memberships:
                self._append_event("dataset.membership_added", identity, revision,
                                   {"dataset_id": dataset, "content_id": identity}, dataset_id=dataset)
            previous_payload = json.loads(row["payload"]) if row else {}
            if row:
                revoked = _revoked_asset_paths(previous_payload, stored)
                if revoked:
                    self._append_event("asset.rights_downgraded", identity, revision,
                                       {"dataset_ids": sorted(memberships | {dataset}), "asset_hashes": revoked})
            return "inserted" if revision == 1 else "updated"

    def _append_event(self, event_type: str, identity: str, revision: int,
                      payload: dict[str, Any], dataset_id: str | None = None) -> None:
        entity_type = ("dataset" if event_type.startswith("dataset.") else
                       "asset" if event_type.startswith("asset.") else
                       "store" if event_type == "resync.required" else "content")
        entity_id = payload.get("dataset_id", identity) if entity_type == "dataset" else identity
        self.db.execute("""INSERT INTO change_outbox(identity,revision,operation,schema_version,event_id,event_type,
            occurred_at,entity_type,entity_id,dataset_id,payload_json) VALUES(?,?,?,?,?,?,?,?,?,?,?)""",
            (identity, revision, event_type, "1.0", str(uuid.uuid4()), event_type, _now(),
             entity_type, entity_id, dataset_id, json.dumps(payload, ensure_ascii=False, sort_keys=True)))

    def remove_membership(self, dataset: str, identity: str) -> bool:
        if self.read_only: raise StorageError("storage opened read-only")
        with self._mutex, self.db:
            row = self.db.execute("SELECT revision FROM items WHERE identity=? ORDER BY revision DESC LIMIT 1", (identity,)).fetchone()
            removed = self.db.execute("DELETE FROM dataset_items WHERE dataset=? AND identity=?", (dataset, identity)).rowcount
            if removed and row:
                self._append_event("dataset.membership_removed", identity, row[0],
                                   {"dataset_id": dataset, "content_id": identity}, dataset_id=dataset)
            return bool(removed)

    def withdraw(self, identity: str, reason_code: str = "WITHDRAWN") -> bool:
        if self.read_only: raise StorageError("storage opened read-only")
        with self._mutex, self.db:
            row = self.db.execute("SELECT revision FROM items WHERE identity=? ORDER BY revision DESC LIMIT 1", (identity,)).fetchone()
            if not row: return False
            datasets = [r[0] for r in self.db.execute("SELECT dataset FROM dataset_items WHERE identity=? ORDER BY dataset", (identity,))]
            self.db.execute("DELETE FROM dataset_items WHERE identity=?", (identity,))
            self._append_event("content.withdrawn", identity, row[0],
                               {"id": identity, "reason_code": str(reason_code)[:64], "dataset_ids": datasets})
            return True

    def quarantine_asset(self, identity: str, revision: int, path: str,
                         reason_code: str = "QUARANTINED") -> bool:
        if self.read_only: raise StorageError("storage opened read-only")
        with self._mutex, self.db:
            row = self.db.execute("SELECT payload FROM items WHERE identity=? AND revision=?",
                                  (identity, revision)).fetchone()
            if not row: return False
            item = json.loads(row[0])
            asset = next((a for a in item.get("assets", []) if a.get("path") == path), None)
            if not asset: return False
            asset["rights_status"] = "restricted"
            self.db.execute("UPDATE items SET payload=? WHERE identity=? AND revision=?",
                            (json.dumps(item, ensure_ascii=False), identity, revision))
            self.db.execute("DELETE FROM content_assets WHERE identity=? AND revision=? AND path=?",
                            (identity, revision, path))
            self._append_event("asset.quarantined", identity, revision,
                               {"content_id": identity, "asset_sha256": asset.get("sha256"),
                                "reason_code": str(reason_code)[:64]})
            return True

    def changes(self, after_sequence: int = 0, limit: int = 100) -> list[dict[str, Any]]:
        return self.change_page(after_sequence, limit)["events"]

    def change_page(self, after_sequence: int = 0, limit: int = 100) -> dict[str, Any]:
        if isinstance(after_sequence, bool) or not isinstance(after_sequence, int) or after_sequence < 0:
            raise ValueError("after_sequence must be a non-negative integer")
        if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= 1000:
            raise ValueError("limit must be between 1 and 1000")
        high_water = int(self.db.execute("SELECT COALESCE(MAX(sequence),0) FROM change_outbox").fetchone()[0])
        minimum = int(self.db.execute("SELECT COALESCE(MIN(sequence),1) FROM change_outbox").fetchone()[0])
        if after_sequence < minimum - 1:
            event = {"schema_version": "1.0", "sequence": high_water, "event_id": f"resync-{high_water}",
                     "event_type": "resync.required", "occurred_at": _now(), "entity_type": "store",
                     "entity_id": "content", "revision": None, "dataset_id": None,
                     "payload": {"reason": "cursor_expired", "minimum_sequence": minimum,
                                 "high_water_mark": high_water}}
            return {"events": [event], "high_water_mark": high_water, "minimum_sequence": minimum,
                    "next_cursor": high_water,
                    "has_more": False, "resync_required": True}
        rows = self.db.execute("""SELECT sequence,schema_version,event_id,event_type,occurred_at,entity_type,
            entity_id,revision,dataset_id,payload_json FROM change_outbox WHERE sequence>? AND sequence<=?
            ORDER BY sequence LIMIT ?""", (after_sequence, high_water, limit + 1)).fetchall()
        has_more = len(rows) > limit
        rows = rows[:limit]
        events = []
        for r in rows:
            payload = json.loads(r[9] or "{}")
            datasets = [row[0] for row in self.db.execute(
                "SELECT dataset FROM dataset_items WHERE identity=? ORDER BY dataset", (r[6],)).fetchall()]
            events.append({"schema_version": r[1], "sequence": r[0], "event_id": r[2],
                           "event_type": r[3], "occurred_at": r[4], "entity_type": r[5],
                           "entity_id": r[6], "revision": r[7], "dataset_id": r[8],
                           "payload": payload, "id": r[6], "operation": r[3],
                           "content": payload, "current_datasets": datasets})
        return {"events": events, "high_water_mark": high_water, "minimum_sequence": minimum,
                "next_cursor": events[-1]["sequence"] if events else after_sequence,
                "has_more": has_more, "resync_required": False}

    def compact_changes(self, retain_after_sequence: int) -> int:
        if self.read_only: raise StorageError("storage opened read-only")
        if isinstance(retain_after_sequence, bool) or not isinstance(retain_after_sequence, int) or retain_after_sequence < 1:
            raise ValueError("retain_after_sequence must be a positive integer")
        with self._mutex, self.db:
            removed = self.db.execute("DELETE FROM change_outbox WHERE sequence<?", (retain_after_sequence,)).rowcount
            if removed:
                self._append_event("resync.required", "content", 0,
                                   {"minimum_sequence": retain_after_sequence, "reason": "retention_compaction"})
            return removed

    def get(self, identity: str, revision: int | None = None) -> dict[str, Any] | None:
        if revision is None:
            row = self.db.execute("SELECT payload,last_seen FROM items WHERE identity=? ORDER BY revision DESC LIMIT 1", (identity,)).fetchone()
        else:
            row = self.db.execute("SELECT payload,last_seen FROM items WHERE identity=? AND revision=?", (identity, revision)).fetchone()
        return {**json.loads(row[0]), "last_seen": row[1]} if row else None

    def query(self, dataset: str, item_type: str | None = None, limit: int = 100, history: bool = False, offset: int = 0) -> list[dict[str, Any]]:
        _validate_dataset_id(dataset)
        if limit <= 0:
            raise ValueError("limit must be positive")
        filter_type = f" AND {self.json_type_expression}=?" if item_type else ""
        params = (dataset, item_type, limit) if item_type else (dataset, limit)
        latest_filter = "" if history else "AND i.revision=(SELECT MAX(j.revision) FROM items j WHERE j.identity=i.identity)"
        rows = self.db.execute(f"""SELECT i.payload,i.last_seen FROM dataset_items d JOIN items i ON i.identity=d.identity
            WHERE d.dataset=? {latest_filter} {filter_type} ORDER BY i.identity,i.revision LIMIT ? OFFSET ?""", (*params, offset)).fetchall()
        return [{**json.loads(row[0]), "last_seen": row[1]} for row in rows]

    def count(self, dataset: str, item_type: str | None = None, history: bool = False) -> int:
        _validate_dataset_id(dataset)
        filter_type = f" AND {self.json_type_expression}=?" if item_type else ""
        params = (dataset, item_type) if item_type else (dataset,)
        latest_filter = "" if history else "AND i.revision=(SELECT MAX(j.revision) FROM items j WHERE j.identity=i.identity)"
        return int(self.db.execute(f"SELECT COUNT(*) FROM dataset_items d JOIN items i ON i.identity=d.identity WHERE d.dataset=? {latest_filter} {filter_type}", params).fetchone()[0])

    def checkpoint(self, source_id: str, value: str) -> None:
        with self.db:
            self.db.execute("INSERT INTO checkpoints(source_id,cursor) VALUES(?,?) ON CONFLICT(source_id) DO UPDATE SET cursor=excluded.cursor", (source_id, value))

    def get_checkpoint(self, source_id: str) -> str | None:
        row = self.db.execute("SELECT cursor FROM checkpoints WHERE source_id=?", (source_id,)).fetchone()
        return row[0] if row else None

    def export(self, dataset: str, history: bool = False) -> list[dict[str, Any]]:
        return self.query(dataset, limit=1_000_000, history=history)

    def has_membership(self, dataset: str, identity: str) -> bool:
        return self.db.execute("SELECT 1 FROM dataset_items WHERE dataset=? AND identity=?", (dataset, identity)).fetchone() is not None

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


class _PostgresRow(tuple):
    """Tuple-compatible row that also supports the SQLite mapping access pattern."""
    def __new__(cls, values, names):
        value = super().__new__(cls, values)
        value._names = names
        return value

    def __getitem__(self, key):
        if isinstance(key, str):
            key = self._names.index(key)
        return super().__getitem__(key)


class _PostgresConnection:
    def __init__(self, connection):
        self.connection = connection

    def execute(self, sql, params=()):
        import re
        ignored_insert = bool(re.match(r"\s*INSERT\s+OR\s+IGNORE\s+INTO\b", sql, re.I))
        if ignored_insert:
            sql = re.sub(r"\bINSERT\s+OR\s+IGNORE\s+INTO\b", "INSERT INTO", sql, count=1, flags=re.I)
            sql = sql.rstrip().rstrip(";") + " ON CONFLICT DO NOTHING"
        sql = sql.replace("?", "%s")
        return self.connection.execute(sql, params)

    def executemany(self, sql, params):
        sql = sql.replace("?", "%s")
        return self.connection.cursor().executemany(sql, params)

    def __enter__(self):
        transaction = self.connection.transaction()
        transaction.__enter__()
        self._transactions = getattr(self, "_transactions", [])
        self._transactions.append(transaction)
        return self

    def __exit__(self, exc_type, exc, tb):
        transaction = self._transactions.pop()
        return transaction.__exit__(exc_type, exc, tb)

    def close(self):
        self.connection.close()


class PostgresStorage(SQLiteStorage):
    """PostgreSQL-backed equivalent of SQLiteStorage, using the same ContentItem schema."""
    json_type_expression = "i.payload::jsonb ->> 'type'"

    def __init__(self, dsn: str, read_only: bool = False,
                 max_asset_bytes: int = 1_048_576, external_asset_root: str | Path | None = None):
        try:
            import psycopg
        except ImportError as exc:
            raise StorageError("PostgreSQL storage requires the optional 'postgres' extra") from exc
        self.read_only = read_only
        self.max_asset_bytes = min(max_asset_bytes, 1_048_576)
        self.external_asset_root = Path(external_asset_root).resolve() if external_asset_root else None
        self._lock = None
        self._mutex = threading.Lock()

        def row_factory(cursor):
            names = [column.name for column in cursor.description] if cursor.description else []
            return lambda values: _PostgresRow(values, names)

        try:
            # Statements outside an explicit transaction must commit on their own.
            # Otherwise a preceding read (for example a checkpoint lookup) opens an
            # implicit transaction and every later "with self.db" block becomes a
            # savepoint that is rolled back when the connection closes.
            connection = psycopg.connect(dsn, autocommit=True, row_factory=row_factory)
            self.db = _PostgresConnection(connection)
            if read_only:
                self.db.execute("SET default_transaction_read_only = on")
            else:
                self._initialize_schema()
        except Exception as exc:
            if hasattr(self, "db"):
                self.db.close()
            if isinstance(exc, StorageError):
                raise
            raise StorageError("cannot initialize PostgreSQL storage") from exc

    def _initialize_schema(self):
        statements = [
            "CREATE TABLE IF NOT EXISTS items (identity TEXT NOT NULL, revision INTEGER NOT NULL, content_hash TEXT NOT NULL, payload TEXT NOT NULL, created_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP, last_seen TEXT, PRIMARY KEY(identity,revision))",
            "CREATE TABLE IF NOT EXISTS dataset_items (dataset TEXT NOT NULL, identity TEXT NOT NULL, PRIMARY KEY(dataset,identity))",
            "CREATE TABLE IF NOT EXISTS checkpoints (source_id TEXT PRIMARY KEY, cursor TEXT NOT NULL)",
            "CREATE TABLE IF NOT EXISTS change_outbox (sequence BIGINT GENERATED BY DEFAULT AS IDENTITY PRIMARY KEY, identity TEXT NOT NULL, revision INTEGER NOT NULL, operation TEXT NOT NULL DEFAULT 'upsert', schema_version TEXT NOT NULL DEFAULT '1.0', event_id TEXT, event_type TEXT, occurred_at TEXT, entity_type TEXT NOT NULL DEFAULT 'content', entity_id TEXT, dataset_id TEXT, payload_json TEXT)",
            "CREATE TABLE IF NOT EXISTS content_assets (identity TEXT NOT NULL, revision INTEGER NOT NULL, path TEXT NOT NULL, mime TEXT NOT NULL, sha256 TEXT NOT NULL, size_bytes BIGINT NOT NULL, rights_status TEXT NOT NULL, content BYTEA NOT NULL, PRIMARY KEY(identity,revision,path))",
            "CREATE TABLE IF NOT EXISTS schema_migrations (version INTEGER PRIMARY KEY, applied_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP)",
            "CREATE OR REPLACE VIEW v_content_assets_v1 AS SELECT identity AS id, revision, path, mime, sha256, size_bytes, rights_status, content FROM content_assets",
            "CREATE OR REPLACE VIEW v_content_items_v1 AS SELECT i.identity AS id, i.revision, i.payload::jsonb ->> 'type' AS type, i.payload::jsonb ->> 'title' AS title, i.payload::jsonb #>> '{source,url}' AS source_url, i.payload::jsonb #>> '{source,published_at}' AS published_at, i.payload::jsonb ->> 'fetched_at' AS fetched_at, i.payload::jsonb #>> '{rights,status}' AS rights, i.payload::jsonb ->> 'status' AS status FROM items i WHERE i.revision=(SELECT MAX(j.revision) FROM items j WHERE j.identity=i.identity)",
        ]
        with self.db:
            for statement in statements:
                self.db.execute(statement)
            for version in (1, 2, 3):
                self.db.execute("INSERT INTO schema_migrations(version) VALUES(?) ON CONFLICT DO NOTHING", (version,))

    def close(self):
        self.db.close()


class HybridStorage:
    """Write immutable files first, then publish their index transactionally."""
    def __init__(self, root: str | Path, sqlite_path: str | Path | None = None, read_only: bool = False,
                 max_asset_bytes: int = MAX_FILE_ASSET_BYTES):
        self.root = Path(root).resolve()
        self.files = FileStorage(self.root, read_only=read_only, indexed=False, max_asset_bytes=max_asset_bytes)
        db_path = Path(sqlite_path) if sqlite_path else self.root / "index.sqlite"
        try:
            self.index = SQLiteStorage(db_path, read_only=read_only, external_asset_root=self.root,
                                       max_asset_bytes=min(max_asset_bytes, 1_048_576))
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

    def put(self, dataset: str, item: dict[str, Any], asset_payloads: dict[str, Any] | None = None) -> str:
        identity = content_identity(item)
        digest = content_revision_hash(item)
        current = self.index.get(identity)
        revision = current["revision"] if current and current.get("content_hash") == digest else (current["revision"] + 1 if current else 1)
        stored, payloads = _storage_payload(item, identity, revision, digest, asset_payloads, self.files.max_asset_bytes)
        # Write an unreachable immutable revision before committing its public index row.
        staged_item = self.files._item_path(dataset, identity, revision)
        if not staged_item.exists():
            _atomic_json(staged_item, stored)
        descriptors = {asset["path"]: asset for asset in stored["assets"]}
        for asset_path, payload in payloads.items():
            descriptor = descriptors[asset_path]
            _atomic_copy_payload(self.root, asset_path, payload, descriptor["sha256"], descriptor["size_bytes"])
        status = self.index.put(dataset, item, asset_payloads)
        committed = self.index.get(identity, revision)
        if committed is None:
            raise StorageError("SQLite commit did not expose the staged revision")
        memberships = [row[0] for row in self.index.db.execute("SELECT dataset FROM dataset_items WHERE identity=?", (identity,))]
        history = [(rev, json.loads(payload)) for rev, payload in self.index.db.execute(
            "SELECT revision,payload FROM items WHERE identity=? ORDER BY revision", (identity,))]
        for member in memberships:
            for old_revision, old_item in history:
                _atomic_json(self.files._item_path(member, identity, old_revision), old_item)
            _atomic_json(self.files.root / "datasets" / member / "items" / identity / "latest.json",
                         {"revision": revision, "content_hash": digest, "last_seen": committed.get("last_seen")})
        # Quarantine only assets that are unreferenced across the whole index,
        # not merely across the item currently being written.
        referenced: set[str] = set()
        for _row in self.index.db.execute("SELECT payload FROM items"):
            try:
                payload_row = json.loads(_row[0])
            except (TypeError, ValueError):
                continue
            if not isinstance(payload_row, dict):
                continue
            referenced.update(
                str(asset.get("path"))
                for asset in payload_row.get("assets", [])
                if isinstance(asset, dict) and asset.get("path")
            )
        _quarantine_unreferenced_assets(self.root, referenced)
        return status

    def get(self, identity: str, revision: int | None = None) -> dict[str, Any] | None:
        return self.index.get(identity, revision)

    def query(self, dataset: str, item_type: str | None = None, limit: int = 100, history: bool = False, offset: int = 0) -> list[dict[str, Any]]:
        return self.index.query(dataset, item_type, limit, history, offset)

    def count(self, dataset: str, item_type: str | None = None, history: bool = False) -> int:
        return self.index.count(dataset, item_type, history)

    def checkpoint(self, source_id: str, value: str) -> None:
        self.index.checkpoint(source_id, value)

    def get_checkpoint(self, source_id: str) -> str | None:
        return self.index.get_checkpoint(source_id)

    def changes(self, after_sequence: int = 0, limit: int = 100) -> list[dict[str, Any]]:
        return self.index.changes(after_sequence, limit)

    def change_page(self, after_sequence: int = 0, limit: int = 100) -> dict[str, Any]:
        return self.index.change_page(after_sequence, limit)

    def compact_changes(self, retain_after_sequence: int) -> int:
        return self.index.compact_changes(retain_after_sequence)

    def remove_membership(self, dataset: str, identity: str) -> bool:
        return self.index.remove_membership(dataset, identity)

    def withdraw(self, identity: str, reason_code: str = "WITHDRAWN") -> bool:
        return self.index.withdraw(identity, reason_code)

    def quarantine_asset(self, identity: str, revision: int, path: str,
                         reason_code: str = "QUARANTINED") -> bool:
        return self.index.quarantine_asset(identity, revision, path, reason_code)

    def cleanup_unreferenced_assets(self, dry_run: bool = True) -> list[str]:
        return self.files.cleanup_unreferenced_assets(dry_run=dry_run)

    def export(self, dataset: str, history: bool = False) -> list[dict[str, Any]]:
        return self.index.export(dataset, history)

    def has_membership(self, dataset: str, identity: str) -> bool:
        return self.index.has_membership(dataset, identity)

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
        referenced = {row[0] for row in self.index.db.execute("SELECT path FROM content_assets")}
        for payload, in self.index.db.execute("SELECT payload FROM items"):
            try:
                referenced.update(asset["path"] for asset in json.loads(payload).get("assets", []))
            except (ValueError, TypeError, KeyError):
                continue
        _quarantine_unreferenced_assets(self.root, referenced)


def open_storage(mode: str, root: str | Path, sqlite_path: str | Path | None = None,
                 read_only: bool = False, max_asset_bytes: int = MAX_FILE_ASSET_BYTES,
                 postgres_dsn: str | None = None) -> Storage:
    if mode == "file":
        return FileStorage(root, read_only=read_only, max_asset_bytes=max_asset_bytes)
    if mode == "sqlite":
        return SQLiteStorage(sqlite_path or Path(root) / "index.sqlite", read_only=read_only,
                             max_asset_bytes=min(max_asset_bytes, 1_048_576))
    if mode == "hybrid":
        return HybridStorage(root, sqlite_path, read_only=read_only, max_asset_bytes=max_asset_bytes)
    if mode == "postgres":
        if not postgres_dsn:
            raise StorageError("PostgreSQL storage requires a DSN from the configured environment variable")
        return PostgresStorage(postgres_dsn, read_only=read_only, max_asset_bytes=min(max_asset_bytes, 1_048_576))
    raise ValueError(f"unsupported storage mode: {mode}")


def open_configured_storage(config: dict[str, Any], root: str | Path, *, read_only: bool = False,
                            max_asset_bytes: int | None = None) -> Storage:
    import os
    settings = config["storage"]
    dsn = None
    if settings["mode"] == "postgres":
        dsn_env = settings["dsn_env"]
        dsn = os.environ.get(dsn_env)
    return open_storage(settings["mode"], root, Path(root) / settings.get("sqlite", "index.sqlite"),
                        read_only=read_only,
                        max_asset_bytes=max_asset_bytes if max_asset_bytes is not None else settings.get("max_asset_bytes", MAX_FILE_ASSET_BYTES),
                        postgres_dsn=dsn)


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


def _storage_payload(item: dict[str, Any], identity: str, revision: int, digest: str,
                     asset_payloads: dict[str, Any] | None = None,
                     max_asset_bytes: int = MAX_FILE_ASSET_BYTES) -> tuple[dict[str, Any], dict[str, Any]]:
    stored = {**item, "id": identity, "revision": revision, "content_hash": digest}
    stored["assets"] = [dict(asset) for asset in item.get("assets", [])]
    stored.pop("_asset_payloads", None)
    payloads = dict(asset_payloads or item.get("_asset_payloads", {}))
    body_value = stored.pop("content_text", None)
    if body_value is not None:
        rights = stored.get("rights", {})
        if rights.get("status") != "permitted" or not rights.get("permission_basis"):
            raise StorageError("full text requires permitted rights and a permission_basis")
        body = body_value.encode("utf-8") if isinstance(body_value, str) else bytes(body_value)
        asset_path = f"assets/{identity}/{revision}/content.md"
        asset = {"type": "text", "path": asset_path, "mime": "text/markdown; charset=utf-8",
                 "sha256": __import__("hashlib").sha256(body).hexdigest(), "size_bytes": len(body),
                 "rights_status": "permitted", "permission_basis": rights["permission_basis"]}
        stored["assets"] = [asset for asset in stored["assets"] if asset.get("path") != asset_path]
        stored["assets"].append(asset)
        payloads[asset_path] = body
    prefix = f"assets/{identity}/{revision}/"
    rewritten = {}
    for old_path, payload in payloads.items():
        from content_intelligence.content_item import _is_safe_relative_asset_path
        if not _is_safe_relative_asset_path(old_path):
            raise StorageError("asset path must be a safe relative POSIX path")
        new_path = old_path if old_path.startswith(prefix) else prefix + old_path.lstrip("/")
        if new_path != old_path:
            for asset in stored["assets"]:
                if asset.get("path") == old_path:
                    asset["path"] = new_path
        rewritten[new_path] = payload
    payloads = rewritten
    known_paths = {asset["path"]: asset for asset in stored["assets"]}
    extra = set(payloads) - set(known_paths)
    if extra:
        raise StorageError("asset payload has no matching ContentItem asset descriptor")
    for asset_path, payload in payloads.items():
        asset = known_paths[asset_path]
        rights = stored.get("rights", {})
        if asset.get("rights_status") != "permitted" or not (asset.get("permission_basis") or rights.get("permission_basis")):
            raise StorageError("asset bytes require permitted rights and a permission_basis")
        digest_actual, size_actual = _payload_digest(payload, max_asset_bytes)
        if digest_actual != asset["sha256"] or size_actual != asset["size_bytes"]:
            raise StorageError(f"asset integrity mismatch: {asset_path}")
    return stored, payloads


def _payload_digest(payload: Any, limit: int | None = None) -> tuple[str, int]:
    import hashlib
    digest = hashlib.sha256()
    size = 0
    if isinstance(payload, (bytes, bytearray, memoryview)):
        chunks = (bytes(payload),)
    elif isinstance(payload, (str, Path)):
        path = Path(payload)
        def read_chunks():
            with path.open("rb") as stream:
                yield from iter(lambda: stream.read(1024 * 1024), b"")
        chunks = read_chunks()
    else:
        raise StorageError("asset payload must be bytes or a local file path")
    for chunk in chunks:
        digest.update(chunk)
        size += len(chunk)
        if limit is not None and size > limit:
            raise StorageError(f"asset exceeds the {limit}-byte storage limit")
    return digest.hexdigest(), size


def _payload_to_bytes(payload: Any, limit: int) -> bytes:
    _, size = _payload_digest(payload, limit)
    if size > limit:
        raise StorageError(f"SQLite asset limit is {limit} bytes")
    if isinstance(payload, (bytes, bytearray, memoryview)):
        return bytes(payload)
    return Path(payload).read_bytes()


def _atomic_copy_payload(root: Path, relative_path: str, payload: Any,
                         expected_sha256: str | None = None, expected_size: int | None = None) -> None:
    from content_intelligence.content_item import _is_safe_relative_asset_path
    if not _is_safe_relative_asset_path(relative_path):
        raise StorageError("asset path must be a safe relative POSIX path")
    target = (root / Path(*relative_path.split("/"))).resolve()
    if not target.is_relative_to(root.resolve()):
        raise StorageError("asset path escapes storage root")
    target.parent.mkdir(parents=True, exist_ok=True)
    fd, temp_name = tempfile.mkstemp(prefix=".staging-asset-", dir=target.parent)
    try:
        import hashlib
        digest = hashlib.sha256()
        size = 0
        with os.fdopen(fd, "wb") as output:
            if isinstance(payload, (bytes, bytearray, memoryview)):
                block = bytes(payload)
                output.write(block); digest.update(block); size = len(block)
            else:
                with Path(payload).open("rb") as source:
                    for block in iter(lambda: source.read(1024 * 1024), b""):
                        output.write(block); digest.update(block); size += len(block)
            output.flush(); os.fsync(output.fileno())
        if expected_sha256 and (digest.hexdigest() != expected_sha256 or (expected_size is not None and size != expected_size)):
            raise StorageError("asset changed while being stored")
        os.replace(temp_name, target)
    except Exception:
        Path(temp_name).unlink(missing_ok=True)
        raise


def _quarantine_unreferenced_assets(root: Path, referenced: set[str], dry_run: bool = False) -> list[str]:
    asset_root = root / "assets"
    if not asset_root.exists():
        return []
    quarantine = root / "quarantine" / "assets"
    candidates = []
    for path in list(asset_root.rglob("*")):
        if not path.is_file():
            continue
        try:
            relative = path.relative_to(root).as_posix()
            resolved = path.resolve()
            if not resolved.is_relative_to(root.resolve()):
                continue
        except (OSError, ValueError):
            continue
        if relative in referenced and not path.name.startswith(".staging-asset-"):
            continue
        candidates.append((path, relative))
    if dry_run:
        return [relative for _, relative in candidates]
    moved = []
    for path, relative in candidates:
        quarantine.mkdir(parents=True, exist_ok=True)
        import hashlib
        token = hashlib.sha256(relative.encode("utf-8")).hexdigest()[:16]
        destination = quarantine / f"{token}-{path.name}"
        if destination.exists():
            destination = quarantine / f"{token}-{os.urandom(4).hex()}-{path.name}"
        os.replace(path, destination)
        moved.append(relative)
    return moved


def _check_dataset_visibility(dataset: str, identity: str, item: dict[str, Any], memberships: dict[str, Any]) -> None:
    protected = item.get("rights", {}).get("status") in {"permitted", "restricted"} or any(
        asset.get("rights_status") in {"permitted", "restricted"} for asset in item.get("assets", [])
        if isinstance(asset, dict))
    if protected and any(member != dataset and identity in records for member, records in memberships.items()):
        raise StorageError("rights-protected content cannot be shared across datasets")


def _assets_requiring_revocation(previous: dict[str, Any], incoming: dict[str, Any]) -> bool:
    _, revoked = _strip_revoked_assets(previous, incoming)
    return bool(revoked)


def _safe_event_content(item: dict[str, Any]) -> dict[str, Any]:
    """Return an allow-listed metadata projection; never publish bodies or local paths."""
    source = item.get("source", {}) if isinstance(item.get("source"), dict) else {}
    rights = item.get("rights", {}) if isinstance(item.get("rights"), dict) else {}
    metadata = item.get("metadata", {}) if isinstance(item.get("metadata"), dict) else {}
    return {
        "id": item.get("id"), "revision": item.get("revision"), "type": item.get("type"),
        "title": item.get("title"), "source": {key: source.get(key) for key in
            ("provider", "source_id", "platform", "external_id", "url", "published_at", "author")
            if source.get(key) is not None},
        "fetched_at": item.get("fetched_at"), "status": item.get("status"),
        "rights": {"status": rights.get("status", "unknown")},
        "assets": [{key: asset.get(key) for key in ("type", "mime", "sha256", "size_bytes", "rights_status")
                    if asset.get(key) is not None} for asset in item.get("assets", []) if isinstance(asset, dict)],
        "metadata": {key: metadata[key] for key in
                     ("language", "duration_seconds", "subtitle_status", "channel", "category")
                     if key in metadata},
    }


def _revoked_asset_paths(previous: dict[str, Any], incoming: dict[str, Any]) -> list[str]:
    _, paths = _strip_revoked_assets(previous, incoming)
    return [asset.get("sha256", "") for asset in previous.get("assets", [])
            if isinstance(asset, dict) and asset.get("path") in paths and asset.get("sha256")]


def _strip_revoked_assets(previous: dict[str, Any], incoming: dict[str, Any]) -> tuple[dict[str, Any], list[str]]:
    old_rights, new_rights = previous.get("rights", {}), incoming.get("rights", {})
    item_permission_lost = (old_rights.get("status") == "permitted" and
        (new_rights.get("status") != "permitted" or old_rights.get("permission_basis") != new_rights.get("permission_basis")))
    new_asset_signatures = set()
    for asset in incoming.get("assets", []):
        if isinstance(asset, dict) and asset.get("rights_status") == "permitted":
            new_asset_signatures.add((asset.get("type"), asset.get("sha256"),
                                      asset.get("permission_basis") or new_rights.get("permission_basis")))
    content_text = incoming.get("content_text")
    if content_text is not None and new_rights.get("status") == "permitted" and new_rights.get("permission_basis"):
        import hashlib
        body = content_text.encode("utf-8") if isinstance(content_text, str) else bytes(content_text)
        new_asset_signatures.add(("text", hashlib.sha256(body).hexdigest(), new_rights.get("permission_basis")))
    retained, revoked_paths, revoked_hashes = [], [], []
    for asset in previous.get("assets", []):
        if not isinstance(asset, dict) or asset.get("rights_status") != "permitted":
            retained.append(asset)
            continue
        signature = (asset.get("type"), asset.get("sha256"),
                     asset.get("permission_basis") or old_rights.get("permission_basis"))
        should_revoke = item_permission_lost or signature not in new_asset_signatures
        if should_revoke:
            revoked_paths.append(asset.get("path"))
            revoked_hashes.append(asset.get("sha256"))
        else:
            retained.append(asset)
    if not revoked_paths:
        return previous, []
    updated = {**previous, "assets": retained, "metadata": dict(previous.get("metadata", {}))}
    updated["metadata"].pop("summary", None)
    updated["metadata"]["rights_revoked_at"] = _now()
    updated["metadata"]["revoked_asset_sha256"] = revoked_hashes
    return updated, revoked_paths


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





