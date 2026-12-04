# Content Intelligence

Standalone multimodal content collection and sharing toolkit. CI-001 provides package metadata and the `ci init` / `ci doctor` commands. CI-002 validates ContentItem v1 metadata, UTC timestamps, rights states, and optional asset hashes. Collectors and persistence remain planned by `TASKS.md` and are not represented as complete.

## Quick start

Requires Python 3.11+.

```sh
python -m venv .venv
. .venv/bin/activate   # Windows: .venv\\Scripts\\Activate.ps1
python -m pip install -e .
ci init --config config.yaml
ci doctor --config config.yaml --json
```

`ci init` never overwrites an existing file. Relative storage paths resolve from the config file directory. The starter config uses local storage paths; do not commit collected data or credentials.

## ContentItem validation

```python
from content_intelligence.content_item import validate_content_item
errors = validate_content_item(item, asset_root="./data/assets")
```

Pass `asset_root` to verify relative asset paths, SHA-256, and size. Omitting it validates metadata only. Unknown rights remain `unknown`; video metadata can be valid without a subtitle asset.

## Scope

See `TASKS.md` for the staged roadmap and `ACCEPTANCE.md` for real-data acceptance requirements. No source collection or persistence backends are implemented yet.
