"""Shared settings: data directory, ports, entity catalogue and the user-editable config.

Everything here is plain standard library, so it can be imported by every other module
(and by the launcher) without pulling in the heavy NLP dependencies.
"""

from __future__ import annotations

import json
import os
import re
import threading
from pathlib import Path

# Everything the gateway writes (vault with real values, history, config, logs) stays on this machine.
DATA_DIR = Path(os.environ.get("PII_GATEWAY_DATA_DIR") or Path.home() / ".claude-code-pii-gateway").expanduser()
DATA_DIR.mkdir(parents=True, exist_ok=True)
CONFIG_FILE = DATA_DIR / "config.json"
VAULT_FILE = DATA_DIR / "vault.json"  # contains the real values
HISTORY_FILE = DATA_DIR / "history.db"

UPSTREAM = os.environ.get("UPSTREAM_URL", "https://api.anthropic.com")
UPSTREAM_KEY = os.environ.get("UPSTREAM_API_KEY", "").strip()
PORT = int(os.environ.get("PORT", "8787"))
PROXY_PORT = int(os.environ.get("PROXY_PORT", "8788"))  # set by the launcher

# Global lock protecting the vaults, the config and the engine caches.
LOCK = threading.Lock()

# Placeholder label and description for each Presidio entity type
ENTITY_LABELS = {
    "PERSON": ("PERSON", "Names of people"),
    "LOCATION": ("LOCATION", "Cities, addresses, countries"),
    "ORGANIZATION": ("COMPANY", "Company and organization names"),
    "EMAIL_ADDRESS": ("EMAIL", "Email addresses"),
    "PHONE_NUMBER": ("PHONE", "Phone numbers"),
    "IT_FISCAL_CODE": ("FISCAL_CODE", "Italian fiscal code (codice fiscale)"),
    "IT_VAT_CODE": ("VAT_NUMBER", "Italian VAT number (partita IVA)"),
    "IBAN_CODE": ("IBAN", "IBAN bank account numbers"),
    "CREDIT_CARD": ("CREDIT_CARD", "Credit card numbers"),
    "IT_IDENTITY_CARD": ("ID_CARD", "Italian identity card"),
    "IT_PASSPORT": ("PASSPORT", "Passport"),
    "IT_DRIVER_LICENSE": ("DRIVER_LICENSE", "Driver's license"),
    "IP_ADDRESS": ("IP", "IP addresses"),
    "URL": ("URL", "Web addresses"),
    "DATE_TIME": ("DATE", "Dates and times"),
    # only with the GLiNER engine (spaCy does not recognize them); off by default
    "DATE_OF_BIRTH": ("BIRTH_DATE", "Dates of birth (GLiNER engine only)"),
    "HEALTH_DATA": ("HEALTH_DATA", "Illnesses, treatments, health data (GLiNER engine only)"),
    "SECRET": ("SECRET", "Passwords, API keys, tokens (GLiNER engine only)"),
    "CUSTOM": ("CONFIDENTIAL", "Words from the 'always mask' list"),
}
# Not preceded/followed by a letter or digit. An underscore next to the placeholder is allowed (unlike \b):
# file names like "mario_rossi_cv.pdf" are masked as "PERSON_3_cv.pdf" and must be restored.
PLACEHOLDER_RE = re.compile(
    r"(?<![^\W_])(" + "|".join(sorted({v[0] for v in ENTITY_LABELS.values()}, key=len, reverse=True)) + r")_(\d+)(?![^\W_])")

DEFAULT_CONFIG = {
    "enabled": True,
    "entities": {
        "PERSON": True, "LOCATION": False, "ORGANIZATION": False, "EMAIL_ADDRESS": True,
        "PHONE_NUMBER": True, "IT_FISCAL_CODE": True, "IT_VAT_CODE": True, "IBAN_CODE": True,
        "CREDIT_CARD": True, "IT_IDENTITY_CARD": True, "IT_PASSPORT": True, "IT_DRIVER_LICENSE": True,
        "IP_ADDRESS": False, "URL": False, "DATE_TIME": False,
        "DATE_OF_BIRTH": False, "HEALTH_DATA": False, "SECRET": False,
    },
    # engine recognizing names, places and companies: "spacy" (light) | "gliner" (more accurate, slower)
    "engine": "spacy",
    "threshold": 0.6,
    # words that must never be masked (tool names, products, your own name...)
    "never_mask": ["Claude", "Claude Code", "Anthropic", "Bash", "Read", "Write", "Edit", "Glob", "Grep",
                   "WebFetch", "WebSearch", "Task", "Agent", "TodoWrite", "Skill", "Tools", "Sonnet", "Haiku", "Opus",
                   "Fable", "However", "Respond", "Referente", "Buongiorno", "Gentile", "Ciao"],
    # words that must always be masked (customer codes, confidential projects...)
    "always_mask": [],
    "mask_system": False,
    "scan_reminders": False,
    # how many days the full request bodies are kept (the statistics are kept forever)
    "retention_days": 7,
    # where the Claude Code settings lines are written: "folders" = only the listed folders (default),
    # "user" = every folder on the computer (not recommended: every session goes through the gateway)
    "claude_scope": "folders",
    "claude_folders": [],
}


def load_json(path: Path, default):
    if path.exists():
        try:
            return json.loads(path.read_text())
        except Exception:
            pass
    return json.loads(json.dumps(default))


config = load_json(CONFIG_FILE, DEFAULT_CONFIG)
for _key, _value in DEFAULT_CONFIG.items():
    config.setdefault(_key, json.loads(json.dumps(_value)))
for _key, _value in DEFAULT_CONFIG["entities"].items():
    config["entities"].setdefault(_key, _value)


def save_config():
    CONFIG_FILE.write_text(json.dumps(config, indent=2, ensure_ascii=False))
