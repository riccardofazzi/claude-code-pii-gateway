"""bards.ai engine: label mapping and word-level decoding with fake probabilities (no model needed)."""

from __future__ import annotations

import re

import numpy as np
import pytest

from pii_gateway import bardsai, detection, settings

LABELS = ["O", "B-PERSON_NAME", "I-PERSON_NAME", "B-PHONE_NUMBER", "I-PHONE_NUMBER", "B-IDENTIFYING_LINK",
          "I-IDENTIFYING_LINK", "B-PERSON_ROLE_OR_TITLE", "I-PERSON_ROLE_OR_TITLE", "B-LOCATION", "I-LOCATION"]
ID2LABEL = dict(enumerate(LABELS))


def fake_window(text: str, tags: dict[str, str], conf: float = 0.9):
    """One window with one token per whitespace-separated word. tags: word -> label (others are 'O')."""
    offs, probs = [], []
    for m in re.finditer(r"\S+", text):
        offs.append(m.span())
        p = np.full(len(LABELS), (1 - conf) / (len(LABELS) - 1), dtype=np.float32)
        p[LABELS.index(tags.get(m.group(), "O"))] = conf
        probs.append(p)
    return [(np.array(probs), offs, [1] * len(offs))]


def decode(text, tags, conf=0.9):
    dec = bardsai.Decoder(ID2LABEL)
    return [(text[s:e], t, round(sc, 2)) for s, e, t, sc in dec.decode(text, fake_window(text, tags, conf))]


def test_label_map_targets_are_gateway_types():
    assert set(bardsai.LABEL_MAP.values()) <= set(settings.ENTITY_LABELS)
    assert bardsai.LABEL_MAP["PERSON_NAME"] == "PERSON"
    assert bardsai.LABEL_MAP["POSTAL_ADDRESS"] == "LOCATION"
    assert bardsai.LABEL_MAP["PAYMENT_CARD_SECURITY"] == "SECRET"
    assert bardsai.LABEL_MAP["BANK_ACCOUNT_IDENTIFIER"] == "IBAN_CODE"
    assert "PERSON_ROLE_OR_TITLE" not in bardsai.LABEL_MAP  # ignored types


def test_adjacent_words_merge_and_score_is_type_probability():
    out = decode("Ciao Mario Rossi!", {"Mario": "B-PERSON_NAME", "Rossi!": "I-PERSON_NAME"})
    assert out == [("Mario Rossi", "PERSON_NAME", 0.91)]  # B+I mass pooled; edge punctuation trimmed


def test_b_and_i_mass_pooled_per_type():
    # the model is unsure between B- and I- of the same type: the word still gets the type
    text = "Mario"
    dec = bardsai.Decoder(ID2LABEL)
    p = np.zeros(len(LABELS), dtype=np.float32)
    p[LABELS.index("B-PERSON_NAME")], p[LABELS.index("I-PERSON_NAME")] = 0.4, 0.5
    p[0] = 0.1
    spans = dec.decode(text, [(np.array([p]), [(0, 5)], [1])])
    assert [(s, e, t) for s, e, t, _ in spans] == [(0, 5, "PERSON_NAME")]
    assert spans[0][3] == pytest.approx(0.9)


def test_new_entity_start_is_not_merged():
    text = "Mario Luigi"
    out = decode(text, {"Mario": "B-PERSON_NAME", "Luigi": "B-PERSON_NAME"})
    assert [o[0] for o in out] == ["Mario", "Luigi"]


def test_format_checks_drop_bad_spans():
    assert decode("tel abc", {"abc": "B-PHONE_NUMBER"}) == []  # a phone needs 5+ digits
    assert decode("tel 12345", {"12345": "B-PHONE_NUMBER"})[0][1] == "PHONE_NUMBER"
    assert decode("vai pippo", {"pippo": "B-IDENTIFYING_LINK"}) == []  # a link must look like a URL
    assert decode("vai a.com", {"a.com": "B-IDENTIFYING_LINK"})[0][1] == "IDENTIFYING_LINK"


def test_email_regex_overrides_model_spans():
    text = "scrivi a mario.rossi@example.it subito"
    out = decode(text, {"mario.rossi@example.it": "B-PERSON_NAME"})
    assert out == [("mario.rossi@example.it", "EMAIL_ADDRESS", 0.99)]


def test_empty_text_and_all_o():
    dec = bardsai.Decoder(ID2LABEL)
    assert dec.decode("   ", []) == []
    assert decode("niente di personale", {}) == []


def test_ignored_types_are_dropped_by_predict_mapping():
    text = "il direttore Mario"
    out = decode(text, {"direttore": "B-PERSON_ROLE_OR_TITLE", "Mario": "B-PERSON_NAME"})
    mapped = [(v, bardsai.LABEL_MAP[t]) for v, t, _ in out if t in bardsai.LABEL_MAP]
    assert mapped == [("Mario", "PERSON")]


def test_engine_selection_falls_back_to_spacy_until_ready():
    settings.config["engine"] = "bardsai-int8"
    state = detection.optional["bardsai-int8"]
    old = state["state"]
    try:
        state["state"] = "loading"
        assert detection.effective_engine() == "spacy"
        state["state"] = "ready"
        assert detection.effective_engine() == "bardsai-int8"
    finally:
        state["state"] = old
    assert set(detection.engine_timings) == {"spacy", "gliner", "bardsai", "bardsai-int8"}


@pytest.mark.skipif(not bardsai.model_cached(), reason="bardsai model not in the Hugging Face cache")
@pytest.mark.parametrize("int8", [False, True])
def test_real_model_finds_italian_pii(int8):
    pytest.importorskip("torch")
    pytest.importorskip("transformers")
    det = bardsai.load_model(int8=int8)
    text = "Sono Mario Rossi, codice fiscale RSSMRA80A01H501U, scrivetemi a mario.rossi@example.it."
    found = {(text[s:e], t) for s, e, t, _ in det.predict(text)}
    assert ("RSSMRA80A01H501U", "IT_FISCAL_CODE") in found
    assert ("mario.rossi@example.it", "EMAIL_ADDRESS") in found
