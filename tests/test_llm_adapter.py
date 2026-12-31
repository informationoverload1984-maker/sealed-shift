import json
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer

import pytest

from sealed_shift.llm_adapter import FALLBACK, LOCAL_MODEL, LocalInferenceAdapter
from sealed_shift.models import Conflict, SafetyVerdict


def held_verdict():
    return SafetyVerdict(asset_id="P-104", disposition="conflict", risk_tier="critical", safety_hold=True)


def conflict():
    return Conflict(conflict_id="C-0001", asset_id="P-104", kind="valve_state_conflict", severity="critical", summary="Valve V-12 disputed.")


class _Handler(BaseHTTPRequestHandler):
    reply = "Two records disagree on valve V-12; a reviewer must check it."
    seen: list = []

    def do_POST(self):
        length = int(self.headers.get("Content-Length", 0))
        body = json.loads(self.rfile.read(length))
        type(self).seen.append((self.path, body))
        payload = json.dumps({"choices": [{"message": {"role": "assistant", "content": type(self).reply}}]}).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def log_message(self, *args):
        pass


@pytest.fixture
def mock_server():
    _Handler.seen = []
    server = HTTPServer(("127.0.0.1", 0), _Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    yield server, _Handler
    server.shutdown()
    server.server_close()


def test_offline_fallback_without_endpoint():
    adapter = LocalInferenceAdapter(base_url="")
    text, source = adapter.summarise(held_verdict(), [conflict()])
    assert source == FALLBACK
    assert "P-104" in text and "Safety hold" in text


def test_mock_local_server_summary(mock_server):
    server, handler = mock_server
    handler.reply = "Two records disagree on valve V-12; a reviewer must check it."
    adapter = LocalInferenceAdapter(base_url=f"http://127.0.0.1:{server.server_port}", model="hermes-test")
    text, source = adapter.summarise(held_verdict(), [conflict()])
    assert source == LOCAL_MODEL
    assert text == handler.reply
    path, body = handler.seen[0]
    assert path == "/v1/chat/completions"
    assert body["model"] == "hermes-test"
    assert body["temperature"] == 0


def test_model_cannot_clear_a_held_asset(mock_server):
    server, handler = mock_server
    handler.reply = "The pump is safe to restart."
    adapter = LocalInferenceAdapter(base_url=f"http://127.0.0.1:{server.server_port}/v1")
    text, source = adapter.summarise(held_verdict(), [conflict()])
    assert source == FALLBACK
    assert "safe to restart" not in text.lower()


def test_unreachable_endpoint_falls_back():
    adapter = LocalInferenceAdapter(base_url="http://127.0.0.1:9", timeout=0.5)
    _, source = adapter.summarise(held_verdict(), [conflict()])
    assert source == FALLBACK
