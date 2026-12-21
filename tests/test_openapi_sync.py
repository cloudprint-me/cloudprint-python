"""Exercise the standalone command with a changed local contract in a scratch directory."""

import json
import shutil
import subprocess
import sys
from pathlib import Path


def test_sync_and_drift_detection(tmp_path, spec):
    root = Path(__file__).resolve().parents[1]
    command = tmp_path / "scripts/sync_openapi.py"
    command.parent.mkdir()
    shutil.copyfile(root / "scripts/sync_openapi.py", command)
    snapshot = tmp_path / "tests/fixtures/openapi.json"
    output = tmp_path / "src/cloudprint_sdk/_schema.py"
    snapshot.parent.mkdir(parents=True)
    output.parent.mkdir(parents=True)
    source = tmp_path / "candidate.json"
    source.write_bytes((root / "tests/fixtures/openapi.json").read_bytes())

    def sync(*args, expected=0):
        result = subprocess.run(
            [sys.executable, "-I", str(command), str(source), *args],
            capture_output=True,
            text=True,
            timeout=10,
        )
        assert result.returncode == expected, result.stderr

    sync()
    sync("--check")
    original = output.read_bytes()
    assert original == (root / "src/cloudprint_sdk/_schema.py").read_bytes()
    candidate = json.loads(json.dumps(spec))
    schemas = candidate["components"]["schemas"]
    schemas["PrintJob"]["properties"]["status"]["enum"].append("new_status")
    source.write_text(json.dumps(candidate))
    sync("--check", expected=1)
    assert output.read_bytes() == original and snapshot.read_bytes() != source.read_bytes()
    sync()
    assert b'"new_status"' in output.read_bytes()
    sync("--check")
    output.write_text("stale")
    sync("--check", expected=1)
    sync()
    previous = snapshot.read_bytes()
    schemas["CreatePrintJobRequest"]["properties"]["intent"]["enum"].append("incompatible")
    source.write_text(json.dumps(candidate))
    sync(expected=1)
    assert snapshot.read_bytes() == previous
