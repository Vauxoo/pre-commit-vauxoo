"""Shared fixture of the catalogue lint tests: a synthetic configured project materialized in a temp dir."""

import atexit
import json
import shutil
import tempfile
from pathlib import Path

DATA = Path(__file__).resolve().parent / "data" / "check_catalogues"
NATIVE = DATA / "native_fixtures"


def materialize():
    """Write the committed project fixture to a temporary directory and return its root."""
    root = Path(tempfile.mkdtemp(prefix="vx-check-catalogues-"))
    atexit.register(shutil.rmtree, root, True)
    files = json.loads((DATA / "project.json").read_text(encoding="utf-8"))["files"]
    for path, text in files.items():
        target = root / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text, encoding="utf-8")
    return root


PROJECT = materialize()
