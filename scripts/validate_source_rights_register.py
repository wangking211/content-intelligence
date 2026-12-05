from __future__ import annotations

import argparse
import json
from pathlib import Path
from urllib.parse import parse_qsl, urlsplit

import yaml
from jsonschema import Draft202012Validator, FormatChecker


_CREDENTIAL_QUERY_KEYS = {"token", "access_token", "api_key", "key", "password", "secret", "authorization"}
_URL_FIELDS = {"canonical_homepage", "access_endpoint"}


def validate_register(register_path: str | Path, schema_path: str | Path) -> tuple[int, int]:
    register = yaml.safe_load(Path(register_path).read_text(encoding="utf-8"))
    schema = json.loads(Path(schema_path).read_text(encoding="utf-8"))
    validator = Draft202012Validator(schema, format_checker=FormatChecker())
    validator.check_schema(schema)
    errors = sorted(validator.iter_errors(register), key=lambda error: tuple(str(part) for part in error.path))
    if errors:
        paths = ["/" + "/".join(str(part) for part in error.absolute_path) for error in errors]
        raise ValueError("register schema validation failed at: " + ", ".join(paths))

    sources = register["sources"]
    for index, source in enumerate(sources):
        for field in _URL_FIELDS:
            parsed = urlsplit(source[field])
            query_keys = {key.casefold() for key, _ in parse_qsl(parsed.query, keep_blank_values=True)}
            if parsed.username or parsed.password or query_keys & _CREDENTIAL_QUERY_KEYS:
                raise ValueError(f"source {index} has credentials in {field}")
    enabled = sum(source["enabled"] is True for source in sources)
    return len(sources), enabled


def main() -> int:
    parser = argparse.ArgumentParser(description="Validate an operator-maintained source rights register")
    parser.add_argument("register", nargs="?", default="config/source-rights-register.yaml")
    parser.add_argument("--schema", default="schema/source-rights-register.v1.schema.json")
    args = parser.parse_args()
    try:
        total, enabled = validate_register(args.register, args.schema)
    except (OSError, UnicodeError, json.JSONDecodeError, yaml.YAMLError, ValueError) as exc:
        print(f"invalid source rights register: {exc}")
        return 1
    print(f"valid source rights register: {total} source(s), {enabled} enabled")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
