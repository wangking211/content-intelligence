"""Runtime enforcement for the operator-maintained source rights register."""
from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import yaml
from jsonschema import Draft202012Validator, FormatChecker


class RightsGateError(ValueError):
    pass


def approved_source(config: dict[str, Any], source: dict[str, Any]) -> dict[str, Any] | None:
    governance = config.get("rights_governance", {})
    mode = governance.get("mode", "compatibility") if isinstance(governance, dict) else "compatibility"
    if mode == "compatibility":
        return None
    if mode != "strict":
        raise RightsGateError("rights_governance.mode must be compatibility or strict")
    config_dir = Path(config.get("_config_dir", ".")).resolve()
    register_path = Path(governance.get("register", "config/source-rights-register.yaml"))
    if not register_path.is_absolute():
        register_path = config_dir / register_path
    schema_candidates = (Path(__file__).resolve().parent / "schemas" / "source-rights-register.v1.schema.json",
                        Path(__file__).resolve().parents[2] / "schema" / "source-rights-register.v1.schema.json")
    schema_path = next((path for path in schema_candidates if path.is_file()), schema_candidates[0])
    try:
        register = yaml.safe_load(register_path.read_text(encoding="utf-8"))
        schema = json.loads(schema_path.read_text(encoding="utf-8"))
        errors = list(Draft202012Validator(schema, format_checker=FormatChecker()).iter_errors(register))
    except (OSError, UnicodeError, yaml.YAMLError, json.JSONDecodeError) as exc:
        raise RightsGateError("strict rights register cannot be read") from exc
    if errors:
        raise RightsGateError("strict rights register failed schema validation")
    source_id = source.get("rights_source_id", source.get("id"))
    record = next((item for item in register["sources"] if item["source_id"] == source_id), None)
    if not record or record.get("enabled") is not True:
        raise RightsGateError(f"source {source_id} is not enabled in the rights register")
    configured = urlsplit(source.get("url", ""))
    approved = urlsplit(record["access_endpoint"])
    base_path = approved.path.rstrip("/") or "/"
    path_match = (configured.path.startswith("/") if base_path == "/" else
                  configured.path == base_path or configured.path.startswith(base_path + "/"))
    if (configured.scheme != approved.scheme or configured.hostname != approved.hostname
            or configured.port != approved.port or not path_match):
        raise RightsGateError(f"source {source_id} URL is outside its approved access endpoint")
    now = datetime.now(timezone.utc)
    reviewed = datetime.fromisoformat(record["terms_reviewed_at"].replace("Z", "+00:00"))
    max_age_days = governance.get("max_terms_age_days", 365)
    if reviewed > now or now - reviewed > timedelta(days=max_age_days):
        raise RightsGateError(f"source {source_id} terms review is expired")
    expires = record.get("approval_expires_at")
    if expires and datetime.fromisoformat(expires.replace("Z", "+00:00")) <= now:
        raise RightsGateError(f"source {source_id} approval is expired")
    operations = set(record["allowed_operations"])
    required = {"discover", "fetch_metadata", "store_metadata"}
    if not required.issubset(operations):
        raise RightsGateError(f"source {source_id} lacks the required metadata collection scope")
    return {**record, "body_allowed": {"fetch_body", "store_body"}.issubset(operations),
            "redistribute_allowed": "redistribute" in operations}
