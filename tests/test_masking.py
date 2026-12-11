import pytest

from pii_gateway.redaction import PLACEHOLDER_NOTE, mask_blocks, mask_request, mask_text

IT = "Il cliente Mario Rossi ha email mario.rossi@example.com e telefono 333 1234567."
EN = "Please contact Mario Rossi at mario.rossi@example.com or call +39 333 1234567."


def test_italian_name_email_phone(count):
    out = mask_text(IT, count)
    assert out == "Il cliente PERSON_1 ha email EMAIL_1 e telefono PHONE_1."
    assert "Mario" not in out and "example.com" not in out


def test_english_name_email_phone(count):
    out = mask_text(EN, count)
    assert "PERSON_1" in out and "EMAIL_1" in out and "PHONE_1" in out
    assert "Rossi" not in out and "1234567" not in out


def test_fiscal_code_iban_vat(count):
    out = mask_text("Codice fiscale RSSMRA80A01H501U, IBAN IT60X0542811101000000123456, partita IVA 12345678903.", count)
    assert out == "Codice fiscale FISCAL_CODE_1, IBAN IBAN_1, partita IVA VAT_NUMBER_1."


def test_same_value_same_placeholder(count):
    out = mask_text("Mario Rossi ha scritto. Poi Mario Rossi ha risposto, mail mario.rossi@example.com e mario.rossi@example.com.", count)
    assert out.count("PERSON_1") == 2
    assert out.count("EMAIL_1") == 2
    assert "PERSON_2" not in out and "EMAIL_2" not in out


def test_same_value_across_calls(count):
    a = mask_text("Scrivi a mario.rossi@example.com", count)
    b = mask_text("Rispondi a mario.rossi@example.com", count)
    assert a.endswith("EMAIL_1") and b.endswith("EMAIL_1")


def test_different_people_different_numbers(count, v):
    out = mask_text("Mario Rossi incontra Luisa Bianchi domani.", count)
    assert "PERSON_1" in out and "PERSON_2" in out
    assert v.inverse["PERSON_1"] != v.inverse["PERSON_2"]
    out2 = mask_text("Scrivi a mario.rossi@example.com e a luisa.bianchi@example.com", count)
    assert "EMAIL_1" in out2 and "EMAIL_2" in out2


def test_never_mask_untouched(count):
    out = mask_text("Claude Code e Anthropic aiutano Mario Rossi con Bash e Read.", count)
    for word in ("Claude Code", "Anthropic", "Bash", "Read"):
        assert word in out
    assert "Rossi" not in out


def test_never_mask_custom_word(count, cfg):
    cfg["never_mask"].append("Mario Rossi")
    assert mask_text("Parla Mario Rossi.", count) == "Parla Mario Rossi."


def test_always_mask_word(count, cfg):
    cfg["always_mask"] = ["ProgettoZeta"]
    out = mask_text("Il ProgettoZeta parte domani.", count)
    assert out == "Il CONFIDENTIAL_1 parte domani."


def test_disabled_gateway_is_noop(count, cfg):
    cfg["enabled"] = False
    assert mask_text(IT, count) == IT


def test_system_reminder_untouched(count):
    reminder = "<system-reminder>Contatto: Mario Rossi, mario.rossi@example.com</system-reminder>"
    out = mask_blocks(f"Scrivi a Luisa Bianchi.\n{reminder}", count)
    assert reminder in out
    assert "Luisa" not in out


def test_system_reminder_in_message_list(count):
    reminder = "<system-reminder>Mario Rossi mario.rossi@example.com</system-reminder>"
    out = mask_blocks([{"type": "text", "text": reminder}], count)
    assert out == [{"type": "text", "text": reminder}]


def _body():
    return {
        "model": "claude-sonnet-4-5",
        "max_tokens": 1024,
        "metadata": {"user_id": '{"session_id": "abcd1234-0000"}'},
        "system": [
            {"type": "text", "text": "You are Claude Code. Contact Mario Rossi.",
             "cache_control": {"type": "ephemeral", "scope": "global"}},
            {"type": "text", "text": "Project owner: Luisa Bianchi"},
        ],
        "tools": [{"name": "Bash", "description": "run", "input_schema": {"type": "object"}}],
        "messages": [
            {"role": "user", "content": [
                {"type": "text", "text": "<system-reminder>Mario Rossi</system-reminder>"},
                {"type": "text", "text": "Scrivi a Mario Rossi, email mario.rossi@example.com."}]},
            {"role": "assistant", "content": [
                {"type": "text", "text": "Cerco il contatto."},
                {"type": "tool_use", "id": "toolu_1", "name": "Bash",
                 "input": {"command": "grep mario.rossi@example.com contatti.txt", "n": 3}}]},
            {"role": "user", "content": [
                {"type": "tool_result", "tool_use_id": "toolu_1",
                 "content": "Mario Rossi, tel 333 1234567"},
                {"type": "tool_result", "tool_use_id": "toolu_2",
                 "content": [{"type": "text", "text": "Fattura per mario.rossi@example.com"}]}]},
        ],
    }


def test_mask_request_keeps_structure(count):
    body = _body()
    snapshot = repr(body)
    out = mask_request(body, count)
    assert repr(body) == snapshot, "input must not be mutated"
    assert out["model"] == body["model"] and out["tools"] == body["tools"] and out["metadata"] == body["metadata"]
    assert [m["role"] for m in out["messages"]] == ["user", "assistant", "user"]
    # system untouched (mask_system off) plus the placeholder note appended
    assert out["system"][:2] == body["system"]
    assert out["system"][2] == {"type": "text", "text": PLACEHOLDER_NOTE}
    u1, a, u2 = out["messages"]
    assert u1["content"][0]["text"] == "<system-reminder>Mario Rossi</system-reminder>"
    assert u1["content"][1]["text"] == "Scrivi a PERSON_1, email EMAIL_1."
    assert a["content"][0] == {"type": "text", "text": "Cerco il contatto."}
    tu = a["content"][1]
    assert (tu["type"], tu["id"], tu["name"]) == ("tool_use", "toolu_1", "Bash")
    assert tu["input"] == {"command": "grep EMAIL_1 contatti.txt", "n": 3}
    r1, r2 = u2["content"]
    assert r1 == {"type": "tool_result", "tool_use_id": "toolu_1", "content": "PERSON_1, tel PHONE_1"}
    assert r2["tool_use_id"] == "toolu_2"
    assert r2["content"] == [{"type": "text", "text": "Fattura per EMAIL_1"}]


def test_mask_request_system_string_not_touched_by_default(count):
    body = {"system": "Mario Rossi", "messages": [{"role": "user", "content": "Ciao"}]}
    assert mask_request(body, count)["system"] == "Mario Rossi"


def test_mask_request_mask_system_option(count, cfg):
    cfg["mask_system"] = True
    out = mask_request({"system": "Owner: Mario Rossi mario.rossi@example.com", "messages": []}, count)
    assert "Rossi" not in out["system"] and "EMAIL_1" in out["system"]


def test_mask_request_thread_continue_untouched(count):
    body = {"thread": {"type": "continue"}, "system": [{"type": "text", "text": "x"}],
            "messages": [{"role": "user", "content": "Scrivi a mario.rossi@example.com"}]}
    out = mask_request(body, count)
    assert out["system"] == body["system"]  # no note added: error 400 otherwise
    assert out["messages"][0]["content"] == "Scrivi a EMAIL_1"


# --- partially overlapping values of the same type ---

def _vault_with(*items):
    from pii_gateway.vault import SessionVault
    v = SessionVault()
    for value, type_ in items:
        v.register(value, type_)
    return v


def test_partial_overlap_same_type_merges(cfg):
    cfg["entities"]["LOCATION"] = True
    text = "Via dei Salici 14, 35127 Padova (PD)"
    v = _vault_with(("Via dei Salici 14", "LOCATION"), ("dei Salici 14, 35127 Padova (PD", "LOCATION"))
    v.merge_overlapping(text)
    assert "Via dei Salici 14, 35127 Padova (PD" in v.values
    out = v.replace_known(text)
    assert "35127" not in out and "Salici" not in out
    assert v.restore(out) == text
    # the short value is still used where it appears alone
    alone = "Abito in Via dei Salici 14 da anni."
    out2 = v.replace_known(alone)
    assert "Salici" not in out2 and v.restore(out2) == alone


def test_containment_creates_nothing_person(cfg):
    text = "Mario Rossi e poi Mario Rossi"
    v = _vault_with(("Mario Rossi", "PERSON"))   # also registers "Mario" and "Rossi"
    before = set(v.values)
    v.merge_overlapping(text)
    assert set(v.values) == before
    out = v.replace_known(text)
    assert out == "PERSON_1 e poi PERSON_1"
    assert len({i["placeholder"] for i in v.values.values()}) == 1
    assert v.restore(out) == text


def test_contained_address_creates_nothing(cfg):
    cfg["entities"]["LOCATION"] = True
    text = "Via dei Salici 14, 35127 Padova (PD)"
    v = _vault_with(("Via dei Salici 14, 35127 Padova (PD)", "LOCATION"), ("Via dei Salici 14", "LOCATION"))
    before = set(v.values)
    v.merge_overlapping(text)
    assert set(v.values) == before
    out = v.replace_known(text)
    assert "Salici" not in out and v.restore(out) == text


def test_different_types_do_not_merge(cfg):
    cfg["entities"]["LOCATION"] = True
    cfg["entities"]["ORGANIZATION"] = True
    text = "Via dei Salici 14, 35127 Padova (PD)"
    v = _vault_with(("Via dei Salici 14", "LOCATION"), ("dei Salici 14, 35127 Padova (PD", "ORGANIZATION"))
    before = set(v.values)
    v.merge_overlapping(text)
    assert set(v.values) == before
