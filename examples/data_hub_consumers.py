"""Three detached, standard-library Data Hub consumer examples.

Examples are projections only: they do not write to a product knowledge base,
make recommendations, or assert that any downstream integration is deployed.
"""
from __future__ import annotations

import argparse
import importlib.util
import json
from pathlib import Path


def _reader():
    path = Path(__file__).with_name("read_exports.py")
    spec = importlib.util.spec_from_file_location("ci_detached_reader", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def project(kind: str, exports: Path, dataset: str) -> dict:
    summary = _reader().read_hub(exports, dataset, "jsonl")
    rows = []
    with Path(summary["artifact"]).open("r", encoding="utf-8") as stream:
        for line in stream:
            if line.strip():
                row = json.loads(line)
                source = row.get("source", {})
                citation = {"content_id": row.get("id"), "revision": row.get("revision"),
                            "title": row.get("title"), "url": source.get("url"),
                            "published_at": source.get("published_at"),
                            "rights_status": row.get("rights", {}).get("status", "unknown")}
                if kind == "mindos":
                    rows.append({**citation, "evidence_type": "source_note"})
                elif kind == "ri":
                    # An import manifest is a review queue only; it never writes to RI.
                    rows.append({**citation, "target": "review_required", "imported": False})
                else:
                    rows.append({**citation, "material_type": row.get("type", "other"),
                                 "medical_advice": False, "use_for_recommendation": False})
    return {"consumer": kind, "dataset_id": dataset, "generation": summary["generation"],
            "high_water_mark": summary["high_water_mark"], "items": rows,
            "notice": {"mindos": "Evidence bundle projection; verify rights and freshness before use.",
                       "ri": "Review-only import manifest; no knowledge-base write is performed.",
                       "topic": "Source-material index only; this output is not medical advice."}[kind]}


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("consumer", choices=("mindos", "ri", "topic"))
    parser.add_argument("--hub-dir", type=Path, required=True)
    parser.add_argument("--dataset", required=True)
    parser.add_argument("--output", type=Path)
    args = parser.parse_args()
    result = project(args.consumer, args.hub_dir, args.dataset)
    rendered = json.dumps(result, ensure_ascii=False, indent=2) + "\n"
    if args.output:
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(rendered, encoding="utf-8")
    else:
        print(rendered, end="")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
