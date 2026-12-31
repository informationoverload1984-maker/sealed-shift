import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

EXAMPLES = ROOT / "examples"


@pytest.fixture
def examples_dir() -> Path:
    return EXAMPLES


@pytest.fixture
def store(tmp_path):
    from sealed_shift.audit import Store

    s = Store(tmp_path / "test.sqlite")
    yield s
    s.close()


@pytest.fixture
def client(tmp_path):
    from fastapi.testclient import TestClient

    from sealed_shift.api import create_app
    from sealed_shift.llm_adapter import LocalInferenceAdapter

    app = create_app(str(tmp_path / "api.sqlite"), adapter=LocalInferenceAdapter(base_url=""))
    with TestClient(app) as c:
        c.app_store = app.state.store
        yield c


@pytest.fixture
def example_sources():
    return [{"filename": p.name, "content": p.read_text(encoding="utf-8")} for p in sorted(EXAMPLES.iterdir()) if p.is_file()]
