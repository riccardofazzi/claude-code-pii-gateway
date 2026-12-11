"""Plain-text trace (values that left unmasked) and masking of values inside file names (slugs)."""

import pytest
from fastapi.testclient import TestClient

from pii_gateway import history, plaintext, server  # noqa: F401  (server opens the history database)
from pii_gateway.redaction import MaskCount, mask_json, mask_request, mask_text, slug_copy, text_to_analyze
from pii_gateway.vault import vault_for

GREP = ('fatture/01-termoidraulica-bellotto-s-n-c.txt:CLIENTE: Termoidraulica Bellotto S.n.c.\n'
        'fatture/01-termoidraulica-bellotto-s-n-c.txt:Via Roma 12, 35100 Padova (PD)\n')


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


# ---------------------------------------------------------------- plain-text trace

def _record_incident(session, cfg):
    """Prompt about Padova, Claude greps fatture/, the result goes out; LOCATION and ORGANIZATION are off."""
    cfg["entities"].update({"LOCATION": False, "ORGANIZATION": False})
    q = {"role": "user", "content": "Dimmi i clienti vicino a Padova"}
    tool_use = {"type": "tool_use", "id": "toolu_g1", "name": "Bash", "input": {"command": "grep -r Padova fatture/"}}
    r1 = {"model": "m", "messages": [q]}
    s1, turn = history.new_step(session, "/proj", q["content"], "user_message", "", "m", {}, [])
    history.close_step(s1, turn, "Bash", {"request_before": r1, "request_after": mask_request(r1, MaskCount()),
                                          "response_before": {"content": [tool_use]}}, "in_progress", tools=["Bash"])
    r2 = {"model": "m", "messages": [q, {"role": "assistant", "content": [tool_use]},
                                    {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "toolu_g1",
                                                                 "content": GREP}]}]}
    s2, _ = history.new_step(session, "/proj", "", "tool_result", "", "m", {}, [])
    answer = {"content": [{"type": "text", "text": "Vicino a Padova: Termoidraulica Bellotto S.n.c., Via Roma 12."}]}
    history.close_step(s2, turn, "text", {"request_before": r2, "request_after": mask_request(r2, MaskCount()),
                                          "response_before": answer}, "done", tools=[])
    return s1, s2, turn


def test_trace_reports_values_sent_in_clear(cfg):
    s1, s2, turn = _record_incident("trace001", cfg)
    t = plaintext.trace("trace001")
    items = {i["value"]: i for i in t["items"]}
    # "Padova" is in the prompt itself (step 1, user text) ...
    assert items["Padova"]["step"] == s1 and items["Padova"]["source"] == "user text"
    assert items["Padova"]["type"] == "LOCATION" and items["Padova"]["reason"] == "type off"
    # ... the city in the grep result (step 2) with the tool and its input
    roma = items["Roma"]
    assert roma["step"] == s2 and roma["turn"] == turn and roma["source"] == "tool result"
    assert roma["tool"] == "Bash" and "grep -r Padova fatture/" in roma["tool_input"]
    assert roma["reason"] == "type off" and roma["repeated"] is True and roma["repeated_step"] == s2
    assert items["Padova"]["repeated"] is True
    assert t["by_step"][s2] == len([i for i in t["items"] if i["step"] == s2])
    assert "current engine" in t["note"]


def test_trace_lists_each_value_once_at_its_first_step(cfg):
    s1, s2, _ = _record_incident("trace002", cfg)
    t = plaintext.trace("trace002")
    values = [i["value"].casefold() for i in t["items"]]
    assert len(values) == len(set(values))
    assert all(i["step"] == s2 for i in t["items"] if i["source"] == "tool result")
    # step 2 resends the prompt: "Padova" must not be reported again there
    assert sum(1 for i in t["items"] if i["value"] == "Padova") == 1


def test_trace_nothing_when_types_are_on(cfg):
    """Masked values leave only placeholders: nothing to report."""
    cfg["entities"].update({"LOCATION": True, "ORGANIZATION": True})
    session = "trace003"
    q = {"role": "user", "content": "Cliente Mario Rossi"}
    r = {"model": "m", "messages": [q]}
    s, turn = history.new_step(session, "/p", "x", "user_message", "", "m", {}, [])
    history.close_step(s, turn, "text", {"request_before": r, "request_after": mask_request(r, MaskCount()),
                                         "response_before": {"content": []}}, "done")
    assert plaintext.trace(session)["items"] == []


def test_trace_cache_invalidated_by_new_steps_and_config(cfg):
    _record_incident("trace004", cfg)
    a = plaintext.trace("trace004")
    assert plaintext.trace("trace004") is a
    cfg["threshold"] = 0.99
    b = plaintext.trace("trace004")
    assert b is not a and {i["reason"] for i in b["items"]} <= {"type off", "below threshold"}
    s, turn = history.new_step("trace004", "/proj", "", "tool_result", "", "m", {}, [])
    history.close_step(s, turn, "text", {"request_before": {"messages": []}, "request_after": {"messages": []},
                                         "response_before": {"content": []}}, "done")
    assert plaintext.trace("trace004") is not b


def test_api_plaintext_endpoint(cfg):
    _record_incident("trace005", cfg)
    r = TestClient(server.app).get("/api/plaintext", params={"session": "trace005"})
    assert r.status_code == 200
    data = r.json()
    assert data["count"] == len(data["items"]) > 0 and "by_step" in data
