import json

import httpx
import pytest
from fastapi.testclient import TestClient

from pii_gateway import server
from pii_gateway.sse import message_from_events, rebuild_stream, to_sse


@pytest.fixture
def mario(v):
    v.register("Mario Rossi", "PERSON")
    v.register("mario.rossi@example.com", "EMAIL_ADDRESS")
    return v


def ev(d, name=None):
    return (name or d["type"], d)


def text_events(chunks, index=0):
    out = [ev({"type": "message_start", "message": {"id": "msg_1", "role": "assistant", "content": [],
                                                    "usage": {"input_tokens": 5}}}),
           ev({"type": "content_block_start", "index": index, "content_block": {"type": "text", "text": ""}})]
    out += [ev({"type": "content_block_delta", "index": index, "delta": {"type": "text_delta", "text": c}})
            for c in chunks]
    out += [ev({"type": "content_block_stop", "index": index}),
            ev({"type": "message_delta", "delta": {"stop_reason": "end_turn"}, "usage": {"output_tokens": 7}}),
            ev({"type": "message_stop"})]
    return out


def test_placeholder_split_across_text_deltas(mario):
    events = text_events(["Dear PERS", "ON_1,", " write to EMA", "IL_1."])
    out = rebuild_stream(events, mario)
    msg = message_from_events(out)
    assert msg["content"][0]["text"] == "Dear Mario Rossi, write to mario.rossi@example.com."


def test_event_order_and_indices_preserved(mario):
    events = text_events(["Dear PERS", "ON_1,"])
    out = rebuild_stream(events, mario)
    assert [n for n, _ in out] == ["message_start", "content_block_start", "content_block_delta",
                                   "content_block_stop", "message_delta", "message_stop"]
    assert [d.get("index") for _, d in out] == [None, 0, 0, 0, None, None]
    # event name always matches the payload type
    assert all(n == d["type"] for n, d in out)


def test_multiple_blocks_keep_their_indices(mario):
    a = text_events(["PERSON_1"], index=0)
    b = [ev({"type": "content_block_start", "index": 1, "content_block": {"type": "text", "text": ""}}),
         ev({"type": "content_block_delta", "index": 1, "delta": {"type": "text_delta", "text": "EMAIL"}}),
         ev({"type": "content_block_delta", "index": 1, "delta": {"type": "text_delta", "text": "_1"}}),
         ev({"type": "content_block_stop", "index": 1})]
    events = a[:-2] + b + a[-2:]
    msg = message_from_events(rebuild_stream(events, mario))
    assert [c["text"] for c in msg["content"]] == ["Mario Rossi", "mario.rossi@example.com"]


def tool_events(chunks):
    return [ev({"type": "message_start", "message": {"id": "msg_2", "role": "assistant", "content": []}}),
            ev({"type": "content_block_start", "index": 0,
                "content_block": {"type": "tool_use", "id": "toolu_1", "name": "Bash", "input": {}}})] + \
           [ev({"type": "content_block_delta", "index": 0, "delta": {"type": "input_json_delta", "partial_json": c}})
            for c in chunks] + \
           [ev({"type": "content_block_stop", "index": 0}),
            ev({"type": "message_delta", "delta": {"stop_reason": "tool_use"}}),
            ev({"type": "message_stop"})]


def test_placeholder_split_across_input_json_deltas(mario):
    events = tool_events(['{"command": "mail EMA', 'IL_1 PERSON', '_1"}'])
    out = rebuild_stream(events, mario)
    msg = message_from_events(out)
    block = msg["content"][0]
    assert block["input"] == {"command": "mail mario.rossi@example.com Mario Rossi"}
    assert block["id"] == "toolu_1"
    # the rebuilt partial_json is valid JSON on its own
    deltas = [d["delta"]["partial_json"] for _, d in out if d.get("type") == "content_block_delta"]
    assert len(deltas) == 1 and json.loads(deltas[0]) == block["input"]


def test_invalid_tool_json_falls_back_to_text_restore(mario):
    out = rebuild_stream(tool_events(['{"a": "PERSON_1', ]), mario)
    delta = [d for _, d in out if d.get("type") == "content_block_delta"][0]
    assert delta["delta"]["partial_json"] == '{"a": "Mario Rossi'


def test_empty_tool_input(mario):
    out = rebuild_stream(tool_events([]), mario)
    assert message_from_events(out)["content"][0]["input"] == {}


def test_thinking_block_untouched(mario):
    events = [ev({"type": "content_block_start", "index": 0,
                  "content_block": {"type": "thinking", "thinking": "PERSON_1", "signature": ""}}),
              ev({"type": "content_block_delta", "index": 0,
                  "delta": {"type": "thinking_delta", "thinking": "PERSON_1"}}),
              ev({"type": "content_block_stop", "index": 0})]
    out = rebuild_stream(events, mario)
    assert out == events


def test_unknown_placeholder_in_stream(mario):
    msg = message_from_events(rebuild_stream(text_events(["Hi PERSON_", "99"]), mario))
    assert msg["content"][0]["text"] == "Hi PERSON_99"


def parse_sse(raw: str):
    events = []
    for block in raw.strip().split("\n\n"):
        name = data = None
        for line in block.split("\n"):
            if line.startswith("event:"):
                name = line[6:].strip()
            elif line.startswith("data:"):
                data = json.loads(line[5:].strip())
        events.append((name, data))
    return events


def test_to_sse_roundtrip(mario):
    out = rebuild_stream(text_events(["Dear PERS", "ON_1, ciao è ☺"]), mario)
    assert parse_sse(to_sse(out)) == out


# --- server: upstream SSE bytes split anywhere, via the real route with a mocked upstream

SESSION = '{"session_id": "abcd1234-0000"}'


def sse_bytes(events) -> bytes:
    return to_sse(events).encode()


def split_at(data: bytes, points):
    pieces, prev = [], 0
    for p in list(points) + [len(data)]:
        pieces.append(data[prev:p])
        prev = p
    return [p for p in pieces if p]


class ByteStream(httpx.AsyncByteStream):
    def __init__(self, chunks):
        self.chunks = chunks

    async def __aiter__(self):
        for c in self.chunks:
            yield c


@pytest.fixture
def api(monkeypatch):
    """TestClient whose upstream is a MockTransport; returns (client, captured requests, set_response)."""
    state = {"requests": [], "response": None}

    def handler(request: httpx.Request):
        state["requests"].append(request)
        return state["response"]

    monkeypatch.setattr(server, "client", httpx.AsyncClient(base_url="http://upstream.test",
                                                             transport=httpx.MockTransport(handler)))
    return TestClient(server.app), state


def request_body():
    return {"model": "claude-sonnet-4-5", "max_tokens": 100, "metadata": {"user_id": SESSION},
            "messages": [{"role": "user", "content": "Scrivi a Mario Rossi, mario.rossi@example.com."}]}


@pytest.mark.parametrize("cut", ["mid_line", "mid_event", "single_bytes_prefix"])
def test_route_sse_split_mid_line_and_event(api, cut):
    client, state = api
    events = text_events(["Dear PERS", "ON_1, ", "mail EMAIL_1"])
    data = sse_bytes(events)
    if cut == "mid_line":
        points = [data.index(b"data:") + 9, data.index(b"content_block_delta") + 5]
    elif cut == "mid_event":
        points = [data.index(b"\n\n") + 1, data.index(b"\n\n", data.index(b"\n\n") + 2) + 1]
    else:
        points = list(range(3, 400, 7))
    chunks = split_at(data, points)
    assert len(chunks) > 2
    state["response"] = httpx.Response(200, headers={"content-type": "text/event-stream"}, stream=ByteStream(chunks))

    r = client.post("/v1/messages", json=request_body())
    assert r.status_code == 200
    # upstream got placeholders, not real values
    sent = json.loads(state["requests"][0].content)
    assert sent["messages"][0]["content"] == "Scrivi a PERSON_1, EMAIL_1."
    got = parse_sse(r.text)
    msg = message_from_events(got)
    assert msg["content"][0]["text"] == "Dear Mario Rossi, mail mario.rossi@example.com"
    assert [n for n, _ in got if n != "ping"] == [n for n, _ in rebuild_stream(events, server.vaults["abcd1234"])]


def test_route_sse_crlf_line_endings(api):
    client, state = api
    data = sse_bytes(text_events(["PERSON", "_1"])).replace(b"\n", b"\r\n")
    state["response"] = httpx.Response(200, headers={"content-type": "text/event-stream"},
                                       stream=ByteStream(split_at(data, [11, 50, 51])))
    r = client.post("/v1/messages", json=request_body())
    assert message_from_events(parse_sse(r.text.replace("\r\n", "\n")))["content"][0]["text"] == "Mario Rossi"


def test_route_sse_tool_use_split(api):
    client, state = api
    data = sse_bytes(tool_events(['{"command": "mail EMA', 'IL_1"}']))
    state["response"] = httpx.Response(200, headers={"content-type": "text/event-stream"},
                                       stream=ByteStream(split_at(data, [40, 200, 333])))
    r = client.post("/v1/messages", json=request_body())
    block = message_from_events(parse_sse(r.text))["content"][0]
    assert block["input"] == {"command": "mail mario.rossi@example.com"}


def test_route_error_forwarded_untouched(api):
    client, state = api
    state["response"] = httpx.Response(400, json={"type": "error", "error": {"message": "bad PERSON_1"}})
    r = client.post("/v1/messages", json=request_body())
    assert r.status_code == 400
    assert r.json()["error"]["message"] == "bad PERSON_1"
