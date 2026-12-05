from __future__ import annotations

import runpy
from pathlib import Path

import pytest
import yaml


ROOT = Path(__file__).resolve().parents[1]
VALIDATE = runpy.run_path(str(ROOT / "scripts" / "validate_source_rights_register.py"), run_name="rights_register_test")


def _record(**overrides):
    return {
        "source_id": "synthetic-test-source",
        "display_name": "Synthetic validator fixture",
        "canonical_homepage": "https://example.invalid/",
        "access_endpoint": "https://example.invalid/feed.xml",
        "access_method": "operator-approved test fixture",
        "owner_or_publisher": "Synthetic fixture owner",
        "permission_basis": "",
        "allowed_operations": [],
        "attribution_requirements": "",
        "retention_policy": "",
        "rate_limit_policy": "",
        "terms_reviewed_at": None,
        "approval_reference": None,
        "enabled": False,
        **overrides,
    }


def _write_register(tmp_path, sources):
    path = tmp_path / "register.yaml"
    path.write_text(yaml.safe_dump({"schema_version": "1.0", "sources": sources}), encoding="utf-8")
    return path


def test_empty_committed_register_is_valid_and_has_no_enabled_sources():
    count, enabled = VALIDATE["validate_register"](
        ROOT / "config" / "source-rights-register.yaml",
        ROOT / "schema" / "source-rights-register.v1.schema.json",
    )
    assert (count, enabled) == (0, 0)


def test_source_cannot_be_enabled_without_explicit_approval(tmp_path):
    register = _write_register(tmp_path, [_record(enabled=True)])
    with pytest.raises(ValueError, match="schema validation failed"):
        VALIDATE["validate_register"](register, ROOT / "schema" / "source-rights-register.v1.schema.json")


def test_register_rejects_credentials_and_unknown_fields(tmp_path):
    register = _write_register(tmp_path, [_record(access_endpoint="https://example.invalid/feed?api_key=secret")])
    with pytest.raises(ValueError, match="credentials"):
        VALIDATE["validate_register"](register, ROOT / "schema" / "source-rights-register.v1.schema.json")

    register = _write_register(tmp_path, [_record(api_key="secret")])
    with pytest.raises(ValueError, match="schema validation failed"):
        VALIDATE["validate_register"](register, ROOT / "schema" / "source-rights-register.v1.schema.json")


def test_register_validation_error_never_echoes_submitted_value(tmp_path):
    register = _write_register(tmp_path, [{**_record(), "source_id": "confidential-token-value", "unexpected": "do-not-echo"}])
    with pytest.raises(ValueError) as error:
        VALIDATE["validate_register"](register, ROOT / "schema" / "source-rights-register.v1.schema.json")
    assert "confidential-token-value" not in str(error.value)
    assert "do-not-echo" not in str(error.value)
