"""Privacy gateway for Claude Code.

Sits between Claude Code and Anthropic: in requests it replaces personal data with
placeholders (PERSON_1, EMAIL_2, ...), in responses it puts the real values back.
Control panel at http://localhost:8787/panel

Start:  uv run pii-gateway   (or: python -m pii_gateway.server)
Key:    if the UPSTREAM_API_KEY variable is set, the gateway uses that key towards Anthropic
        (needed for Claude Desktop). Otherwise it forwards the credentials that come from
        the client (the CLI's subscription login).
"""

from __future__ import annotations

import asyncio
import itertools
import json
import re
import shutil
import subprocess
import sys
import threading
import time
from collections import Counter, deque
from pathlib import Path

import httpx
import uvicorn
from fastapi import FastAPI, Request
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import FileResponse, JSONResponse, RedirectResponse, Response, StreamingResponse

from . import claude_config, history, plaintext
from .detection import (INSTALL_COMMANDS, OPTIONAL_ENGINES, clear_cache, effective_engine, engine_installed, engine_state,
                        engine_timings, find_entities, optional, request_engine, thread_state)
from .redaction import MaskCount, PLACEHOLDER_NOTE, acceptable, last_text, mask_request
from .settings import (ENTITY_LABELS, HISTORY_FILE, LOCK, PLACEHOLDER_RE, PORT, PROXY_PORT, UPSTREAM,
                       UPSTREAM_KEY, config, save_config)
from .sse import (message_from_events, rebuild_stream, response_outcome, response_text, restorable_text,
                  restored_placeholders, to_sse)
from .vault import NO_SESSION, SessionVault, clear_vaults, current_vault, last_session, prune_vaults, \
    save_vault, vault_for, vaults, forget_analyses

STATIC_DIR = Path(__file__).parent / "static"


# ---------------------------------------------------------------- log for the panel

request_log: deque = deque(maxlen=60)
last_exchange: dict = {}   # short version, for the cards
# The full history (sessions, turns, steps, detections) lives in history.py (history.db).
history.open_db(HISTORY_FILE, config["retention_days"])


def _hourly_cleanup():
    while True:
        time.sleep(3600)
        try:
            history.prune(config["retention_days"])
            prune_vaults(config["retention_days"])
        except Exception as e:  # a failed cleanup must not stop the gateway
            print("History cleanup failed:", e, flush=True)


threading.Thread(target=_hourly_cleanup, daemon=True).start()

FOLDER_RE = re.compile(r"Primary working directory:\s*(.+)")
TYPE_NAMES = {v[0]: k for k, v in ENTITY_LABELS.items()}  # PERSON (label) -> PERSON (type)


def folder_of(body: dict) -> str:
    """The working folder, written by Claude Code in the system prompt or in a "system" message
    (absent in the 'continue' turns)."""
    pieces = [body.get("system", "")] + [m.get("content", "") for m in body.get("messages", [])[:6]]
    for c in pieces:
        if isinstance(c, list):
            c = "\n".join(b.get("text", "") for b in c if isinstance(b, dict) and b.get("type") == "text")
        m = FOLDER_RE.search(c) if isinstance(c, str) and "Primary working directory" in c else None
        if m:
            return m.group(1).strip()
    return ""


def step_entities(body_after: dict, new: list[str], v: SessionVault) -> list[tuple[str, str, bool]]:
    """Placeholders present in the request after the gateway, plus those added to the vault in this step."""
    text = json.dumps(body_after, ensure_ascii=False).replace(PLACEHOLDER_NOTE, "")  # the note only gives examples
    found = {m.group(0) for m in PLACEHOLDER_RE.finditer(text)}
    result = []
    for placeholder in sorted(found | set(new), key=lambda x: (x.rsplit("_", 1)[0], int(x.rsplit("_", 1)[1]))):
        value = v.inverse.get(placeholder)
        if value is None and placeholder not in new:
            continue  # looks like a placeholder but the gateway never created it
        type_ = v.values[value]["type"] if value is not None else TYPE_NAMES.get(placeholder.rsplit("_", 1)[0], "")
        result.append((placeholder, type_, placeholder in new))
    return result


def real_value(placeholder: str, session: str = ""):
    """The real value of a placeholder in the session's vault, or None if the vault no longer has it."""
    v = vaults.get(session or last_session["id"] or NO_SESSION)
    return v.inverse.get(placeholder) if v else None


def session_of(body: dict) -> str:
    try:
        return json.loads(body["metadata"]["user_id"]).get("session_id", "")[:8]
    except (KeyError, TypeError, ValueError):
        return ""


def what_asks(body: dict) -> str:
    """Summary of the last user message: a question or the result of a tool."""
    user = [m for m in body.get("messages", []) if m.get("role") == "user"]
    c = user[-1].get("content", "") if user else ""
    if isinstance(c, list) and any(b.get("type") == "tool_result" for b in c):
        return "tool_result"
    return "user_message"


def what_answers(msg: dict) -> str:
    parts = []
    for b in msg.get("content", []):
        if b.get("type") == "tool_use":
            parts.append(b.get("name", "tool"))
        elif b.get("type") == "text" and b.get("text", "").strip():
            parts.append("text")
    return " + ".join(parts) or "-"


# ---------------------------------------------------------------- live events (animated panel)
# Small in-memory bus: every request sends phase events, the panel receives them from /api/events.
# It must never slow the gateway down: one queue per open panel, if it is full the event is dropped.
_listeners: set = set()
_request_numbers = itertools.count(1)


def emit(rid, phase: str, **data):
    """Sends a phase event to all connected panels (nobody connected = does nothing)."""
    if not _listeners or rid is None:
        return
    event = {"id": rid, "phase": phase, "ts": int(time.time() * 1000), **data}
    for queue in list(_listeners):
        try:
            queue.put_nowait(event)
        except asyncio.QueueFull:
            pass


# ---------------------------------------------------------------- app

app = FastAPI()
client = httpx.AsyncClient(base_url=UPSTREAM, timeout=httpx.Timeout(600.0, connect=30.0))
EXCLUDED_HEADERS = {"host", "content-length", "accept-encoding", "connection", "transfer-encoding"}
EXCLUDED_RESPONSE_HEADERS = {"content-length", "content-encoding", "transfer-encoding", "connection"}


def headers_to_anthropic(request: Request) -> list[tuple[str, str]]:
    # a list and not a dict: some headers (anthropic-beta) can arrive repeated
    h = [(k.decode(), v.decode()) for k, v in request.headers.raw if k.decode().lower() not in EXCLUDED_HEADERS]
    if UPSTREAM_KEY:
        h = [(k, v) for k, v in h if k.lower() not in ("authorization", "x-api-key")]
        h.append(("x-api-key", UPSTREAM_KEY))
    return h


def close_exchange(exchange: dict, response_before: dict):
    """Saves the answer and the full bodies of the step in the history. The turn is over
    when Claude no longer asks for a tool."""
    done = response_before.get("stop_reason") != "tool_use"
    bodies = {k: exchange.get(k) for k in ("request_before", "request_after", "response_before", "response_after",
                                           "sse_before", "sse_after")}
    tools = [b.get("name", "tool") for b in response_before.get("content", []) if b.get("type") == "tool_use"]
    duration = round((time.time() - exchange["start"]) * 1000) if exchange.get("start") else None
    u = response_before.get("usage") or {}
    # tokens in = all the text read by the model, including the part served from the cache
    tokens_in = sum(u.get(k) or 0 for k in ("input_tokens", "cache_creation_input_tokens", "cache_read_input_tokens")) or None
    history.close_step(exchange["step"], exchange["turn"], exchange["answers"], bodies,
                       "done" if done else "in_progress", duration, tools,
                       tokens_in, u.get("output_tokens"))


@app.api_route("/v1/{path:path}", methods=["GET", "POST", "PUT", "DELETE"])
async def proxy(path: str, request: Request):
    start = time.time()
    last_call["ts"] = start
    url = f"/v1/{path}"
    if request.url.query:
        url += "?" + request.url.query
    headers = headers_to_anthropic(request)
    raw = await request.body()
    entry = {"time": time.strftime("%H:%M:%S"), "path": "/v1/" + path, "model": "", "masked": {}, "status": None}
    if not path.startswith("messages/count_tokens"):  # dozens per turn: not shown
        request_log.appendleft(entry)

    body = None
    if request.method == "POST" and raw:
        try:
            body = json.loads(raw)
        except json.JSONDecodeError:
            body = None

    active = config["enabled"] and body is not None and "messages" in body
    show, exchange, rid = False, None, None
    count = MaskCount()
    with LOCK:  # vault of this request's session (with the gateway off, we only restore)
        vs = (vault_for(session_of(body)) if active else
              vaults.get(session_of(body) if body else "") or current_vault() or SessionVault())
    if active:
        entry["model"] = body.get("model", "")
        original = last_text(body)
        original_body = body
        # the panel only shows the conversation: no token counts, titles, suggestions
        show = (path == "messages" and ("thread" in body or "thinking" in body)
                and not original.lstrip().startswith("[SUGGESTION MODE"))
        if show:
            rid = next(_request_numbers)
            emit(rid, "received", session=session_of(body), asks=what_asks(body),
                 model=body.get("model", ""), chars=len(original))
            emit(rid, "analysis")
        elif path == "messages":
            emit(next(_request_numbers), "secondary", model=body.get("model", ""))
        engine_used = effective_engine()

        def _process(b, c, known_only):
            thread_state.known_only = known_only
            thread_state.vault = vs
            thread_state.engine_ms = 0.0
            try:
                # Two passes. The first one detects the data in the whole request and puts it in the vault;
                # the second one replaces. This way a value found in one place (e.g. in the question)
                # is hidden also where the model had not recognized it (e.g. in the invoices
                # read earlier): Claude always sees the same placeholder for the same value.
                if not known_only:
                    dry_run = MaskCount(); dry_run.new = c.new
                    mask_request(b, dry_run)
                return mask_request(b, c), thread_state.engine_ms
            finally:
                thread_state.known_only = False
                thread_state.vault = None
        # detection time = only the engine (spaCy/GLiNER); 0 if it was not needed
        body, engine_ms = await run_in_threadpool(_process, body, count, path.startswith("messages/count_tokens"))
        scan_ms = round(engine_ms)
        await run_in_threadpool(save_vault)
        raw = json.dumps(body, ensure_ascii=False).encode()
        entry["masked"] = dict(count)
        if show:
            last_exchange.update({"time": entry["time"], "you_write": original[-4000:],
                                  "anthropic_receives": last_text(body)[-4000:],
                                  "anthropic_answers": "", "you_receive": "",
                                  "number": last_exchange.get("number", 0) + 1})
            exchange = {"request_before": original_body, "request_after": body}
            asks = what_asks(original_body)
            entities = step_entities(body, count.new, vs)
            by_type = Counter(e[0].rsplit("_", 1)[0] for e in entities)
            listing = sorted(entities, key=lambda e: not e[2])[:20]  # new placeholders first
            emit(rid, "masked", total=len(entities), by_type=dict(by_type),
                 list=[{"type": t, "placeholder": sp, "value": vs.inverse.get(sp) or "", "is_new": new}
                       for sp, t, new in listing])
            exchange["step"], exchange["turn"] = await run_in_threadpool(
                history.new_step, session_of(body), folder_of(original_body), original[:300], asks,
                (body.get("thread") or {}).get("type", ""), body.get("model", ""), dict(count), entities,
                scan_ms, engine_used)
            exchange["start"] = start
    elif body is not None:
        entry["model"] = body.get("model", "")

    req = client.build_request(request.method, url, headers=headers, content=raw)
    emit(rid, "sent")
    try:
        response = await client.send(req, stream=True)
    except httpx.HTTPError as e:
        emit(rid, "error", message=f"Anthropic is not responding ({type(e).__name__})")
        raise
    entry["status"] = response.status_code
    resp_headers = {k: v for k, v in response.headers.items() if k.lower() not in EXCLUDED_RESPONSE_HEADERS}
    content_type = response.headers.get("content-type", "")

    # gateway off or error: direct forwarding
    if not active or response.status_code >= 400:
        if "text/event-stream" in content_type and response.status_code < 400:
            async def direct():
                async for chunk in response.aiter_bytes():  # decompressed: content-encoding is not forwarded
                    yield chunk
                await response.aclose()
            return StreamingResponse(direct(), status_code=response.status_code, headers=resp_headers)
        content = await response.aread()
        await response.aclose()
        entry["seconds"] = round(time.time() - start, 1)
        if response.status_code >= 400:
            entry["error"] = content[:300].decode(errors="replace")
            print("ERROR", response.status_code, entry["path"], entry["error"], flush=True)
            emit(rid, "error", message=f"Anthropic responded with error {response.status_code}")
            if exchange:
                await run_in_threadpool(history.close_step, exchange["step"], exchange["turn"],
                                        f"error {response.status_code}", None, "error")
        return Response(content, status_code=response.status_code, headers=resp_headers)

    if "text/event-stream" in content_type:
        async def buffered():
            # solution (a): the whole response is collected, then restored and sent back
            events, name, last_ping = [], None, time.time()
            async for line in response.aiter_lines():
                if line.startswith("event:"):
                    name = line[6:].strip()
                elif line.startswith("data:"):
                    events.append((name or "message", json.loads(line[5:].strip())))
                if time.time() - last_ping > 5:  # keeps the connection alive while waiting
                    last_ping = time.time()
                    yield b'event: ping\ndata: {"type": "ping"}\n\n'
            await response.aclose()
            emit(rid, "response", **response_outcome(events))
            restored = rebuild_stream(events, vs)
            if rid is not None:
                emit(rid, "restored", **restored_placeholders(restorable_text(events), vs))
            if show:
                last_exchange["anthropic_answers"] = response_text(events)[-4000:]
                last_exchange["you_receive"] = response_text(restored)[-4000:]
                last_exchange["number"] += 1
                exchange.update({"response_before": message_from_events(events),
                                 "response_after": message_from_events(restored),
                                 "sse_before": to_sse(events), "sse_after": to_sse(restored)})
                exchange["answers"] = what_answers(exchange["response_before"])
                await run_in_threadpool(close_exchange, exchange, exchange["response_before"])
            entry["seconds"] = round(time.time() - start, 1)
            for n, d in restored:
                yield f"event: {n}\ndata: {json.dumps(d, ensure_ascii=False)}\n\n".encode()
            emit(rid, "delivered", duration=int((time.time() - start) * 1000))
        return StreamingResponse(buffered(), status_code=response.status_code, headers=resp_headers)

    content = await response.aread()
    await response.aclose()
    entry["seconds"] = round(time.time() - start, 1)
    try:
        data = json.loads(content)
        if rid is not None:
            emit(rid, "response", stop_reason=data.get("stop_reason"),
                 tokens_in=(data.get("usage") or {}).get("input_tokens"),
                 tokens_out=(data.get("usage") or {}).get("output_tokens"))
            emit(rid, "restored", **restored_placeholders(json.dumps(data.get("content", ""), ensure_ascii=False), vs))
        if show and isinstance(data.get("content"), list):
            last_exchange["anthropic_answers"] = "".join(b.get("text", "") for b in data["content"])[-4000:]
            exchange["response_before"] = data
        data = vs.restore_json(data)
        if show and isinstance(data.get("content"), list):
            last_exchange["you_receive"] = "".join(b.get("text", "") for b in data["content"])[-4000:]
            last_exchange["number"] += 1
            exchange["response_after"] = data
            exchange["answers"] = what_answers(data)
            await run_in_threadpool(close_exchange, exchange, exchange["response_before"])
        content = json.dumps(data, ensure_ascii=False).encode()
    except (json.JSONDecodeError, AttributeError):
        pass
    emit(rid, "delivered", duration=int((time.time() - start) * 1000))
    return Response(content, status_code=response.status_code, headers=resp_headers)


# ---------------------------------------------------------------- control panel

last_call = {"ts": None}  # epoch of the last request received from Claude Code


def claude_config_status() -> dict:
    return claude_config.overall_status(config["claude_scope"], config["claude_folders"], PROXY_PORT)


@app.get("/")
async def root():
    return RedirectResponse("/panel")


@app.get("/panel")
async def panel():
    # no-store: after a gateway update the browser must not show the old panel
    return FileResponse(STATIC_DIR / "panel.html", headers={"Cache-Control": "no-store"})


def engine_status() -> dict:
    return {
        "selected": config.get("engine", "spacy"),
        "effective": effective_engine(),
        # per optional engine: state (not_installed | not_loaded | loading | ready | error), error, load time, install command
        "engines": {e: {"state": engine_state(e), "error": optional[e]["error"],
                        "load_seconds": optional[e]["load_seconds"], "command": INSTALL_COMMANDS[e]}
                    for e in OPTIONAL_ENGINES},
        "timings": {m: {"analyses": n, "avg_ms": round(t / n) if n else None} for m, (n, t) in engine_timings.items()},
    }


@app.get("/api/state")
async def state():
    return {
        "config": config,
        "labels": {k: {"name": v[0], "description": v[1]} for k, v in ENTITY_LABELS.items() if k != "CUSTOM"},
        "vault": (current_vault().listing() if current_vault() else []),  # of the most recent session
        "log": list(request_log),
        "last": last_exchange,
        "own_key": bool(UPSTREAM_KEY),
        "version": history.version(),
        "claude_config": claude_config_status(),
        "last_call": last_call["ts"],
        "engine": engine_status(),
    }


@app.get("/api/events")
async def api_events(request: Request):
    """Server-Sent Events: the phases of every request, live, for the animated panel."""
    queue: asyncio.Queue = asyncio.Queue(maxsize=200)
    _listeners.add(queue)

    async def stream():
        try:
            yield ": connected\n\n"
            while True:
                try:
                    event = await asyncio.wait_for(queue.get(), timeout=15)
                except asyncio.TimeoutError:
                    if await request.is_disconnected():
                        break
                    yield ": still here\n\n"  # keep-alive every 15 seconds
                    continue
                yield f"data: {json.dumps(event, ensure_ascii=False)}\n\n"
        finally:
            _listeners.discard(queue)  # the browser disconnected

    return StreamingResponse(stream(), media_type="text/event-stream",
                             headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})


@app.get("/api/claude-config")
async def api_claude_config(scope: str | None = None):
    """Link status: global + one entry for each linked folder.
    With ?scope=user|folders the panel saves which choice to show (it touches no file)."""
    if scope in ("user", "folders"):
        config["claude_scope"] = scope
        save_config()
    return {**claude_config_status(), "json_to_add": {"env": claude_config.expected_values(PROXY_PORT)}}


async def _body(request: Request) -> dict:
    try:
        body = await request.json()
    except ValueError:
        return {}
    return body if isinstance(body, dict) else {}


def _choose_scope(body: dict, add: bool) -> tuple[str, str]:
    """Scope and folder of the action. A valid folder goes (or stays) in the list if add=True."""
    scope = body.get("scope", "user")
    if scope not in ("user", "folder"):
        raise claude_config.ConfigError("Invalid scope: choose 'user' or 'folder'.")
    if scope == "user":
        if add:
            config["claude_scope"] = "user"
            save_config()
        return "user", ""
    folder = claude_config.normalize_folder(str(body.get("folder", "")))
    if add:
        if folder not in config["claude_folders"]:
            config["claude_folders"].append(folder)
        config["claude_scope"] = "folders"
        save_config()
    return "folder", folder


async def _config_action(request: Request, function, with_port: bool, add: bool = False):
    body = await _body(request)
    try:
        scope, folder = _choose_scope(body, add)
        args = (scope, folder) + ((PROXY_PORT,) if with_port else ())
        outcome = await run_in_threadpool(function, *args)
    except claude_config.ConfigError as e:
        return JSONResponse({"ok": False, "error": str(e)}, status_code=400)
    return {**outcome, "claude_config": claude_config_status()}


@app.post("/api/claude-config/apply")
async def api_apply(request: Request):
    """{scope:"user"} or {scope:"folder", folder:"/path"}: writes the two lines (the folder joins the list)."""
    return await _config_action(request, claude_config.apply, True, add=True)


@app.post("/api/claude-config/remove")
async def api_remove(request: Request):
    """Removes the two lines from the given scope; the folder stays in the list (it can be reactivated)."""
    return await _config_action(request, claude_config.remove, True)


_PS_CHOOSE_FOLDER = r"""
[Console]::OutputEncoding = [System.Text.Encoding]::UTF8
Add-Type -AssemblyName System.Windows.Forms
[System.Windows.Forms.Application]::EnableVisualStyles()
$owner = New-Object System.Windows.Forms.Form -Property @{ TopMost = $true }
$dialog = New-Object System.Windows.Forms.FolderBrowserDialog
$dialog.Description = 'TITLE'
$dialog.ShowNewFolderButton = $false
$dialog.SelectedPath = [Environment]::GetFolderPath('Desktop')
if ($dialog.ShowDialog($owner) -eq [System.Windows.Forms.DialogResult]::OK) { [Console]::Out.Write($dialog.SelectedPath) }
$owner.Dispose()
"""


def _choose_folder_dialog() -> str | None:
    """Opens the system dialog to choose a folder (Finder on Mac, File Explorer on Windows).
    None if the user cancels or if the system has no suitable dialog."""
    title = "Choose the folder where you will use Claude Code"
    options = {}
    if sys.platform == "darwin":
        # "activate" brings the window in front of the browser
        cmd = ["osascript", "-e", "activate", "-e", f'POSIX path of (choose folder with prompt "{title}")']
    elif sys.platform.startswith("win"):
        import base64
        script = _PS_CHOOSE_FOLDER.replace("TITLE", title)
        cmd = ["powershell", "-NoProfile", "-STA", "-EncodedCommand",
               base64.b64encode(script.encode("utf-16-le")).decode("ascii")]
        options["creationflags"] = 0x08000000  # CREATE_NO_WINDOW: no black PowerShell window
    elif shutil.which("zenity"):
        cmd = ["zenity", "--file-selection", "--directory", f"--title={title}"]
    else:
        return None
    r = subprocess.run(cmd, capture_output=True, timeout=600, **options)
    path = r.stdout.decode("utf-8", errors="replace").strip().lstrip("﻿")
    return path or None


@app.post("/api/choose-folder")
async def api_choose_folder():
    """Opens the system dialog (Finder / File Explorer) and returns the chosen folder (it links nothing)."""
    try:
        chosen = await run_in_threadpool(_choose_folder_dialog)
    except (OSError, subprocess.SubprocessError) as e:
        return JSONResponse({"ok": False, "error": f"I cannot open the dialog: {e}"}, status_code=400)
    if not chosen:
        return {"ok": False, "cancelled": True}
    return {"ok": True, "folder": chosen.rstrip("/\\") or chosen}


@app.post("/api/claude-config/folders")
async def api_folders(request: Request):
    """{action:"add"|"remove", folder}: adds to the list (writing nothing) or removes from the list
    (first removes the two lines from that folder, if the folder still exists)."""
    body = await _body(request)
    action = body.get("action")
    try:
        if action == "add":
            c = claude_config.normalize_folder(str(body.get("folder", "")))
            if c not in config["claude_folders"]:
                config["claude_folders"].append(c)
                save_config()
        elif action == "remove":
            text = str(body.get("folder", "")).strip()
            try:
                c = claude_config.normalize_folder(text)
            except claude_config.ConfigError:
                c = text  # the folder no longer exists: it is enough to remove it from the list
            if c not in config["claude_folders"]:
                raise claude_config.ConfigError("This folder is not in the list.")
            if Path(c).is_dir():
                await run_in_threadpool(claude_config.remove, "folder", c, PROXY_PORT)
            config["claude_folders"].remove(c)
            save_config()
        else:
            raise claude_config.ConfigError("Invalid action: 'add' or 'remove'.")
    except claude_config.ConfigError as e:
        return JSONResponse({"ok": False, "error": str(e)}, status_code=400)
    return {"ok": True, "claude_config": claude_config_status()}


@app.post("/api/claude-config/open")
async def api_open(request: Request):
    return await _config_action(request, claude_config.open_file, False)


@app.get("/api/sessions")
async def api_sessions(since: float | None = None, until: float | None = None, folder: str | None = None):
    return await run_in_threadpool(history.sessions, since, until, folder)


@app.get("/api/folders")
async def api_seen_folders():
    """Folders present in the history (for the panel filter)."""
    return await run_in_threadpool(history.seen_folders)


@app.get("/api/session-summary")
async def api_session_summary(session: str | None = None, folder: str | None = None):
    return await run_in_threadpool(history.session_summary, session, folder) or {}


@app.get("/api/turns")
async def api_turns(session: str):
    return await run_in_threadpool(history.turns, session)


@app.get("/api/turn/{number}")
async def api_turn(number: int):
    t = await run_in_threadpool(history.turn, number, real_value)
    if t is not None:  # also the spellings joined to the same placeholder, to highlight them in the panel
        v = vaults.get(t["session"])
        for e in t["entities"]:
            e["variants"] = v.variants(e["placeholder"]) if v else []
    return t if t is not None else JSONResponse({"error": "turn not found"}, status_code=404)


@app.get("/api/step/{number}")
async def api_step(number: int):
    """Full request and response of a step: before and after the gateway (empty if expired)."""
    p = await run_in_threadpool(history.step, number)
    return p if p is not None else JSONResponse({"error": "step not found"}, status_code=404)


@app.get("/api/plaintext")
async def api_plaintext(session: str):
    """Values that reached Anthropic unmasked in this session, with the first step, tool and input."""
    return await run_in_threadpool(plaintext.trace, session)


@app.get("/api/detections")
async def api_detections(after: int = 0, limit: int = 100, only_new: int = 0, folder: str | None = None):
    return await run_in_threadpool(history.detections, after, limit, bool(only_new), real_value, folder)


@app.get("/api/statistics")
async def api_statistics(since: float | None = None, until: float | None = None, folder: str | None = None):
    return await run_in_threadpool(history.statistics, since, until, real_value, folder)


@app.post("/api/config")
async def update_config(request: Request):
    new = await request.json()
    for k in ("enabled", "threshold", "never_mask", "always_mask", "mask_system", "scan_reminders"):
        if k in new:
            config[k] = new[k]
    if "entities" in new:
        config["entities"].update(new["entities"])
    if new.get("engine") in ("spacy", *OPTIONAL_ENGINES) and new["engine"] != config.get("engine"):
        config["engine"] = new["engine"]
        clear_cache()
    if config.get("engine") in OPTIONAL_ENGINES:
        request_engine(config["engine"])  # loads in a thread: meanwhile spaCy is used
    if "retention_days" in new:
        try:
            config["retention_days"] = max(1, int(new["retention_days"]))
        except (TypeError, ValueError):
            pass
    config["never_mask"] = [x.strip() for x in config["never_mask"] if x.strip()]
    config["always_mask"] = [x.strip() for x in config["always_mask"] if x.strip()]
    with LOCK:
        forget_analyses()
    save_config()
    await run_in_threadpool(history.prune, config["retention_days"])
    await run_in_threadpool(prune_vaults, config["retention_days"])
    return {"ok": True}


@app.post("/api/clear-vault")
async def clear_vault():
    with LOCK:
        clear_vaults()
    return {"ok": True}


@app.post("/api/reset")
async def reset():
    """"Reset data" button: history, vault, analysis memory and statistics.
    The config and the never/always lists remain."""
    with LOCK:
        clear_vaults()
        clear_cache()
        request_log.clear()
        last_exchange.clear()
        last_call["ts"] = None
        for m in engine_timings:
            engine_timings[m] = [0, 0.0]
    await run_in_threadpool(history.clear)
    return {"ok": True}


@app.post("/api/clear-history")
async def clear_history():
    await run_in_threadpool(history.clear)
    return {"ok": True}


@app.post("/api/try")
async def try_text(request: Request):
    """Shows what would come out in a new conversation (empty, temporary vault: the real one does not change)."""
    text = (await request.json()).get("text", "")
    t0 = time.perf_counter()
    found = await run_in_threadpool(find_entities, text, True, False)
    ms = round((time.perf_counter() - t0) * 1000)
    never = {m.lower() for m in config["never_mask"]}
    rows, test_vault = [], SessionVault()
    for type_, value, score in found:
        if not config["entities"].get(type_):
            outcome = "type off"
        elif score < config["threshold"]:
            outcome = "below threshold"
        elif value.lower() in never:
            outcome = "never-mask list"
        elif not acceptable(type_, value, score, never):
            outcome = "doesn't look like a name"
        else:
            outcome = "masked"
            test_vault.register(value, type_)
        rows.append({"type": type_, "value": value, "score": score, "outcome": outcome})
    for word in config["always_mask"]:
        if word and word in text and word not in test_vault.values:
            test_vault.register(word, "CUSTOM")
            rows.append({"type": "CUSTOM", "value": word, "score": 1.0, "outcome": "masked"})
    result = test_vault.replace_known(text)
    return {"result": result, "entities": rows, "engine": effective_engine(), "ms": ms,
            "selected_engine": config.get("engine", "spacy"),
            "selected_state": engine_state(config["engine"]) if config.get("engine") in OPTIONAL_ENGINES else "ready"}


def main():
    if engine_installed("gliner"):
        request_engine("gliner")  # prepares it right away in the background: when you pick it in the panel it is already ready
    if config.get("engine") in OPTIONAL_ENGINES and engine_installed(config["engine"]):
        request_engine(config["engine"])  # the selected bards.ai variant (these are not preloaded: they use more memory)
    print(f"Gateway on http://localhost:{PORT}  (panel: http://localhost:{PORT}/panel)")
    print("Key towards Anthropic:", "UPSTREAM_API_KEY" if UPSTREAM_KEY else "the client's own (CLI login)")
    uvicorn.run(app, host="127.0.0.1", port=PORT, log_level="warning")


if __name__ == "__main__":
    main()
