"""Plain-text trace: which values reached Anthropic WITHOUT being masked, and where.

For each step of a session we look only at what is NEW in the request that went out after masking (tool
results and user text added since the previous step: Claude Code resends the whole conversation every time),
run the detection on it with every type enabled and report the FIRST step where each distinct value left in
clear. It lists only what the CURRENT engine and config recognise: a value the engine does not see is not
listed, so an empty list is not a guarantee.
"""

from __future__ import annotations

import hashlib
import json
import re

from . import history
from .detection import effective_engine, find_entities
from .redaction import REMINDER_RE, TECHNICAL_TAG_RE, plausible, text_to_analyze
from .settings import PLACEHOLDER_RE, config

_cache: dict[str, tuple] = {}   # session -> (signature, result)


def _text_of(content) -> str:
    if isinstance(content, str):
        return content
    return "\n".join(b.get("text", "") for b in content or [] if isinstance(b, dict) and b.get("type") == "text")


def _new_units(messages: list, seen: set) -> list[dict]:
    """Text units of a request not seen in an earlier step: user text and tool results (what we send)."""
    tools: dict[str, tuple[str, object]] = {}
    for m in messages:
        if isinstance(m.get("content"), list):
            for b in m["content"]:
                if isinstance(b, dict) and b.get("type") == "tool_use":
                    tools[b.get("id", "")] = (b.get("name", ""), b.get("input"))
    units = []

    def add(key, kind, text, tool_id=""):
        if key in seen:
            return
        seen.add(key)
        if text and text.strip():
            name, inp = tools.get(tool_id, ("", None))
            units.append({"kind": kind, "text": text, "tool": name, "input": inp, "tool_id": tool_id})

    for m in messages:
        if m.get("role") != "user":
            continue
        c = m.get("content")
        blocks = [{"type": "text", "text": c}] if isinstance(c, str) else [b for b in c or [] if isinstance(b, dict)]
        for b in blocks:
            if b.get("type") == "text":
                t = TECHNICAL_TAG_RE.sub(" ", b.get("text", ""))
                add(("t", hashlib.sha1(t.encode()).hexdigest()), "user text", t)
            elif b.get("type") == "tool_result":
                add(("r", b.get("tool_use_id") or hashlib.sha1(json.dumps(b, sort_keys=True).encode()).hexdigest()),
                    "tool result", _text_of(b.get("content")), b.get("tool_use_id", ""))
    return units


def _input_label(inp) -> str:
    if inp is None:
        return ""
    if isinstance(inp, dict):
        for k in ("command", "file_path", "path", "pattern", "url", "query"):
            if isinstance(inp.get(k), str):
                label = inp[k] if k in ("command", "file_path", "path") else f"{k}: {inp[k]}"
                if k == "pattern" and isinstance(inp.get("path"), str):
                    label += f"  ({inp['path']})"
                return label[:300]
    return json.dumps(inp, ensure_ascii=False)[:300]


def _answer_text(response: dict | None) -> str:
    if not isinstance(response, dict):
        return ""
    return "\n".join(b.get("text", "") for b in response.get("content") or []
                     if isinstance(b, dict) and b.get("type") == "text")


def _norm(v: str) -> str:
    return " ".join(re.split(r"[\s\-_]+", v.casefold())).strip()


def _config_signature() -> str:
    never = sorted(m.lower() for m in config["never_mask"])
    return json.dumps([sorted(k for k, on in config["entities"].items() if on), config["threshold"], never,
                       effective_engine(), config.get("scan_reminders")])


def trace(session: str) -> dict:
    """Plain-text trace of a session (cached until the session gets new steps or the config changes)."""
    sig = (history.session_signature(session), _config_signature())
    hit = _cache.get(session)
    if hit and hit[0] == sig:
        return hit[1]
    result = _compute(session)
    _cache[session] = (sig, result)
    return result


def _compute(session: str) -> dict:
    never = {m.lower() for m in config["never_mask"]}
    steps = history.session_steps(session)
    seen: set = set()
    found: dict[str, dict] = {}
    answers: list[tuple[int, str]] = []
    expired = 0
    for row in steps:
        p = history.step(row["id"])
        if not p or p.get("expired"):
            expired += 1
            continue
        before, after = p.get("request_before") or {}, p.get("request_after") or {}
        answers.append((row["id"], _answer_text(p.get("response_before")).casefold()))
        # the real tool input (before masking): it says WHAT Claude asked for
        real_tools = {b.get("id"): b for m in before.get("messages", []) if isinstance(m.get("content"), list)
                      for b in m["content"] if isinstance(b, dict) and b.get("type") == "tool_use"}
        for u in _new_units(after.get("messages", []), seen):
            text = text_to_analyze(u["text"])
            if not text.strip():
                continue
            for type_, value, score in find_entities(text, all_types=True):
                if PLACEHOLDER_RE.search(value) or not plausible(type_, value, never):
                    continue
                key = _norm(value)
                if not key or key in found:
                    continue
                if not config["entities"].get(type_):
                    reason = "type off"
                elif score < config["threshold"]:
                    reason = "below threshold"
                else:
                    reason = "not masked"
                real = real_tools.get(u["tool_id"])   # the tool input as Claude wrote it (real values)
                inp = real.get("input") if real else u["input"]
                found[key] = {"value": value, "type": type_, "score": score, "reason": reason,
                              "step": row["id"], "turn": row["turn"], "source": u["kind"],
                              "tool": u["tool"], "tool_input": _input_label(inp)}
    items = list(found.values())
    for it in items:
        needle = _norm(it["value"])
        hit = next((sid for sid, a in answers if sid >= it["step"] and needle and needle in _norm(a)), None)
        it["repeated"], it["repeated_step"] = hit is not None, hit
    by_step: dict[int, int] = {}
    for it in items:
        by_step[it["step"]] = by_step.get(it["step"], 0) + 1
    return {"session": session, "engine": effective_engine(), "threshold": config["threshold"],
            "types_on": sorted(k for k, on in config["entities"].items() if on),
            "steps": len(steps), "expired_steps": expired, "count": len(items), "items": items,
            "by_step": by_step,
            "note": "Only values the current engine and settings recognise are listed: values it does not "
                    "recognise may still have been sent in clear."}
