"""Helpers for streamed (SSE) responses: rebuild the stream with real values, summarize it."""

from __future__ import annotations

import json

from .settings import PLACEHOLDER_RE
from .vault import SessionVault


def rebuild_stream(events: list[tuple[str, dict]], v: SessionVault) -> list[tuple[str, dict]]:
    """Joins the pieces of each block, puts the real values back and rewrites the stream."""
    texts: dict[int, list[str]] = {}
    jsons: dict[int, list[str]] = {}
    for _, d in events:
        if d.get("type") == "content_block_delta":
            delta = d["delta"]
            if delta.get("type") == "text_delta":
                texts.setdefault(d["index"], []).append(delta["text"])
            elif delta.get("type") == "input_json_delta":
                jsons.setdefault(d["index"], []).append(delta["partial_json"])
    out = []
    for name, d in events:
        t = d.get("type")
        if t == "content_block_delta" and d["delta"].get("type") in ("text_delta", "input_json_delta"):
            continue  # replaced by a single delta before the stop
        if t == "content_block_start":
            block = d["content_block"]
            if block.get("type") not in ("thinking", "redacted_thinking"):
                d = {**d, "content_block": v.restore_json(block)}
        if t == "content_block_stop":
            i = d["index"]
            if i in texts:
                out.append(("content_block_delta", {"type": "content_block_delta", "index": i,
                            "delta": {"type": "text_delta", "text": v.restore("".join(texts[i]))}}))
            if i in jsons:
                raw = "".join(jsons[i])
                try:
                    ready = json.dumps(v.restore_json(json.loads(raw)), ensure_ascii=False) if raw else ""
                except json.JSONDecodeError:
                    ready = v.restore(raw)
                out.append(("content_block_delta", {"type": "content_block_delta", "index": i,
                            "delta": {"type": "input_json_delta", "partial_json": ready}}))
        out.append((name, d))
    return out


def message_from_events(events) -> dict:
    """Puts the stream pieces back together into a single message, as the API would return it without streaming."""
    msg, blocks, pieces = {}, {}, {}
    for _, d in events:
        t = d.get("type")
        if t == "message_start":
            msg = {k: v for k, v in d["message"].items() if k != "content"}
        elif t == "content_block_start":
            blocks[d["index"]] = dict(d["content_block"])
        elif t == "content_block_delta":
            delta = d["delta"]
            field = {"text_delta": "text", "thinking_delta": "thinking",
                     "input_json_delta": "partial_json"}.get(delta.get("type"))
            if field:
                pieces.setdefault((d["index"], field), []).append(delta.get(field, ""))
        elif t == "message_delta":
            msg.update(d.get("delta", {}))
            if d.get("usage"):
                msg["usage"] = {**(msg.get("usage") or {}), **{k: v for k, v in d["usage"].items() if v is not None}}
    for (i, field), parts in pieces.items():
        if i not in blocks:
            continue
        text = "".join(parts)
        if field == "partial_json":
            try:
                blocks[i]["input"] = json.loads(text) if text else {}
            except json.JSONDecodeError:
                blocks[i]["input"] = text
        else:
            blocks[i][field] = text
    msg["content"] = [blocks[i] for i in sorted(blocks)]
    return msg


def to_sse(events) -> str:
    return "".join(f"event: {n}\ndata: {json.dumps(d, ensure_ascii=False)}\n\n" for n, d in events)


def response_text(events) -> str:
    return "".join(d["delta"].get("text", "") for _, d in events
                   if d.get("type") == "content_block_delta" and d["delta"].get("type") == "text_delta")


def restorable_text(events) -> str:
    """The text and tool inputs of a streamed response, for counting placeholders."""
    parts = []
    for _, d in events:
        if d.get("type") == "content_block_delta":
            delta = d["delta"]
            parts.append(delta.get("text") or delta.get("partial_json") or "")
    return "".join(parts)


def response_outcome(events) -> dict:
    """Stop reason and tokens of a streamed response."""
    out = {}
    for _, d in events:
        if d.get("type") == "message_start":
            out["tokens_in"] = (d["message"].get("usage") or {}).get("input_tokens")
        elif d.get("type") == "message_delta":
            out["stop_reason"] = (d.get("delta") or {}).get("stop_reason")
            out["tokens_out"] = (d.get("usage") or {}).get("output_tokens")
    return {k: v for k, v in out.items() if v is not None}


def restored_placeholders(text: str, v: SessionVault) -> dict:
    """Placeholders in the text that the vault can turn back into real values: how many, and up to 10 examples {placeholder, value}."""
    examples, total = {}, 0
    for m in PLACEHOLDER_RE.finditer(text):
        value = v.inverse.get(m.group(0))
        if value is None:
            continue
        total += 1
        if len(examples) < 10:
            examples.setdefault(m.group(0), value)
    return {"total": total, "examples": [{"placeholder": k, "value": val} for k, val in examples.items()]}
