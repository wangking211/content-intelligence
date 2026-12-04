"""ContentItem v1 schema validation and asset integrity checks."""
from __future__ import annotations

import hashlib
import json
from pathlib import Path, PurePosixPath
from typing import Any, Iterable

from jsonschema import Draft202012Validator, FormatChecker

_SCHEMA_PATH = Path(__file__).with_name("schemas") / "content-item.schema.json"
_SCHEMA = json.loads(_SCHEMA_PATH.read_text(encoding="utf-8"))
_VALIDATOR = Draft202012Validator(_SCHEMA, format_checker=FormatChecker())


class ContentItemValidationError(ValueError):
    """Raised when a ContentItem or referenced asset is invalid."""


def validate_content_item(item: Any, asset_root: str | Path | None = None) -> list[str]:
    """Return validation errors; an empty list means the item is valid.

    If ``asset_root`` is supplied, each asset must resolve inside that root and
    match the declared SHA-256 and byte size.
    """
    errors = [f"{_format_path(error.absolute_path)}: {error.message}"
              for error in _VALIDATOR.iter_errors(item)]
    if errors or not isinstance(item, dict) or asset_root is None:
        return errors

    root = Path(asset_root).resolve()
    for index, asset in enumerate(item.get("assets", [])):
        relative = asset["path"]
        posix = PurePosixPath(relative.replace("\\", "/"))
        if posix.is_absolute() or any(part in {"", ".", ".."} for part in posix.parts):
            errors.append(f"assets[{index}].path: must be a safe relative path")
            continue
        target = (root / Path(*posix.parts)).resolve()
        if not target.is_relative_to(root):
            errors.append(f"assets[{index}].path: resolves outside asset root")
            continue
        if not target.is_file():
            errors.append(f"assets[{index}].path: file does not exist")
            continue
        digest, size = _digest_file(target)
        if digest != asset["sha256"]:
            errors.append(f"assets[{index}].sha256: does not match file content")
        if size != asset["size_bytes"]:
            errors.append(f"assets[{index}].size_bytes: does not match file size")
    return errors


def require_valid_content_item(item: Any, asset_root: str | Path | None = None) -> None:
    """Raise a readable exception if validation fails."""
    errors = validate_content_item(item, asset_root)
    if errors:
        raise ContentItemValidationError("invalid ContentItem:\n- " + "\n- ".join(errors))


def content_revision_hash(item: dict[str, Any]) -> str:
    """Hash canonical item content, excluding the assigned revision number."""
    payload = {key: value for key, value in item.items() if key != "revision"}
    canonical = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _digest_file(path: Path) -> tuple[str, int]:
    digest = hashlib.sha256()
    size = 0
    with path.open("rb") as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(block)
            size += len(block)
    return digest.hexdigest(), size


def _format_path(path: Iterable[Any]) -> str:
    parts = list(path)
    return ".".join(str(part) for part in parts) if parts else "$"
