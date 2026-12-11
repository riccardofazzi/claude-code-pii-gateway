"""Entity detection: Presidio + spaCy (Italian model), optionally GLiNER2-PII or the bards.ai EU PII model.

Finds personal data in a text and returns (entity type, value, score) triples. Which of them
actually get masked is decided by the config (see redaction.py).
"""

from __future__ import annotations

import hashlib
import os
import re
import threading
import time

from .settings import LOCK, PLACEHOLDER_RE, config
from .vault import forget_analyses

print("Loading the Italian model (a few seconds)...", flush=True)
from presidio_analyzer import AnalyzerEngine, EntityRecognizer, RecognizerRegistry, RecognizerResult  # noqa: E402
from presidio_analyzer.nlp_engine import NlpEngineProvider  # noqa: E402

# --- Italian phone numbers
# Presidio's phone recognizer knows nothing about Italy and gives everything the same
# score (0.4): with threshold 0.6 it masks nothing, with 0.4 it also masks invoices and orders.
# Here we use our own: it looks for Italian-shaped numbers and the score depends on the clues.
_SEP = r"[\s.\-]"
_PHONE_RE = re.compile(
    r"(?<![\w/])(?<!\d[.,\-])"  # not in the middle of another word or of a longer number
    + r"(?P<pref>(?:\+|00)39[\s.\-]?)?"
    + r"(?P<num>"
    + r"3\d{2}" + _SEP + r"?(?:\d{6,7}|\d{3}" + _SEP + r"\d{3,4})"  # mobile: 3xx + 6-7 digits
    + r"|0\d{1,3}" + _SEP + r"?\d{2,4}(?:" + _SEP + r"?\d{2,4})?"  # landline: 0 + area code + number
    + r")(?![\w/])(?![.\-]\d)"
)
# Italian context words: they appear in Italian text, so they stay Italian
_PHONE_WORDS = ["tel", "telefono", "cell", "cellulare", "chiamami", "chiamare", "numero", "fisso",
                "whatsapp", "recapito", "mobile", "phone"]
_NOT_PHONE_WORDS = ["fattura", "ordine", "matricola", "protocollo", "pratica", "codice", "n.", "nr",
                    "importo", "cap", "iva", "iban"]
_YES_RE = re.compile(r"(?<![a-z])(" + "|".join(_PHONE_WORDS) + r")(?![a-z])", re.I)
_NO_RE = re.compile(r"(?<![a-z])(" + "|".join(re.escape(w) for w in _NOT_PHONE_WORDS) + r")(?![a-z])", re.I)
_WINDOW_BEFORE, _WINDOW_AFTER = 25, 12  # how many characters around the number are inspected


class ItalianPhoneRecognizer(EntityRecognizer):
    """Mobile (3xx) and landline (0 + area code) numbers, with or without +39 / 0039."""

    def __init__(self):
        super().__init__(supported_entities=["PHONE_NUMBER"], supported_language="it", name="ItalianPhoneRecognizer")

    def load(self):
        pass

    def analyze(self, text, entities, nlp_artifacts=None):
        results = []
        for m in _PHONE_RE.finditer(text):
            num, pref = m.group("num"), m.group("pref")
            digits = re.sub(r"\D", "", num)
            if not 9 <= len(digits) <= 10 and num[0] == "3":
                continue
            if num[0] == "0" and not 6 <= len(digits) <= 11:
                continue
            before = text[max(0, m.start() - _WINDOW_BEFORE):m.start()]
            after = text[m.end():m.end() + _WINDOW_AFTER]
            yes_before = list(_YES_RE.finditer(before))
            no_before = list(_NO_RE.finditer(before))
            # if an "invoice-like" word is nearby, the one closest to the number wins; +39 beats it
            if no_before and not pref and (not yes_before or no_before[-1].start() > yes_before[-1].start()):
                continue
            score = 0.3  # bare, attached digits: too little to mask
            if re.search(_SEP, num):
                score = 0.7  # grouped with spaces, dots or dashes the way a phone number is written
            if yes_before or _YES_RE.search(after):
                score = max(score, 0.9)  # nearby context word (spaCy sometimes sees a location with 0.85)
            if pref:
                score = max(score, 0.95)  # international prefix
            results.append(RecognizerResult("PHONE_NUMBER", m.start(), m.end(), score))
        return results


_nlp = NlpEngineProvider(nlp_configuration={
    "nlp_engine_name": "spacy",
    "models": [{"lang_code": "it", "model_name": "it_core_news_md"}],
    "ner_model_configuration": {
        "model_to_presidio_entity_mapping": {"PER": "PERSON", "LOC": "LOCATION", "ORG": "ORGANIZATION"},
        "labels_to_ignore": ["MISC"],
    },
}).create_engine()


def _new_registry(with_spacy: bool) -> RecognizerRegistry:
    reg = RecognizerRegistry(supported_languages=["it"])
    reg.load_predefined_recognizers(languages=["it"], nlp_engine=_nlp)
    reg.remove_recognizer("PhoneRecognizer")  # Presidio's does not know Italian numbers
    reg.add_recognizer(ItalianPhoneRecognizer())
    if not with_spacy:
        reg.remove_recognizer("SpacyRecognizer")  # with GLiNER it finds the names itself
    return reg


# --- GLiNER2-PII engine (optional: requires `uv run --extra gliner pii-gateway`)
GLINER_MODEL = "fastino/gliner2-privacy-filter-PII-multi"
GLINER_COMMAND = "uv run --extra gliner pii-gateway"
# model label -> Presidio type (free-form labels like "organization" work: the model is zero-shot)
GLINER_LABEL_MAP = {
    "person": "PERSON",
    "address": "LOCATION", "street_address": "LOCATION", "city": "LOCATION",
    "state_or_region": "LOCATION", "postal_code": "LOCATION", "country": "LOCATION",
    "organization": "ORGANIZATION",
    "email": "EMAIL_ADDRESS", "phone_number": "PHONE_NUMBER",
    "date_of_birth": "DATE_OF_BIRTH",
    "medical condition": "HEALTH_DATA", "medication": "HEALTH_DATA",
    "password": "SECRET", "api_key": "SECRET", "access_token": "SECRET", "secret": "SECRET",
}
GLINER_CHUNK, GLINER_OVERLAP = 800, 150  # characters: the model has a length limit
GLINER_THRESHOLD = 0.3  # the real threshold is applied by the config, here we take everything plausible
_gliner_all = False  # True: query every label (used by "Try a text")

# --- bards.ai EU PII model (optional: requires `uv run --extra bardsai pii-gateway`), fp32 and int8 variants
BARDSAI_COMMAND = "uv run --extra bardsai pii-gateway"

# Optional engines: each has its own state: not_loaded | not_installed | loading | ready | error
OPTIONAL_ENGINES = ("gliner", "bardsai", "bardsai-int8")
INSTALL_COMMANDS = {"gliner": GLINER_COMMAND, "bardsai": BARDSAI_COMMAND, "bardsai-int8": BARDSAI_COMMAND}
optional = {e: {"state": "not_loaded", "model": None, "error": "", "load_seconds": None} for e in OPTIONAL_ENGINES}
gliner = optional["gliner"]
_BARDSAI_VARIANTS = ("bardsai", "bardsai-int8")  # they share the weights: only one is kept in memory


def engine_installed(engine: str) -> bool:
    import importlib.util
    modules = ("gliner2",) if engine == "gliner" else ("torch", "transformers", "safetensors")
    return all(importlib.util.find_spec(m) is not None for m in modules)


def gliner_installed() -> bool:
    return engine_installed("gliner")


def gliner_labels(all_types: bool = False) -> list[str]:
    return [e for e, t in GLINER_LABEL_MAP.items() if all_types or config["entities"].get(t)]


def text_chunks(text: str, size: int = GLINER_CHUNK, overlap: int = GLINER_OVERLAP):
    """Splits into overlapping chunks, cutting at a space/newline. Yields (start, chunk)."""
    n = len(text)
    if n <= size:
        yield 0, text
        return
    start = 0
    while start < n:
        end = min(n, start + size)
        if end < n:
            cut = max(text.rfind("\n", start + size // 2, end), text.rfind(" ", start + size // 2, end))
            if cut > start:
                end = cut
        yield start, text[start:end]
        if end >= n:
            return
        next_start = max(end - overlap, start + 1)
        space = text.find(" ", next_start, end)  # restart at the beginning of a word
        start = space + 1 if space != -1 else next_start


class GlinerRecognizer(EntityRecognizer):
    """Names, places, companies and more with GLiNER2-PII. Chunk offsets are remapped onto the whole text."""

    def __init__(self):
        super().__init__(supported_entities=sorted(set(GLINER_LABEL_MAP.values())), supported_language="it",
                         name="Gliner2PII")

    def load(self):
        pass

    def analyze(self, text, entities, nlp_artifacts=None):
        model = gliner["model"]
        labels = gliner_labels(_gliner_all)
        if model is None or not labels:
            return []
        results = []
        for start, chunk in text_chunks(text):
            r = model.extract_entities(chunk, labels, threshold=GLINER_THRESHOLD,
                                       include_confidence=True, include_spans=True)
            for label, items in (r.get("entities") or {}).items():
                type_ = GLINER_LABEL_MAP.get(label)
                for v in items:
                    if type_ and "start" in v:
                        if label == "postal_code" and v["text"].strip().isdigit() and len(v["text"].strip()) != 5:
                            continue  # 4-digit serial and order numbers are not postal codes
                        results.append(RecognizerResult(type_, start + v["start"], start + v["end"],
                                                        float(v.get("confidence", 0.5))))
        return results


class BardsaiRecognizer(EntityRecognizer):
    """Names, places, companies, ids... with the bards.ai model; the score is the words' type probability."""

    def __init__(self, engine: str):
        from .bardsai import LABEL_MAP
        self.engine = engine
        super().__init__(supported_entities=sorted(set(LABEL_MAP.values())), supported_language="it",
                         name="BardsaiPII")

    def load(self):
        pass

    def analyze(self, text, entities, nlp_artifacts=None):
        model = optional[self.engine]["model"]
        if model is None:
            return []
        return [RecognizerResult(t, s, e, round(float(sc), 4)) for s, e, t, sc in model.predict(text)]


ENGINE_NAMES = {"spacy": "spaCy Italian", "gliner": "GLiNER2-PII", "bardsai": "bards.ai EU PII (fp32)",
                "bardsai-int8": "bards.ai EU PII (int8)"}


def _load_engine(engine: str):
    t0 = time.time()
    st = optional[engine]
    try:
        import torch
        torch.set_num_threads(max(1, min(4, (os.cpu_count() or 2) // 2 or 1)))
        if engine == "gliner":
            from gliner2 import GLiNER2
            model = GLiNER2.from_pretrained(GLINER_MODEL)
        else:
            from .bardsai import load_model
            for other in _BARDSAI_VARIANTS:  # same weights: free the other variant first
                if other != engine and optional[other]["state"] == "ready":
                    optional[other].update(state="not_loaded", model=None, load_seconds=None)
            model = load_model(int8=engine == "bardsai-int8")
        st["model"] = model
        st["load_seconds"] = round(time.time() - t0, 1)
        st["state"] = "ready"
        print(f"{ENGINE_NAMES[engine]} ready ({st['load_seconds']} s).", flush=True)
        with LOCK:  # the active engine changes from now on: analyses made with spaCy are no longer valid
            forget_analyses()
    except Exception as e:  # noqa: BLE001
        st["state"], st["error"] = "error", f"{type(e).__name__}: {e}"[:300]
        print(f"{ENGINE_NAMES[engine]}: error:", st["error"], flush=True)


def request_engine(engine: str):
    """Starts (once) loading in a thread. Until it is ready spaCy is used."""
    st = optional[engine]
    if st["state"] in ("loading", "ready"):
        return
    if not engine_installed(engine):
        st["state"] = "not_installed"
        return
    st["state"], st["error"] = "loading", ""
    threading.Thread(target=_load_engine, args=(engine,), name=f"load-{engine}", daemon=True).start()


def request_gliner():
    request_engine("gliner")


def engine_state(engine: str) -> str:
    st = optional[engine]["state"]
    if st in ("not_loaded", "not_installed") and not engine_installed(engine):
        return "not_installed"
    return st


def gliner_state() -> str:
    return engine_state("gliner")


def effective_engine() -> str:
    e = config.get("engine")
    return e if e in optional and optional[e]["state"] == "ready" else "spacy"


_registry = _new_registry(with_spacy=True)
analyzer = AnalyzerEngine(nlp_engine=_nlp, registry=_registry, supported_languages=["it"])
analyzers = {"spacy": analyzer}
for _engine in OPTIONAL_ENGINES:  # the optional engines find the names themselves: no SpacyRecognizer
    _reg = _new_registry(with_spacy=False)
    _reg.add_recognizer(GlinerRecognizer() if _engine == "gliner" else BardsaiRecognizer(_engine))
    analyzers[_engine] = AnalyzerEngine(nlp_engine=_nlp, registry=_reg, supported_languages=["it"])
print("Model ready.", flush=True)

_ner_cache: dict[tuple, list[tuple[str, str, float]]] = {}  # (text, engine, labels) -> [(type, value, score)]
_ner_lock = threading.Lock()  # the NER models must not be used by two threads at once
engine_timings = {e: [0, 0.0] for e in ("spacy", *OPTIONAL_ENGINES)}  # engine -> [analyses, total milliseconds]

# State of the thread handling a request: the vault of its session and, for service requests
# (token counting), "known_only": Claude Code puts lists of skills, agents and tools there
# as plain text, without tags. No detection there, only the values already known.
thread_state = threading.local()


def find_entities(text: str, all_types: bool = False, cache: bool = True) -> list[tuple[str, str, float]]:
    """All the entities found in the text (unfiltered: the config applies the filters).
    all_types=True: with GLiNER also query the types that are switched off. cache=False: always re-analyze (for measuring)."""
    global _gliner_all
    engine = effective_engine()
    key = (hashlib.sha1(text.encode()).hexdigest(), engine,
           tuple(gliner_labels(all_types)) if engine == "gliner" else ())
    if cache and key in _ner_cache:
        return _ner_cache[key]
    with _ner_lock:
        _gliner_all = all_types
        t0 = time.perf_counter()
        engine_analyzer = analyzers[engine]
        # a single newline (text copied from a PDF, broken lines) or a non-breaking space
        # is read as a space: same length, so the positions found also hold on the real text
        ner_text = re.sub(r"(?<!\n)\n(?!\n)", " ", text).replace(" ", " ")
        results = engine_analyzer.analyze(text=ner_text, language="it", score_threshold=0.0)
        engine_timings[engine][0] += 1
        engine_timings[engine][1] += (time.perf_counter() - t0) * 1000
        thread_state.engine_ms = getattr(thread_state, "engine_ms", 0.0) + (time.perf_counter() - t0) * 1000
    # keep the non-overlapping ranges: highest score first, then the longest
    results.sort(key=lambda r: (-r.score, -(r.end - r.start)))
    taken, occupied = [], []
    for r in results:
        if any(r.start < e and s < r.end for s, e in occupied):
            continue
        value = text[r.start:r.end].strip()
        if len(value) < 2 or PLACEHOLDER_RE.fullmatch(value):
            continue
        occupied.append((r.start, r.end))
        taken.append((r.entity_type, value, round(r.score, 2)))
    if cache:
        _ner_cache[key] = taken
    return taken


def clear_cache():
    _ner_cache.clear()
