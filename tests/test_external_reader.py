from pathlib import Path
import subprocess
import sys


def test_standard_library_reader_script_has_no_product_import():
    source = (Path(__file__).parents[1] / "examples/read_exports.py").read_text(encoding="utf-8")
    assert "import content_intelligence" not in source
    assert "sqlite3" in source and "json" in source
