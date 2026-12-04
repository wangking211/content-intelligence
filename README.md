# Content Intelligence

Standalone multimodal content collection and sharing toolkit. This repository currently implements the CI-001 bootstrap: package metadata, `ci init`, config validation, and `ci doctor`. Collectors and persistence are planned by `TASKS.md` and are not represented as complete.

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

## Scope

See `TASKS.md` for the staged roadmap and `ACCEPTANCE.md` for real-data acceptance requirements. The current bootstrap does not yet collect sources, store content, or satisfy the real collection acceptance cases.
