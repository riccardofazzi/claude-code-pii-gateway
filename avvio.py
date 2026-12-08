"""Avvia gateway privacy + proxy per Claude Desktop. Funziona su Mac e Windows.

Porte (variabili d'ambiente): PORTA (gateway, default 8787), PORTA_PROXY (proxy, default 8788).
Ctrl+C o chiusura della finestra fermano tutto.
"""
import json
import os
import signal
import subprocess
import sys
import time
import webbrowser
from pathlib import Path

import configurazione

QUI = Path(__file__).resolve().parent
DATI = QUI / "dati"
PORTA = int(os.environ.get("PORTA", "8787"))
PORTA_PROXY = int(os.environ.get("PORTA_PROXY", "8788"))
WINDOWS = os.name == "nt"
CERT = Path.home() / ".mitmproxy" / "mitmproxy-ca-cert.pem"

figli: list[subprocess.Popen] = []
log_aperti = []


def lancia(nome: str, comando: list[str]) -> subprocess.Popen:
    log = open(DATI / f"{nome}.log", "w", encoding="utf-8")
    log_aperti.append(log)
    extra = {}
    if WINDOWS:
        extra["creationflags"] = subprocess.CREATE_NEW_PROCESS_GROUP
    else:
        extra["start_new_session"] = True  # gruppo proprio: lo fermiamo per intero
    p = subprocess.Popen(comando, cwd=QUI, stdout=log, stderr=subprocess.STDOUT,
                         stdin=subprocess.DEVNULL, **extra)
    figli.append(p)
    return p


def ferma_tutto(*_args) -> None:
    for p in figli:
        if p.poll() is not None:
            continue
        try:
            if WINDOWS:
                subprocess.run(["taskkill", "/T", "/F", "/PID", str(p.pid)],
                               capture_output=True, check=False)
            else:
                os.killpg(p.pid, signal.SIGTERM)
        except (ProcessLookupError, PermissionError, OSError):
            pass
    scadenza = time.time() + 5
    for p in figli:
        try:
            p.wait(timeout=max(0.1, scadenza - time.time()))
        except subprocess.TimeoutExpired:
            try:
                if WINDOWS:
                    p.kill()
                else:
                    os.killpg(p.pid, signal.SIGKILL)
            except OSError:
                pass
    for log in log_aperti:
        log.close()


def esci(*_args) -> None:
    ferma_tutto()
    avviso_alla_chiusura()
    os._exit(0)


def impostazioni_per_claude() -> dict:
    cert = str(CERT)  # su Windows ha gia' le barre rovesciate corrette
    return {"env": {"HTTPS_PROXY": f"http://127.0.0.1:{PORTA_PROXY}",
                    "NODE_EXTRA_CA_CERTS": cert}}


def avviso_alla_chiusura() -> None:
    """Se Claude Code e' configurato per passare da qui, avvisa che senza gateway non risponde."""
    try:
        cfg = json.loads((QUI / "config.json").read_text(encoding="utf-8"))
        cartelle = list(cfg.get("cartelle_claude", []))
        if cfg.get("cartella_claude"):  # vecchio formato, prima della migrazione
            cartelle.append(cfg["cartella_claude"])
        tutti = [configurazione.stato("utente", "", PORTA_PROXY)] + [configurazione.stato("cartella", c, PORTA_PROXY) for c in cartelle]
        attivi = [st for st in tutti if st["configurato"]]
    except Exception:
        return
    if not attivi:
        return
    print()
    print("  ATTENZIONE: Claude Code e' ancora configurato per passare dal gateway.")
    print("  Ora il gateway e' spento, quindi Claude Code NON RISPONDERA' finche' non risolvi:")
    print("    - riaccendi il gateway (doppio clic su 'Avvia gateway'), oppure")
    print("    - riaccendilo e usa il pulsante 'Disattiva' nel pannello, oppure")
    print("    - togli a mano le righe HTTPS_PROXY e NODE_EXTRA_CA_CERTS da:")
    for st in attivi:
        print(f"        {st['file']}")
    print()


def main() -> int:
    sys.stdout.reconfigure(line_buffering=True)
    DATI.mkdir(exist_ok=True)
    env = os.environ.copy()
    env["PORTA"] = str(PORTA)
    env["PORTA_PROXY"] = str(PORTA_PROXY)  # il gateway la usa per sapere se Claude Code e' configurato
    os.environ.update(env)

    # chiusura pulita: Ctrl+C, terminazione, chiusura finestra
    signal.signal(signal.SIGINT, esci)
    signal.signal(signal.SIGTERM, esci)
    if WINDOWS:
        signal.signal(signal.SIGBREAK, esci)
        try:
            import ctypes
            from ctypes import wintypes

            gestore_tipo = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.DWORD)

            def gestore(_evento):  # CTRL_CLOSE_EVENT, logoff, shutdown
                ferma_tutto()
                return False

            globals()["_gestore"] = gestore_tipo(gestore)  # tenerlo vivo
            ctypes.windll.kernel32.SetConsoleCtrlHandler(globals()["_gestore"], True)
        except Exception:
            pass
    else:
        signal.signal(signal.SIGHUP, esci)

    print("Avvio il gateway (la prima volta carica il modello italiano, ci vuole qualche secondo)...")
    gateway = lancia("gateway", [sys.executable, "-u", "gateway.py"])
    proxy = lancia("proxy", [
        sys.executable, "-c", "from mitmproxy.tools.main import mitmdump; mitmdump()",
        "--listen-host", "127.0.0.1", "-p", str(PORTA_PROXY),
        "--allow-hosts", r"^api\.anthropic\.com(:443)?$",
        "-s", "dirotta.py", "--set", "flow_detail=0",
    ])

    # aspetta certificato (creato da mitmproxy al primo avvio)
    for _ in range(120):
        if CERT.exists() or proxy.poll() is not None:
            break
        time.sleep(0.5)

    impostazioni = impostazioni_per_claude()
    (DATI / "impostazioni-per-claude.json").write_text(
        json.dumps(impostazioni, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")

    url = f"http://localhost:{PORTA}/pannello"
    print()
    print(f"  Pannello:  {url}")
    print(f"  Gateway:   porta {PORTA}    Proxy per Claude Desktop: porta {PORTA_PROXY}")
    print()
    print("  Per usarlo con Claude Code segui la finestra di configurazione che si apre nel pannello")
    print("  (le righe da aggiungere sono anche in " + str(DATI / "impostazioni-per-claude.json") + ").")
    print("  Poi apri una NUOVA sessione di Claude Code.")
    print("  Per fermare tutto: Ctrl+C o chiudi questa finestra.")
    print()

    # apri il browser quando il gateway risponde
    import urllib.request
    for _ in range(240):
        if gateway.poll() is not None:
            break
        try:
            urllib.request.urlopen(f"http://127.0.0.1:{PORTA}/pannello", timeout=1).close()
            if not os.environ.get("NO_BROWSER"):
                webbrowser.open(url)
            break
        except Exception:
            time.sleep(0.5)

    # resta in attesa; se un figlio muore, ferma tutto
    try:
        while True:
            for nome, p in (("gateway", gateway), ("proxy", proxy)):
                if p.poll() is not None:
                    print(f"Il {nome} si e' fermato (vedi dati/{nome}.log). Fermo tutto.")
                    ferma_tutto()
                    avviso_alla_chiusura()
                    return 1
            time.sleep(1)
    finally:
        ferma_tutto()


if __name__ == "__main__":
    sys.exit(main())
