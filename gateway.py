"""Gateway privacy per Claude Code (prototipo).

Sta tra Claude Code e Anthropic: nelle richieste sostituisce i dati personali
con segnaposti (PERSONA_1, EMAIL_2, ...), nelle risposte rimette i valori veri.
Pannello di controllo su http://localhost:8787/pannello

Avvio:  .venv/bin/python gateway.py
Chiave: se la variabile UPSTREAM_API_KEY e' impostata, il gateway usa quella chiave
        verso Anthropic (serve per Claude Desktop). Altrimenti inoltra le credenziali
        che arrivano dal client (login dell'abbonamento della CLI).
"""

from __future__ import annotations

import asyncio
import hashlib
import itertools
import json
import os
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

import archivio
import configurazione

QUI = Path(__file__).parent
FILE_CONFIG = QUI / "config.json"
DATI = QUI / "dati"  # vault e archivio: restano solo sul tuo computer
FILE_VAULT = DATI / "vault.json"  # contiene i dati veri
FILE_ARCHIVIO = DATI / "archivio.db"
UPSTREAM = os.environ.get("UPSTREAM_URL", "https://api.anthropic.com")
UPSTREAM_KEY = os.environ.get("UPSTREAM_API_KEY", "").strip()
PORTA = int(os.environ.get("PORTA", "8787"))
PORTA_PROXY = int(os.environ.get("PORTA_PROXY", "8788"))  # la passa avvio.py

# Nome del segnaposto per ogni tipo di entita' di Presidio
ETICHETTE = {
    "PERSON": ("PERSONA", "Nomi e cognomi di persone"),
    "LOCATION": ("LUOGO", "Citta', indirizzi, paesi"),
    "ORGANIZATION": ("AZIENDA", "Nomi di aziende ed enti"),
    "EMAIL_ADDRESS": ("EMAIL", "Indirizzi email"),
    "PHONE_NUMBER": ("TELEFONO", "Numeri di telefono"),
    "IT_FISCAL_CODE": ("CODICE_FISCALE", "Codice fiscale italiano"),
    "IT_VAT_CODE": ("PARTITA_IVA", "Partita IVA italiana"),
    "IBAN_CODE": ("IBAN", "Coordinate bancarie IBAN"),
    "CREDIT_CARD": ("CARTA", "Numeri di carta di credito"),
    "IT_IDENTITY_CARD": ("CARTA_IDENTITA", "Carta d'identita'"),
    "IT_PASSPORT": ("PASSAPORTO", "Passaporto"),
    "IT_DRIVER_LICENSE": ("PATENTE", "Patente di guida"),
    "IP_ADDRESS": ("IP", "Indirizzi IP"),
    "URL": ("URL", "Indirizzi web"),
    "DATE_TIME": ("DATA", "Date e orari"),
    # solo con il motore GLiNER (spaCy non li riconosce); spenti di default
    "DATE_OF_BIRTH": ("DATA_NASCITA", "Date di nascita (solo motore GLiNER)"),
    "HEALTH_DATA": ("DATO_SANITARIO", "Malattie, terapie, dati sanitari (solo motore GLiNER)"),
    "SECRET": ("SEGRETO", "Password, chiavi API, token (solo motore GLiNER)"),
    "CUSTOM": ("RISERVATO", "Parole della lista 'maschera sempre'"),
}
PLACEHOLDER_RE = re.compile(r"\b(" + "|".join(sorted({v[0] for v in ETICHETTE.values()}, key=len, reverse=True)) + r")_(\d+)\b")

CONFIG_DEFAULT = {
    "attivo": True,
    "entita": {
        "PERSON": True, "LOCATION": False, "ORGANIZATION": False, "EMAIL_ADDRESS": True,
        "PHONE_NUMBER": True, "IT_FISCAL_CODE": True, "IT_VAT_CODE": True, "IBAN_CODE": True,
        "CREDIT_CARD": True, "IT_IDENTITY_CARD": True, "IT_PASSPORT": True, "IT_DRIVER_LICENSE": True,
        "IP_ADDRESS": False, "URL": False, "DATE_TIME": False,
        "DATE_OF_BIRTH": False, "HEALTH_DATA": False, "SECRET": False,
    },
    # motore di riconoscimento di nomi, luoghi e aziende: "spacy" (leggero) | "gliner" (piu' preciso, piu' lento)
    "motore": "spacy",
    "soglia": 0.6,
    # parole da non mascherare mai (nomi di strumenti, prodotti, il proprio nome...)
    "mai": ["Claude", "Claude Code", "Anthropic", "Bash", "Read", "Write", "Edit", "Glob", "Grep",
            "WebFetch", "WebSearch", "Task", "Agent", "TodoWrite", "Skill", "Tools", "Sonnet", "Haiku", "Opus", "Fable",
            "However", "Respond", "Referente", "Buongiorno", "Gentile", "Ciao"],
    # parole da mascherare sempre (codici cliente, progetti riservati...)
    "sempre": [],
    "anonimizza_system": False,
    "analizza_promemoria": False,
    # per quanti giorni si tiene il contenuto completo delle richieste (le statistiche restano per sempre)
    "conserva_giorni": 7,
    # dove si scrivono le righe per Claude Code: "cartelle" = solo le cartelle dell'elenco (default),
    # "utente" = tutte le cartelle del computer (sconsigliato: ogni sessione passa dal gateway)
    "ambito_claude": "cartelle",
    "cartelle_claude": [],
}


# ---------------------------------------------------------------- configurazione

def carica_json(path: Path, default):
    if path.exists():
        try:
            return json.loads(path.read_text())
        except Exception:
            pass
    return json.loads(json.dumps(default))


config = carica_json(FILE_CONFIG, CONFIG_DEFAULT)
for k, v in CONFIG_DEFAULT.items():
    config.setdefault(k, json.loads(json.dumps(v)))
for k, v in CONFIG_DEFAULT["entita"].items():
    config["entita"].setdefault(k, v)


def _migra_cartelle() -> bool:
    """Vecchia configurazione (una sola cartella) -> elenco di cartelle."""
    cambiato = False
    vecchia = str(config.pop("cartella_claude", "") or "").strip()
    if vecchia and vecchia not in config["cartelle_claude"]:
        config["cartelle_claude"].append(vecchia)
        cambiato = True
    if config.get("ambito_claude") == "cartella":
        config["ambito_claude"] = "cartelle"
        cambiato = True
    return cambiato


def salva_config():
    FILE_CONFIG.write_text(json.dumps(config, indent=2, ensure_ascii=False))


if _migra_cartelle():
    salva_config()


# ---------------------------------------------------------------- riconoscimento (Presidio)

print("Carico il modello italiano (qualche secondo)...", flush=True)
from presidio_analyzer import AnalyzerEngine, EntityRecognizer, RecognizerRegistry, RecognizerResult  # noqa: E402
from presidio_analyzer.nlp_engine import NlpEngineProvider  # noqa: E402

# --- telefoni italiani
# Il riconoscitore di telefoni di Presidio non conosce l'Italia e da' a tutto lo stesso
# punteggio (0.4): con la soglia 0.6 non maschera nulla, con 0.4 maschera anche fatture e ordini.
# Qui ne usiamo uno nostro: cerca numeri di forma italiana e il punteggio dipende dagli indizi.
_PREFISSO_TEL = r"(?:(?:\+|00)39[\s.\-]?)?"
_SEP = r"[\s.\-]"
_RE_TEL = re.compile(
    r"(?<![\w/])(?<!\d[.,\-])"  # non nel mezzo di un'altra parola o di un numero piu' lungo
    + r"(?P<pref>(?:\+|00)39[\s.\-]?)?"
    + r"(?P<num>"
    + r"3\d{2}" + _SEP + r"?(?:\d{6,7}|\d{3}" + _SEP + r"\d{3,4})"  # cellulare: 3xx + 6-7 cifre
    + r"|0\d{1,3}" + _SEP + r"?\d{2,4}(?:" + _SEP + r"?\d{2,4})?"  # fisso: 0 + prefisso + numero
    + r")(?![\w/])(?![.\-]\d)"
)
_PAROLE_TEL = ["tel", "telefono", "cell", "cellulare", "chiamami", "chiamare", "numero", "fisso",
               "whatsapp", "recapito", "mobile", "phone"]
_PAROLE_NO_TEL = ["fattura", "ordine", "matricola", "protocollo", "pratica", "codice", "n.", "nr",
                  "importo", "cap", "iva", "iban"]
_RE_SI = re.compile(r"(?<![a-z])(" + "|".join(_PAROLE_TEL) + r")(?![a-z])", re.I)
_RE_NO = re.compile(r"(?<![a-z])(" + "|".join(re.escape(w) for w in _PAROLE_NO_TEL) + r")(?![a-z])", re.I)
_FINESTRA_PRIMA, _FINESTRA_DOPO = 25, 12  # quanti caratteri intorno al numero si guardano


class TelefoniItaliani(EntityRecognizer):
    """Cellulari (3xx) e fissi (0 + prefisso), con o senza +39 / 0039."""

    def __init__(self):
        super().__init__(supported_entities=["PHONE_NUMBER"], supported_language="it", name="TelefoniItaliani")

    def load(self):
        pass

    def analyze(self, text, entities, nlp_artifacts=None):
        risultati = []
        for m in _RE_TEL.finditer(text):
            num, pref = m.group("num"), m.group("pref")
            cifre = re.sub(r"\D", "", num)
            if not 9 <= len(cifre) <= 10 and num[0] == "3":
                continue
            if num[0] == "0" and not 6 <= len(cifre) <= 11:
                continue
            prima = text[max(0, m.start() - _FINESTRA_PRIMA):m.start()]
            dopo = text[m.end():m.end() + _FINESTRA_DOPO]
            si_prima = list(_RE_SI.finditer(prima))
            no_prima = list(_RE_NO.finditer(prima))
            # se c'e' una parola "da fattura" vicina, vince la piu' vicina al numero; il +39 la batte
            if no_prima and not pref and (not si_prima or no_prima[-1].start() > si_prima[-1].start()):
                continue
            punteggio = 0.3  # cifre nude e attaccate: troppo poco per mascherare
            if re.search(_SEP, num):
                punteggio = 0.7  # raggruppate a spazi, punti o trattini come si scrive un telefono
            if si_prima or _RE_SI.search(dopo):
                punteggio = max(punteggio, 0.9)  # parola di contesto vicina (spaCy a volte vede un luogo con 0.85)
            if pref:
                punteggio = max(punteggio, 0.95)  # prefisso internazionale
            risultati.append(RecognizerResult("PHONE_NUMBER", m.start(), m.end(), punteggio))
        return risultati


_nlp = NlpEngineProvider(nlp_configuration={
    "nlp_engine_name": "spacy",
    "models": [{"lang_code": "it", "model_name": "it_core_news_md"}],
    "ner_model_configuration": {
        "model_to_presidio_entity_mapping": {"PER": "PERSON", "LOC": "LOCATION", "ORG": "ORGANIZATION"},
        "labels_to_ignore": ["MISC"],
    },
}).create_engine()
def _nuovo_registro(con_spacy: bool) -> RecognizerRegistry:
    reg = RecognizerRegistry(supported_languages=["it"])
    reg.load_predefined_recognizers(languages=["it"], nlp_engine=_nlp)
    reg.remove_recognizer("PhoneRecognizer")  # quello di Presidio non conosce i numeri italiani
    reg.add_recognizer(TelefoniItaliani())
    if not con_spacy:
        reg.remove_recognizer("SpacyRecognizer")  # con GLiNER i nomi li trova lui
    return reg


# --- motore GLiNER2-PII (opzionale: serve `uv run --extra gliner avvio.py`)
GLINER_MODELLO = "fastino/gliner2-privacy-filter-PII-multi"
COMANDO_GLINER = "uv run --extra gliner avvio.py"
# etichetta del modello -> tipo di Presidio (le etichette libere come "organization" funzionano: il modello e' zero-shot)
MAPPA_GLINER = {
    "person": "PERSON",
    "address": "LOCATION", "street_address": "LOCATION", "city": "LOCATION",
    "state_or_region": "LOCATION", "postal_code": "LOCATION", "country": "LOCATION",
    "organization": "ORGANIZATION",
    "email": "EMAIL_ADDRESS", "phone_number": "PHONE_NUMBER",
    "date_of_birth": "DATE_OF_BIRTH",
    "medical condition": "HEALTH_DATA", "medication": "HEALTH_DATA",
    "password": "SECRET", "api_key": "SECRET", "access_token": "SECRET", "secret": "SECRET",
}
GLINER_PEZZO, GLINER_SOVRAPPOSIZIONE = 800, 150  # caratteri: il modello ha un limite di lunghezza
GLINER_SOGLIA = 0.3  # la soglia vera la applica la configurazione, qui si prende tutto cio' che e' plausibile
gliner = {"stato": "non caricato", "modello": None, "errore": "", "secondi_caricamento": None}
_gliner_tutti = False  # True: interroga tutte le etichette (serve a "Prova un testo")


def gliner_installato() -> bool:
    import importlib.util
    return importlib.util.find_spec("gliner2") is not None


def etichette_gliner(tutti: bool = False) -> list[str]:
    return [e for e, t in MAPPA_GLINER.items() if tutti or config["entita"].get(t)]


def pezzi_di_testo(testo: str, size: int = GLINER_PEZZO, sovr: int = GLINER_SOVRAPPOSIZIONE):
    """Spezza in pezzi con sovrapposizione, tagliando su uno spazio/a capo. Restituisce (inizio, pezzo)."""
    n = len(testo)
    if n <= size:
        yield 0, testo
        return
    inizio = 0
    while inizio < n:
        fine = min(n, inizio + size)
        if fine < n:
            taglio = max(testo.rfind("\n", inizio + size // 2, fine), testo.rfind(" ", inizio + size // 2, fine))
            if taglio > inizio:
                fine = taglio
        yield inizio, testo[inizio:fine]
        if fine >= n:
            return
        prossimo = max(fine - sovr, inizio + 1)
        spazio = testo.find(" ", prossimo, fine)  # riparte all'inizio di una parola
        inizio = spazio + 1 if spazio != -1 else prossimo


class GlinerRecognizer(EntityRecognizer):
    """Nomi, luoghi, aziende e altro con GLiNER2-PII. Gli offset dei pezzi si rimappano sul testo intero."""

    def __init__(self):
        super().__init__(supported_entities=sorted(set(MAPPA_GLINER.values())), supported_language="it",
                         name="Gliner2PII")

    def load(self):
        pass

    def analyze(self, text, entities, nlp_artifacts=None):
        modello = gliner["modello"]
        etichette = etichette_gliner(_gliner_tutti)
        if modello is None or not etichette:
            return []
        risultati = []
        for inizio, pezzo in pezzi_di_testo(text):
            r = modello.extract_entities(pezzo, etichette, threshold=GLINER_SOGLIA,
                                         include_confidence=True, include_spans=True)
            for etichetta, voci in (r.get("entities") or {}).items():
                tipo = MAPPA_GLINER.get(etichetta)
                for v in voci:
                    if tipo and "start" in v:
                        if etichetta == "postal_code" and v["text"].strip().isdigit() and len(v["text"].strip()) != 5:
                            continue  # matricole e numeri d'ordine a 4 cifre non sono CAP
                        risultati.append(RecognizerResult(tipo, inizio + v["start"], inizio + v["end"],
                                                          float(v.get("confidence", 0.5))))
        return risultati


def _carica_gliner():
    t0 = time.time()
    try:
        import torch
        from gliner2 import GLiNER2
        torch.set_num_threads(max(1, min(4, (os.cpu_count() or 2) // 2 or 1)))
        gliner["modello"] = GLiNER2.from_pretrained(GLINER_MODELLO)
        gliner["secondi_caricamento"] = round(time.time() - t0, 1)
        gliner["stato"] = "pronto"
        print(f"GLiNER2-PII pronto ({gliner['secondi_caricamento']} s).", flush=True)
        with _lock:  # da ora il motore attivo cambia: le analisi fatte con spaCy non valgono piu'
            dimentica_analisi()
    except Exception as e:  # noqa: BLE001
        gliner["stato"], gliner["errore"] = "errore", f"{type(e).__name__}: {e}"[:300]
        print("GLiNER2-PII: errore:", gliner["errore"], flush=True)


def richiedi_gliner():
    """Avvia (una volta) il caricamento in un thread. Finche' non e' pronto si usa spaCy."""
    if gliner["stato"] in ("caricamento", "pronto"):
        return
    if not gliner_installato():
        gliner["stato"] = "non installato"
        return
    gliner["stato"], gliner["errore"] = "caricamento", ""
    threading.Thread(target=_carica_gliner, name="carica-gliner", daemon=True).start()


def stato_gliner() -> str:
    if gliner["stato"] in ("non caricato", "non installato") and not gliner_installato():
        return "non installato"
    return gliner["stato"]


def motore_effettivo() -> str:
    return "gliner" if config.get("motore") == "gliner" and gliner["stato"] == "pronto" else "spacy"


_reg = _nuovo_registro(con_spacy=True)
analyzer = AnalyzerEngine(nlp_engine=_nlp, registry=_reg, supported_languages=["it"])
_reg_gliner = _nuovo_registro(con_spacy=False)
_reg_gliner.add_recognizer(GlinerRecognizer())
analyzer_gliner = AnalyzerEngine(nlp_engine=_nlp, registry=_reg_gliner, supported_languages=["it"])
print("Modello pronto.", flush=True)

_cache_ner: dict[tuple, list[tuple[str, str, float]]] = {}  # (testo, motore, etichette) -> [(tipo, valore, punteggio)]
_lock = threading.Lock()
_lock_ner = threading.Lock()  # il modello GLiNER non va usato da due thread insieme
tempi_motore = {"spacy": [0, 0.0], "gliner": [0, 0.0]}  # motore -> [analisi, millisecondi totali]


def trova_entita(testo: str, tutti: bool = False, cache: bool = True) -> list[tuple[str, str, float]]:
    """Tutte le entita' trovate nel testo (senza filtri: i filtri li applica la configurazione).
    tutti=True: con GLiNER interroga anche i tipi spenti. cache=False: rifa' sempre l'analisi (per misurare)."""
    global _gliner_tutti
    motore = motore_effettivo()
    chiave = (hashlib.sha1(testo.encode()).hexdigest(), motore,
              tuple(etichette_gliner(tutti)) if motore == "gliner" else ())
    if cache and chiave in _cache_ner:
        return _cache_ner[chiave]
    with _lock_ner:
        _gliner_tutti = tutti
        t0 = time.perf_counter()
        motore_analisi = analyzer_gliner if motore == "gliner" else analyzer
        # un a capo singolo (testo copiato da un PDF, righe spezzate) o uno spazio non separabile
        # si leggono come spazio: stessa lunghezza, le posizioni trovate valgono anche sul testo vero
        testo_ner = re.sub(r"(?<!\n)\n(?!\n)", " ", testo).replace("\u00a0", " ")
        risultati = motore_analisi.analyze(text=testo_ner, language="it", score_threshold=0.0)
        tempi_motore[motore][0] += 1
        tempi_motore[motore][1] += (time.perf_counter() - t0) * 1000
        _solo_noti.ms_motore = getattr(_solo_noti, "ms_motore", 0.0) + (time.perf_counter() - t0) * 1000
    # tieni gli intervalli che non si sovrappongono: prima il punteggio piu' alto, poi il piu' lungo
    risultati.sort(key=lambda r: (-r.score, -(r.end - r.start)))
    presi, occupato = [], []
    for r in risultati:
        if any(r.start < e and s < r.end for s, e in occupato):
            continue
        valore = testo[r.start:r.end].strip()
        if len(valore) < 2 or PLACEHOLDER_RE.fullmatch(valore):
            continue
        occupato.append((r.start, r.end))
        presi.append((r.entity_type, valore, round(r.score, 2)))
    if cache:
        _cache_ner[chiave] = presi
    return presi


# ---------------------------------------------------------------- vault: valore vero <-> segnaposto
# Un vault per ogni sessione di Claude Code: in una conversazione nuova i segnaposti ripartono
# da 1 e i nomi visti in altre conversazioni non contano. Si salva in dati/vault.json e si tiene
# quanto lo storico (conserva_giorni).

DATI.mkdir(exist_ok=True)
SENZA_ID = "senza-id"   # richieste senza sessione: usano il vault dell'ultima sessione vista


def _parole(valore: str) -> frozenset:
    """Le parole di un nome, per il confronto: "Marco  BELLINI" -> {marco, bellini}; "M." resta "m."."""
    return frozenset(p.strip(",;:") for p in valore.casefold().split() if p.strip(",;:"))


_INIZIALE = re.compile(r"[^\W\d_]\.?")   # "m." o "m": un'iniziale, non un nome


def _norma(v: str) -> str:
    return " ".join(v.split()).casefold()


class VaultSessione:
    """Valori veri e segnaposti di UNA sessione.
    valori: valore scritto -> {segnaposto, tipo, volte, proprio?, parola?}
      segnaposto = quello che si usa ora; proprio = il segnaposto creato per quel valore (se c'e'):
      il valore vero di un segnaposto e' chi lo ha come "proprio"."""

    def __init__(self, dati: dict | None = None):
        self.dati = dati or {"valori": {}, "contatori": {}}
        self.dati["ora"] = self.dati.get("ora") or time.time()
        self.valori: dict[str, dict] = self.dati["valori"]
        self.inverso: dict[str, str] = {v["proprio"]: k for k, v in self.valori.items() if v.get("proprio")}
        self.regex: re.Pattern | None = None
        self.mappa: dict[str, dict] = {}
        self.gia_analizzati: set[int] = set()   # testi gia' passati dal modello in questa sessione

    def _nuovo_segnaposto(self, tipo: str, valore: str) -> str:
        nome = ETICHETTE.get(tipo, (tipo, ""))[0]
        n = self.dati["contatori"].get(nome, 0) + 1
        self.dati["contatori"][nome] = n
        segnaposto = f"{nome}_{n}"
        self.inverso[segnaposto] = valore
        return segnaposto

    def _proprio(self, valore: str, info: dict) -> str:
        """Il segnaposto tutto suo di un valore; "MARIO ROSSI" usa quello di "Mario Rossi"."""
        if info.get("proprio"):
            return info["proprio"]
        n = _norma(valore)
        for k, v in self.valori.items():
            if k != valore and v["tipo"] == info["tipo"] and v.get("proprio") and _norma(k) == n:
                return v["proprio"]
        info["proprio"] = self._nuovo_segnaposto(info["tipo"], valore)
        return info["proprio"]

    def ricollega(self):
        """Regola per i nomi di persona: un nome tutto contenuto in UN solo nome piu' lungo della
        sessione ne prende il segnaposto ("Bellini" -> quello di "Marco Bellini"). Se i nomi piu'
        lunghi sono due ("Marco Bellini" e "Luca Bellini") e' ambiguo: "Bellini" resta a parte.
        Non copre le iniziali ne' i soprannomi: solo parole uguali. Un nome con un'iniziale
        ("M. Bellini") resta a parte e non conta come candidato: "M." non dice chi e'."""
        persone = [(k, v) for k, v in self.valori.items() if v["tipo"] == "PERSON"]
        parole = {k: _parole(k) for k, _ in persone}
        completi = {k for k in parole if not any(_INIZIALE.fullmatch(p) for p in parole[k])}
        # dal nome piu' lungo al piu' corto: quando tocca a un nome, quelli che lo contengono sono gia' sistemati
        for k, info in sorted(persone, key=lambda x: -len(parole[x[0]])):
            candidati = {v["segnaposto"] for f, v in persone if f in completi and parole[k] < parole[f]}
            info["segnaposto"] = candidati.pop() if len(candidati) == 1 else self._proprio(k, info)

    def registra(self, valore: str, tipo: str, nuove: list | None = None, parola: bool = False) -> bool:
        """Aggiunge un valore; True se ha creato segnaposti nuovi (annotati in `nuove`)."""
        if valore in self.valori:
            return False
        prima = set(self.inverso)
        info = {"segnaposto": "", "tipo": tipo, "volte": 0}
        if parola:
            info["parola"] = True   # pezzo di nome: si cerca solo con la maiuscola
        self.valori[valore] = info
        self.regex = None
        if tipo == "PERSON":
            self.ricollega()
        else:
            info["segnaposto"] = self._proprio(valore, info)
        creati = [s for s in self.inverso if s not in prima]
        if nuove is not None:
            nuove.extend(creati)
        # nome completo di persona: anche nome e cognome da soli ("Mario", "Rossi") si nascondono,
        # cosi' non escono quando il riconoscimento non li trova (con la regola sopra prendono
        # il segnaposto del nome completo, se e' l'unico che li contiene)
        if tipo == "PERSON" and len(valore.split()) > 1:
            mai = {m.lower() for m in config["mai"]}
            for p in valore.split():
                # solo parole fatte di lettere: "S.r.l", "S.n.c" o "2000" non sono pezzi di nome
                if (len(p) >= 3 and p[0].isupper() and re.fullmatch(r"[^\W\d_]+(?:['’][^\W\d_]+)?", p)
                        and p.casefold() not in PARTICELLE and p.casefold() not in mai):
                    # non va tra i dati "nuovi" del passo: conta solo se compare davvero nel testo
                    self.registra(p, "PERSON", None, parola=True)
        return bool(creati)

    def valori_attivi(self) -> list[str]:
        mai = {m.lower() for m in config["mai"]}
        return [k for k, v in self.valori.items()
                if (config["entita"].get(v["tipo"], False) or v["tipo"] == "CUSTOM") and k.lower() not in mai]

    def regex_valori(self) -> re.Pattern:
        if self.regex is None:
            self.mappa.clear()
            voci = {k: (self.valori[k], not self.valori[k].get("parola")) for k in self.valori_attivi()}
            for k, (v, ci) in voci.items():
                self.mappa[k.casefold() if ci else k] = v
            ordine = sorted(voci, key=len, reverse=True)
            alt = "|".join(f"(?i:{re.escape(k)})" if voci[k][1] else re.escape(k) for k in ordine)
            self.regex = re.compile(r"(?<!\w)(" + alt + r")(?!\w)") if ordine else re.compile(r"(?!x)x")
        return self.regex

    def sostituisci_noti(self, testo: str, conta: Counter | None = None) -> str:
        """Sostituisce tutti i valori gia' nel vault (passata deterministica, senza modello)."""
        def f(m):
            t = m.group(1)
            info = self.mappa.get(t) or self.mappa.get(t.casefold())
            info["volte"] += 1
            if conta is not None:
                conta[info["segnaposto"].rsplit("_", 1)[0]] += 1
            return info["segnaposto"]
        return self.regex_valori().sub(f, testo)

    def ripristina(self, testo: str) -> str:
        return PLACEHOLDER_RE.sub(lambda m: self.inverso.get(m.group(0), m.group(0)), testo)

    def ripristina_json(self, obj):
        if isinstance(obj, str):
            return self.ripristina(obj)
        if isinstance(obj, list):
            return [self.ripristina_json(x) for x in obj]
        if isinstance(obj, dict):
            return {k: (v if k in ("signature", "id", "tool_use_id") else self.ripristina_json(v)) for k, v in obj.items()}
        return obj

    def varianti(self, segnaposto: str) -> list[str]:
        """Tutti i modi di scrivere che usano questo segnaposto ("Bellini" e "Marco" per "Marco Bellini")."""
        return sorted((k for k, v in self.valori.items() if v["segnaposto"] == segnaposto), key=len, reverse=True)

    def elenco(self) -> list[dict]:
        return sorted(({"valore": k, **{c: v[c] for c in ("segnaposto", "tipo", "volte")}} for k, v in self.valori.items()),
                      key=lambda x: (x["segnaposto"].rsplit("_", 1)[0], int(x["segnaposto"].rsplit("_", 1)[1] or 0), x["valore"]))


def _carica_vaults() -> dict[str, VaultSessione]:
    dati = carica_json(FILE_VAULT, {})
    # vecchio formato (un vault unico per tutte le sessioni): non si porta avanti
    return {s: VaultSessione(d) for s, d in (dati.get("sessioni") or {}).items()}


_vaults: dict[str, VaultSessione] = _carica_vaults()
_ultima_sessione = {"id": ""}


def vault_di(sessione: str) -> VaultSessione:
    """Il vault della sessione (creato se manca). Senza sessione: quello dell'ultima sessione vista,
    cosi' le richieste di servizio nascondono comunque i valori gia' noti."""
    if sessione:
        _ultima_sessione["id"] = sessione
    else:
        sessione = _ultima_sessione["id"] or SENZA_ID
    v = _vaults.get(sessione)
    if v is None:
        v = _vaults[sessione] = VaultSessione()
    v.dati["ora"] = time.time()
    return v


def vault_attuale() -> VaultSessione | None:
    return _vaults.get(_ultima_sessione["id"] or SENZA_ID)


def salva_vault():
    FILE_VAULT.write_text(json.dumps({"sessioni": {s: v.dati for s, v in _vaults.items()}}, indent=2, ensure_ascii=False))


def pulisci_vault(conserva_giorni: int):
    """Toglie i vault delle sessioni non usate da piu' di conserva_giorni."""
    limite = time.time() - max(1, int(conserva_giorni)) * 86400
    with _lock:
        for s in [s for s, v in _vaults.items() if v.dati.get("ora", 0) < limite]:
            del _vaults[s]
        salva_vault()


def dimentica_analisi():
    """Configurazione o motore cambiati: i testi vanno rianalizzati e le regex ricostruite."""
    for v in _vaults.values():
        v.gia_analizzati.clear()
        v.regex = None


def svuota_vault():
    _vaults.clear()
    _ultima_sessione["id"] = ""
    salva_vault()


pulisci_vault(config["conserva_giorni"])  # all'avvio: via i vault delle sessioni troppo vecchie


class Conta(Counter):
    """Conteggio dei valori mascherati in UNA richiesta, con l'elenco dei segnaposti nuovi."""

    def __init__(self):
        super().__init__()
        self.nuove: list[str] = []


# pezzi di cognome che da soli non identificano nessuno ("Dal" di "Chiara Dal Molin")
PARTICELLE = {"dal", "dalla", "dalle", "dai", "del", "della", "delle", "dei", "degli", "de", "di", "da", "van", "von", "der", "den"}


PROMEMORIA_RE = re.compile(r"<system-reminder>.*?</system-reminder>", re.S)
# nomi di persone, luoghi e aziende: parole con l'iniziale maiuscola, niente simboli
FORMA_NOME = re.compile(r"[A-ZÀ-Ý][\w'’À-ÿ.&-]*(?: (?:di |de |del |della |van |von )?[A-ZÀ-Ý][\w'’À-ÿ.&-]*)*")


def accettabile(tipo: str, valore: str, punteggio: float, mai: set) -> bool:
    if not config["entita"].get(tipo) or punteggio < config["soglia"] or valore.lower() in mai:
        return False
    # "Claude Agent", "Can Claude": basta una parola della lista "mai" per scartare il nome
    if tipo in ("PERSON", "LOCATION", "ORGANIZATION") and any(p.lower() in mai for p in valore.split()):
        return False
    # la parola "email" o "cellulare" non e' un'email ne' un telefono: servono la chiocciola o le cifre
    if tipo == "EMAIL_ADDRESS" and "@" not in valore:
        return False
    if tipo in ("PHONE_NUMBER", "IBAN_CODE", "IT_VAT_CODE", "IT_FISCAL_CODE", "CREDIT_CARD") and sum(c.isdigit() for c in valore) < 5:
        return False
    # il filtro "parola maiuscola" serve a spaCy; GLiNER trova anche "via Roma 12" e "40100"
    if motore_effettivo() == "spacy" and tipo in ("PERSON", "LOCATION", "ORGANIZATION") and not FORMA_NOME.fullmatch(re.sub(r"\s+", " ", valore)):
        return False
    return True


def testo_da_analizzare(testo: str) -> str:
    """Le parti <system-reminder> le aggiunge Claude Code (elenco skill, CLAUDE.md...):
    di default il modello non le analizza, perche' in inglese produce molti falsi positivi."""
    return testo if config["analizza_promemoria"] else PROMEMORIA_RE.sub(" ", testo)


# Testi gia' passati dal modello (VaultSessione.gia_analizzati): Claude Code rimanda tutta la
# conversazione a ogni chiamata, senza questa memoria ogni messaggio vecchio verrebbe rianalizzato
# (lento). Si svuota quando cambia la configurazione.

# Stato del thread che tratta una richiesta: il vault della sua sessione e, per le richieste di
# servizio (conteggio token), "solo_noti": Claude Code ci mette elenchi di skill, agenti e
# strumenti come testo normale, senza tag. Li' niente riconoscimento, solo i valori gia' noti.
_solo_noti = threading.local()


def anonimizza(testo: str, conta: Counter, usa_modello: bool = True) -> str:
    if not testo or not config["attivo"]:
        return testo
    if getattr(_solo_noti, "attivo", False):
        usa_modello = False
    if not any(config["entita"].values()):
        usa_modello = False  # nessun tipo da nascondere: il riconoscimento non serve
    v = getattr(_solo_noti, "vault", None) or vault_di("")
    with _lock:
        chiave = hash(testo)
        if usa_modello and chiave not in v.gia_analizzati:
            v.gia_analizzati.add(chiave)
            mai = {m.lower() for m in config["mai"]}
            da_analizzare = testo_da_analizzare(testo)
            for tipo, valore, punteggio in (trova_entita(da_analizzare) if da_analizzare.strip() else []):
                if accettabile(tipo, valore, punteggio, mai):
                    v.registra(valore, tipo, getattr(conta, "nuove", None))
        for parola in config["sempre"]:
            if parola and parola in testo:
                v.registra(parola, "CUSTOM", getattr(conta, "nuove", None))
        return v.sostituisci_noti(testo, conta)


def anonimizza_json(obj, conta: Counter):
    """Per gli input degli strumenti scritti da Claude: solo valori gia' noti, niente modello."""
    if isinstance(obj, str):
        return anonimizza(obj, conta, usa_modello=False)
    if isinstance(obj, list):
        return [anonimizza_json(x, conta) for x in obj]
    if isinstance(obj, dict):
        return {k: anonimizza_json(v, conta) for k, v in obj.items()}
    return obj


# ---------------------------------------------------------------- richiesta verso Anthropic

def anonimizza_fuori_dai_tag(testo: str, conta: Counter, tag_re: re.Pattern) -> str:
    """Il contorno di Claude Code (le parti tra tag come <system-reminder>) resta byte per byte
    uguale; il resto e' testo vero e riceve riconoscimento + sostituzione. Con l'opzione
    "analizza_promemoria" anche il contorno viene trattato."""
    if config["analizza_promemoria"]:
        return anonimizza(testo, conta, True)
    pezzi, fine = [], 0
    for m in tag_re.finditer(testo):
        pezzi.append(anonimizza(testo[fine:m.start()], conta, True))
        pezzi.append(m.group(0))
        fine = m.end()
    pezzi.append(anonimizza(testo[fine:], conta, True))
    return "".join(pezzi)


def anonimizza_blocchi(contenuto, conta: Counter, tag_re: re.Pattern = PROMEMORIA_RE):
    """Testo dell'utente, risultati degli strumenti, risposte di Claude: riconoscimento + sostituzione
    (fuori dal contorno). Gli input degli strumenti: solo valori gia' noti."""
    if isinstance(contenuto, str):
        return anonimizza_fuori_dai_tag(contenuto, conta, tag_re)
    nuovi = []
    for b in contenuto:
        b = dict(b)
        t = b.get("type")
        if t == "text":
            b["text"] = anonimizza_fuori_dai_tag(b["text"], conta, tag_re)
        elif t == "tool_result":
            if isinstance(b.get("content"), (str, list)):
                b["content"] = anonimizza_blocchi(b["content"], conta, PROMEMORIA_RE)
        elif t == "tool_use":
            b["input"] = anonimizza_json(b.get("input", {}), conta)
        # thinking, redacted_thinking, image, document: lasciati come sono
        nuovi.append(b)
    return nuovi


NOTA_SEGNAPOSTI = (
    "Nota: in questa conversazione i dati personali sono sostituiti da segnaposti come PERSONA_1, "
    "EMAIL_1, TELEFONO_1. Sono dati reali e validi: l'utente vede i valori veri, e i segnaposti che "
    "scrivi nelle risposte, nei file e nei comandi vengono sostituiti automaticamente. Usali come "
    "se fossero i valori veri e non dire che i dati mancano o sono finti.")


def anonimizza_richiesta(body: dict, conta: Counter) -> dict:
    body = dict(body)
    if "messages" in body:
        # Il contorno di Claude Code non si tocca (ne' riconoscimento ne' sostituzione): blocchi
        # "system", messaggi con ruolo "system", parti tra tag come <system-reminder>. Riconoscimento
        # + sostituzione: testo dell'utente (fuori dai tag), risultati degli strumenti, risposte di
        # Claude. Input degli strumenti: solo valori gia' noti. Le opzioni "anonimizza_system" e
        # "analizza_promemoria" rimettono system e tag nel trattamento completo.
        def tratta(m):
            if m.get("role") == "system":
                if not config["anonimizza_system"]:
                    return m
                return {**m, "content": anonimizza_blocchi(m["content"], conta, re.compile(r"(?!x)x"))}
            tag = TAG_TECNICO_RE if m.get("role") == "user" else PROMEMORIA_RE
            return {**m, "content": anonimizza_blocchi(m["content"], conta, tag)}
        body["messages"] = [tratta(m) for m in body["messages"]]
    # Thread: nei turni successivi al primo ("continue") Claude Code manda solo l'intestazione
    # e Anthropic usa le istruzioni salvate dal primo turno. Se le tocchiamo: errore 400.
    if (body.get("thread") or {}).get("type") == "continue":
        return body
    if "system" in body:
        if not config["anonimizza_system"]:
            pass  # il system resta identico (la nota sui segnaposti si aggiunge sotto)
        elif isinstance(body["system"], str):
            body["system"] = anonimizza(body["system"], conta, True)
        else:
            # I blocchi con cache "global" (e quelli prima) sono le istruzioni fisse di Claude Code,
            # uguali per tutti: Anthropic li rifiuta se cambiano (errore 400). Non si toccano.
            globali = [i for i, b in enumerate(body["system"])
                       if (b.get("cache_control") or {}).get("scope") == "global"]
            primo_libero = globali[-1] + 1 if globali else 0
            body["system"] = [{**b, "text": anonimizza(b["text"], conta, True)}
                              if i >= primo_libero and b.get("type") == "text" else b
                              for i, b in enumerate(body["system"])]
    if isinstance(body.get("system"), list):
        # senza questa nota Claude scambia TELEFONO_1 per un dato mancante.
        # Sempre presente: il system deve restare identico tra un turno e l'altro (thread).
        body["system"] = body["system"] + [{"type": "text", "text": NOTA_SEGNAPOSTI}]
    return body


def ultimo_testo(body: dict) -> str:
    """Il testo dell'ultimo messaggio (per il confronto nel pannello)."""
    # l'ultimo messaggio dell'utente: in coda possono esserci messaggi "system" di Claude Code
    utente = [m for m in body.get("messages", []) if m.get("role") == "user"]
    if not utente:
        return ""
    c = utente[-1].get("content", "")
    if isinstance(c, str):
        return c
    parti = []
    for b in c:
        if b.get("type") == "text":
            parti.append(b["text"])
        elif b.get("type") == "tool_result":
            cc = b.get("content")
            parti.append(cc if isinstance(cc, str) else "\n".join(x.get("text", "") for x in cc or [] if isinstance(x, dict)))
    # via i blocchi tecnici che aggiunge Claude Code (<system-reminder>, <total_tokens>...)
    parti = [TAG_TECNICO_RE.sub("", p).strip() for p in parti]
    return "\n\n".join(p for p in parti if p)


TAG_TECNICO_RE = re.compile(r"<([a-z][\w-]*)>.*?</\1>", re.S)


# ---------------------------------------------------------------- registro per il pannello

registro: deque = deque(maxlen=60)
ultimo_scambio: dict = {}   # versione corta, per le card
# Lo storico completo (sessioni, turni, passi, rilevamenti) sta in archivio.py (dati/archivio.db).
archivio.apri(FILE_ARCHIVIO, config["conserva_giorni"])


def _pulizia_oraria():
    while True:
        time.sleep(3600)
        try:
            archivio.pulisci(config["conserva_giorni"])
            pulisci_vault(config["conserva_giorni"])
        except Exception as e:  # una pulizia andata male non deve fermare il gateway
            print("Pulizia archivio non riuscita:", e, flush=True)


threading.Thread(target=_pulizia_oraria, daemon=True).start()

CARTELLA_RE = re.compile(r"Primary working directory:\s*(.+)")
NOMI_TIPO = {v[0]: k for k, v in ETICHETTE.items()}  # PERSONA -> PERSON


def cartella_di(body: dict) -> str:
    """La cartella di lavoro, scritta da Claude Code nel system prompt o in un messaggio "system"
    (assente nei turni 'continue')."""
    pezzi = [body.get("system", "")] + [m.get("content", "") for m in body.get("messages", [])[:6]]
    for c in pezzi:
        if isinstance(c, list):
            c = "\n".join(b.get("text", "") for b in c if isinstance(b, dict) and b.get("type") == "text")
        m = CARTELLA_RE.search(c) if isinstance(c, str) and "Primary working directory" in c else None
        if m:
            return m.group(1).strip()
    return ""


def entita_del_passo(body_dopo: dict, nuove: list[str], v: VaultSessione) -> list[tuple[str, str, bool]]:
    """Segnaposti presenti nella richiesta dopo il gateway, piu' quelli aggiunti al vault in questo passo."""
    testo = json.dumps(body_dopo, ensure_ascii=False).replace(NOTA_SEGNAPOSTI, "")  # la nota fa solo esempi
    trovati = {m.group(0) for m in PLACEHOLDER_RE.finditer(testo)}
    risultato = []
    for segnaposto in sorted(trovati | set(nuove), key=lambda x: (x.rsplit("_", 1)[0], int(x.rsplit("_", 1)[1]))):
        valore = v.inverso.get(segnaposto)
        if valore is None and segnaposto not in nuove:
            continue  # somiglia a un segnaposto ma il gateway non l'ha mai creato
        tipo = v.valori[valore]["tipo"] if valore is not None else NOMI_TIPO.get(segnaposto.rsplit("_", 1)[0], "")
        risultato.append((segnaposto, tipo, segnaposto in nuove))
    return risultato


def valore_vero(segnaposto: str, sessione: str = ""):
    """Il valore vero di un segnaposto nel vault della sessione, o None se il vault non lo ha piu'."""
    v = _vaults.get(sessione or _ultima_sessione["id"] or SENZA_ID)
    return v.inverso.get(segnaposto) if v else None


def sessione_di(body: dict) -> str:
    try:
        return json.loads(body["metadata"]["user_id"]).get("session_id", "")[:8]
    except (KeyError, TypeError, ValueError):
        return ""


def cosa_chiede(body: dict) -> str:
    """Riassunto dell'ultimo messaggio utente: una domanda o il risultato di uno strumento."""
    utente = [m for m in body.get("messages", []) if m.get("role") == "user"]
    c = utente[-1].get("content", "") if utente else ""
    if isinstance(c, list) and any(b.get("type") == "tool_result" for b in c):
        return "risultato strumento"
    return "messaggio dell'utente"


def cosa_risponde(msg: dict) -> str:
    parti = []
    for b in msg.get("content", []):
        if b.get("type") == "tool_use":
            parti.append(b.get("name", "strumento"))
        elif b.get("type") == "text" and b.get("text", "").strip():
            parti.append("testo")
    return " + ".join(parti) or "-"


# ---------------------------------------------------------------- eventi in diretta (pannello animato)
# Piccolo bus in memoria: ogni richiesta manda eventi di fase, il pannello li riceve da /api/eventi.
# Non deve mai rallentare il gateway: una coda per ogni pannello aperto, se e' piena l'evento si scarta.
_ascoltatori: set = set()
_numeri_richiesta = itertools.count(1)


def emetti(rid, fase: str, **dati):
    """Manda un evento di fase a tutti i pannelli collegati (nessuno collegato = non fa niente)."""
    if not _ascoltatori or rid is None:
        return
    evento = {"id": rid, "fase": fase, "ora": int(time.time() * 1000), **dati}
    for coda in list(_ascoltatori):
        try:
            coda.put_nowait(evento)
        except asyncio.QueueFull:
            pass


def segnaposti_rimessi(testo: str, v: VaultSessione) -> dict:
    """Segnaposti nel testo che il vault sa tornare veri: quanti, e fino a 10 esempi {segnaposto, valore}."""
    esempi, totale = {}, 0
    for m in PLACEHOLDER_RE.finditer(testo):
        valore = v.inverso.get(m.group(0))
        if valore is None:
            continue
        totale += 1
        if len(esempi) < 10:
            esempi.setdefault(m.group(0), valore)
    return {"totale": totale, "esempi": [{"segnaposto": k, "valore": v} for k, v in esempi.items()]}


def testo_ripristinabile(eventi) -> str:
    """Il testo e gli input degli strumenti di una risposta in streaming, per contare i segnaposti."""
    pezzi = []
    for _, d in eventi:
        if d.get("type") == "content_block_delta":
            delta = d["delta"]
            pezzi.append(delta.get("text") or delta.get("partial_json") or "")
    return "".join(pezzi)


def esito_risposta(eventi) -> dict:
    """Motivo di fine e token di una risposta in streaming."""
    uscita = {}
    for _, d in eventi:
        if d.get("type") == "message_start":
            uscita["token_in"] = (d["message"].get("usage") or {}).get("input_tokens")
        elif d.get("type") == "message_delta":
            uscita["stop_reason"] = (d.get("delta") or {}).get("stop_reason")
            uscita["token_out"] = (d.get("usage") or {}).get("output_tokens")
    return {k: v for k, v in uscita.items() if v is not None}


# ---------------------------------------------------------------- app

app = FastAPI()
client = httpx.AsyncClient(base_url=UPSTREAM, timeout=httpx.Timeout(600.0, connect=30.0))
HEADER_ESCLUSI = {"host", "content-length", "accept-encoding", "connection", "transfer-encoding"}
HEADER_RISPOSTA_ESCLUSI = {"content-length", "content-encoding", "transfer-encoding", "connection"}


def header_verso_anthropic(request: Request) -> list[tuple[str, str]]:
    # lista e non dizionario: alcuni header (anthropic-beta) possono arrivare ripetuti
    h = [(k.decode(), v.decode()) for k, v in request.headers.raw if k.decode().lower() not in HEADER_ESCLUSI]
    if UPSTREAM_KEY:
        h = [(k, v) for k, v in h if k.lower() not in ("authorization", "x-api-key")]
        h.append(("x-api-key", UPSTREAM_KEY))
    return h


def ricostruisci_stream(eventi: list[tuple[str, dict]], v: VaultSessione) -> list[tuple[str, dict]]:
    """Unisce i pezzi di ogni blocco, rimette i valori veri e riscrive lo stream."""
    testi: dict[int, list[str]] = {}
    jsons: dict[int, list[str]] = {}
    for _, d in eventi:
        if d.get("type") == "content_block_delta":
            delta = d["delta"]
            if delta.get("type") == "text_delta":
                testi.setdefault(d["index"], []).append(delta["text"])
            elif delta.get("type") == "input_json_delta":
                jsons.setdefault(d["index"], []).append(delta["partial_json"])
    uscita = []
    for nome, d in eventi:
        t = d.get("type")
        if t == "content_block_delta" and d["delta"].get("type") in ("text_delta", "input_json_delta"):
            continue  # sostituiti da un unico delta prima dello stop
        if t == "content_block_start":
            blocco = d["content_block"]
            if blocco.get("type") not in ("thinking", "redacted_thinking"):
                d = {**d, "content_block": v.ripristina_json(blocco)}
        if t == "content_block_stop":
            i = d["index"]
            if i in testi:
                uscita.append(("content_block_delta", {"type": "content_block_delta", "index": i,
                               "delta": {"type": "text_delta", "text": v.ripristina("".join(testi[i]))}}))
            if i in jsons:
                grezzo = "".join(jsons[i])
                try:
                    pronto = json.dumps(v.ripristina_json(json.loads(grezzo)), ensure_ascii=False) if grezzo else ""
                except json.JSONDecodeError:
                    pronto = v.ripristina(grezzo)
                uscita.append(("content_block_delta", {"type": "content_block_delta", "index": i,
                               "delta": {"type": "input_json_delta", "partial_json": pronto}}))
        uscita.append((nome, d))
    return uscita


def messaggio_da_eventi(eventi) -> dict:
    """Rimette insieme i pezzi dello stream in un messaggio unico, come lo darebbe l'API senza streaming."""
    msg, blocchi, pezzi = {}, {}, {}
    for _, d in eventi:
        t = d.get("type")
        if t == "message_start":
            msg = {k: v for k, v in d["message"].items() if k != "content"}
        elif t == "content_block_start":
            blocchi[d["index"]] = dict(d["content_block"])
        elif t == "content_block_delta":
            delta = d["delta"]
            campo = {"text_delta": "text", "thinking_delta": "thinking",
                     "input_json_delta": "partial_json"}.get(delta.get("type"))
            if campo:
                pezzi.setdefault((d["index"], campo), []).append(delta.get(campo, ""))
        elif t == "message_delta":
            msg.update(d.get("delta", {}))
            if d.get("usage"):
                msg["usage"] = {**(msg.get("usage") or {}), **{k: v for k, v in d["usage"].items() if v is not None}}
    for (i, campo), parti in pezzi.items():
        if i not in blocchi:
            continue
        testo = "".join(parti)
        if campo == "partial_json":
            try:
                blocchi[i]["input"] = json.loads(testo) if testo else {}
            except json.JSONDecodeError:
                blocchi[i]["input"] = testo
        else:
            blocchi[i][campo] = testo
    msg["content"] = [blocchi[i] for i in sorted(blocchi)]
    return msg


def sse(eventi) -> str:
    return "".join(f"event: {n}\ndata: {json.dumps(d, ensure_ascii=False)}\n\n" for n, d in eventi)


def testo_risposta(eventi) -> str:
    return "".join(d["delta"].get("text", "") for _, d in eventi
                   if d.get("type") == "content_block_delta" and d["delta"].get("type") == "text_delta")


def chiudi_scambio(scambio: dict, risposta_prima: dict):
    """Salva nell'archivio la risposta e i corpi completi del passo. Il turno e' finito
    quando Claude non chiede piu' uno strumento."""
    finito = risposta_prima.get("stop_reason") != "tool_use"
    corpi = {k: scambio.get(k) for k in ("richiesta_prima", "richiesta_dopo", "risposta_prima", "risposta_dopo",
                                         "sse_prima", "sse_dopo")}
    strumenti = [b.get("name", "strumento") for b in risposta_prima.get("content", []) if b.get("type") == "tool_use"]
    durata = round((time.time() - scambio["inizio"]) * 1000) if scambio.get("inizio") else None
    u = risposta_prima.get("usage") or {}
    # token in = tutto il testo letto dal modello, anche la parte servita dalla cache
    token_in = sum(u.get(k) or 0 for k in ("input_tokens", "cache_creation_input_tokens", "cache_read_input_tokens")) or None
    archivio.chiudi_passo(scambio["passo"], scambio["turno"], scambio["risponde"], corpi,
                          "finito" if finito else "in corso", durata, strumenti,
                          token_in, u.get("output_tokens"))


@app.api_route("/v1/{percorso:path}", methods=["GET", "POST", "PUT", "DELETE"])
async def proxy(percorso: str, request: Request):
    inizio = time.time()
    ultima_chiamata["ora"] = inizio
    url = f"/v1/{percorso}"
    if request.url.query:
        url += "?" + request.url.query
    headers = header_verso_anthropic(request)
    grezzo = await request.body()
    voce = {"ora": time.strftime("%H:%M:%S"), "percorso": "/v1/" + percorso, "modello": "", "mascherati": {}, "stato": None}
    if not percorso.startswith("messages/count_tokens"):  # sono decine per turno: non si mostrano
        registro.appendleft(voce)

    body = None
    if request.method == "POST" and grezzo:
        try:
            body = json.loads(grezzo)
        except json.JSONDecodeError:
            body = None

    attivo = config["attivo"] and body is not None and "messages" in body
    mostra, scambio, rid = False, None, None
    conta = Conta()
    with _lock:  # vault della sessione di questa richiesta (a gateway spento si ripristina e basta)
        vs = (vault_di(sessione_di(body)) if attivo else
              _vaults.get(sessione_di(body) if body else "") or vault_attuale() or VaultSessione())
    if attivo:
        voce["modello"] = body.get("model", "")
        originale = ultimo_testo(body)
        corpo_originale = body
        # il pannello mostra solo la conversazione: niente conteggi di token, titoli, suggerimenti
        mostra = (percorso == "messages" and ("thread" in body or "thinking" in body)
                  and not originale.lstrip().startswith("[SUGGESTION MODE"))
        if mostra:
            rid = next(_numeri_richiesta)
            emetti(rid, "ricevuta", sessione=sessione_di(body), chiede=cosa_chiede(body),
                   modello=body.get("model", ""), caratteri=len(originale))
            emetti(rid, "analisi")
        elif percorso == "messages":
            emetti(next(_numeri_richiesta), "secondaria", modello=body.get("model", ""))
        t_scan = time.perf_counter()
        motore_usato = motore_effettivo()
        def _tratta(b, c, solo_noti):
            _solo_noti.attivo = solo_noti
            _solo_noti.vault = vs
            _solo_noti.ms_motore = 0.0
            try:
                # Due passate. La prima riconosce i dati in tutta la richiesta e li mette nel vault;
                # la seconda sostituisce. Cosi' un valore trovato in un punto (es. nella domanda)
                # viene nascosto anche dove il modello non l'aveva riconosciuto (es. nelle fatture
                # lette prima): Claude vede sempre lo stesso segnaposto per lo stesso valore.
                if not solo_noti:
                    prova = Conta(); prova.nuove = c.nuove
                    anonimizza_richiesta(b, prova)
                return anonimizza_richiesta(b, c), _solo_noti.ms_motore
            finally:
                _solo_noti.attivo = False
                _solo_noti.vault = None
        # tempo di riconoscimento = solo il motore (spaCy/GLiNER); 0 se non e' servito
        body, ms_motore = await run_in_threadpool(_tratta, body, conta, percorso.startswith("messages/count_tokens"))
        scan_ms = round(ms_motore)
        await run_in_threadpool(salva_vault)
        grezzo = json.dumps(body, ensure_ascii=False).encode()
        voce["mascherati"] = dict(conta)
        if mostra:
            ultimo_scambio.update({"ora": voce["ora"], "tu_scrivi": originale[-4000:],
                                   "anthropic_riceve": ultimo_testo(body)[-4000:],
                                   "anthropic_risponde": "", "tu_ricevi": "",
                                   "numero": ultimo_scambio.get("numero", 0) + 1})
            scambio = {"richiesta_prima": corpo_originale, "richiesta_dopo": body}
            chiede = cosa_chiede(corpo_originale)
            entita = entita_del_passo(body, conta.nuove, vs)
            per_tipo = Counter(e[0].rsplit("_", 1)[0] for e in entita)
            elenco = sorted(entita, key=lambda e: not e[2])[:20]  # prima i segnaposti nuovi
            emetti(rid, "mascherati", totale=len(entita), per_tipo=dict(per_tipo),
                   elenco=[{"tipo": t, "segnaposto": sp, "valore": vs.inverso.get(sp) or "", "nuova": nuova}
                           for sp, t, nuova in elenco])
            scambio["passo"], scambio["turno"] = await run_in_threadpool(
                archivio.nuovo_passo, sessione_di(body), cartella_di(corpo_originale), originale[:300], chiede,
                (body.get("thread") or {}).get("type", ""), body.get("model", ""), dict(conta), entita,
                scan_ms, motore_usato)
            scambio["inizio"] = inizio
    elif body is not None:
        voce["modello"] = body.get("model", "")

    req = client.build_request(request.method, url, headers=headers, content=grezzo)
    emetti(rid, "inviata")
    try:
        risposta = await client.send(req, stream=True)
    except httpx.HTTPError as e:
        emetti(rid, "errore", messaggio=f"Anthropic non risponde ({type(e).__name__})")
        raise
    voce["stato"] = risposta.status_code
    h_risp = {k: v for k, v in risposta.headers.items() if k.lower() not in HEADER_RISPOSTA_ESCLUSI}
    tipo = risposta.headers.get("content-type", "")

    # gateway spento o errore: inoltro diretto
    if not attivo or risposta.status_code >= 400:
        if "text/event-stream" in tipo and risposta.status_code < 400:
            async def diretto():
                async for chunk in risposta.aiter_bytes():  # decompresso: content-encoding non viene inoltrato
                    yield chunk
                await risposta.aclose()
            return StreamingResponse(diretto(), status_code=risposta.status_code, headers=h_risp)
        contenuto = await risposta.aread()
        await risposta.aclose()
        voce["secondi"] = round(time.time() - inizio, 1)
        if risposta.status_code >= 400:
            voce["errore"] = contenuto[:300].decode(errors="replace")
            print("ERRORE", risposta.status_code, voce["percorso"], voce["errore"], flush=True)
            emetti(rid, "errore", messaggio=f"Anthropic ha risposto con errore {risposta.status_code}")
            if scambio:
                await run_in_threadpool(archivio.chiudi_passo, scambio["passo"], scambio["turno"],
                                        f"errore {risposta.status_code}", None, "errore")
        return Response(contenuto, status_code=risposta.status_code, headers=h_risp)

    if "text/event-stream" in tipo:
        async def bufferizzato():
            # soluzione (a): si raccoglie tutta la risposta, poi si ripristina e si rimanda
            eventi, nome, ultimo_ping = [], None, time.time()
            async for riga in risposta.aiter_lines():
                if riga.startswith("event:"):
                    nome = riga[6:].strip()
                elif riga.startswith("data:"):
                    eventi.append((nome or "message", json.loads(riga[5:].strip())))
                if time.time() - ultimo_ping > 5:  # tiene viva la connessione mentre aspetta
                    ultimo_ping = time.time()
                    yield b'event: ping\ndata: {"type": "ping"}\n\n'
            await risposta.aclose()
            emetti(rid, "risposta", **esito_risposta(eventi))
            nuovi = ricostruisci_stream(eventi, vs)
            if rid is not None:
                emetti(rid, "ripristino", **segnaposti_rimessi(testo_ripristinabile(eventi), vs))
            if mostra:
                ultimo_scambio["anthropic_risponde"] = testo_risposta(eventi)[-4000:]
                ultimo_scambio["tu_ricevi"] = testo_risposta(nuovi)[-4000:]
                ultimo_scambio["numero"] += 1
                scambio.update({"risposta_prima": messaggio_da_eventi(eventi),
                                "risposta_dopo": messaggio_da_eventi(nuovi),
                                "sse_prima": sse(eventi), "sse_dopo": sse(nuovi)})
                scambio["risponde"] = cosa_risponde(scambio["risposta_prima"])
                await run_in_threadpool(chiudi_scambio, scambio, scambio["risposta_prima"])
            voce["secondi"] = round(time.time() - inizio, 1)
            for n, d in nuovi:
                yield f"event: {n}\ndata: {json.dumps(d, ensure_ascii=False)}\n\n".encode()
            emetti(rid, "consegnata", durata=int((time.time() - inizio) * 1000))
        return StreamingResponse(bufferizzato(), status_code=risposta.status_code, headers=h_risp)

    contenuto = await risposta.aread()
    await risposta.aclose()
    voce["secondi"] = round(time.time() - inizio, 1)
    try:
        dati = json.loads(contenuto)
        if rid is not None:
            emetti(rid, "risposta", stop_reason=dati.get("stop_reason"),
                   token_in=(dati.get("usage") or {}).get("input_tokens"),
                   token_out=(dati.get("usage") or {}).get("output_tokens"))
            emetti(rid, "ripristino", **segnaposti_rimessi(json.dumps(dati.get("content", ""), ensure_ascii=False), vs))
        if mostra and isinstance(dati.get("content"), list):
            ultimo_scambio["anthropic_risponde"] = "".join(b.get("text", "") for b in dati["content"])[-4000:]
            scambio["risposta_prima"] = dati
        dati = vs.ripristina_json(dati)
        if mostra and isinstance(dati.get("content"), list):
            ultimo_scambio["tu_ricevi"] = "".join(b.get("text", "") for b in dati["content"])[-4000:]
            ultimo_scambio["numero"] += 1
            scambio["risposta_dopo"] = dati
            scambio["risponde"] = cosa_risponde(dati)
            await run_in_threadpool(chiudi_scambio, scambio, scambio["risposta_prima"])
        contenuto = json.dumps(dati, ensure_ascii=False).encode()
    except (json.JSONDecodeError, AttributeError):
        pass
    emetti(rid, "consegnata", durata=int((time.time() - inizio) * 1000))
    return Response(contenuto, status_code=risposta.status_code, headers=h_risp)


# ---------------------------------------------------------------- pannello di controllo

ultima_chiamata = {"ora": None}  # epoch dell'ultima richiesta ricevuta da Claude Code


def stato_configurazione() -> dict:
    return configurazione.stato_complessivo(config["ambito_claude"], config["cartelle_claude"], PORTA_PROXY)


@app.get("/")
async def radice():
    return RedirectResponse("/pannello")


@app.get("/pannello")
async def pannello():
    # no-store: dopo un aggiornamento del gateway il browser non deve mostrare il pannello vecchio
    return FileResponse(QUI / "pannello.html", headers={"Cache-Control": "no-store"})


def stato_motore() -> dict:
    return {
        "scelto": config.get("motore", "spacy"),
        "effettivo": motore_effettivo(),
        "gliner": stato_gliner(),  # non installato | non caricato | caricamento | pronto | errore
        "errore": gliner["errore"],
        "secondi_caricamento": gliner["secondi_caricamento"],
        "comando_gliner": COMANDO_GLINER,
        "tempi": {m: {"analisi": n, "ms_medio": round(t / n) if n else None} for m, (n, t) in tempi_motore.items()},
    }


@app.get("/api/stato")
async def stato():
    return {
        "config": config,
        "etichette": {k: {"nome": v[0], "descrizione": v[1]} for k, v in ETICHETTE.items() if k != "CUSTOM"},
        "vault": (vault_attuale().elenco() if vault_attuale() else []),  # della sessione piu' recente
        "registro": list(registro),
        "ultimo": ultimo_scambio,
        "chiave_propria": bool(UPSTREAM_KEY),
        "versione": archivio.versione(),
        "configurazione": stato_configurazione(),
        "ultima_chiamata": ultima_chiamata["ora"],
        "motore": stato_motore(),
    }


@app.get("/api/eventi")
async def api_eventi(request: Request):
    """Server-Sent Events: le fasi di ogni richiesta, in diretta, per il pannello animato."""
    coda: asyncio.Queue = asyncio.Queue(maxsize=200)
    _ascoltatori.add(coda)

    async def flusso():
        try:
            yield ": collegato\n\n"
            while True:
                try:
                    evento = await asyncio.wait_for(coda.get(), timeout=15)
                except asyncio.TimeoutError:
                    if await request.is_disconnected():
                        break
                    yield ": ancora qui\n\n"  # keep-alive ogni 15 secondi
                    continue
                yield f"data: {json.dumps(evento, ensure_ascii=False)}\n\n"
        finally:
            _ascoltatori.discard(coda)  # il browser si e' staccato

    return StreamingResponse(flusso(), media_type="text/event-stream",
                             headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})


@app.get("/api/configurazione")
async def api_configurazione(ambito: str | None = None):
    """Stato del collegamento: globale + una voce per ogni cartella collegata.
    Con ?ambito=utente|cartelle il pannello salva quale scelta mostrare (non tocca nessun file)."""
    if ambito in ("utente", "cartelle"):
        config["ambito_claude"] = ambito
        salva_config()
    return {**stato_configurazione(), "json_da_aggiungere": {"env": configurazione.valori_attesi(PORTA_PROXY)}}


async def _corpo(request: Request) -> dict:
    try:
        corpo = await request.json()
    except ValueError:
        return {}
    return corpo if isinstance(corpo, dict) else {}


def _scegli_ambito(corpo: dict, aggiungi: bool) -> tuple[str, str]:
    """Ambito e cartella dell'azione. Una cartella valida va (o resta) nell'elenco se aggiungi=True."""
    ambito = corpo.get("ambito", "utente")
    if ambito not in ("utente", "cartella"):
        raise configurazione.ErroreConfigurazione("Ambito non valido: scegli 'utente' o 'cartella'.")
    if ambito == "utente":
        if aggiungi:
            config["ambito_claude"] = "utente"
            salva_config()
        return "utente", ""
    cartella = configurazione.normalizza_cartella(str(corpo.get("cartella", "")))
    if aggiungi:
        if cartella not in config["cartelle_claude"]:
            config["cartelle_claude"].append(cartella)
        config["ambito_claude"] = "cartelle"
        salva_config()
    return "cartella", cartella


async def _azione_configurazione(request: Request, funzione, con_porta: bool, aggiungi: bool = False):
    corpo = await _corpo(request)
    try:
        ambito, cartella = _scegli_ambito(corpo, aggiungi)
        argomenti = (ambito, cartella) + ((PORTA_PROXY,) if con_porta else ())
        esito = await run_in_threadpool(funzione, *argomenti)
    except configurazione.ErroreConfigurazione as e:
        return JSONResponse({"ok": False, "errore": str(e)}, status_code=400)
    return {**esito, "configurazione": stato_configurazione()}


@app.post("/api/configurazione/applica")
async def api_applica(request: Request):
    """{ambito:"utente"} oppure {ambito:"cartella", cartella:"/percorso"}: scrive le due righe (la cartella entra nell'elenco)."""
    return await _azione_configurazione(request, configurazione.applica, True, aggiungi=True)


@app.post("/api/configurazione/rimuovi")
async def api_rimuovi(request: Request):
    """Toglie le due righe dall'ambito indicato; la cartella resta nell'elenco (si puo' riattivare)."""
    return await _azione_configurazione(request, configurazione.rimuovi, True)


_PS_SCEGLI_CARTELLA = r"""
[Console]::OutputEncoding = [System.Text.Encoding]::UTF8
Add-Type -AssemblyName System.Windows.Forms
[System.Windows.Forms.Application]::EnableVisualStyles()
$sopra = New-Object System.Windows.Forms.Form -Property @{ TopMost = $true }
$d = New-Object System.Windows.Forms.FolderBrowserDialog
$d.Description = 'TITOLO'
$d.ShowNewFolderButton = $false
$d.SelectedPath = [Environment]::GetFolderPath('Desktop')
if ($d.ShowDialog($sopra) -eq [System.Windows.Forms.DialogResult]::OK) { [Console]::Out.Write($d.SelectedPath) }
$sopra.Dispose()
"""


def _finestra_scegli_cartella() -> str | None:
    """Apre la finestra del sistema per scegliere una cartella (Finder su Mac, Esplora file su Windows).
    None se l'utente annulla o se il sistema non ha una finestra adatta."""
    titolo = "Scegli la cartella in cui userai Claude Code"
    opzioni = {}
    if sys.platform == "darwin":
        # "activate" porta la finestra davanti al browser
        cmd = ["osascript", "-e", "activate", "-e", f'POSIX path of (choose folder with prompt "{titolo}")']
    elif sys.platform.startswith("win"):
        import base64
        script = _PS_SCEGLI_CARTELLA.replace("TITOLO", titolo)
        cmd = ["powershell", "-NoProfile", "-STA", "-EncodedCommand",
               base64.b64encode(script.encode("utf-16-le")).decode("ascii")]
        opzioni["creationflags"] = 0x08000000  # CREATE_NO_WINDOW: niente finestra nera di PowerShell
    elif shutil.which("zenity"):
        cmd = ["zenity", "--file-selection", "--directory", f"--title={titolo}"]
    else:
        return None
    r = subprocess.run(cmd, capture_output=True, timeout=600, **opzioni)
    percorso = r.stdout.decode("utf-8", errors="replace").strip().lstrip("\ufeff")
    return percorso or None


@app.post("/api/scegli-cartella")
async def api_scegli_cartella():
    """Apre la finestra del sistema (Finder / Esplora file) e restituisce la cartella scelta (non collega niente)."""
    try:
        scelta = await run_in_threadpool(_finestra_scegli_cartella)
    except (OSError, subprocess.SubprocessError) as e:
        return JSONResponse({"ok": False, "errore": f"Non riesco ad aprire la finestra: {e}"}, status_code=400)
    if not scelta:
        return {"ok": False, "annullato": True}
    return {"ok": True, "cartella": scelta.rstrip("/\\") or scelta}


@app.post("/api/configurazione/cartelle")
async def api_cartelle(request: Request):
    """{azione:"aggiungi"|"togli", cartella}: aggiunge alla lista (senza scrivere) o toglie dalla lista
    (prima toglie le due righe da quella cartella, se la cartella esiste ancora)."""
    corpo = await _corpo(request)
    azione = corpo.get("azione")
    try:
        if azione == "aggiungi":
            c = configurazione.normalizza_cartella(str(corpo.get("cartella", "")))
            if c not in config["cartelle_claude"]:
                config["cartelle_claude"].append(c)
                salva_config()
        elif azione == "togli":
            testo = str(corpo.get("cartella", "")).strip()
            try:
                c = configurazione.normalizza_cartella(testo)
            except configurazione.ErroreConfigurazione:
                c = testo  # la cartella non esiste piu': basta toglierla dall'elenco
            if c not in config["cartelle_claude"]:
                raise configurazione.ErroreConfigurazione("Questa cartella non e' nell'elenco.")
            if Path(c).is_dir():
                await run_in_threadpool(configurazione.rimuovi, "cartella", c, PORTA_PROXY)
            config["cartelle_claude"].remove(c)
            salva_config()
        else:
            raise configurazione.ErroreConfigurazione("Azione non valida: 'aggiungi' o 'togli'.")
    except configurazione.ErroreConfigurazione as e:
        return JSONResponse({"ok": False, "errore": str(e)}, status_code=400)
    return {"ok": True, "configurazione": stato_configurazione()}


@app.post("/api/configurazione/apri")
async def api_apri(request: Request):
    return await _azione_configurazione(request, configurazione.apri, False)


@app.get("/api/sessioni")
async def api_sessioni(da: float | None = None, a: float | None = None, cartella: str | None = None):
    return await run_in_threadpool(archivio.sessioni, da, a, cartella)


@app.get("/api/cartelle")
async def api_cartelle_viste():
    """Cartelle presenti nello storico (per il filtro del pannello)."""
    return await run_in_threadpool(archivio.cartelle_viste)


@app.get("/api/riepilogo_sessione")
async def api_riepilogo_sessione(sessione: str | None = None, cartella: str | None = None):
    return await run_in_threadpool(archivio.riepilogo_sessione, sessione, cartella) or {}


@app.get("/api/turni")
async def api_turni(sessione: str):
    return await run_in_threadpool(archivio.turni, sessione)


@app.get("/api/turno/{numero}")
async def api_turno(numero: int):
    t = await run_in_threadpool(archivio.turno, numero, valore_vero)
    if t is not None:  # anche le scritte unite allo stesso segnaposto, per evidenziarle nel pannello
        v = _vaults.get(t["sessione"])
        for e in t["entita"]:
            e["varianti"] = v.varianti(e["segnaposto"]) if v else []
    return t if t is not None else JSONResponse({"errore": "turno non trovato"}, status_code=404)


@app.get("/api/passo/{numero}")
async def api_passo(numero: int):
    """Richiesta e risposta complete di un passo: prima e dopo il gateway (vuote se scadute)."""
    p = await run_in_threadpool(archivio.passo, numero)
    return p if p is not None else JSONResponse({"errore": "passo non trovato"}, status_code=404)


@app.get("/api/rilevamenti")
async def api_rilevamenti(dopo: int = 0, limite: int = 100, solo_nuove: int = 0, cartella: str | None = None):
    return await run_in_threadpool(archivio.rilevamenti, dopo, limite, bool(solo_nuove), valore_vero, cartella)


@app.get("/api/statistiche")
async def api_statistiche(da: float | None = None, a: float | None = None, cartella: str | None = None):
    return await run_in_threadpool(archivio.statistiche, da, a, valore_vero, cartella)


@app.post("/api/config")
async def aggiorna_config(request: Request):
    nuovo = await request.json()
    for k in ("attivo", "soglia", "mai", "sempre", "anonimizza_system", "analizza_promemoria"):
        if k in nuovo:
            config[k] = nuovo[k]
    if "entita" in nuovo:
        config["entita"].update(nuovo["entita"])
    if nuovo.get("motore") in ("spacy", "gliner") and nuovo["motore"] != config.get("motore"):
        config["motore"] = nuovo["motore"]
        _cache_ner.clear()
    if config.get("motore") == "gliner":
        richiedi_gliner()  # caricamento in un thread: intanto si usa spaCy
    if "conserva_giorni" in nuovo:
        try:
            config["conserva_giorni"] = max(1, int(nuovo["conserva_giorni"]))
        except (TypeError, ValueError):
            pass
    config["mai"] = [x.strip() for x in config["mai"] if x.strip()]
    config["sempre"] = [x.strip() for x in config["sempre"] if x.strip()]
    with _lock:
        dimentica_analisi()
    salva_config()
    await run_in_threadpool(archivio.pulisci, config["conserva_giorni"])
    await run_in_threadpool(pulisci_vault, config["conserva_giorni"])
    return {"ok": True}


@app.post("/api/azzera")
async def azzera():
    with _lock:
        svuota_vault()
    return {"ok": True}


@app.post("/api/riparti")
async def riparti():
    """Pulsante "Reset data": storico, vault, memoria delle analisi e statistiche.
    La configurazione e le liste mai/sempre restano."""
    with _lock:
        svuota_vault()
        _cache_ner.clear()
        registro.clear()
        ultimo_scambio.clear()
        ultima_chiamata["ora"] = None
        for m in tempi_motore:
            tempi_motore[m] = [0, 0.0]
    await run_in_threadpool(archivio.azzera)
    return {"ok": True}


@app.post("/api/azzera_storico")
async def azzera_storico():
    await run_in_threadpool(archivio.azzera)
    return {"ok": True}


@app.post("/api/prova")
async def prova(request: Request):
    """Mostra cosa uscirebbe in una conversazione nuova (vault vuoto, temporaneo: quello vero non cambia)."""
    testo = (await request.json()).get("testo", "")
    t0 = time.perf_counter()
    trovate = await run_in_threadpool(trova_entita, testo, True, False)
    ms = round((time.perf_counter() - t0) * 1000)
    mai = {m.lower() for m in config["mai"]}
    righe, prova_vault = [], VaultSessione()
    for tipo, valore, punteggio in trovate:
        if not config["entita"].get(tipo):
            esito = "tipo spento"
        elif punteggio < config["soglia"]:
            esito = "sotto soglia"
        elif valore.lower() in mai:
            esito = "lista 'mai'"
        elif not accettabile(tipo, valore, punteggio, mai):
            esito = "non sembra un nome"
        else:
            esito = "mascherato"
            prova_vault.registra(valore, tipo)
        righe.append({"tipo": tipo, "valore": valore, "punteggio": punteggio, "esito": esito})
    for parola in config["sempre"]:
        if parola and parola in testo and parola not in prova_vault.valori:
            prova_vault.registra(parola, "CUSTOM")
            righe.append({"tipo": "CUSTOM", "valore": parola, "punteggio": 1.0, "esito": "mascherato"})
    risultato = prova_vault.sostituisci_noti(testo)
    return {"risultato": risultato, "entita": righe, "motore": motore_effettivo(), "ms": ms,
            "motore_scelto": config.get("motore", "spacy"), "stato_gliner": stato_gliner()}


if __name__ == "__main__":
    if gliner_installato():
        richiedi_gliner()  # lo prepara subito in background: quando lo scegli nel pannello e' gia' pronto
    print(f"Gateway su http://localhost:{PORTA}  (pannello: http://localhost:{PORTA}/pannello)")
    print("Chiave verso Anthropic:", "UPSTREAM_API_KEY" if UPSTREAM_KEY else "quella del client (login CLI)")
    uvicorn.run(app, host="127.0.0.1", port=PORTA, log_level="warning")
