"""Masking of values inside file names (slugs)."""

import pytest

from pii_gateway.redaction import mask_json, mask_text, slug_copy, text_to_analyze
from pii_gateway.vault import vault_for

# ---------------------------------------------------------------- slugs

@pytest.fixture
def known(cfg):
    cfg["entities"].update({"ORGANIZATION": True, "LOCATION": True})
    v = vault_for("")
    v.register("Termoidraulica Bellotto S.n.c.", "ORGANIZATION")
    v.register("Mario Rossi", "PERSON")
    return v


def test_slug_of_known_value_is_masked(known, count):
    out = mask_text("fatture/01-termoidraulica-bellotto-s-n-c.txt e mario_rossi_cv.pdf", count, use_model=False)
    assert "bellotto" not in out and "rossi" not in out.lower()
    assert out.startswith("fatture/01-COMPANY_") and "PERSON_" in out and out.endswith("_cv.pdf")


def test_slug_without_legal_form_is_masked(known, count):
    out = mask_text("02-termoidraulica-bellotto.txt / Termoidraulica_Bellotto_SNC.pdf", count, use_model=False)
    assert "ellotto" not in out


def test_slug_restore_is_byte_exact_for_tool_input(known, count):
    """Claude writes the placeholder inside a path: the real path must come back untouched."""
    masked = mask_text("fatture/01-termoidraulica-bellotto-s-n-c.txt", count, use_model=False)
    assert masked != "fatture/01-termoidraulica-bellotto-s-n-c.txt"
    tool_use = {"type": "tool_use", "id": "toolu_1", "name": "Read", "input": {"file_path": f"/x/{masked}"}}
    restored = known.restore_json(tool_use)
    assert restored["input"]["file_path"] == "/x/fatture/01-termoidraulica-bellotto-s-n-c.txt"
    assert known.restore(masked.replace("fatture/", "clienti/")) == "clienti/01-termoidraulica-bellotto-s-n-c.txt"


def test_each_spelling_restores_to_itself(known, count):
    text = "mario_rossi_cv.pdf Mario_Rossi_CV.pdf MARIO-ROSSI.doc Mario-Rossi-CV.pdf"
    masked = mask_text(text, count, use_model=False)
    assert "ossi" not in masked
    assert known.restore(masked) == text


def test_readable_value_still_restores_readable(known, count):
    text = "Cliente Termoidraulica Bellotto S.n.c. (file 01-termoidraulica-bellotto-s-n-c.txt) di Mario Rossi"
    masked = mask_text(text, count, use_model=False)
    assert known.restore(masked) == text
    assert "ellotto" not in masked


def test_slug_value_detected_in_same_text_is_masked(count):
    text = "Ho incontrato Giulia Fornasier ieri. La scheda e' in clienti/giulia_fornasier_scheda.pdf"
    out = mask_text(text, count)
    assert "ornasier" not in out
    assert vault_for("").restore(out) == text


def test_name_seen_only_in_a_file_name_is_detected(count):
    """The NER gets a readable same-length copy of the file name, so it can find a name it never saw."""
    text = "clienti/giulia_fornasier_scheda.pdf"
    out = mask_text(text, count)
    assert "ornasier" not in out and out.endswith("_scheda.pdf")
    assert vault_for("").restore(out) == text


def test_no_false_slug_match_on_unrelated_words(known, count):
    text = "mario-kart.txt rossini_budget.xlsx bellottone-note.md termoidraulica-generale.txt mariorossi.txt"
    assert mask_text(text, count, use_model=False) == text


def test_email_with_slug_shape_is_not_cut(known, count):
    out = mask_text("scrivi a mario.rossi@example.com", count, use_model=False)
    assert "@example.com" in out and "mario.rossi" in out


def test_slug_in_tool_use_input_masked_with_known_values_only(known, count):
    masked = mask_json({"command": "cat fatture/01-termoidraulica-bellotto-s-n-c.txt"}, count)
    assert "bellotto" not in masked["command"]
    assert known.restore_json(masked) == {"command": "cat fatture/01-termoidraulica-bellotto-s-n-c.txt"}


def test_placeholder_next_to_underscore_is_restored(known):
    known.register("Padova", "LOCATION")
    assert known.restore("a_LOCATION_1_cv") == "a_Padova_cv"
    assert known.restore("xLOCATION_1") == "xLOCATION_1"   # a letter before it: not a placeholder


def test_slug_copy_same_length_and_selective():
    t = "fatture/01-termoidraulica-bellotto-s-n-c.txt mario_rossi@example.com https://a-b.com/x well-known"
    c = slug_copy(t)
    assert len(c) == len(t)
    assert "Termoidraulica Bellotto S N C" in c
    assert "mario_rossi@example.com" in c and "https://a-b.com/x" in c and "well-known" in c
    assert text_to_analyze(t) == c
