from __future__ import annotations

import glob
import os
import subprocess
import sys
import tempfile
import venv
from pathlib import Path


def run(command: list[str], *, env: dict[str, str] | None = None) -> None:
    subprocess.run(command, check=True, env=env)


def main() -> None:
    wheelhouse = Path(sys.argv[1] if len(sys.argv) > 1 else "wheelhouse")
    wheels = glob.glob(str(wheelhouse / "*.whl"))
    if len(wheels) != 1:
        raise SystemExit(f"expected one wheel in {wheelhouse}, found {len(wheels)}")
    wheel = Path(wheels[0]).resolve()
    with tempfile.TemporaryDirectory(prefix="ci-install-verify-") as temporary:
        root = Path(temporary)
        for mode in ("base", "web"):
            environment = root / mode
            venv.EnvBuilder(with_pip=True).create(environment)
            python = environment / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
            requirement = f"{wheel}[web]" if mode == "web" else str(wheel)
            run([str(python), "-m", "pip", "install", requirement])
            run([str(python), "-c", "import content_intelligence.cli,sys; assert 'fastapi' not in sys.modules"])
            scripts = environment / ("Scripts" if os.name == "nt" else "bin")
            ci = scripts / ("ci.exe" if os.name == "nt" else "ci")
            run([str(ci), "--version"])
            run([str(ci), "init", "--config", str(root / f"{mode}.yaml")])
            run([str(ci), "doctor", "--config", str(root / f"{mode}.yaml"), "--json"])
            run([str(python), "-c", "from importlib.resources import files; p=files('content_intelligence'); assert p.joinpath('web_static/index.html').is_file(); assert p.joinpath('schemas/change-event.schema.json').is_file(); assert p.joinpath('templates/source_catalog.v1.json').is_file(); assert p.joinpath('templates/source_catalog.v1.schema.json').is_file()"])
            if mode == "web":
                run([str(python), "-c", "import fastapi,uvicorn; from content_intelligence.web import create_app"])
    print("base and Web wheel installs passed")


if __name__ == "__main__":
    main()
