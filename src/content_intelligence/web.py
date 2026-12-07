"""Optional localhost-only Web workbench."""
from __future__ import annotations

import hashlib
import hmac
import json
import re
import secrets
import uuid
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urlsplit

from fastapi import FastAPI, Header, HTTPException, Request, Response
from fastapi.exceptions import RequestValidationError
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse
from fastapi.staticfiles import StaticFiles

from content_intelligence.config import ConfigError, load_config, resolve_data_root
from content_intelligence.services import (RetryCooldown, config_etag, enqueue_collection, enqueue_export,
    jobs_page as query_jobs_page, list_exports, overview, providers, query_items, retry_job, save_config)
from content_intelligence.source_catalog import CatalogError, add_templates, catalog_view
from content_intelligence.source_health import source_health as summarize_source_health
from content_intelligence.storage import open_storage

MAX_BODY = 256_000
MAX_DOWNLOAD = 25_000_000
_STATIC = Path(__file__).with_name("web_static")


def create_app(
    config_path: str | Path,
    *,
    allowed_hosts: tuple[str, ...] | list[str] | None = None,
    secure_cookies: bool = False,
) -> FastAPI:
    config_file = Path(config_path).expanduser().resolve()
    config = load_config(config_file)
    app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None)
    csrf_secret = secrets.token_bytes(32)
    app.state.config_path = config_file
    host_allowlist = {"localhost", "127.0.0.1", "::1"}
    for entry in allowed_hosts or ():
        value = str(entry).strip().lower().rstrip(".")
        if value not in host_allowlist and not re.fullmatch(
            r"(?=.{1,253}$)(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z]{2,63}", value
        ):
            raise ValueError("allowed_hosts must contain exact DNS hostnames")
        host_allowlist.add(value)

    @app.exception_handler(HTTPException)
    async def http_error(request: Request, exc: HTTPException):
        detail = exc.detail if isinstance(exc.detail, str) else "Request is invalid"
        code = detail if detail.isupper() and len(detail) < 64 else f"HTTP_{exc.status_code}"
        return JSONResponse({"error": {"code": code, "message": detail},
                             "request_id": getattr(request.state, "request_id", "unknown")}, status_code=exc.status_code)

    @app.exception_handler(RequestValidationError)
    async def validation_error(request: Request, exc: RequestValidationError):
        return JSONResponse({"error": {"code": "INVALID_REQUEST", "message": "Query or path parameters are invalid"},
                             "request_id": getattr(request.state, "request_id", "unknown")}, status_code=422)

    @app.exception_handler(Exception)
    async def internal_error(request: Request, exc: Exception):
        return JSONResponse({"error": {"code": "INTERNAL_ERROR", "message": "The request could not be completed"},
                             "request_id": getattr(request.state, "request_id", "unknown")}, status_code=500)

    @app.middleware("http")
    async def boundary(request: Request, call_next):
        request.state.request_id = uuid.uuid4().hex
        host = request.headers.get("host", "")
        try:
            host_parts = urlsplit(f"http://{host}")
            hostname = (host_parts.hostname or "").lower()
            _ = host_parts.port
        except ValueError:
            hostname = ""
        if hostname not in host_allowlist:
            return JSONResponse({"error": {"code": "INVALID_HOST", "message": "Host is not allowed"}, "request_id": request.state.request_id}, status_code=400)
        if int(request.headers.get("content-length", "0") or 0) > MAX_BODY:
            return JSONResponse({"error": {"code": "BODY_TOO_LARGE", "message": "Request body exceeds limit"}, "request_id": request.state.request_id}, status_code=413)
        body = bytearray()
        async for chunk in request.stream():
            body.extend(chunk)
            if len(body) > MAX_BODY:
                return JSONResponse({"error": {"code": "BODY_TOO_LARGE", "message": "Request body exceeds limit"}, "request_id": request.state.request_id}, status_code=413)
        request.state.body = bytes(body)
        if request.method in {"POST", "PATCH", "DELETE"}:
            origin = request.headers.get("origin")
            if origin:
                origin_parts = urlsplit(origin)
                if origin_parts.scheme not in {"http", "https"} or origin_parts.netloc.lower() != host.lower():
                    return JSONResponse({"error": {"code": "INVALID_ORIGIN", "message": "Origin is not allowed"}, "request_id": request.state.request_id}, status_code=403)
            cookie = request.cookies.get("ci_csrf")
            supplied = request.headers.get("x-csrf-token", "")
            if not cookie or not supplied or not hmac.compare_digest(cookie, supplied):
                return JSONResponse({"error": {"code": "CSRF", "message": "CSRF token required"}, "request_id": request.state.request_id}, status_code=403)
        response = await call_next(request)
        response.headers["Content-Security-Policy"] = "default-src 'self'; img-src 'self' data:; style-src 'self'; script-src 'self'; object-src 'none'; base-uri 'none'; frame-ancestors 'none'"
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["Referrer-Policy"] = "no-referrer"
        response.headers["Cache-Control"] = "no-store"
        response.headers["X-Request-ID"] = request.state.request_id
        return response

    @app.get("/api/v1/csrf")
    def csrf(response: Response):
        token = hmac.new(csrf_secret, secrets.token_bytes(24), hashlib.sha256).hexdigest()
        response.set_cookie("ci_csrf", token, httponly=False, samesite="strict", secure=secure_cookies, path="/")
        return {"token": token}

    def cfg():
        return load_config(config_file)

    async def json_body(request: Request):
        body = request.state.body
        if len(body) > MAX_BODY: raise HTTPException(413, "BODY_TOO_LARGE")
        try: value = json.loads(body or b"{}")
        except (ValueError, UnicodeDecodeError): raise HTTPException(400, "INVALID_JSON")
        if not isinstance(value, dict): raise HTTPException(422, "JSON_OBJECT_REQUIRED")
        return value

    @app.get("/api/v1/overview")
    def get_overview(): return overview(cfg())

    @app.get("/api/v1/datasets")
    def datasets():
        c = cfg(); return [{"id": d["id"], "enabled": d.get("enabled", True), "source_count": len(d.get("sources", []))} for d in c["datasets"]]

    @app.post("/api/v1/datasets")
    async def add_dataset(request: Request, if_match: str | None = Header(default=None)):
        body = await json_body(request); c = cfg(); _match_etag(config_file, if_match)
        c["datasets"].append({"id": body.get("id"), "enabled": body.get("enabled", True), "sources": []})
        return _save(c, if_match.strip('"'))

    @app.patch("/api/v1/datasets/{dataset_id}")
    async def edit_dataset(dataset_id: str, request: Request, if_match: str | None = Header(default=None)):
        body = await json_body(request); c = cfg(); _match_etag(config_file, if_match)
        target = next((d for d in c["datasets"] if d["id"] == dataset_id), None)
        if target is None: raise HTTPException(404, "dataset not found")
        if "enabled" in body: target["enabled"] = body["enabled"]
        return _save(c, if_match.strip('"'))

    @app.get("/api/v1/sources")
    def sources(dataset: str | None = None):
        result = []
        for d in cfg()["datasets"]:
            if dataset and dataset != d["id"]: continue
            for s in d.get("sources", []):
                result.append({"dataset": d["id"], **_redact(s)})
        return JSONResponse({"items": result, "etag": config_etag(config_file)}, headers={"ETag": config_etag(config_file)})

    @app.get("/api/v1/source-health")
    def source_health(dataset: str | None = None, window_hours: int = 168,
                      limit: int = 100, offset: int = 0):
        try:
            result = summarize_source_health(resolve_data_root(cfg()) / "jobs", window_hours=window_hours,
                                             limit=limit, offset=offset, dataset_id=dataset)
        except ValueError as exc:
            raise HTTPException(422, "invalid source-health query") from exc
        return result

    @app.get("/api/v1/catalog")
    def get_catalog(category: str | None = None, provider: str | None = None,
                    availability: str | None = None):
        try:
            result = catalog_view(cfg(), category=category, provider=provider, availability=availability)
        except CatalogError as exc:
            raise HTTPException(500, "CATALOG_INVALID") from exc
        etag = config_etag(config_file)
        result["etag"] = etag
        return JSONResponse(result, headers={"ETag": etag})

    @app.post("/api/v1/catalog/import")
    async def import_catalog(request: Request, if_match: str | None = Header(default=None)):
        body = await json_body(request)
        _match_etag(config_file, if_match)
        dataset_id = body.get("dataset")
        template_ids = body.get("template_ids")
        if not isinstance(dataset_id, str) or not isinstance(template_ids, list) or not template_ids or not all(isinstance(item, str) for item in template_ids):
            raise HTTPException(422, "dataset and template_ids are required")
        try:
            result = add_templates(str(config_file), dataset_id, template_ids, if_match.strip('"'))
        except CatalogError as exc:
            code = str(exc).split(":", 1)[0]
            status = 409 if code in {"IMPORT_CONFLICT", "CONFIG_VERSION_CONFLICT"} else 422
            if exc.conflicts:
                return JSONResponse({"added": [], "skipped": [], "conflicts": exc.conflicts,
                                     "errors": [], "saved_etag": None}, status_code=status)
            raise HTTPException(status, code) from exc
        return JSONResponse(result, headers={"ETag": result["saved_etag"]})

    @app.post("/api/v1/sources")
    async def add_source(request: Request, if_match: str | None = Header(default=None)):
        body = await json_body(request); c = cfg()
        _match_etag(config_file, if_match)
        dataset_id = body.pop("dataset", None)
        dataset = next((d for d in c["datasets"] if d["id"] == dataset_id), None)
        if dataset is None: raise HTTPException(422, "unknown dataset")
        dataset.setdefault("sources", []).append(body)
        return _save(c, if_match.strip('"'))

    @app.patch("/api/v1/sources/{source_id}")
    async def edit_source(source_id: str, request: Request, dataset: str, if_match: str | None = Header(default=None)):
        body = await json_body(request); c = cfg(); _match_etag(config_file, if_match)
        item = next((s for d in c["datasets"] if d["id"] == dataset for s in d.get("sources", []) if s["id"] == source_id), None)
        if item is None: raise HTTPException(404, "source not found")
        if "id" in body and body["id"] != source_id: raise HTTPException(422, "source ID is immutable")
        item.update(body)
        return _save(c, if_match.strip('"'))

    def _save(c, expected_etag):
        try: etag = save_config(config_file, c, expected_etag)
        except ConfigError as exc: raise HTTPException(409 if "CONFLICT" in str(exc) else 422, str(exc)) from exc
        return JSONResponse({"saved": True, "etag": etag}, headers={"ETag": etag})

    @app.post("/api/v1/sources/{source_id}/test")
    def test_source(source_id: str, dataset: str):
        c = cfg(); source = next((s for d in c["datasets"] if d["id"] == dataset for s in d.get("sources", []) if s["id"] == source_id), None)
        if source is None: raise HTTPException(404, "source not found")
        # Uses only the configured safe provider and returns only probe metadata.
        from content_intelligence.optional_providers import ProviderRegistry
        try:
            from content_intelligence.source_rights import RightsGateError, approved_source
            approved_source(c, source)
            instance = ProviderRegistry(c.get("providers", {}), c.get("policy", {})).create(source["provider"])
            if hasattr(instance, "discover"):
                if source["provider"] == "native_rss":
                    candidates, _, result = instance.discover(source, max_pages=1)
                else:
                    candidates, _, result = instance.discover(source)
                if candidates and hasattr(instance, "fetch"):
                    fetched = instance.fetch(candidates[0], c.get("policy", {}))
                    if isinstance(fetched, tuple): fetched = fetched[0]
                    state = getattr(fetched, "status", "unknown")
                else: state = getattr(result, "status", "ok") if result else "ok"
                return {"status": "available" if state in {"ok", "not_modified", "unknown"} else "unavailable",
                        "candidate_count": len(candidates)}
            return {"status": "not_probed"}
        except RightsGateError as exc:
            raise HTTPException(403, "RIGHTS_NOT_APPROVED") from exc
        except Exception as exc:
            return {"status": "unavailable", "error_code": getattr(exc, "code", "UNAVAILABLE")}

    @app.get("/api/v1/items")
    def items(dataset: str, limit: int = 50, offset: int = 0, type: str | None = None,
              source: str | None = None, rights: str | None = None, status: str | None = None,
              keyword: str | None = None, sort_by: str | None = None):
        try: return query_items(cfg(), dataset, limit=limit, offset=offset, item_type=type, source_id=source, rights=rights, status=status, keyword=keyword, sort_by=sort_by)
        except ValueError as exc: raise HTTPException(422, str(exc)) from exc

    @app.get("/api/v1/items/{identity}")
    def item_detail(identity: str, dataset: str, revision: int | None = None):
        store = _store(cfg())
        try:
            row = store.get(identity, revision)
            if not row or not any(item.get("id") == identity for item in store.query(dataset, limit=100_000, history=True)):
                raise HTTPException(404, "item not found")
            rights = row.get("rights", {}).get("status", "unknown")
            safe = {k: v for k, v in row.items() if k not in {"content_text", "_asset_payloads"}}
            safe["downloadable_assets"] = [i for i, asset in enumerate(row.get("assets", [])) if rights == "permitted" and asset.get("rights_status") == "permitted"]
            safe["datasets"] = [d["id"] for d in cfg()["datasets"]
                                if any(item.get("id") == identity for item in store.query(d["id"], limit=100_000, history=True))]
            return safe
        finally: store.close()

    @app.get("/api/v1/items/{identity}/preview")
    def item_preview(identity: str, dataset: str, revision: int):
        config = cfg(); store = _store(config)
        try:
            row = store.get(identity, revision)
            belongs = row and any(item.get("id") == identity for item in store.query(dataset, limit=100_000, history=True))
            if not belongs: raise HTTPException(404, "item not found")
            if row.get("rights", {}).get("status") != "permitted":
                raise HTTPException(403, "content preview is not authorized")
            content = row.get("content_text")
            kind = "text"
            if content is None:
                content = None
                for asset_desc in row.get("assets", []):
                    mime = str(asset_desc.get("mime", "")).lower()
                    if asset_desc.get("rights_status") != "permitted" or not (mime.startswith("text/") or "subtitle" in str(asset_desc.get("type", "")).lower()):
                        continue
                    root = resolve_data_root(config).resolve(); path = (root / asset_desc.get("path", "")).resolve()
                    if not path.is_relative_to(root) or not path.is_file() or path.stat().st_size > 1_000_000:
                        continue
                    payload = path.read_bytes()
                    if hashlib.sha256(payload).hexdigest() != asset_desc.get("sha256"):
                        raise HTTPException(409, "asset integrity check failed")
                    content = payload.decode("utf-8", errors="strict")
                    kind = "subtitle"
                    break
            if not isinstance(content, str): raise HTTPException(404, "no readable text or subtitle asset")
            return {"kind": kind, "text": content[:1_000_000]}
        except UnicodeDecodeError as exc:
            raise HTTPException(422, "asset is not valid UTF-8 text") from exc
        finally: store.close()

    @app.get("/api/v1/items/{identity}/assets/{asset_id}")
    def asset(identity: str, asset_id: int, dataset: str, revision: int):
        store = _store(cfg())
        try:
            row = store.get(identity, revision)
            if not row or asset_id < 0 or asset_id >= len(row.get("assets", [])): raise HTTPException(404, "asset not found")
            if not any(item.get("id") == identity for item in store.query(dataset, limit=100_000, history=True)): raise HTTPException(404, "asset not found")
            desc = row["assets"][asset_id]
            if row.get("rights", {}).get("status") != "permitted" or desc.get("rights_status") != "permitted": raise HTTPException(403, "asset is not authorized for download")
            root = resolve_data_root(cfg()).resolve(); path = (root / desc["path"]).resolve()
            if not path.is_relative_to(root) or not path.is_file() or path.stat().st_size > MAX_DOWNLOAD: raise HTTPException(404, "asset unavailable")
            if hashlib.sha256(path.read_bytes()).hexdigest() != desc.get("sha256"): raise HTTPException(409, "asset integrity check failed")
            return FileResponse(path, media_type=desc.get("mime", "application/octet-stream"), filename=Path(desc["path"]).name)
        finally: store.close()

    @app.get("/api/v1/jobs")
    def jobs(limit: int = 50, offset: int = 0):
        if not 1 <= limit <= 200 or offset < 0: raise HTTPException(422, "invalid pagination")
        return query_jobs_page(cfg(), limit=limit, offset=offset)

    @app.post("/api/v1/jobs")
    async def trigger(request: Request):
        body = await json_body(request)
        try:
            result = enqueue_collection(cfg(), body.get("dataset", ""), body.get("source_id"), body.get("request_id"))
            return JSONResponse(result, status_code=202, headers={"Retry-After": "5"})
        except ValueError as exc: raise HTTPException(422, str(exc)) from exc

    @app.post("/api/v1/jobs/{job_id}/cancel")
    def cancel_job(job_id: str):
        from content_intelligence.runner import cancel_queued
        if not cancel_queued(cfg(), job_id): raise HTTPException(409, "job is not queued or cannot be cancelled")
        return {"status": "cancelled"}

    @app.post("/api/v1/jobs/{job_id}/retry")
    def retry(job_id: str):
        try:
            result = retry_job(cfg(), job_id)
            return JSONResponse(result, status_code=202, headers={"Retry-After": "5"})
        except RetryCooldown as exc:
            raise HTTPException(429, "RETRY_COOLDOWN", headers={"Retry-After": str(exc.seconds)}) from exc
        except ValueError as exc: raise HTTPException(409, str(exc)) from exc

    @app.get("/api/v1/research/topics")
    def research_topics(dataset: str | None = None):
        from content_intelligence.research import ResearchError, read_research
        root = resolve_data_root(cfg()) / "research"
        topics = []
        if root.is_dir():
            for directory in sorted(root.iterdir()):
                if not directory.is_dir() or not (directory / "manifest.json").is_file():
                    continue
                try:
                    manifest, _, events = read_research(cfg(), directory.name, dataset, refresh=False)
                    if dataset and dataset not in manifest.get("dataset_ids", []):
                        continue
                    topics.append({"topic_id": directory.name, "generation": manifest["generation"],
                                   "decision_version": manifest.get("decision_version", 0),
                                   "counts": {"events": len(events), "matches": manifest.get("counts", {}).get("matches", 0)},
                                   "dataset_ids": manifest.get("dataset_ids", [])})
                except (OSError, ValueError, ResearchError):
                    continue
        return {"items": topics[:100], "etag": config_etag(config_file)}

    @app.get("/api/v1/research/{topic_id}")
    def research_results(topic_id: str, dataset: str | None = None):
        from content_intelligence.research import ResearchError, read_research
        try:
            manifest, matches, events = read_research(cfg(), topic_id, dataset, refresh=False)
            return {"topic_id": topic_id, "generation": manifest["generation"],
                    "decision_version": manifest.get("decision_version", 0),
                    "matches": matches[:500], "events": events[:500],
                    "counts": {"matches": len(matches), "events": len(events)},
                    "etag": config_etag(config_file)}
        except (OSError, ValueError, ResearchError) as exc:
            raise HTTPException(404, "research generation not found or invalid") from exc

    @app.post("/api/v1/research/{topic_id}/decisions")
    async def research_decision(topic_id: str, request: Request, if_match: str | None = Header(default=None)):
        from content_intelligence.research import ResearchError, record_decision
        body = await json_body(request)
        _match_etag(config_file, if_match)
        try:
            state = record_decision(cfg(), topic_id, body.get("action", ""), body.get("event_id", ""),
                expected_version=body.get("expected_version"), other_event_ids=body.get("other_event_ids"),
                member=body.get("member"), note=body.get("note"))
            return JSONResponse({"decision_version": state["version"], "saved": True},
                                headers={"ETag": config_etag(config_file)})
        except ResearchError as exc:
            status = 409 if "CONFLICT" in str(exc) or "current research" in str(exc) else 422
            raise HTTPException(status, str(exc)) from exc

    @app.get("/api/v1/exports")
    def exports(limit: int = 50, offset: int = 0, page: bool = False):
        if not 1 <= limit <= 200 or offset < 0: raise HTTPException(422, "invalid pagination")
        c = cfg()
        items = list_exports(c, limit=limit, offset=offset)
        if not page: return items
        manifest_dir = resolve_data_root(c) / "exports"
        total = sum(1 for _ in manifest_dir.glob("*/manifest.*.json")) if manifest_dir.exists() else 0
        return {"items": items, "total": total, "limit": limit, "offset": offset}

    @app.get("/api/v1/data-hub")
    def data_hub_catalog():
        path = resolve_data_root(cfg()) / "exports" / "catalog.json"
        if not path.is_file():
            return {"available": False, "datasets": [], "message": "尚未发布数据目录"}
        if path.stat().st_size > 2_000_000:
            raise HTTPException(409, "Data Hub catalog exceeds size limit")
        try:
            catalog = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            raise HTTPException(409, "Data Hub catalog is invalid") from exc
        if catalog.get("schema_version") != "1.0":
            raise HTTPException(409, "unsupported Data Hub catalog")
        return {"available": True, "generation": catalog.get("generation"),
                "created_at": catalog.get("created_at"), "store_id": catalog.get("store_id"),
                "changes": catalog.get("changes"), "datasets": catalog.get("datasets", [])}

    @app.post("/api/v1/exports")
    async def export(request: Request):
        body = await json_body(request)
        try:
            result = enqueue_export(cfg(), body.get("dataset", ""), body.get("formats"), body.get("request_id"))
            return JSONResponse(result, status_code=202, headers={"Retry-After": "5"})
        except (ValueError, OSError) as exc: raise HTTPException(422, str(exc)) from exc

    @app.get("/api/v1/exports/{dataset}/{fmt}")
    def download_export(dataset: str, fmt: str):
        if fmt not in {"jsonl", "markdown", "sqlite"} or dataset not in {d["id"] for d in cfg()["datasets"]}: raise HTTPException(404, "export not found")
        root = (resolve_data_root(cfg()) / "exports" / dataset).resolve()
        try: manifest = json.loads((root / f"manifest.{fmt}.json").read_text(encoding="utf-8"))
        except (OSError, ValueError): raise HTTPException(404, "export not found")
        path = (root / manifest.get("artifact", "")).resolve()
        if not path.is_relative_to(root) or not path.is_file() or path.stat().st_size > MAX_DOWNLOAD: raise HTTPException(404, "export unavailable")
        if hashlib.sha256(path.read_bytes()).hexdigest() != manifest.get("sha256"): raise HTTPException(409, "export integrity check failed")
        return FileResponse(path, filename=path.name)

    @app.get("/api/v1/providers")
    def get_providers(): return providers(cfg())

    @app.get("/api/v1/settings")
    def settings():
        from content_intelligence.services import runner_state
        c = cfg(); runner = runner_state(c)
        return {"storage_mode": c["storage"]["mode"], "data_root": str(resolve_data_root(c)),
                "providers": providers(c), "saved_version": config_etag(config_file),
                "effective_version": runner.get("effective_config_version"),
                "config_load_error": runner.get("config_load_error")}

    @app.get("/", response_class=HTMLResponse)
    def home(): return FileResponse(_STATIC / "index.html")

    app.mount("/static", StaticFiles(directory=_STATIC), name="static")
    return app


def _match_etag(path: Path, supplied: str | None):
    current = config_etag(path)
    if not supplied or supplied.strip('"') != current: raise HTTPException(409, "CONFIG_VERSION_CONFLICT")


def _redact(value):
    if isinstance(value, dict):
        return {key: _redact(item) for key, item in value.items()
                if key.lower().endswith("_env") or not any(term in key.lower() for term in ("secret", "token", "password", "credential", "api_key"))}
    if isinstance(value, list): return [_redact(item) for item in value]
    return value


def _store(config):
    root = resolve_data_root(config)
    return open_storage(config["storage"]["mode"], root, root / config["storage"].get("sqlite", "index.sqlite"), read_only=True)
