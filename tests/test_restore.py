import json

import pytest

from pii_gateway.vault import SessionVault, vault_for


@pytest.fixture
def mario(v):
    v.register("Mario Rossi", "PERSON")
    v.register("mario.rossi@example.com", "EMAIL_ADDRESS")
    return v


def test_restore_plain_text(mario):
    assert mario.restore("Dear PERSON_1 (EMAIL_1)") == "Dear Mario Rossi (mario.rossi@example.com)"


def test_restore_json_response(mario):
    msg = {"id": "msg_PERSON_1", "type": "message", "role": "assistant",
           "content": [{"type": "text", "text": "Ciao PERSON_1, scrivo a EMAIL_1"}],
           "stop_reason": "end_turn"}
    out = mario.restore_json(msg)
    assert out["content"][0]["text"] == "Ciao Mario Rossi, scrivo a mario.rossi@example.com"
    assert out["id"] == "msg_PERSON_1"  # ids are never rewritten
    assert out["stop_reason"] == "end_turn"


def test_restore_tool_use_input(mario):
    block = {"type": "tool_use", "id": "toolu_1", "name": "Bash",
             "input": {"command": "mail EMAIL_1", "args": ["PERSON_1", 3, None, True]}}
    out = mario.restore_json(block)
    assert out["input"] == {"command": "mail mario.rossi@example.com", "args": ["Mario Rossi", 3, None, True]}
    assert out["id"] == "toolu_1"


def test_signature_and_tool_use_id_preserved(mario):
    d = {"signature": "PERSON_1", "tool_use_id": "PERSON_1", "text": "PERSON_1"}
    assert mario.restore_json(d) == {"signature": "PERSON_1", "tool_use_id": "PERSON_1", "text": "Mario Rossi"}


def test_unknown_placeholder_left_alone(mario):
    assert mario.restore("PERSON_99 e EMAIL_7") == "PERSON_99 e EMAIL_7"


def test_placeholder_not_inside_longer_word(mario):
    assert mario.restore("XPERSON_1 PERSON_10") == "XPERSON_1 PERSON_10"


def test_restore_empty_vault():
    assert SessionVault().restore("PERSON_1") == "PERSON_1"


def test_sessions_are_separate():
    a, b = vault_for("aaaa"), vault_for("bbbb")
    a.register("Mario Rossi", "PERSON")
    b.register("Luisa Bianchi", "PERSON")
    assert a.restore("PERSON_1") == "Mario Rossi"
    assert b.restore("PERSON_1") == "Luisa Bianchi"


# --- name variants (vault.relink / register)

def test_surname_alone_shares_placeholder_of_full_name(v):
    v.register("Marco Bellini", "PERSON")
    assert v.replace_known("Bellini e Marco") == "PERSON_1 e PERSON_1"
    assert v.restore("PERSON_1") == "Marco Bellini"
    assert v.variants("PERSON_1") == ["Marco Bellini", "Bellini", "Marco"]


def test_name_match_is_case_insensitive_for_full_name(v):
    v.register("Marco Bellini", "PERSON")
    assert v.replace_known("MARCO BELLINI") == "PERSON_1"


def test_ambiguous_surname_stays_separate(v):
    v.register("Marco Bellini", "PERSON")
    v.register("Luca Bellini", "PERSON")
    out = v.replace_known("Marco Bellini, Luca Bellini, Bellini")
    p1, p2, p3 = out.split(", ")
    assert len({p1, p2, p3}) == 3
    assert v.restore(p3) == "Bellini"


def test_initial_does_not_merge(v):
    v.register("Marco Bellini", "PERSON")
    v.register("M. Bellini", "PERSON")
    assert v.values["M. Bellini"]["placeholder"] != v.values["Marco Bellini"]["placeholder"]


def test_name_particles_not_registered(v):
    v.register("Chiara Dal Molin", "PERSON")
    assert "Dal" not in v.values
    assert v.values["Molin"]["placeholder"] == v.values["Chiara Dal Molin"]["placeholder"]


def test_short_fragment_word_only_capitalized(v):
    v.register("Marco Bellini", "PERSON")
    # fragments are "word" entries: only matched with the capital letter
    assert v.replace_known("il marco polo") == "il marco polo"
    assert v.replace_known("Marco") == "PERSON_1"


def test_never_mask_blocks_fragment(v, cfg):
    cfg["never_mask"].append("Rossi")
    v.register("Mario Rossi", "PERSON")
    assert v.replace_known("Mario Rossi e Rossi") == "PERSON_1 e Rossi"


def test_vault_listing_and_save(tmp_path, mario):
    from pii_gateway import vault
    vault.save_vault()
    data = json.loads(vault.VAULT_FILE.read_text())
    assert any(s for s in data["sessions"])
    assert {r["placeholder"] for r in mario.listing()} == {"PERSON_1", "EMAIL_1"}
