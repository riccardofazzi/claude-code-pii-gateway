"""Vault: real value <-> placeholder, one vault per Claude Code session.

In a new conversation the placeholders restart from 1 and the names seen in other conversations
do not count. Saved in vault.json and kept as long as the history (retention_days).
"""

from __future__ import annotations

import json
import re
import time
import unicodedata
from collections import Counter

from .settings import ENTITY_LABELS, LOCK, PLACEHOLDER_RE, VAULT_FILE, config, load_json

NO_SESSION = "no-id"   # requests without a session: they use the vault of the last session seen

# surname fragments that do not identify anyone on their own ("Dal" in "Chiara Dal Molin")
NAME_PARTICLES = {"dal", "dalla", "dalle", "dai", "del", "della", "delle", "dei", "degli", "de", "di", "da",
                  "van", "von", "der", "den"}

_INITIAL = re.compile(r"[^\W\d_]\.?")   # "m." or "m": an initial, not a name

# --- Slugs: values written inside file names ("01-termoidraulica-bellotto-s-n-c.txt", "mario_rossi_cv.pdf").
# The normal pass cannot see them: "_" is a word character, the case differs, the words are joined by "-".
# Design: every distinct SPELLING found in the text is registered as its OWN vault value (flag "slug"),
# with its own placeholder (COMPANY_7). The placeholder restores to exactly that spelling, so a path the model
# writes back ("fatture/01-COMPANY_7.txt") is restored byte for byte, whatever the case or separators were.
# They never share the placeholder of the readable value ("Termoidraulica Bellotto S.n.c." -> COMPANY_1):
# that would restore the readable form into a path and break it. Slug values are kept out of values_regex()
# (case-insensitive: it would merge "MARIO_ROSSI" and "mario_rossi"); slug_regex() finds them from the
# readable values instead.
SLUG_TYPES = {"PERSON", "ORGANIZATION", "LOCATION"}
SLUG_SEP = r"[-_.]"
_LEGAL_TAILS = [("s", "r", "l"), ("s", "n", "c"), ("s", "a", "s"), ("s", "p", "a"), ("s", "s"), ("s", "a", "p", "a"),
                ("s", "c", "a", "r", "l"), ("s", "r", "l", "s"), ("srl",), ("snc",), ("sas",), ("spa",), ("sapa",),
                ("srls",), ("scarl",), ("ltd",), ("llc",), ("inc",), ("gmbh",), ("ag",), ("sa",)]


def _ascii(s: str) -> str:
    return "".join(c for c in unicodedata.normalize("NFD", s) if not unicodedata.combining(c))


def slug_forms(value: str) -> list[list[str]]:
    """Word lists a value can take inside a file name: the whole value, and the value without its legal form
    ("Termoidraulica Bellotto S.n.c." -> [termoidraulica, bellotto, s, n, c] and [termoidraulica, bellotto])."""
    tokens = [t.casefold() for t in re.findall(r"[^\W_]+", value)]
    forms = [tokens]
    for tail in sorted(_LEGAL_TAILS, key=len, reverse=True):
        n = len(tail)
        if len(tokens) > n and tuple(tokens[-n:]) == tail:
            forms.append(tokens[:-n])
            break
    return [f for f in forms if f and sum(map(len, f)) >= 4]


def _slug_pattern(tokens: list[str]) -> str:
    """Regex for the words joined by - _ . (the legal-form letters may also be glued: "snc")."""
    legal = next((n for n in range(len(tokens) - 1, 0, -1)
                  if any(tuple(tokens[n:]) == t for t in _LEGAL_TAILS) and len(tokens[n:]) > 1), len(tokens))
    parts = []
    for i, t in enumerate(tokens):
        if i:
            parts.append(SLUG_SEP + ("*" if i > legal else "+"))
        a = _ascii(t)   # file names often drop the accents
        parts.append(re.escape(t) if a == t else f"(?:{re.escape(t)}|{re.escape(a)})")
    return "".join(parts)


def _words(value: str) -> frozenset:
    """The words of a name, for comparison: "Marco  BELLINI" -> {marco, bellini}; "M." stays "m."."""
    return frozenset(p.strip(",;:") for p in value.casefold().split() if p.strip(",;:"))


def _normalize(v: str) -> str:
    return " ".join(v.split()).casefold()


class SessionVault:
    """Real values and placeholders of ONE session.
    values: written value -> {placeholder, type, times, own?, word?}
      placeholder = the one used now; own = the placeholder created for that value (if any):
      the real value of a placeholder is whoever has it as "own"."""

    def __init__(self, data: dict | None = None):
        self.data = data or {"values": {}, "counters": {}}
        self.data["last_used"] = self.data.get("last_used") or time.time()
        self.values: dict[str, dict] = self.data["values"]
        self.inverse: dict[str, str] = {v["own"]: k for k, v in self.values.items() if v.get("own")}
        self.regex: re.Pattern | None = None
        self.slug_re: re.Pattern | None = None
        self.lookup: dict[str, dict] = {}
        self.analyzed: set[int] = set()   # texts already run through the model in this session

    def _new_placeholder(self, type_: str, value: str) -> str:
        name = ENTITY_LABELS.get(type_, (type_, ""))[0]
        n = self.data["counters"].get(name, 0) + 1
        self.data["counters"][name] = n
        placeholder = f"{name}_{n}"
        self.inverse[placeholder] = value
        return placeholder

    def _own(self, value: str, info: dict) -> str:
        """The value's very own placeholder; "MARIO ROSSI" uses the one of "Mario Rossi"."""
        if info.get("own"):
            return info["own"]
        n = _normalize(value)
        for k, v in self.values.items():
            if k != value and v["type"] == info["type"] and v.get("own") and _normalize(k) == n:
                return v["own"]
        info["own"] = self._new_placeholder(info["type"], value)
        return info["own"]

    def relink(self):
        """Rule for person names: a name entirely contained in exactly ONE longer name of the
        session takes its placeholder ("Bellini" -> the one of "Marco Bellini"). If there are two
        longer names ("Marco Bellini" and "Luca Bellini") it is ambiguous: "Bellini" stays separate.
        It does not cover initials or nicknames: only identical words. A name with an initial
        ("M. Bellini") stays separate and does not count as a candidate: "M." does not say who it is."""
        people = [(k, v) for k, v in self.values.items() if v["type"] == "PERSON" and not v.get("slug")]
        words = {k: _words(k) for k, _ in people}
        complete = {k for k in words if not any(_INITIAL.fullmatch(p) for p in words[k])}
        # from the longest name to the shortest: when a name's turn comes, those containing it are already settled
        for k, info in sorted(people, key=lambda x: -len(words[x[0]])):
            candidates = {v["placeholder"] for f, v in people if f in complete and words[k] < words[f]}
            info["placeholder"] = candidates.pop() if len(candidates) == 1 else self._own(k, info)

    def register(self, value: str, type_: str, new: list | None = None, word: bool = False) -> bool:
        """Adds a value; True if it created new placeholders (recorded in `new`)."""
        if value in self.values:
            return False
        before = set(self.inverse)
        info = {"placeholder": "", "type": type_, "times": 0}
        if word:
            info["word"] = True   # name fragment: only searched with the capital letter
        self.values[value] = info
        self.regex = None
        if type_ == "PERSON":
            self.relink()
        else:
            info["placeholder"] = self._own(value, info)
        created = [s for s in self.inverse if s not in before]
        if new is not None:
            new.extend(created)
        # full person name: first name and surname alone ("Mario", "Rossi") are hidden too,
        # so they do not leak when recognition misses them (with the rule above they take
        # the placeholder of the full name, if it is the only one containing them)
        if type_ == "PERSON" and len(value.split()) > 1:
            never = {m.lower() for m in config["never_mask"]}
            for p in value.split():
                # only words made of letters: "S.r.l", "S.n.c" or "2000" are not name fragments
                if (len(p) >= 3 and p[0].isupper() and re.fullmatch(r"[^\W\d_]+(?:['’][^\W\d_]+)?", p)
                        and p.casefold() not in NAME_PARTICLES and p.casefold() not in never):
                    # not part of the step's "new" data: it only counts if it really appears in the text
                    self.register(p, "PERSON", None, word=True)
        return bool(created)

    def active_values(self) -> list[str]:
        never = {m.lower() for m in config["never_mask"]}
        return [k for k, v in self.values.items()
                if (config["entities"].get(v["type"], False) or v["type"] == "CUSTOM") and k.lower() not in never
                and not v.get("slug")]

    def values_regex(self) -> re.Pattern:
        if self.regex is None:
            self.lookup.clear()
            entries = {k: (self.values[k], not self.values[k].get("word")) for k in self.active_values()}
            for k, (v, ci) in entries.items():
                self.lookup[k.casefold() if ci else k] = v
            order = sorted(entries, key=len, reverse=True)
            alt = "|".join(f"(?i:{re.escape(k)})" if entries[k][1] else re.escape(k) for k in order)
            self.regex = re.compile(r"(?<!\w)(" + alt + r")(?!\w)") if order else re.compile(r"(?!x)x")
            self.slug_re = self._build_slug_regex(order)
        return self.regex

    def _build_slug_regex(self, active: list[str]) -> re.Pattern | None:
        """Case-insensitive regex for the slug spellings of the readable, active values (fragments such as
        "Rossi" alone are left out: "rossi-budget" would be too easy a false match)."""
        patterns = set()
        for k in active:
            v = self.values[k]
            if v["type"] in SLUG_TYPES and not v.get("word"):
                patterns.update(_slug_pattern(f) for f in slug_forms(k))
        if not patterns:
            return None
        return re.compile(r"(?<![^\W_])(?i:" + "|".join(sorted(patterns, key=len, reverse=True)) + r")(?![^\W_])")

    def _replace_slugs(self, text: str, count: Counter | None) -> str:
        if self.slug_re is None:
            return text
        holes = [m.span() for m in PLACEHOLDER_RE.finditer(text)]   # never inside a placeholder already written

        def f(m):
            s, a, b = m.group(0), m.start(), m.end()
            if any(h0 < b and a < h1 for h0, h1 in holes):
                return s
            before, after = text[a - 1:a], text[b:b + 1]
            if before == "@" or after == "@":
                return s   # an email address, not a file name
            # it must look like a file name: several words joined by - _ . ; a single word only next to
            # "-" or "_", or as the stem of a file ("bellotto.txt")
            if not re.search(SLUG_SEP, s) and not (
                    before in ("-", "_") or after in ("-", "_")
                    or (before in ("", "/", "\\", " ") and re.match(r"\.[A-Za-z0-9]{1,5}(?![^\W_])", text[b:b + 7]))):
                return s
            info = self.values.get(s)
            if info is None:
                type_ = next((self.values[k]["type"] for k in self.active_values()
                              if self.values[k]["type"] in SLUG_TYPES and not self.values[k].get("word")
                              and any(re.fullmatch(_slug_pattern(fo), s, re.I) for fo in slug_forms(k))), "PERSON")
                info = {"placeholder": "", "type": type_, "times": 0, "slug": True}
                before_ph = set(self.inverse)
                info["own"] = info["placeholder"] = self._new_placeholder(type_, s)
                self.values[s] = info
                if getattr(count, "new", None) is not None:
                    count.new.extend(p for p in self.inverse if p not in before_ph)
            info["times"] += 1
            if count is not None:
                count[info["placeholder"].rsplit("_", 1)[0]] += 1
            return info["placeholder"]
        return self.slug_re.sub(f, text)

    def merge_overlapping(self, text: str, new: list | None = None) -> None:
        """Two values of the same type that partially overlap in the text ("Via dei Salici 14" and
        "dei Salici 14, 35127 Padova (PD") cannot both be replaced: the leftmost one wins and the rest
        of the other leaks in clear. The union is then registered as an extra value (the originals stay:
        where they appear alone they are used). A value entirely inside another ("Mario" in
        "Mario Rossi") is not an overlap: the longest-first order already handles it."""
        for _ in range(3):   # chained unions: at most three rounds
            spans = []
            for k in self.active_values():
                info = self.values[k]
                if info["type"] == "CUSTOM":
                    continue
                flags = 0 if info.get("word") else re.I
                for m in re.finditer(r"(?<!\w)" + re.escape(k) + r"(?!\w)", text, flags):
                    spans.append((m.start(), m.end(), info["type"]))
            spans.sort()
            unions = set()
            for i, (a0, a1, ta) in enumerate(spans):
                for b0, b1, tb in spans[i + 1:]:
                    if b0 >= a1:
                        break
                    if ta == tb and a0 < b0 and a1 < b1:   # only a partial overlap
                        unions.add((text[a0:b1], ta))
            unions = {(u, t) for u, t in unions if u not in self.values}
            if not unions:
                return
            for u, t in unions:
                self.register(u, t, new)

    def replace_known(self, text: str, count: Counter | None = None) -> str:
        """Replaces every value already in the vault (deterministic pass, no model)."""
        def f(m):
            t = m.group(1)
            info = self.lookup.get(t) or self.lookup.get(t.casefold())
            info["times"] += 1
            if count is not None:
                count[info["placeholder"].rsplit("_", 1)[0]] += 1
            return info["placeholder"]
        regex = self.values_regex()   # also (re)builds slug_re
        # slugs FIRST: "Mario-Rossi-CV.pdf" must become one slug placeholder, not "PERSON_1-PERSON_1-CV.pdf"
        # (PERSON_1 restores to "Mario Rossi", which would change the path)
        return regex.sub(f, self._replace_slugs(text, count))

    def restore(self, text: str) -> str:
        return PLACEHOLDER_RE.sub(lambda m: self.inverse.get(m.group(0), m.group(0)), text)

    def restore_json(self, obj):
        if isinstance(obj, str):
            return self.restore(obj)
        if isinstance(obj, list):
            return [self.restore_json(x) for x in obj]
        if isinstance(obj, dict):
            return {k: (v if k in ("signature", "id", "tool_use_id") else self.restore_json(v)) for k, v in obj.items()}
        return obj

    def variants(self, placeholder: str) -> list[str]:
        """All the spellings that use this placeholder ("Bellini" and "Marco" for "Marco Bellini")."""
        return sorted((k for k, v in self.values.items() if v["placeholder"] == placeholder), key=len, reverse=True)

    def listing(self) -> list[dict]:
        return sorted(({"value": k, **{c: v[c] for c in ("placeholder", "type", "times")}} for k, v in self.values.items()),
                      key=lambda x: (x["placeholder"].rsplit("_", 1)[0], int(x["placeholder"].rsplit("_", 1)[1] or 0), x["value"]))


def _load_vaults() -> dict[str, SessionVault]:
    data = load_json(VAULT_FILE, {})
    return {s: SessionVault(d) for s, d in (data.get("sessions") or {}).items()}


vaults: dict[str, SessionVault] = _load_vaults()
last_session = {"id": ""}


def vault_for(session: str) -> SessionVault:
    """The session's vault (created if missing). Without a session: the one of the last session seen,
    so service requests still hide the values already known."""
    if session:
        last_session["id"] = session
    else:
        session = last_session["id"] or NO_SESSION
    v = vaults.get(session)
    if v is None:
        v = vaults[session] = SessionVault()
    v.data["last_used"] = time.time()
    return v


def current_vault() -> SessionVault | None:
    return vaults.get(last_session["id"] or NO_SESSION)


def save_vault():
    VAULT_FILE.write_text(json.dumps({"sessions": {s: v.data for s, v in vaults.items()}}, indent=2, ensure_ascii=False))


def prune_vaults(retention_days: int):
    """Removes the vaults of sessions not used for more than retention_days."""
    limit = time.time() - max(1, int(retention_days)) * 86400
    with LOCK:
        for s in [s for s, v in vaults.items() if v.data.get("last_used", 0) < limit]:
            del vaults[s]
        save_vault()


def forget_analyses():
    """Config or engine changed: the texts must be re-analyzed and the regexes rebuilt."""
    for v in vaults.values():
        v.analyzed.clear()
        v.regex = None


def clear_vaults():
    vaults.clear()
    last_session["id"] = ""
    save_vault()


prune_vaults(config["retention_days"])  # at startup: drop the vaults of sessions that are too old
