"""Archivio del gateway: sessioni, turni, passi e rilevamenti in un file SQLite.

- Sessione = una chat di Claude Code. Turno = una domanda dell'utente con tutta la risposta
  (anche i giri con gli strumenti). Passo = una chiamata a Anthropic. Rilevamento = un dato
  personale comparso in un passo.
- Le statistiche restano per sempre; i corpi completi delle richieste (compressi) si tengono
  solo per qualche giorno (config "conserva_giorni").
- Il valore vero di un dato NON e' qui dentro: si legge dal vault della sessione quando serve
  (funzione valore_di(segnaposto, sessione)). Se il vault viene azzerato restano segnaposto e tipo.
- Ogni sessione ha i suoi segnaposti: PERSONA_1 di due sessioni sono (di solito) due persone
  diverse, quindi i conteggi usano la coppia sessione + segnaposto.
- Solo libreria standard.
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
_versione = int(time.time())  # parte da un numero nuovo a ogni avvio: il pannello ricarica sempre

SCHEMA = """
CREATE TABLE IF NOT EXISTS sessioni(id TEXT PRIMARY KEY, cartella TEXT, inizio REAL, fine REAL);
CREATE TABLE IF NOT EXISTS turni(id INTEGER PRIMARY KEY, sessione TEXT, inizio REAL, fine REAL,
    domanda TEXT, n_passi INT, stato TEXT);
CREATE TABLE IF NOT EXISTS passi(id INTEGER PRIMARY KEY, turno INT, ora REAL, thread TEXT, modello TEXT,
    chiede TEXT, risponde TEXT, mascherati TEXT, corpi BLOB);
CREATE TABLE IF NOT EXISTS rilevamenti(id INTEGER PRIMARY KEY, ora REAL, passo INT, turno INT, sessione TEXT,
    segnaposto TEXT, tipo TEXT, nuova INT);
CREATE INDEX IF NOT EXISTS i_turni_sessione ON turni(sessione);
CREATE INDEX IF NOT EXISTS i_turni_inizio ON turni(inizio);
CREATE INDEX IF NOT EXISTS i_passi_turno ON passi(turno);
CREATE INDEX IF NOT EXISTS i_passi_ora ON passi(ora);
CREATE INDEX IF NOT EXISTS i_ril_turno ON rilevamenti(turno);
CREATE INDEX IF NOT EXISTS i_ril_sessione ON rilevamenti(sessione);
"""


def apri(percorso: Path, conserva_giorni: int = 7):
    """Apre (o crea) l'archivio e toglie i corpi scaduti."""
    global _db
    percorso.parent.mkdir(parents=True, exist_ok=True)
    _db = sqlite3.connect(str(percorso), check_same_thread=False)
    _db.row_factory = sqlite3.Row
    _db.execute("PRAGMA journal_mode=WAL")
    _db.execute("PRAGMA synchronous=NORMAL")
    _db.executescript(SCHEMA)
    for colonna in ("durata_ms INT", "scan_ms INT", "motore TEXT", "strumenti TEXT", "token_in INT", "token_out INT"):  # archivi vecchi: si aggiungono
        try:
            _db.execute(f"ALTER TABLE passi ADD COLUMN {colonna}")
        except sqlite3.OperationalError:
            pass  # c'e' gia'
    # turni rimasti "in corso" da un avvio precedente: sono stati interrotti
    _db.execute("UPDATE turni SET stato='errore' WHERE stato='in corso'")
    _db.commit()
    pulisci(conserva_giorni)


def versione() -> int:
    return _versione


def _scritto():
    global _versione
    _versione += 1


def pulisci(conserva_giorni: int):
    """Toglie i corpi dei passi piu' vecchi di conserva_giorni (le statistiche restano)."""
    limite = time.time() - max(1, int(conserva_giorni)) * 86400
    with _lock:
        c = _db.execute("UPDATE passi SET corpi=NULL WHERE corpi IS NOT NULL AND ora < ?", (limite,))
        _db.commit()
        if c.rowcount:
            _scritto()


def azzera():
    """Svuota tutto lo storico."""
    with _lock:
        for t in ("rilevamenti", "passi", "turni", "sessioni"):
            _db.execute(f"DELETE FROM {t}")
        _db.commit()
        _db.execute("VACUUM")
        _scritto()


# ---------------------------------------------------------------- scrittura

def nuovo_passo(sessione: str, cartella: str, domanda: str, chiede: str, thread: str, modello: str,
                mascherati: dict, entita: list[tuple[str, str, bool]],
                scan_ms: int | None = None, motore: str = "") -> tuple[int, int]:
    """Registra un passo (con il turno e i rilevamenti). entita = [(segnaposto, tipo, nuova)].
    Ritorna (id passo, id turno)."""
    sessione = sessione or "senza-id"
    ora = time.time()
    with _lock:
        _db.execute("INSERT OR IGNORE INTO sessioni(id, cartella, inizio, fine) VALUES(?,?,?,?)",
                    (sessione, cartella or "", ora, ora))
        _db.execute("UPDATE sessioni SET fine=?, cartella=CASE WHEN ?<>'' THEN ? ELSE cartella END WHERE id=?",
                    (ora, cartella or "", cartella or "", sessione))
        turno = None
        if chiede != "messaggio dell'utente":  # risultato di uno strumento: va nell'ultimo turno
            r = _db.execute("SELECT id FROM turni WHERE sessione=? ORDER BY id DESC LIMIT 1", (sessione,)).fetchone()
            turno = r["id"] if r else None
        if turno is None:
            turno = _db.execute("INSERT INTO turni(sessione, inizio, fine, domanda, n_passi, stato) "
                                "VALUES(?,?,?,?,0,'in corso')", (sessione, ora, ora, (domanda or "")[:300])).lastrowid
        else:
            _db.execute("UPDATE turni SET stato='in corso' WHERE id=?", (turno,))
        _db.execute("UPDATE turni SET n_passi=n_passi+1, fine=? WHERE id=?", (ora, turno))
        passo = _db.execute("INSERT INTO passi(turno, ora, thread, modello, chiede, risponde, mascherati, scan_ms, motore) "
                            "VALUES(?,?,?,?,?,?,?,?,?)",
                            (turno, ora, thread, modello, chiede, "...", json.dumps(mascherati),
                             scan_ms, motore)).lastrowid
        _db.executemany("INSERT INTO rilevamenti(ora, passo, turno, sessione, segnaposto, tipo, nuova) "
                        "VALUES(?,?,?,?,?,?,?)",
                        [(ora, passo, turno, sessione, s, t, 1 if n else 0) for s, t, n in entita])
        _db.commit()
        _scritto()
    return passo, turno


def chiudi_passo(passo: int, turno: int, risponde: str, corpi: dict | None, stato: str,
                 durata_ms: int | None = None, strumenti: list | None = None,
                 token_in: int | None = None, token_out: int | None = None):
    """Completa un passo con la risposta. stato: "finito" | "in corso" (il turno continua) | "errore"."""
    blob = zlib.compress(json.dumps(corpi, ensure_ascii=False).encode(), 6) if corpi else None
    ora = time.time()
    with _lock:
        _db.execute("UPDATE passi SET risponde=?, corpi=?, durata_ms=?, strumenti=?, token_in=?, token_out=? WHERE id=?",
                    (risponde, blob, durata_ms, json.dumps(strumenti or []), token_in, token_out, passo))
        _db.execute("UPDATE turni SET stato=?, fine=? WHERE id=?", (stato, ora, turno))
        _db.execute("UPDATE sessioni SET fine=? WHERE id=(SELECT sessione FROM turni WHERE id=?)", (ora, turno))
        _db.commit()
        _scritto()


# ---------------------------------------------------------------- lettura

def _righe(sql: str, par=()):
    with _lock:
        return [dict(r) for r in _db.execute(sql, par).fetchall()]


def _intervallo(da, a):
    return (da if da is not None else 0), (a if a is not None else 4e12)


def _di_cartella(cartella, colonna="sessione"):
    """Frammento SQL (+ parametri) per limitare a una cartella: None = tutte."""
    if cartella is None or cartella == "":
        return "", ()
    return f" AND {colonna} IN (SELECT id FROM sessioni WHERE cartella=?)", (cartella,)


def cartelle_viste() -> list[dict]:
    """Le cartelle che compaiono nello storico, con numero di sessioni e ultima attivita'."""
    return _righe("SELECT cartella, COUNT(*) AS sessioni, MAX(fine) AS fine FROM sessioni "
                  "GROUP BY cartella ORDER BY fine DESC")


def sessioni(da=None, a=None, cartella=None) -> list[dict]:
    da, a = _intervallo(da, a)
    filtro, par = _di_cartella(cartella, "s.id")
    return _righe(f"""
        SELECT s.id, s.cartella, s.inizio, s.fine,
               (SELECT COUNT(*) FROM turni t WHERE t.sessione=s.id) AS n_turni,
               (SELECT COUNT(DISTINCT segnaposto) FROM rilevamenti r WHERE r.sessione=s.id) AS n_entita
        FROM sessioni s WHERE s.fine >= ? AND s.inizio <= ? {filtro} ORDER BY s.fine DESC LIMIT 200""", (da, a) + par)


def turni(sessione: str) -> list[dict]:
    return _righe("""
        SELECT t.id, t.sessione, t.inizio, t.fine, t.domanda, t.n_passi, t.stato,
               (SELECT COUNT(DISTINCT segnaposto) FROM rilevamenti r WHERE r.turno=t.id) AS n_entita,
               (SELECT COUNT(DISTINCT segnaposto) FROM rilevamenti r WHERE r.turno=t.id AND r.nuova=1) AS n_nuove
        FROM turni t WHERE t.sessione=? ORDER BY t.id DESC""", (sessione,))


def turno(id: int, valore_di) -> dict | None:
    r = _righe("SELECT id, sessione, inizio, fine, domanda, n_passi, stato FROM turni WHERE id=?", (id,))
    if not r:
        return None
    t = r[0]
    passi = _righe("SELECT id, ora, thread, modello, chiede, risponde, mascherati, corpi IS NOT NULL AS ha_corpi "
                   "FROM passi WHERE turno=? ORDER BY id", (id,))
    for p in passi:
        p["mascherati"] = json.loads(p["mascherati"] or "{}")
        p["ha_corpi"] = bool(p["ha_corpi"])
    t["passi"] = passi
    ent = _righe("""SELECT segnaposto, tipo, MAX(nuova) AS nuova, COUNT(DISTINCT passo) AS passi
                    FROM rilevamenti WHERE turno=? GROUP BY segnaposto ORDER BY MIN(id)""", (id,))
    for e in ent:
        e["valore"] = valore_di(e["segnaposto"], t["sessione"])
        e["nuova"] = bool(e["nuova"])
    t["entita"] = ent
    return t


def passo(id: int) -> dict | None:
    r = _righe("SELECT id, ora, thread, modello, chiede, risponde, mascherati, corpi FROM passi WHERE id=?", (id,))
    if not r:
        return None
    p = r[0]
    blob = p.pop("corpi")
    p["mascherati"] = json.loads(p["mascherati"] or "{}")
    campi = ("richiesta_prima", "richiesta_dopo", "risposta_prima", "risposta_dopo", "sse_prima", "sse_dopo")
    corpi = json.loads(zlib.decompress(blob)) if blob else {}
    for c in campi:
        p[c] = corpi.get(c)
    if not blob:
        p["scaduto"] = True
    return p


def rilevamenti(dopo: int, limite: int, solo_nuove: bool, valore_di, cartella=None) -> list[dict]:
    filtro, par = _di_cartella(cartella)
    rr = _righe(f"""SELECT id, ora, turno, sessione, segnaposto, tipo, nuova FROM rilevamenti
                    WHERE id > ? {"AND nuova=1" if solo_nuove else ""} {filtro} ORDER BY id DESC LIMIT ?""",
                (dopo,) + par + (max(1, min(limite, 1000)),))
    for r in rr:
        r["valore"] = valore_di(r["segnaposto"], r["sessione"])
        r["nuova"] = bool(r["nuova"])
    return rr


# un dato = segnaposto dentro la sua sessione
DATO = "sessione || '/' || segnaposto"


def statistiche(da, a, valore_di, cartella=None) -> dict:
    da, a = _intervallo(da, a)
    filtro, fpar = _di_cartella(cartella)
    par = (da, a) + fpar
    in_periodo = f"turno IN (SELECT id FROM turni WHERE inizio >= ? AND inizio <= ? {filtro})"
    n_turni = _righe(f"SELECT COUNT(*) AS n FROM turni WHERE inizio >= ? AND inizio <= ? {filtro}", par)[0]["n"]
    n_sess = _righe(f"SELECT COUNT(DISTINCT sessione) AS n FROM turni WHERE inizio >= ? AND inizio <= ? {filtro}", par)[0]["n"]
    distinte = _righe(f"SELECT COUNT(DISTINCT {DATO}) AS n FROM rilevamenti WHERE {in_periodo}", par)[0]["n"]
    nuove = _righe(f"SELECT COUNT(DISTINCT {DATO}) AS n FROM rilevamenti WHERE nuova=1 AND {in_periodo}", par)[0]["n"]
    somma = _righe(f"""SELECT COUNT(*) AS n FROM (SELECT DISTINCT turno, segnaposto FROM rilevamenti
                       WHERE {in_periodo})""", par)[0]["n"]
    per_tipo = {r["tipo"]: r["n"] for r in _righe(
        f"SELECT tipo, COUNT(DISTINCT {DATO}) AS n FROM rilevamenti WHERE {in_periodo} "
        "GROUP BY tipo ORDER BY n DESC", par)}
    giorni = {r["giorno"]: {"giorno": r["giorno"], "turni": r["n"], "entita": 0} for r in _righe(
        "SELECT strftime('%Y-%m-%d', inizio, 'unixepoch', 'localtime') AS giorno, COUNT(*) AS n "
        f"FROM turni WHERE inizio >= ? AND inizio <= ? {filtro} GROUP BY giorno", par)}
    for r in _righe(
            f"SELECT strftime('%Y-%m-%d', ora, 'unixepoch', 'localtime') AS giorno, COUNT(DISTINCT {DATO}) AS n "
            f"FROM rilevamenti WHERE {in_periodo} GROUP BY giorno", par):
        giorni.setdefault(r["giorno"], {"giorno": r["giorno"], "turni": 0, "entita": 0})["entita"] = r["n"]
    # dati piu' frequenti: la stessa persona ha un segnaposto diverso in ogni conversazione,
    # quindi si raggruppa per valore vero. Restano fuori i valori gia' cancellati dalla tabella
    # di corrispondenza: senza valore non si sa piu' a chi appartenevano.
    gruppi: dict = {}
    for r in _righe(f"""SELECT sessione, segnaposto, tipo, COUNT(DISTINCT turno) AS turni FROM rilevamenti
                        WHERE {in_periodo} GROUP BY sessione, segnaposto""", par):
        valore = valore_di(r["segnaposto"], r["sessione"])
        if valore is None:
            continue
        g = gruppi.setdefault((r["tipo"], valore), {"valore": valore, "tipo": r["tipo"], "conversazioni": 0,
                                                     "turni": 0, "segnaposti": []})
        g["conversazioni"] += 1
        g["turni"] += r["turni"]
        g["segnaposti"].append(r["segnaposto"])
    top = sorted(gruppi.values(), key=lambda g: (-g["conversazioni"], -g["turni"], g["valore"]))[:10]
    return {"sessioni": n_sess, "turni": n_turni, "entita_distinte": distinte, "nuove": nuove,
            "media_per_turno": round(somma / n_turni, 2) if n_turni else 0,
            "per_tipo": per_tipo, "per_giorno": [giorni[g] for g in sorted(giorni)], "top": top}


def riepilogo_sessione(sessione: str | None = None, cartella: str | None = None) -> dict | None:
    """Riepilogo dell'ultima sessione (o di quella indicata; con cartella: l'ultima di quella cartella)."""
    if sessione is None:
        filtro, par = _di_cartella(cartella, "id")
        r = _righe(f"SELECT id FROM sessioni WHERE 1=1 {filtro} ORDER BY fine DESC LIMIT 1", par)
        if not r:
            return None
        sessione = r[0]["id"]
    s = _righe("SELECT id, cartella, inizio, fine FROM sessioni WHERE id=?", (sessione,))
    if not s:
        return None
    out = s[0]
    turni_ = _righe("SELECT id, inizio, fine, domanda, n_passi, stato FROM turni WHERE sessione=? ORDER BY id", (sessione,))
    passi_ = _righe("""SELECT p.id, p.turno, p.ora, p.chiede, p.risponde, p.durata_ms, p.scan_ms, p.motore, p.strumenti, p.token_in, p.token_out,
                       (SELECT COUNT(DISTINCT segnaposto) FROM rilevamenti r WHERE r.passo=p.id) AS n_dati
                       FROM passi p WHERE p.turno IN (SELECT id FROM turni WHERE sessione=?) ORDER BY p.id""", (sessione,))
    strumenti: dict = {}
    scan, motori, per_turno = [], {}, {}
    for p in passi_:
        try:
            nomi = json.loads(p.pop("strumenti") or "[]")
        except ValueError:
            nomi = []
        if not nomi:  # archivi precedenti: i nomi si ricavano dalla descrizione "Read + testo"
            nomi = [x.strip() for x in (p["risponde"] or "").split("+") if x.strip() not in ("", "-", "...", "testo")]
        p["strumenti"] = nomi
        for n in nomi:
            strumenti[n] = strumenti.get(n, 0) + 1
        if p["scan_ms"] is not None:
            scan.append(p["scan_ms"])
            motori[p["motore"] or "?"] = motori.get(p["motore"] or "?", 0) + 1
        t = per_turno.setdefault(p["turno"], {"durata_ms": 0, "passi": 0})
        t["durata_ms"] += p["durata_ms"] or 0
        t["passi"] += 1
    per_tipo: dict = {}
    for r in _righe("SELECT DISTINCT segnaposto FROM rilevamenti WHERE sessione=?", (sessione,)):
        base = r["segnaposto"].rsplit("_", 1)[0]  # PERSONA_3 -> PERSONA
        per_tipo[base] = per_tipo.get(base, 0) + 1
    tipi = sorted(({"tipo": k, "n": v} for k, v in per_tipo.items()), key=lambda x: (-x["n"], x["tipo"]))
    # gli stessi conteggi per ogni domanda: il pannello li mostra quando ne scegli una
    tipi_turno: dict = {}
    for r in _righe("SELECT DISTINCT turno, segnaposto FROM rilevamenti WHERE sessione=?", (sessione,)):
        d = tipi_turno.setdefault(r["turno"], {})
        base = r["segnaposto"].rsplit("_", 1)[0]
        d[base] = d.get(base, 0) + 1
    for t in turni_:
        t["durata_ms"] = per_turno.get(t["id"], {}).get("durata_ms", 0)
        d = tipi_turno.get(t["id"], {})
        t["dati_per_tipo"] = sorted(({"tipo": k, "n": v} for k, v in d.items()), key=lambda x: (-x["n"], x["tipo"]))
        t["n_dati"] = sum(d.values())
    out.update({
        "n_turni": len(turni_), "n_passi": len(passi_),
        "n_strumenti": sum(strumenti.values()),
        "strumenti": sorted(({"nome": k, "volte": v} for k, v in strumenti.items()), key=lambda x: (-x["volte"], x["nome"])),
        "n_dati": sum(t["n"] for t in tipi),
        "dati_per_tipo": tipi,
        "turni": turni_,
        "tempo_risposte_ms": sum(p["durata_ms"] or 0 for p in passi_),
        "token_in": sum(p["token_in"] or 0 for p in passi_),
        "token_out": sum(p["token_out"] or 0 for p in passi_),
        "scansione": {"totale_ms": sum(scan), "medio_ms": round(sum(scan) / len(scan)) if scan else None,
                      "passi": len(scan), "motori": motori},
        "passi": passi_,
    })
    return out
