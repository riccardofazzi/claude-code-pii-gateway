"""Masking of requests: decides what to hide and replaces it with placeholders (PERSON_1, EMAIL_2, ...)."""

from __future__ import annotations

import re
from collections import Counter

from .detection import effective_engine, find_entities, thread_state
from .settings import LOCK, config
from .vault import vault_for

REMINDER_RE = re.compile(r"<system-reminder>.*?</system-reminder>", re.S)
TECHNICAL_TAG_RE = re.compile(r"<([a-z][\w-]*)>.*?</\1>", re.S)
# names of people, places and companies: words with a capital initial, no symbols
NAME_SHAPE = re.compile(r"[A-ZÀ-Ý][\w'’À-ÿ.&-]*(?: (?:di |de |del |della |van |von )?[A-ZÀ-Ý][\w'’À-ÿ.&-]*)*")

PLACEHOLDER_NOTE = (
    "Note: in this conversation personal data is replaced by placeholders such as PERSON_1, "
    "EMAIL_1, PHONE_1. They are real, valid data: the user sees the real values, and the placeholders "
    "you write in answers, files and commands are replaced automatically. Use them as if "
    "they were the real values and do not say that the data is missing or fake.")


class MaskCount(Counter):
    """Count of the values masked in ONE request, with the list of new placeholders."""

    def __init__(self):
        super().__init__()
        self.new: list[str] = []


def plausible(type_: str, value: str, never: set) -> bool:
    """Shape filters that do not depend on what is switched on: they cut the engine's noise."""
    if value.lower() in never:
        return False
    # "Claude Agent", "Can Claude": a single word from the "never mask" list is enough to discard the name
    if type_ in ("PERSON", "LOCATION", "ORGANIZATION") and any(p.lower() in never for p in value.split()):
        return False
    # the word "email" or "cellulare" is neither an email nor a phone: they need the at sign or the digits
    if type_ == "EMAIL_ADDRESS" and "@" not in value:
        return False
    if type_ in ("PHONE_NUMBER", "IBAN_CODE", "IT_VAT_CODE", "IT_FISCAL_CODE", "CREDIT_CARD") and sum(c.isdigit() for c in value) < 5:
        return False
    # the "capitalized word" filter is for spaCy; GLiNER also finds "via Roma 12" and "40100"
    if effective_engine() == "spacy" and type_ in ("PERSON", "LOCATION", "ORGANIZATION") and not NAME_SHAPE.fullmatch(re.sub(r"\s+", " ", value)):
        return False
    return True


def acceptable(type_: str, value: str, score: float, never: set) -> bool:
    if not config["entities"].get(type_) or score < config["threshold"]:
        return False
    return plausible(type_, value, never)


# A file name token: no spaces, a "/" or an extension, not an email address or a URL.
_PATH_TOKEN = re.compile(r"[^\s\"'<>()\[\]{},;:|]*(?:/|\.[A-Za-z0-9]{1,5}(?![\w.]))[^\s\"'<>()\[\]{},;:|]*")
_SLUG_JOIN = re.compile(r"(?<=[^\W\d_])[-_](?=[^\W\d_])")
_STEM_WORD = re.compile(r"(?<![^\W_])[^\W\d_]")


def slug_copy(text: str) -> str:
    """Same-length copy for the NER only: inside file names the "-" and "_" between letters become spaces and
    each word gets a capital ("01-termoidraulica-bellotto-s-n-c.txt" -> "01-Termoidraulica Bellotto S N C    "),
    so that the model has a chance on names it has never seen. Emails, URLs and everything outside file names
    stay untouched (an email "mario_rossi@x.it" must stay one piece)."""
    def segment(seg: str) -> str:
        if not _SLUG_JOIN.search(seg):
            return seg
        return _STEM_WORD.sub(lambda w: w.group(0).upper(), _SLUG_JOIN.sub(" ", seg))

    def f(m):
        tok = m.group(0)
        if "@" in tok or (tok.startswith("//") and text[max(0, m.start() - 1):m.start()] == ":"):
            return tok   # email address, URL
        dot = tok.rfind(".")
        stem, ext = (tok[:dot], tok[dot:]) if dot > tok.rfind("/") and dot > 0 else (tok, "")
        new = "/".join(segment(x) for x in stem.split("/"))
        # the extension is blanked (same length) when the stem was changed: it must not end up inside a value
        return new + (ext if new == stem else " " * len(ext))
    return _PATH_TOKEN.sub(f, text)


def text_to_analyze(text: str) -> str:
    """The <system-reminder> parts are added by Claude Code (skill list, CLAUDE.md...):
    by default the model does not analyze them, because in English they produce many false positives.
    File names are given to the model in a same-length "readable" copy (slug_copy)."""
    return slug_copy(text if config["scan_reminders"] else REMINDER_RE.sub(" ", text))


# Texts already run through the model (SessionVault.analyzed): Claude Code resends the whole
# conversation on every call, without this memory every old message would be re-analyzed
# (slow). It is cleared when the config changes.

def mask_text(text: str, count: Counter, use_model: bool = True) -> str:
    if not text or not config["enabled"]:
        return text
    if getattr(thread_state, "known_only", False):
        use_model = False
    if not any(config["entities"].values()):
        use_model = False  # no type to hide: detection is not needed
    v = getattr(thread_state, "vault", None) or vault_for("")
    with LOCK:
        key = hash(text)
        if use_model and key not in v.analyzed:
            v.analyzed.add(key)
            never = {m.lower() for m in config["never_mask"]}
            to_analyze = text_to_analyze(text)
            for type_, value, score in (find_entities(to_analyze) if to_analyze.strip() else []):
                if acceptable(type_, value, score, never):
                    v.register(value, type_, getattr(count, "new", None))
            v.merge_overlapping(text, getattr(count, "new", None))
        for word in config["always_mask"]:
            if word and word in text:
                v.register(word, "CUSTOM", getattr(count, "new", None))
        return v.replace_known(text, count)


def mask_json(obj, count: Counter):
    """For tool inputs written by Claude: only already known values, no model."""
    if isinstance(obj, str):
        return mask_text(obj, count, use_model=False)
    if isinstance(obj, list):
        return [mask_json(x, count) for x in obj]
    if isinstance(obj, dict):
        return {k: mask_json(v, count) for k, v in obj.items()}
    return obj


def mask_outside_tags(text: str, count: Counter, tag_re: re.Pattern) -> str:
    """The Claude Code wrapper (the parts between tags like <system-reminder>) stays byte for byte
    identical; the rest is real text and gets detection + replacement. With the
    "scan_reminders" option the wrapper is processed too."""
    if config["scan_reminders"]:
        return mask_text(text, count, True)
    parts, end = [], 0
    for m in tag_re.finditer(text):
        parts.append(mask_text(text[end:m.start()], count, True))
        parts.append(m.group(0))
        end = m.end()
    parts.append(mask_text(text[end:], count, True))
    return "".join(parts)


def mask_blocks(content, count: Counter, tag_re: re.Pattern = REMINDER_RE):
    """User text, tool results, Claude's answers: detection + replacement
    (outside the wrapper). Tool inputs: only already known values."""
    if isinstance(content, str):
        return mask_outside_tags(content, count, tag_re)
    new_blocks = []
    for b in content:
        b = dict(b)
        t = b.get("type")
        if t == "text":
            b["text"] = mask_outside_tags(b["text"], count, tag_re)
        elif t == "tool_result":
            if isinstance(b.get("content"), (str, list)):
                b["content"] = mask_blocks(b["content"], count, REMINDER_RE)
        elif t == "tool_use":
            b["input"] = mask_json(b.get("input", {}), count)
        # thinking, redacted_thinking, image, document: left as they are
        new_blocks.append(b)
    return new_blocks


def mask_request(body: dict, count: Counter) -> dict:
    body = dict(body)
    if "messages" in body:
        # The Claude Code wrapper is not touched (no detection, no replacement): "system"
        # blocks, messages with role "system", parts between tags like <system-reminder>. Detection
        # + replacement: user text (outside the tags), tool results, Claude's answers. Tool
        # inputs: only already known values. The "mask_system" and "scan_reminders" options
        # put system and tags back into full processing.
        def process(m):
            if m.get("role") == "system":
                if not config["mask_system"]:
                    return m
                return {**m, "content": mask_blocks(m["content"], count, re.compile(r"(?!x)x"))}
            tag = TECHNICAL_TAG_RE if m.get("role") == "user" else REMINDER_RE
            return {**m, "content": mask_blocks(m["content"], count, tag)}
        body["messages"] = [process(m) for m in body["messages"]]
    # Thread: in the turns after the first ("continue") Claude Code only sends the header
    # and Anthropic uses the instructions saved from the first turn. If we touch them: error 400.
    if (body.get("thread") or {}).get("type") == "continue":
        return body
    if "system" in body:
        if not config["mask_system"]:
            pass  # the system stays identical (the placeholder note is added below)
        elif isinstance(body["system"], str):
            body["system"] = mask_text(body["system"], count, True)
        else:
            # The blocks with "global" cache (and those before) are Claude Code's fixed instructions,
            # the same for everyone: Anthropic rejects them if they change (error 400). Not touched.
            global_blocks = [i for i, b in enumerate(body["system"])
                             if (b.get("cache_control") or {}).get("scope") == "global"]
            first_free = global_blocks[-1] + 1 if global_blocks else 0
            body["system"] = [{**b, "text": mask_text(b["text"], count, True)}
                              if i >= first_free and b.get("type") == "text" else b
                              for i, b in enumerate(body["system"])]
    if isinstance(body.get("system"), list):
        # without this note Claude mistakes PHONE_1 for missing data.
        # Always present: the system must stay identical from one turn to the next (thread).
        body["system"] = body["system"] + [{"type": "text", "text": PLACEHOLDER_NOTE}]
    return body


def last_text(body: dict) -> str:
    """The text of the last message (for the comparison in the panel)."""
    # the last user message: at the tail there may be "system" messages from Claude Code
    user = [m for m in body.get("messages", []) if m.get("role") == "user"]
    if not user:
        return ""
    c = user[-1].get("content", "")
    if isinstance(c, str):
        return c
    parts = []
    for b in c:
        if b.get("type") == "text":
            parts.append(b["text"])
        elif b.get("type") == "tool_result":
            cc = b.get("content")
            parts.append(cc if isinstance(cc, str) else "\n".join(x.get("text", "") for x in cc or [] if isinstance(x, dict)))
    # drop the technical blocks Claude Code adds (<system-reminder>, <total_tokens>...)
    parts = [TECHNICAL_TAG_RE.sub("", p).strip() for p in parts]
    return "\n\n".join(p for p in parts if p)
