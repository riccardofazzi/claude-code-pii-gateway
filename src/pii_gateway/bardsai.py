"""bards.ai EU PII model (ModernBertForTokenClassification, 75 BIO labels, 24 EU languages).

Model: https://huggingface.co/bardsai/eu-pii-anonimization-multilang-v3 (Apache-2.0).

The word-level decoding below (512-token windows with stride 128, one label per word from the mean of
its sub-token probabilities with B-/I- mass pooled per entity type, merge rules, format checks, email
regex) is adapted from the model's own `pii_detector.py`, Copyright bards.ai, Apache-2.0
(http://www.apache.org/licenses/LICENSE-2.0). Differences: numpy instead of torch for the decoding (so it
can be tested without the model), and every span carries a score (mean type probability of its words).

This module imports nothing heavy at import time; torch/transformers are loaded by `load_model`.
"""

from __future__ import annotations

import re

import numpy as np

MODEL = "bardsai/eu-pii-anonimization-multilang-v3"

# model type -> gateway (Presidio) type; every other model type is ignored
LABEL_MAP = {
    "PERSON_NAME": "PERSON", "PERSON_ALIAS": "PERSON",
    "POSTAL_ADDRESS": "LOCATION", "LOCATION": "LOCATION", "GEO_LOCATION": "LOCATION",
    "ORGANIZATION_NAME": "ORGANIZATION",
    "EMAIL_ADDRESS": "EMAIL_ADDRESS",
    "PHONE_NUMBER": "PHONE_NUMBER",
    "IP_ADDRESS": "IP_ADDRESS",
    "URL": "URL", "IDENTIFYING_LINK": "URL",
    "DATE_TIME": "DATE_TIME",
    "DATE_OF_BIRTH": "DATE_OF_BIRTH",
    "HEALTH_DATA": "HEALTH_DATA",
    "AUTH_SECRET": "SECRET", "PAYMENT_CARD_SECURITY": "SECRET",
    "PAYMENT_CARD": "CREDIT_CARD",
    "BANK_ACCOUNT_IDENTIFIER": "IBAN_CODE",
    "PERSON_IDENTIFIER": "IT_FISCAL_CODE",
    "ORGANIZATION_IDENTIFIER": "IT_VAT_CODE",
    "DOCUMENT_IDENTIFIER": "IT_IDENTITY_CARD",
}

_EMAIL = re.compile(r"(?<![\w.+-])[\w.+-]+@[\w-]+(?:\.[\w-]+)*\.[A-Za-z]{2,}(?![\w-])")
_URLISH = re.compile(r"(https?://|www\.|\w\.[a-z]{2,}\b|/\w)", re.I)
_WORD = re.compile(r"[^\s,;|\"<>()\[\]{}*^]+")
_ID_TYPES = ("PERSON_IDENTIFIER", "BANK_ACCOUNT_IDENTIFIER", "PAYMENT_CARD", "ACCOUNT_IDENTIFIER",
             "DOCUMENT_IDENTIFIER", "VEHICLE_IDENTIFIER")


def valid(text: str, s: int, e: int, t: str) -> bool:
    """Format check per type: a link must look like a URL, phones and ID numbers need digits."""
    v = text[s:e]
    dg = sum(c.isdigit() for c in v)
    if t == "IDENTIFYING_LINK":
        return bool(_URLISH.search(v))
    if t == "PHONE_NUMBER":
        return dg >= 5
    if t in _ID_TYPES:
        return dg >= 2
    return True


def softmax(logits: np.ndarray) -> np.ndarray:
    z = logits - logits.max(-1, keepdims=True)
    e = np.exp(z)
    return e / e.sum(-1, keepdims=True)


class Decoder:
    """Turns per-token label probabilities into scored character spans."""

    def __init__(self, id2label: dict, max_len: int = 512, stride: int = 128):
        self.id2label = {int(k): v for k, v in id2label.items()}
        self.max_len, self.stride = max_len, stride
        n = len(self.id2label)
        self.types = sorted({lab.split("-", 1)[1] for lab in self.id2label.values() if lab != "O"})
        tix = {t: i for i, t in enumerate(self.types)}
        self.M = np.zeros((n, len(self.types) + 1), dtype=np.float32)  # label -> type (last column = O)
        for i in range(n):
            lab = self.id2label[i]
            self.M[i, len(self.types) if lab == "O" else tix[lab.split("-", 1)[1]]] = 1
        self.is_b = np.array([1.0 if self.id2label[i].startswith(("B-", "S-")) else 0.0 for i in range(n)],
                             dtype=np.float32)

    def char_probs(self, text: str, windows) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
        """windows: iterable of (probs [T, L], offsets [T, 2], mask [T]), one per sliding window."""
        n = len(text)
        acc = np.zeros((n, len(self.types) + 1), dtype=np.float32)
        cnt = np.zeros(n, dtype=np.float32)
        bmass = np.zeros(n, dtype=np.float32)
        for probs, offs, mask in windows:
            pt, pb = probs @ self.M, probs @ self.is_b
            for j, (s, e) in enumerate(offs):
                if e <= s or mask[j] == 0:
                    continue
                while s < e - 1 and text[s].isspace():  # byte-BPE offsets include the leading space
                    s += 1
                acc[s] += pt[j]
                cnt[s] += 1
                bmass[s] += pb[j]
        return acc, cnt, bmass

    def word_spans(self, text: str, windows) -> list[tuple[int, int, str, float]]:
        acc, cnt, bmass = self.char_probs(text, windows)
        o = len(self.types)
        spans: list[list] = []  # [start, end, type, [word scores]]
        for m in _WORD.finditer(text):
            ws, we = m.start(), m.end()
            while ws < we and text[ws] in "([{<\"'«„":
                ws += 1
            while we > ws and text[we - 1] in ")]}>\"'».,;:!?":
                we -= 1
            if we <= ws:
                continue
            sel = cnt[ws:we] > 0
            if not sel.any():
                continue
            v = acc[ws:we][sel].sum(0) / cnt[ws:we][sel].sum()
            k = int(v.argmax())
            if k == o:
                continue
            first = int(sel.nonzero()[0][0])
            startb = bmass[ws + first] / max(cnt[ws + first], 1)
            t = self.types[k]
            if (spans and spans[-1][2] == t and text[spans[-1][1]:ws].strip(" ,-/.()") == ""
                    and "\n\n" not in text[spans[-1][1]:ws] and startb < 0.5):
                spans[-1][1] = we
                spans[-1][3].append(float(v[k]))
            else:
                spans.append([ws, we, t, [float(v[k])]])
        return [(s, e, t, sum(sc) / len(sc)) for s, e, t, sc in spans]

    def decode(self, text: str, windows) -> list[tuple[int, int, str, float]]:
        """Scored spans (start, end, model type, score), sorted; emails come from the regex (score 0.99)."""
        if not text.strip():
            return []
        spans = [s for s in self.word_spans(text, windows) if valid(text, s[0], s[1], s[2])]
        em = [(m.start(), m.end()) for m in _EMAIL.finditer(text)]
        if em:
            spans = [s for s in spans if not any(s[0] < b and a < s[1] for a, b in em)]
            spans += [(a, b, "EMAIL_ADDRESS", 0.99) for a, b in em]
        return sorted(spans)


class BardsaiDetector:
    """Model + tokenizer + decoder. `predict(text)` returns (start, end, gateway type, score) triples."""

    def __init__(self, model, tok, device: str = "cpu", batch: int = 8):
        self.model, self.tok, self.device, self.batch = model, tok, device, batch
        self.decoder = Decoder(model.config.id2label)

    def _windows(self, text: str):
        import torch
        enc = self.tok(text, return_offsets_mapping=True, truncation=True, max_length=self.decoder.max_len,
                       stride=self.decoder.stride, return_overflowing_tokens=True, padding=True,
                       return_tensors="pt")
        offs, ids, mask = enc["offset_mapping"], enc["input_ids"], enc["attention_mask"]
        for i in range(0, ids.shape[0], self.batch):
            with torch.inference_mode():
                logits = self.model(input_ids=ids[i:i + self.batch].to(self.device),
                                    attention_mask=mask[i:i + self.batch].to(self.device)).logits
            probs = softmax(logits.float().cpu().numpy())
            for w in range(probs.shape[0]):
                yield probs[w], offs[i + w].tolist(), mask[i + w].tolist()

    def predict(self, text: str) -> list[tuple[int, int, str, float]]:
        if not text.strip():
            return []
        spans = self.decoder.decode(text, self._windows(text))
        return [(s, e, LABEL_MAP[t], sc) for s, e, t, sc in spans if t in LABEL_MAP]


def _quantize(model):
    """Dynamic int8 quantization of the Linear layers (macOS ARM only has qnnpack)."""
    import torch
    engines = torch.backends.quantized.supported_engines
    if torch.backends.quantized.engine not in engines or "fbgemm" not in engines:
        if "fbgemm" not in engines and "qnnpack" not in engines:
            raise RuntimeError(f"int8 not available: quantized engines {list(engines)}")
        torch.backends.quantized.engine = "fbgemm" if "fbgemm" in engines else "qnnpack"
    return torch.ao.quantization.quantize_dynamic(model, {torch.nn.Linear}, dtype=torch.qint8)


def load_model(int8: bool = False) -> BardsaiDetector:
    import torch
    from transformers import AutoModelForTokenClassification, AutoTokenizer
    try:  # the weights are normally in the local cache: do not touch the network if so
        tok = AutoTokenizer.from_pretrained(MODEL, local_files_only=True)
        model = AutoModelForTokenClassification.from_pretrained(MODEL, dtype=torch.float32, local_files_only=True)
    except Exception:  # noqa: BLE001
        tok = AutoTokenizer.from_pretrained(MODEL)
        model = AutoModelForTokenClassification.from_pretrained(MODEL, dtype=torch.float32)
    model.eval()
    if int8:
        model = _quantize(model)
    return BardsaiDetector(model, tok)


def model_cached() -> bool:
    """True if the weights are already in the Hugging Face cache (used to skip the model test)."""
    try:
        from huggingface_hub import try_to_load_from_cache
        return isinstance(try_to_load_from_cache(MODEL, "model.safetensors"), str)
    except Exception:  # noqa: BLE001
        return False
