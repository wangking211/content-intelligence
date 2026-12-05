"""Versioned, inert source recommendations and conflict-safe config import."""
from __future__ import annotations

import copy
import json
from importlib.resources import files
from typing import Any
from urllib.parse import urlsplit

from jsonschema import Draft202012Validator, FormatChecker

from content_intelligence.config import ConfigError, validate_config
from content_intelligence.content_item import canonicalize_url
from content_intelligence.services import config_etag, save_config


class CatalogError(ValueError):
    def __init__(self, message: str, conflicts: list[dict[str, str]] | None = None):
        super().__init__(message)
        self.conflicts = conflicts or []


def load_catalog() -> dict[str, Any]:
    root = files("content_intelligence").joinpath("templates")
    data = json.loads(root.joinpath("source_catalog.v1.json").read_text(encoding="utf-8"))
    schema = json.loads(root.joinpath("source_catalog.v1.schema.json").read_text(encoding="utf-8"))
    errors = sorted(Draft202012Validator(schema, format_checker=FormatChecker()).iter_errors(data),
                    key=lambda err: list(err.absolute_path))
    if errors:
        raise CatalogError("catalog package is invalid: " + "; ".join(error.message for error in errors))
    ids: set[str] = set()
    for template in data["templates"]:
        if template["template_id"] in ids:
            raise CatalogError("catalog contains duplicate template IDs")
        ids.add(template["template_id"])
        if template["status"] == "verified" and not template["source_url"]:
            raise CatalogError("verified templates must have a verified source URL")
        if template["source_url"]:
            parts = urlsplit(template["source_url"])
            if parts.scheme != "https" or not parts.hostname or parts.username or parts.password:
                raise CatalogError("catalog source URLs must be credential-free HTTPS")
    return data


def source_from_template(template: dict[str, Any]) -> dict[str, Any]:
    if template["status"] != "verified" or not template.get("source_url"):
        raise CatalogError("TEMPLATE_NEEDS_CONFIGURATION")
    source: dict[str, Any] = {
        "id": template["template_id"],
        "title": template["title"],
        "type": template["source_type"],
        "provider": template["provider"],
        "url": template["source_url"],
        "enabled": False,
        "interval_seconds": template["recommended_interval_seconds"],
        "rights_status": "unknown",
        "catalog_template_id": template["template_id"],
        "catalog_template_version": template["version"],
    }
    if template.get("item_type"):
        source["item_type"] = template["item_type"]
    return source


def catalog_view(config: dict[str, Any], *, category: str | None = None,
                 provider: str | None = None, availability: str | None = None) -> dict[str, Any]:
    catalog = load_catalog()
    installed = {
        source.get("catalog_template_id"): (dataset["id"], source)
        for dataset in config.get("datasets", [])
        for source in dataset.get("sources", [])
        if source.get("catalog_template_id")
    }
    rows = []
    for template in catalog["templates"]:
        if category and template["category"] != category:
            continue
        if provider and template["provider"] != provider:
            continue
        existing = installed.get(template["template_id"])
        ready = template["status"] == "verified" and bool(template.get("source_url"))
        proposed = source_from_template(template) if ready else None
        edited_fields = []
        update_available = False
        installed_dataset = None
        if existing:
            installed_dataset, current = existing
            update_available = current.get("catalog_template_version") != template["version"]
            if proposed:
                edited_fields = [key for key, value in proposed.items()
                                 if key not in {"enabled", "rights_status", "catalog_template_id", "catalog_template_version"}
                                 and current.get(key) != value]
        state = "installed" if existing else "ready" if ready else "needs_configuration"
        if availability and state != availability:
            continue
        rows.append({**copy.deepcopy(template), "availability": state,
                     "default_enabled": False, "installed_dataset": installed_dataset,
                     "update_available": update_available, "diff_fields": edited_fields})
    return {"schema_version": catalog["schema_version"], "catalog_version": catalog["catalog_version"],
            "items": rows}


def add_templates(path: str, dataset_id: str, template_ids: list[str], expected_etag: str) -> dict[str, Any]:
    if not template_ids or len(template_ids) != len(set(template_ids)):
        raise CatalogError("TEMPLATE_IDS_REQUIRED_AND_UNIQUE")
    catalog = load_catalog()
    by_id = {template["template_id"]: template for template in catalog["templates"]}
    unknown = [identity for identity in template_ids if identity not in by_id]
    if unknown:
        raise CatalogError("UNKNOWN_TEMPLATE: " + ", ".join(unknown))

    from content_intelligence.config import load_config
    config = load_config(path)
    dataset = next((row for row in config["datasets"] if row["id"] == dataset_id), None)
    if dataset is None:
        raise CatalogError("UNKNOWN_DATASET")

    existing_sources = [source for row in config["datasets"] for source in row.get("sources", [])]
    existing_by_id = {source["id"]: source for source in existing_sources}
    existing_by_url = {canonicalize_url(source["url"]): source for source in existing_sources}
    add, skipped, conflicts = [], [], []
    for identity in template_ids:
        template = by_id[identity]
        installed = next((source for source in existing_sources
                          if source.get("catalog_template_id") == identity), None)
        if installed:
            skipped.append({"template_id": identity, "reason": "already_installed"})
            continue
        try:
            candidate = source_from_template(template)
        except CatalogError:
            conflicts.append({"template_id": identity, "reason": "needs_configuration"})
            continue
        same_id = existing_by_id.get(candidate["id"])
        same_url = existing_by_url.get(canonicalize_url(candidate["url"]))
        if same_id or same_url:
            conflicts.append({"template_id": identity,
                              "reason": "source_id_conflict" if same_id else "source_url_conflict"})
            continue
        add.append(candidate)

    if conflicts:
        raise CatalogError("IMPORT_CONFLICT", conflicts=conflicts)
    if add:
        dataset["sources"].extend(add)
        try:
            validate_config({key: value for key, value in config.items() if not key.startswith("_")})
            saved_etag = save_config(path, config, expected_etag)
        except ConfigError as exc:
            raise CatalogError(str(exc)) from exc
    else:
        if config_etag(path) != expected_etag:
            raise CatalogError("CONFIG_VERSION_CONFLICT")
        saved_etag = expected_etag
    return {"added": [source["id"] for source in add], "skipped": skipped,
            "conflicts": [], "errors": [], "saved_etag": saved_etag,
            "source_ids": [source["id"] for source in add]}
