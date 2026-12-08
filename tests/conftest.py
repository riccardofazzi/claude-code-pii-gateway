"""Test setup: private data dir (set BEFORE the package is imported), spaCy engine only, clean vault per test."""

from __future__ import annotations

import copy
import os
import tempfile

_DATA_DIR = tempfile.mkdtemp(prefix="pii-gateway-tests-")
os.environ["PII_GATEWAY_DATA_DIR"] = _DATA_DIR
os.environ.pop("UPSTREAM_API_KEY", None)

import pytest  # noqa: E402

from pii_gateway import detection, redaction, settings, vault  # noqa: E402,F401

_DEFAULT_CONFIG = copy.deepcopy(settings.config)


@pytest.fixture(autouse=True)
def clean_state():
    """Fresh vaults, default config and spaCy engine for every test."""
    settings.config.clear()
    settings.config.update(copy.deepcopy(_DEFAULT_CONFIG))
    settings.config["engine"] = "spacy"
    vault.vaults.clear()
    vault.last_session["id"] = ""
    detection.clear_cache()
    detection.thread_state.vault = None
    detection.thread_state.known_only = False
    yield
    vault.vaults.clear()
    vault.last_session["id"] = ""


@pytest.fixture
def cfg():
    return settings.config


@pytest.fixture
def count():
    return redaction.MaskCount()


@pytest.fixture
def v():
    return vault.vault_for("")
