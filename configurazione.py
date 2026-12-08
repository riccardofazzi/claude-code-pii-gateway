"""Configurazione guidata di Claude Code: aggiunge/toglie le due righe del proxy nel file settings.

Solo libreria standard. Funziona su Mac, Windows e Linux.
Ambiti: "utente" = ~/.claude/settings.json (tutte le cartelle; rispetta CLAUDE_CONFIG_DIR),
        "cartella" = <cartella>/.claude/settings.local.json (solo quella cartella; se ne possono collegare
        quante si vuole, ognuna e' indipendente).
Un file con JSON non valido non viene mai sovrascritto.
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import time
from pathlib import Path

DATI = Path(__file__).resolve().parent / "dati"
BACKUP = DATI / "backup-settings"
CHIAVI = ("HTTPS_PROXY", "NODE_EXTRA_CA_CERTS")


class ErroreConfigurazione(Exception):
    """Messaggio in italiano semplice, pronto da mostrare."""


def certificato() -> Path:
    return Path.home() / ".mitmproxy" / "mitmproxy-ca-cert.pem"


def valori_attesi(porta_proxy: int) -> dict:
    return {"HTTPS_PROXY": f"http://127.0.0.1:{porta_proxy}",
            "NODE_EXTRA_CA_CERTS": str(certificato())}  # su Windows ha gia' le barre giuste


def percorso_cartella(cartella: str) -> Path:
    """Cartella del progetto: percorso assoluto (la ~ si espande) di una cartella che esiste."""
    testo = (cartella or "").strip().strip("\"'\u201c\u201d\u2018\u2019").strip()   # virgolette di "Copia come percorso"
    if not testo:
        raise ErroreConfigurazione("Scrivi il percorso della cartella del progetto.")
    base = Path(testo).expanduser()
    if not base.is_absolute():
        raise ErroreConfigurazione(f"Il percorso deve essere completo (per esempio /Users/mario/progetto), non '{testo}'.")
    if not base.is_dir():
        raise ErroreConfigurazione(f"La cartella {base} non esiste.")
    return base


def normalizza_cartella(cartella: str) -> str:
    return str(percorso_cartella(cartella))


def file_settings(ambito: str, cartella: str = "") -> Path:
    if ambito == "cartella":
        return percorso_cartella(cartella) / ".claude" / "settings.local.json"
    config = os.environ.get("CLAUDE_CONFIG_DIR", "").strip()
    base = Path(config).expanduser() if config else Path.home() / ".claude"
    return base / "settings.json"


def _leggi(path: Path):
    """(json_valido, contenuto). File assente = valido e vuoto."""
    if not path.exists():
        return True, {}
    try:
        testo = path.read_text(encoding="utf-8-sig")
        dati = json.loads(testo) if testo.strip() else {}
    except (OSError, ValueError):
        return False, {}
    return isinstance(dati, dict), dati if isinstance(dati, dict) else {}


def stato(ambito: str, cartella: str = "", porta_proxy: int = 8788) -> dict:
    attesi = valori_attesi(porta_proxy)
    risultato = {"ambito": ambito, "cartella": cartella, "file": "", "esiste": False, "json_valido": True,
                 "attesi": attesi, "attuali": {}, "certificato_esiste": certificato().exists(),
                 "configurato": False, "problemi": []}
    try:
        path = file_settings(ambito, cartella)
    except ErroreConfigurazione as e:
        risultato["problemi"].append(str(e))
        return risultato
    risultato["file"] = str(path)
    risultato["esiste"] = path.exists()
    valido, dati = _leggi(path)
    risultato["json_valido"] = valido
    env = dati.get("env") if isinstance(dati.get("env"), dict) else {}
    risultato["attuali"] = {k: env[k] for k in CHIAVI if k in env}
    problemi = risultato["problemi"]
    if not valido:
        problemi.append("Il file esiste ma non e' un JSON valido: correggilo a mano, non lo tocco.")
    else:
        for k in CHIAVI:
            if k not in env:
                problemi.append(f"Manca la riga {k}.")
            elif env[k] != attesi[k]:
                problemi.append(f"La riga {k} ha un valore diverso da quello atteso.")
    if not risultato["certificato_esiste"]:
        problemi.append("Il certificato non c'e' ancora: si crea al primo avvio del gateway, aspetta qualche secondo.")
    risultato["configurato"] = valido and all(env.get(k) == attesi[k] for k in CHIAVI)
    return risultato


def stato_complessivo(ambito: str, cartelle: list, porta_proxy: int = 8788) -> dict:
    """Stato del collegamento: il globale (tutte le cartelle) e ogni cartella collegata, ciascuno a se'."""
    globale = stato("utente", "", porta_proxy)
    per_cartella = [stato("cartella", c, porta_proxy) for c in cartelle]
    tutti = [globale] + per_cartella
    return {"ambito": ambito, "globale": globale, "cartelle": per_cartella,
            "attesi": globale["attesi"], "certificato_esiste": globale["certificato_esiste"],
            "configurato": any(st["configurato"] for st in tutti),
            "ovunque": globale["configurato"],
            "problemi": []}


def _copia_di_riserva(path: Path) -> str:
    if not path.exists():
        return ""
    BACKUP.mkdir(parents=True, exist_ok=True)
    nome = f"{path.stem}-{time.strftime('%Y%m%d-%H%M%S')}.json"
    destinazione = BACKUP / nome
    n = 1
    while destinazione.exists():  # due copie nello stesso secondo: non si sovrascrivono
        n += 1
        destinazione = BACKUP / f"{path.stem}-{time.strftime('%Y%m%d-%H%M%S')}-{n}.json"
    destinazione.write_bytes(path.read_bytes())
    return str(destinazione)


def _scrivi(path: Path, dati: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(dati, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")


def _da_modificare(ambito: str, cartella: str):
    path = file_settings(ambito, cartella)
    valido, dati = _leggi(path)
    if not valido:
        raise ErroreConfigurazione(
            f"Il file {path} non e' un JSON valido. Non lo modifico per non rovinarlo: correggilo a mano e riprova.")
    return path, dati


def applica(ambito: str, cartella: str = "", porta_proxy: int = 8788) -> dict:
    path, dati = _da_modificare(ambito, cartella)
    copia = _copia_di_riserva(path)
    env = dati.get("env") if isinstance(dati.get("env"), dict) else {}
    env.update(valori_attesi(porta_proxy))
    dati["env"] = env
    _scrivi(path, dati)
    return {"ok": True, "file": str(path), "copia": copia}


def rimuovi(ambito: str, cartella: str = "", porta_proxy: int = 8788) -> dict:
    path, dati = _da_modificare(ambito, cartella)
    if not path.exists():
        return {"ok": True, "file": str(path), "copia": "", "tolte": []}
    copia = _copia_di_riserva(path)
    attesi = valori_attesi(porta_proxy)
    env = dati.get("env") if isinstance(dati.get("env"), dict) else {}
    tolte = [k for k in CHIAVI if env.get(k) == attesi[k]]  # solo se sono i nostri valori
    for k in tolte:
        del env[k]
    if "env" in dati and not env:
        del dati["env"]
    if tolte:
        _scrivi(path, dati)
    return {"ok": True, "file": str(path), "copia": copia, "tolte": tolte}


def comando_apertura(path: Path) -> list[str] | None:
    """Comando per aprire il file nell'editor di sistema (None su Windows: si usa os.startfile)."""
    if sys.platform == "darwin":
        return ["open", "-t", str(path)]
    if os.name == "nt":
        return None
    return ["xdg-open", str(path)]


def apri(ambito: str, cartella: str = "") -> dict:
    path = file_settings(ambito, cartella)
    if not path.exists():
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("{}\n", encoding="utf-8")
    comando = comando_apertura(path)
    try:
        if comando:
            subprocess.Popen(comando, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        else:
            try:
                os.startfile(str(path))  # type: ignore[attr-defined]
            except OSError:  # nessun programma associato ai .json
                subprocess.Popen(["notepad.exe", str(path)])
    except OSError as e:
        raise ErroreConfigurazione(f"Non riesco ad aprire il file: aprilo a mano ({path}). {e}")
    return {"ok": True, "file": str(path)}
