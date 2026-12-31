import json
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def run(*args, cwd):
    return subprocess.run([sys.executable, "-m", "sealed_shift.cli", *args], cwd=cwd, capture_output=True, text=True, env={"PYTHONPATH": str(ROOT / "src"), "PATH": "/usr/bin:/bin"})


def test_cli_demo(tmp_path):
    r = run("demo", "--examples", str(ROOT / "examples"), "--db", str(tmp_path / "demo.sqlite"), cwd=tmp_path)
    assert r.returncode == 0, r.stderr
    assert "valve_state_conflict" in r.stdout
    assert "approve refused (409)" in r.stdout
    assert "Audit chain: OK" in r.stdout


def test_cli_ingest_and_verify(tmp_path):
    db = str(tmp_path / "cli.sqlite")
    r = run("ingest", str(ROOT / "examples"), "--db", db, cwd=tmp_path)
    assert r.returncode == 0, r.stderr
    assert "Draft work orders: 3" in r.stdout
    v = run("verify-audit", "--db", db, "--json", cwd=tmp_path)
    assert v.returncode == 0
    assert json.loads(v.stdout)["ok"] is True


def test_cli_verify_missing_db(tmp_path):
    r = run("verify-audit", "--db", str(tmp_path / "nope.sqlite"), cwd=tmp_path)
    assert r.returncode == 2


def test_cli_help(tmp_path):
    r = run("--help", cwd=tmp_path)
    assert r.returncode == 0
    for cmd in ("ingest", "demo", "verify-audit", "serve"):
        assert cmd in r.stdout
