import json

import httpx
import pytest
from fastapi.testclient import TestClient

from pii_gateway import server
from pii_gateway.redaction import mask_request
from pii_gateway.sse import message_from_events, rebuild_stream
from pii_gateway.vault import vault_for

from test_streaming import ByteStream, parse_sse, sse_bytes, text_events, tool_events  # noqa: F401


def test_round_trip_mask_then_restore(count):
    body = {"metadata": {}, "messages": [{"role": "user", "content": [
        {"type": "text", "text": "Il cliente Mario Rossi ha email mario.rossi@example.com, tel 333 1234567."}]}]}
    masked = mask_request(body, count)
    text = masked["messages"][0]["content"][0]["text"]
    assert text == "Il cliente PERSON_1 ha email EMAIL_1, tel PHONE_1."
    # fake Anthropic response echoing the placeholders
    response = {"type": "message", "role": "assistant", "stop_reason": "tool_use", "content": [
        {"type": "text", "text": "Ho scritto a PERSON_1 (EMAIL_1), chiamo PHONE_1."},
        {"type": "tool_use", "id": "toolu_9", "name": "Bash", "input": {"command": "mail EMAIL_1"}}]}
    out = vault_for("").restore_json(response)
    assert out["content"][0]["text"] == "Ho scritto a Mario Rossi (mario.rossi@example.com), chiamo 333 1234567."
    assert out["content"][1]["input"] == {"command": "mail mario.rossi@example.com"}


def test_round_trip_streaming(count):
    mask_request({"messages": [{"role": "user", "content": "Scrivi a mario.rossi@example.com"}]}, count)
    out = rebuild_stream(text_events(["Fatto: EMAIL", "_1"]), vault_for(""))
    assert message_from_events(out)["content"][0]["text"] == "Fatto: mario.rossi@example.com"


def test_round_trip_via_route_non_streaming(monkeypatch):
    seen = {}

    def handler(request):
        seen["body"] = json.loads(request.content)
        return httpx.Response(200, json={"type": "message", "role": "assistant", "stop_reason": "end_turn",
                                         "content": [{"type": "text", "text": "Ciao PERSON_1, EMAIL_1"}]})

    monkeypatch.setattr(server, "client", httpx.AsyncClient(base_url="http://upstream.test",
                                                             transport=httpx.MockTransport(handler)))
    body = {"model": "m", "max_tokens": 5, "metadata": {"user_id": '{"session_id": "rt123456"}'},
            "messages": [{"role": "user", "content": "Scrivi a Mario Rossi, mario.rossi@example.com"}]}
    r = TestClient(server.app).post("/v1/messages", json=body)
    assert seen["body"]["messages"][0]["content"] == "Scrivi a PERSON_1, EMAIL_1"
    assert "Rossi" not in json.dumps(seen["body"]["messages"])
    assert r.json()["content"][0]["text"] == "Ciao Mario Rossi, mario.rossi@example.com"


# --- FastAPI smoke

@pytest.fixture
def client():
    return TestClient(server.app)


def test_panel_ok(client):
    r = client.get("/panel")
    assert r.status_code == 200 and "html" in r.headers["content-type"]


def test_api_state_ok(client):
    r = client.get("/api/state")
    assert r.status_code == 200
    assert isinstance(r.json(), dict)


def test_api_try_masks(client):
    r = client.post("/api/try", json={"text": "Scrivi a Mario Rossi, mario.rossi@example.com, tel 333 1234567."})
    assert r.status_code == 200
    data = r.json()
    assert data["result"] == "Scrivi a PERSON_1, EMAIL_1, tel PHONE_1."
    assert data["engine"] == "spacy"
    assert {e["type"] for e in data["entities"] if e["outcome"] == "masked"} >= {"PERSON", "EMAIL_ADDRESS", "PHONE_NUMBER"}
