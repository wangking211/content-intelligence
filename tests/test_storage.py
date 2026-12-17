from content_intelligence.content_item import content_identity
from content_intelligence.storage import FileStorage, HybridStorage, SQLiteStorage, StorageError
import hashlib
import sqlite3
import os
from pathlib import Path
import pytest


def item(title="Story"):
    return {"schema_version": "1.0", "id": "source-id", "revision": 1, "type": "article",
            "title": title, "source": {"provider": "native_rss", "platform": "sample",
                       "external_id": "entry-1", "url": "https://example.org/story", "published_at": None},
            "fetched_at": "2026-12-04T01:00:00Z", "rights": {"status": "unknown"},
            "assets": [], "status": "metadata_only", "metadata": {}, "tags": []}


def permitted_item():
    value = item()
    value["rights"] = {"status": "permitted", "permission_basis": "fixture owner granted storage permission"}
    value["content_text"] = "Licensed body"
    return value


def test_storage_modes_are_idempotent_and_revise_on_semantic_change(tmp_path):
    constructors = [lambda: FileStorage(tmp_path / "file"),
                    lambda: SQLiteStorage(tmp_path / "sqlite" / "index.sqlite"),
                    lambda: HybridStorage(tmp_path / "hybrid")]
    for index, create in enumerate(constructors):
        store = create()
        assert store.put("news", item()) == "inserted"
        assert store.put("featured", item()) == "unchanged"
        assert len(store.query("featured")) == 1
        assert store.put("news", item().copy() | {"fetched_at": "2026-12-05T01:00:00Z"}) == "unchanged"
        assert store.put("news", item("Changed story")) == "updated"
        identity = content_identity(item())
        latest = store.get(identity)
        assert latest["revision"] == 2
        assert store.get(identity, 1)["revision"] == 1
        assert store.query("news", "article", 10)[0]["title"] == "Changed story"
        assert store.query("featured", "article", 10)[0]["title"] == "Changed story"
        assert len(store.export("news")) == 1
        assert len(store.export("news", history=True)) == 2
        assert store.get(identity)["last_seen"]
        store.close()


def test_sqlite_shares_identity_across_datasets(tmp_path):
    store = SQLiteStorage(tmp_path / "index.sqlite")
    assert store.put("news", item()) == "inserted"
    assert store.put("featured", item()) == "unchanged"
    assert len(store.export("news")) == 1
    assert len(store.export("featured")) == 1
    store.close()


def test_sqlite_rolls_back_item_and_membership_when_outbox_write_fails(tmp_path):
    store = SQLiteStorage(tmp_path / "index.sqlite")
    def deny_outbox(action, arg1, arg2, database, trigger):
        if action == sqlite3.SQLITE_INSERT and arg1 == "change_outbox":
            return sqlite3.SQLITE_DENY
        return sqlite3.SQLITE_OK
    store.db.set_authorizer(deny_outbox)
    try:
        try:
            store.put("news", item())
        except sqlite3.DatabaseError:
            pass
        else:
            raise AssertionError("injected outbox failure should abort the write")
    finally:
        store.db.set_authorizer(None)
    assert store.db.execute("SELECT COUNT(*) FROM items").fetchone()[0] == 0
    assert store.db.execute("SELECT COUNT(*) FROM dataset_items").fetchone()[0] == 0
    assert store.db.execute("SELECT COUNT(*) FROM change_outbox").fetchone()[0] == 0
    store.close()


def test_single_writer_is_enforced(tmp_path):
    first = FileStorage(tmp_path)
    try:
        try:
            FileStorage(tmp_path)
        except StorageError:
            pass
        else:
            raise AssertionError("second writer should be refused")
    finally:
        first.close()


def test_read_only_query_does_not_take_writer_lock(tmp_path):
    writer = SQLiteStorage(tmp_path / "db.sqlite")
    reader = SQLiteStorage(tmp_path / "db.sqlite", read_only=True)
    assert reader.query("empty") == []
    reader.close()
    writer.close()


def test_hybrid_quarantines_uncommitted_file_and_recovers_committed_mirror(tmp_path):
    store = HybridStorage(tmp_path)
    assert store.put("news", item()) == "inserted"
    identity = content_identity(item())
    orphan = store.files._item_path("news", identity, 99)
    orphan.parent.mkdir(parents=True, exist_ok=True)
    orphan.write_text('{"orphan": true}', encoding="utf-8")
    store.close()
    recovered = HybridStorage(tmp_path)
    assert recovered.get(identity)["revision"] == 1
    assert not orphan.exists()
    assert list((tmp_path / "quarantine").glob("*.json"))
    recovered.close()


def test_hybrid_keeps_assets_for_multiple_items(tmp_path):
    store = HybridStorage(tmp_path)
    first = permitted_item()
    first["source"]["url"] = "https://example.org/first"
    second = permitted_item()
    second["source"]["external_id"] = "entry-2"
    second["source"]["url"] = "https://example.org/second"
    second["content_text"] = "Second licensed body"
    assert store.put("news", first) == "inserted"
    assert store.put("news", second) == "inserted"
    for saved in store.query("news"):
        path = saved["assets"][0]["path"]
        assert (tmp_path / path).is_file(), path
    store.close()


def test_sqlite_migration_backs_up_and_preserves_legacy_rows(tmp_path):
    db_path = tmp_path / "legacy.sqlite"
    db = sqlite3.connect(db_path)
    db.execute("CREATE TABLE items(identity TEXT NOT NULL, revision INTEGER NOT NULL, content_hash TEXT NOT NULL, payload TEXT NOT NULL, created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP, PRIMARY KEY(identity,revision))")
    db.execute("CREATE TABLE dataset_items(dataset TEXT NOT NULL, identity TEXT NOT NULL, PRIMARY KEY(dataset,identity), FOREIGN KEY(identity) REFERENCES items(identity))")
    payload = '{"schema_version":"1.0","id":"legacy","revision":1,"type":"article","title":"Legacy","source":{"provider":"http","platform":"example.org","external_id":"1","url":"https://example.org/1","published_at":null},"fetched_at":"2026-12-04T01:00:00Z","rights":{"status":"unknown"},"assets":[],"status":"metadata_only"}'
    db.execute("INSERT INTO items(identity,revision,content_hash,payload) VALUES(?,?,?,?)", ("legacy-id",1,"hash",payload))
    db.execute("PRAGMA foreign_keys=OFF")
    db.execute("INSERT INTO dataset_items VALUES('news','legacy-id')")
    db.commit(); db.close()
    store = SQLiteStorage(db_path)
    assert store.get("legacy-id")["title"] == "Legacy"
    assert store.query("news")[0]["title"] == "Legacy"
    assert (tmp_path / "legacy.sqlite.pre-migration.bak").is_file()
    assert store.db.execute("PRAGMA table_info(items)").fetchall()[-1][1] == "last_seen"
    store.close()


def test_permitted_body_is_separate_verified_asset_in_all_modes(tmp_path):
    for mode, factory in [
        ("file", lambda p: FileStorage(p)),
        ("sqlite", lambda p: SQLiteStorage(p / "index.sqlite")),
        ("hybrid", lambda p: HybridStorage(p)),
    ]:
        root = tmp_path / mode
        store = factory(root)
        assert store.put("news", permitted_item()) == "inserted"
        identity = content_identity(permitted_item())
        record = store.get(identity)
        asset = record["assets"][-1]
        assert asset["sha256"] == hashlib.sha256(b"Licensed body").hexdigest()
        if mode == "sqlite":
            blob = store.db.execute("SELECT content FROM v_content_assets_v1 WHERE id=?", (identity,)).fetchone()[0]
            assert blob == b"Licensed body"
        else:
            assert (root / asset["path"]).read_bytes() == b"Licensed body"
        store.close()


def test_unknown_rights_body_is_rejected(tmp_path):
    store = SQLiteStorage(tmp_path / "index.sqlite")
    try:
        try:
            store.put("news", item() | {"content_text": "not licensed"})
        except StorageError as exc:
            assert "requires permitted rights" in str(exc)
        else:
            raise AssertionError("body must not persist with unknown rights")
    finally:
        store.close()

import subprocess
import sys
import time


def test_writer_lock_releases_when_process_is_killed(tmp_path):
    root = tmp_path / "locked"
    code = "from content_intelligence.storage import FileStorage; import sys,time; FileStorage(sys.argv[1]); time.sleep(60)"
    process = subprocess.Popen([sys.executable, "-c", code, str(root)])
    try:
        deadline = time.time() + 5
        lock_path = root / ".file-writer.lock"
        while not lock_path.exists() and time.time() < deadline:
            time.sleep(0.02)
        assert lock_path.exists()
    finally:
        process.terminate()
        process.wait(timeout=5)
    # Windows releases byte-range locks asynchronously after process teardown.
    deadline = time.monotonic() + 5
    while True:
        try:
            store = FileStorage(root)
            break
        except StorageError:
            if time.monotonic() >= deadline:
                raise
            time.sleep(0.05)
    store.close()


def test_sqlite_constructor_failure_releases_writer_lock(tmp_path):
    bad_path = tmp_path / "database.sqlite"
    bad_path.mkdir()
    try:
        SQLiteStorage(bad_path)
    except sqlite3.OperationalError:
        pass
    else:
        raise AssertionError("opening a directory as a database must fail")
    bad_path.rmdir()
    store = SQLiteStorage(bad_path)
    store.close()
import content_intelligence.storage as storage_module


def test_file_catalog_is_atomic_and_quarantines_uncommitted_revision(tmp_path, monkeypatch):
    store = FileStorage(tmp_path)
    assert store.put("news", item()) == "inserted"
    original = storage_module._atomic_json

    def fail_catalog(path, value):
        if Path(path).name == "catalog.json":
            raise OSError("injected failure before catalog commit")
        return original(path, value)

    monkeypatch.setattr(storage_module, "_atomic_json", fail_catalog)
    try:
        store.put("news", item("Not committed"))
    except OSError:
        pass
    else:
        raise AssertionError("injected catalog failure must escape")
    store.close()
    monkeypatch.setattr(storage_module, "_atomic_json", original)
    recovered = FileStorage(tmp_path)
    assert recovered.query("news")[0]["title"] == "Story"
    assert list((tmp_path / "quarantine").glob("*.json"))
    recovered.close()


def test_hybrid_rebuilds_mirror_after_db_commit_pointer_failure(tmp_path, monkeypatch):
    store = HybridStorage(tmp_path)
    original = storage_module._atomic_json
    failed = False

    def fail_pointer(path, value):
        nonlocal failed
        if Path(path).name == "latest.json" and not failed:
            failed = True
            raise OSError("injected mirror publish failure")
        return original(path, value)

    monkeypatch.setattr(storage_module, "_atomic_json", fail_pointer)
    try:
        store.put("news", item())
    except OSError:
        pass
    else:
        raise AssertionError("injected mirror failure must escape")
    identity = content_identity(item())
    assert store.index.get(identity)["revision"] == 1
    store.close()
    monkeypatch.setattr(storage_module, "_atomic_json", original)
    recovered = HybridStorage(tmp_path)
    assert recovered.files.query("news")[0]["title"] == "Story"
    assert recovered.get(identity)["revision"] == 1
    recovered.close()


def test_hybrid_asset_stage_failure_does_not_commit_metadata(tmp_path, monkeypatch):
    store = HybridStorage(tmp_path)
    original = storage_module._atomic_copy_payload
    monkeypatch.setattr(storage_module, "_atomic_copy_payload", lambda *_: (_ for _ in ()).throw(OSError("disk full")))
    try:
        try:
            store.put("news", permitted_item())
        except OSError:
            pass
        else:
            raise AssertionError("injected asset write failure must escape")
        assert store.index.db.execute("select count(*) from items").fetchone()[0] == 0
    finally:
        monkeypatch.setattr(storage_module, "_atomic_copy_payload", original)
        store.close()


def test_postgres_storage_contract_when_configured():
    dsn = os.environ.get("CI_TEST_POSTGRES_DSN")
    if not dsn:
        pytest.skip("set CI_TEST_POSTGRES_DSN to run the PostgreSQL integration test")
    from content_intelligence.storage import PostgresStorage
    value = item("PostgreSQL contract")
    import uuid
    sample_id = uuid.uuid4().hex
    value["source"] = {**value["source"], "external_id": f"pg-contract-{sample_id}",
                        "url": f"https://example.org/pg-contract/{sample_id}"}
    dataset = f"pg_contract_{sample_id[:12]}"
    identity = content_identity(value)
    store = PostgresStorage(dsn)
    try:
        # Regression: a read before the first write must not turn later writes into
        # savepoints of an implicit transaction that is rolled back on close.
        assert store.get(identity) is None
        assert store.get_checkpoint("pg_contract_source") is None
        assert store.put(dataset, value) == "inserted"
        assert store.get(identity)["title"] == "PostgreSQL contract"
        assert store.query(dataset, "article")[0]["id"] == identity
        assert store.count(dataset, "article") == 1
        assert store.change_page(0, 20)["high_water_mark"] >= 2
        store.checkpoint("pg_contract_source", "cursor-1")
        assert store.get_checkpoint("pg_contract_source") == "cursor-1"
        observer = PostgresStorage(dsn, read_only=True)
        try:
            assert observer.get(identity)["title"] == "PostgreSQL contract"
            assert observer.get_checkpoint("pg_contract_source") == "cursor-1"
        finally:
            observer.close()
    finally:
        store.withdraw(identity, "TEST_CLEANUP")
        store.close()
