"""Gateway history: sessions, turns, steps and detections in a SQLite file.

- Session = one Claude Code chat. Turn = one user question with the whole answer
  (including the tool rounds). Step = one call to Anthropic. Detection = a piece of personal
  data that appeared in a step.
- The statistics are kept forever; the full request bodies (compressed) are kept
  only for a few days (config "retention_days").
- The real value of a piece of data is NOT in here: it is read from the session vault when needed
  (function value_of(placeholder, session)). If the vault is wiped, placeholder and type remain.
- Each session has its own placeholders: PERSON_1 in two sessions are (usually) two different
  people, so the counts use the pair session + placeholder.
- Standard library only.
"""

from __future__ import annotations

import json
import sqlite3
import threading
import time
import zlib
from pathlib import Path

_db: sqlite3.Connection | None = None
_lock = threading.RLock()
_version = int(time.time())  # starts from a new number at every launch: the panel always reloads

SCHEMA = """
CREATE TABLE IF NOT EXISTS sessions(id TEXT PRIMARY KEY, folder TEXT, started_at REAL, ended_at REAL);
CREATE TABLE IF NOT EXISTS turns(id INTEGER PRIMARY KEY, session TEXT, started_at REAL, ended_at REAL,
    question TEXT, n_steps INT, status TEXT);
CREATE TABLE IF NOT EXISTS steps(id INTEGER PRIMARY KEY, turn INT, ts REAL, thread TEXT, model TEXT,
    asks TEXT, answers TEXT, masked TEXT, bodies BLOB);
CREATE TABLE IF NOT EXISTS detections(id INTEGER PRIMARY KEY, ts REAL, step INT, turn INT, session TEXT,
    placeholder TEXT, type TEXT, is_new INT);
CREATE INDEX IF NOT EXISTS i_turns_session ON turns(session);
CREATE INDEX IF NOT EXISTS i_turns_started ON turns(started_at);
CREATE INDEX IF NOT EXISTS i_steps_turn ON steps(turn);
CREATE INDEX IF NOT EXISTS i_steps_ts ON steps(ts);
CREATE INDEX IF NOT EXISTS i_det_turn ON detections(turn);
CREATE INDEX IF NOT EXISTS i_det_session ON detections(session);
"""


def open_db(path: Path, retention_days: int = 7):
    """Opens (or creates) the history and removes the expired bodies."""
    global _db
    path.parent.mkdir(parents=True, exist_ok=True)
    _db = sqlite3.connect(str(path), check_same_thread=False)
    _db.row_factory = sqlite3.Row
    _db.execute("PRAGMA journal_mode=WAL")
    _db.execute("PRAGMA synchronous=NORMAL")
    _db.executescript(SCHEMA)
    for column in ("duration_ms INT", "scan_ms INT", "engine TEXT", "tools TEXT", "tokens_in INT", "tokens_out INT"):  # added to existing files
        try:
            _db.execute(f"ALTER TABLE steps ADD COLUMN {column}")
        except sqlite3.OperationalError:
            pass  # already there
    # turns left "in progress" by a previous launch: they were interrupted
    _db.execute("UPDATE turns SET status='error' WHERE status='in_progress'")
    _db.commit()
    prune(retention_days)


def version() -> int:
    return _version


def _written():
    global _version
    _version += 1


def prune(retention_days: int):
    """Removes the bodies of steps older than retention_days (the statistics remain)."""
    limit = time.time() - max(1, int(retention_days)) * 86400
    with _lock:
        c = _db.execute("UPDATE steps SET bodies=NULL WHERE bodies IS NOT NULL AND ts < ?", (limit,))
        _db.commit()
        if c.rowcount:
            _written()


def clear():
    """Wipes the whole history."""
    with _lock:
        for t in ("detections", "steps", "turns", "sessions"):
            _db.execute(f"DELETE FROM {t}")
        _db.commit()
        _db.execute("VACUUM")
        _written()


# ---------------------------------------------------------------- writing

def new_step(session: str, folder: str, question: str, asks: str, thread: str, model: str,
             masked: dict, entities: list[tuple[str, str, bool]],
             scan_ms: int | None = None, engine: str = "") -> tuple[int, int]:
    """Records a step (with its turn and detections). entities = [(placeholder, type, new)].
    Returns (step id, turn id)."""
    session = session or "no-id"
    now = time.time()
    with _lock:
        _db.execute("INSERT OR IGNORE INTO sessions(id, folder, started_at, ended_at) VALUES(?,?,?,?)",
                    (session, folder or "", now, now))
        _db.execute("UPDATE sessions SET ended_at=?, folder=CASE WHEN ?<>'' THEN ? ELSE folder END WHERE id=?",
                    (now, folder or "", folder or "", session))
        turn = None
        if asks != "user_message":  # result of a tool: it goes into the last turn
            r = _db.execute("SELECT id FROM turns WHERE session=? ORDER BY id DESC LIMIT 1", (session,)).fetchone()
            turn = r["id"] if r else None
        if turn is None:
            turn = _db.execute("INSERT INTO turns(session, started_at, ended_at, question, n_steps, status) "
                               "VALUES(?,?,?,?,0,'in_progress')", (session, now, now, (question or "")[:300])).lastrowid
        else:
            _db.execute("UPDATE turns SET status='in_progress' WHERE id=?", (turn,))
        _db.execute("UPDATE turns SET n_steps=n_steps+1, ended_at=? WHERE id=?", (now, turn))
        step = _db.execute("INSERT INTO steps(turn, ts, thread, model, asks, answers, masked, scan_ms, engine) "
                           "VALUES(?,?,?,?,?,?,?,?,?)",
                           (turn, now, thread, model, asks, "...", json.dumps(masked),
                            scan_ms, engine)).lastrowid
        _db.executemany("INSERT INTO detections(ts, step, turn, session, placeholder, type, is_new) "
                        "VALUES(?,?,?,?,?,?,?)",
                        [(now, step, turn, session, s, t, 1 if n else 0) for s, t, n in entities])
        _db.commit()
        _written()
    return step, turn


def close_step(step: int, turn: int, answers: str, bodies: dict | None, status: str,
               duration_ms: int | None = None, tools: list | None = None,
               tokens_in: int | None = None, tokens_out: int | None = None):
    """Completes a step with the answer. status: "done" | "in_progress" (the turn goes on) | "error"."""
    blob = zlib.compress(json.dumps(bodies, ensure_ascii=False).encode(), 6) if bodies else None
    now = time.time()
    with _lock:
        _db.execute("UPDATE steps SET answers=?, bodies=?, duration_ms=?, tools=?, tokens_in=?, tokens_out=? WHERE id=?",
                    (answers, blob, duration_ms, json.dumps(tools or []), tokens_in, tokens_out, step))
        _db.execute("UPDATE turns SET status=?, ended_at=? WHERE id=?", (status, now, turn))
        _db.execute("UPDATE sessions SET ended_at=? WHERE id=(SELECT session FROM turns WHERE id=?)", (now, turn))
        _db.commit()
        _written()


# ---------------------------------------------------------------- reading

def _rows(sql: str, params=()):
    with _lock:
        return [dict(r) for r in _db.execute(sql, params).fetchall()]


def _range(since, until):
    return (since if since is not None else 0), (until if until is not None else 4e12)


def _in_folder(folder, column="session"):
    """SQL fragment (+ parameters) restricting to one folder: None = all."""
    if folder is None or folder == "":
        return "", ()
    return f" AND {column} IN (SELECT id FROM sessions WHERE folder=?)", (folder,)


def seen_folders() -> list[dict]:
    """The folders that appear in the history, with number of sessions and last activity."""
    return _rows("SELECT folder, COUNT(*) AS sessions, MAX(ended_at) AS ended_at FROM sessions "
                 "GROUP BY folder ORDER BY ended_at DESC")


def sessions(since=None, until=None, folder=None) -> list[dict]:
    since, until = _range(since, until)
    flt, par = _in_folder(folder, "s.id")
    return _rows(f"""
        SELECT s.id, s.folder, s.started_at, s.ended_at,
               (SELECT COUNT(*) FROM turns t WHERE t.session=s.id) AS n_turns,
               (SELECT COUNT(DISTINCT placeholder) FROM detections r WHERE r.session=s.id) AS n_entities
        FROM sessions s WHERE s.ended_at >= ? AND s.started_at <= ? {flt} ORDER BY s.ended_at DESC LIMIT 200""", (since, until) + par)


def turns(session: str) -> list[dict]:
    return _rows("""
        SELECT t.id, t.session, t.started_at, t.ended_at, t.question, t.n_steps, t.status,
               (SELECT COUNT(DISTINCT placeholder) FROM detections r WHERE r.turn=t.id) AS n_entities,
               (SELECT COUNT(DISTINCT placeholder) FROM detections r WHERE r.turn=t.id AND r.is_new=1) AS n_new
        FROM turns t WHERE t.session=? ORDER BY t.id DESC""", (session,))


def turn(id: int, value_of) -> dict | None:
    r = _rows("SELECT id, session, started_at, ended_at, question, n_steps, status FROM turns WHERE id=?", (id,))
    if not r:
        return None
    t = r[0]
    steps_ = _rows("SELECT id, ts, thread, model, asks, answers, masked, bodies IS NOT NULL AS has_bodies "
                   "FROM steps WHERE turn=? ORDER BY id", (id,))
    for p in steps_:
        p["masked"] = json.loads(p["masked"] or "{}")
        p["has_bodies"] = bool(p["has_bodies"])
    t["steps"] = steps_
    ent = _rows("""SELECT placeholder, type, MAX(is_new) AS is_new, COUNT(DISTINCT step) AS steps
                   FROM detections WHERE turn=? GROUP BY placeholder ORDER BY MIN(id)""", (id,))
    for e in ent:
        e["value"] = value_of(e["placeholder"], t["session"])
        e["new"] = bool(e.pop("is_new"))
    t["entities"] = ent
    return t


def step(id: int) -> dict | None:
    r = _rows("SELECT id, ts, thread, model, asks, answers, masked, bodies FROM steps WHERE id=?", (id,))
    if not r:
        return None
    p = r[0]
    blob = p.pop("bodies")
    p["masked"] = json.loads(p["masked"] or "{}")
    fields = ("request_before", "request_after", "response_before", "response_after", "sse_before", "sse_after")
    bodies = json.loads(zlib.decompress(blob)) if blob else {}
    for c in fields:
        p[c] = bodies.get(c)
    if not blob:
        p["expired"] = True
    return p


def session_steps(session: str) -> list[dict]:
    """Ids of the steps of a session, in order, with their turn and whether the bodies are still stored."""
    return _rows("SELECT p.id, p.turn, p.asks, p.bodies IS NOT NULL AS has_bodies FROM steps p "
                 "WHERE p.turn IN (SELECT id FROM turns WHERE session=?) ORDER BY p.id", (session,))


def session_signature(session: str) -> tuple:
    """Changes whenever the session gets a new step or a step is closed/pruned (cache key)."""
    r = _rows("SELECT COUNT(*) AS n, MAX(p.id) AS last, SUM(p.bodies IS NOT NULL) AS bodies, "
              "SUM(LENGTH(p.answers)) AS answers FROM steps p "
              "WHERE p.turn IN (SELECT id FROM turns WHERE session=?)", (session,))[0]
    return (r["n"], r["last"], r["bodies"], r["answers"])


def detections(after: int, limit: int, only_new: bool, value_of, folder=None) -> list[dict]:
    flt, par = _in_folder(folder)
    rr = _rows(f"""SELECT id, ts, turn, session, placeholder, type, is_new FROM detections
                   WHERE id > ? {"AND is_new=1" if only_new else ""} {flt} ORDER BY id DESC LIMIT ?""",
               (after,) + par + (max(1, min(limit, 1000)),))
    for r in rr:
        r["value"] = value_of(r["placeholder"], r["session"])
        r["new"] = bool(r.pop("is_new"))
    return rr


# one piece of data = a placeholder inside its session
ITEM = "session || '/' || placeholder"


def statistics(since, until, value_of, folder=None) -> dict:
    since, until = _range(since, until)
    flt, fpar = _in_folder(folder)
    par = (since, until) + fpar
    in_period = f"turn IN (SELECT id FROM turns WHERE started_at >= ? AND started_at <= ? {flt})"
    n_turns = _rows(f"SELECT COUNT(*) AS n FROM turns WHERE started_at >= ? AND started_at <= ? {flt}", par)[0]["n"]
    n_sessions = _rows(f"SELECT COUNT(DISTINCT session) AS n FROM turns WHERE started_at >= ? AND started_at <= ? {flt}", par)[0]["n"]
    distinct = _rows(f"SELECT COUNT(DISTINCT {ITEM}) AS n FROM detections WHERE {in_period}", par)[0]["n"]
    new = _rows(f"SELECT COUNT(DISTINCT {ITEM}) AS n FROM detections WHERE is_new=1 AND {in_period}", par)[0]["n"]
    total = _rows(f"""SELECT COUNT(*) AS n FROM (SELECT DISTINCT turn, placeholder FROM detections
                      WHERE {in_period})""", par)[0]["n"]
    by_type = {r["type"]: r["n"] for r in _rows(
        f"SELECT type, COUNT(DISTINCT {ITEM}) AS n FROM detections WHERE {in_period} "
        "GROUP BY type ORDER BY n DESC", par)}
    days = {r["day"]: {"day": r["day"], "turns": r["n"], "entities": 0} for r in _rows(
        "SELECT strftime('%Y-%m-%d', started_at, 'unixepoch', 'localtime') AS day, COUNT(*) AS n "
        f"FROM turns WHERE started_at >= ? AND started_at <= ? {flt} GROUP BY day", par)}
    for r in _rows(
            f"SELECT strftime('%Y-%m-%d', ts, 'unixepoch', 'localtime') AS day, COUNT(DISTINCT {ITEM}) AS n "
            f"FROM detections WHERE {in_period} GROUP BY day", par):
        days.setdefault(r["day"], {"day": r["day"], "turns": 0, "entities": 0})["entities"] = r["n"]
    # most frequent data: the same person has a different placeholder in every conversation,
    # so we group by real value. Values already deleted from the correspondence table
    # are left out: without the value we no longer know who they belonged to.
    groups: dict = {}
    for r in _rows(f"""SELECT session, placeholder, type, COUNT(DISTINCT turn) AS turns FROM detections
                       WHERE {in_period} GROUP BY session, placeholder""", par):
        value = value_of(r["placeholder"], r["session"])
        if value is None:
            continue
        g = groups.setdefault((r["type"], value), {"value": value, "type": r["type"], "conversations": 0,
                                                    "turns": 0, "placeholders": []})
        g["conversations"] += 1
        g["turns"] += r["turns"]
        g["placeholders"].append(r["placeholder"])
    top = sorted(groups.values(), key=lambda g: (-g["conversations"], -g["turns"], g["value"]))[:10]
    return {"sessions": n_sessions, "turns": n_turns, "distinct_entities": distinct, "new": new,
            "avg_per_turn": round(total / n_turns, 2) if n_turns else 0,
            "by_type": by_type, "by_day": [days[g] for g in sorted(days)], "top": top}


def session_summary(session: str | None = None, folder: str | None = None) -> dict | None:
    """Summary of the last session (or of the given one; with folder: the last one of that folder)."""
    if session is None:
        flt, par = _in_folder(folder, "id")
        r = _rows(f"SELECT id FROM sessions WHERE 1=1 {flt} ORDER BY ended_at DESC LIMIT 1", par)
        if not r:
            return None
        session = r[0]["id"]
    s = _rows("SELECT id, folder, started_at, ended_at FROM sessions WHERE id=?", (session,))
    if not s:
        return None
    out = s[0]
    turn_rows = _rows("SELECT id, started_at, ended_at, question, n_steps, status FROM turns WHERE session=? ORDER BY id", (session,))
    step_rows = _rows("""SELECT p.id, p.turn, p.ts, p.asks, p.answers, p.duration_ms, p.scan_ms, p.engine, p.tools, p.tokens_in, p.tokens_out,
                         (SELECT COUNT(DISTINCT placeholder) FROM detections r WHERE r.step=p.id) AS n_detections
                         FROM steps p WHERE p.turn IN (SELECT id FROM turns WHERE session=?) ORDER BY p.id""", (session,))
    tools: dict = {}
    scan, engines, per_turn = [], {}, {}
    for p in step_rows:
        try:
            names = json.loads(p.pop("tools") or "[]")
        except ValueError:
            names = []
        if not names:  # earlier files: the names are derived from the "Read + text" description
            names = [x.strip() for x in (p["answers"] or "").split("+") if x.strip() not in ("", "-", "...", "text")]
        p["tools"] = names
        for n in names:
            tools[n] = tools.get(n, 0) + 1
        if p["scan_ms"] is not None:
            scan.append(p["scan_ms"])
            engines[p["engine"] or "?"] = engines.get(p["engine"] or "?", 0) + 1
        t = per_turn.setdefault(p["turn"], {"duration_ms": 0, "steps": 0})
        t["duration_ms"] += p["duration_ms"] or 0
        t["steps"] += 1
    by_type: dict = {}
    for r in _rows("SELECT DISTINCT placeholder FROM detections WHERE session=?", (session,)):
        base = r["placeholder"].rsplit("_", 1)[0]  # PERSON_3 -> PERSON
        by_type[base] = by_type.get(base, 0) + 1
    types = sorted(({"type": k, "n": v} for k, v in by_type.items()), key=lambda x: (-x["n"], x["type"]))
    # the same counts for every question: the panel shows them when you pick one
    types_per_turn: dict = {}
    for r in _rows("SELECT DISTINCT turn, placeholder FROM detections WHERE session=?", (session,)):
        d = types_per_turn.setdefault(r["turn"], {})
        base = r["placeholder"].rsplit("_", 1)[0]
        d[base] = d.get(base, 0) + 1
    for t in turn_rows:
        t["duration_ms"] = per_turn.get(t["id"], {}).get("duration_ms", 0)
        d = types_per_turn.get(t["id"], {})
        t["detections_by_type"] = sorted(({"type": k, "n": v} for k, v in d.items()), key=lambda x: (-x["n"], x["type"]))
        t["n_detections"] = sum(d.values())
    out.update({
        "n_turns": len(turn_rows), "n_steps": len(step_rows),
        "n_tools": sum(tools.values()),
        "tools": sorted(({"name": k, "times": v} for k, v in tools.items()), key=lambda x: (-x["times"], x["name"])),
        "n_detections": sum(t["n"] for t in types),
        "detections_by_type": types,
        "turns": turn_rows,
        "response_time_ms": sum(p["duration_ms"] or 0 for p in step_rows),
        "tokens_in": sum(p["tokens_in"] or 0 for p in step_rows),
        "tokens_out": sum(p["tokens_out"] or 0 for p in step_rows),
        "scan": {"total_ms": sum(scan), "avg_ms": round(sum(scan) / len(scan)) if scan else None,
                 "steps": len(scan), "engines": engines},
        "steps": step_rows,
    })
    return out
