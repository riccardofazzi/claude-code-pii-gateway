"""Guided Claude Code setup: adds/removes the two proxy lines in the settings file.

Standard library only (plus the shared data directory). Works on Mac, Windows and Linux.
Scopes: "user" = ~/.claude/settings.json (every folder; honors CLAUDE_CONFIG_DIR),
        "folder" = <folder>/.claude/settings.local.json (only that folder; any number of them
        can be linked, each one is independent).
A file with invalid JSON is never overwritten.
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import time
from pathlib import Path

from .settings import DATA_DIR

BACKUP_DIR = DATA_DIR / "settings-backups"
KEYS = ("HTTPS_PROXY", "NODE_EXTRA_CA_CERTS")


class ConfigError(Exception):
    """Message in plain English, ready to be shown."""


def certificate() -> Path:
    return Path.home() / ".mitmproxy" / "mitmproxy-ca-cert.pem"


def expected_values(proxy_port: int) -> dict:
    return {"HTTPS_PROXY": f"http://127.0.0.1:{proxy_port}",
            "NODE_EXTRA_CA_CERTS": str(certificate())}  # on Windows it already has the right slashes


def folder_path(folder: str) -> Path:
    """Project folder: absolute path (~ is expanded) of a folder that exists."""
    text = (folder or "").strip().strip("\"'“”‘’").strip()   # quotes from "Copy as path"
    if not text:
        raise ConfigError("Enter the path of the project folder.")
    base = Path(text).expanduser()
    if not base.is_absolute():
        raise ConfigError(f"The path must be complete (for example /Users/mario/project), not '{text}'.")
    if not base.is_dir():
        raise ConfigError(f"The folder {base} does not exist.")
    return base


def normalize_folder(folder: str) -> str:
    return str(folder_path(folder))


def settings_file(scope: str, folder: str = "") -> Path:
    if scope == "folder":
        return folder_path(folder) / ".claude" / "settings.local.json"
    config = os.environ.get("CLAUDE_CONFIG_DIR", "").strip()
    base = Path(config).expanduser() if config else Path.home() / ".claude"
    return base / "settings.json"


def _read(path: Path):
    """(valid_json, content). Missing file = valid and empty."""
    if not path.exists():
        return True, {}
    try:
        text = path.read_text(encoding="utf-8-sig")
        data = json.loads(text) if text.strip() else {}
    except (OSError, ValueError):
        return False, {}
    return isinstance(data, dict), data if isinstance(data, dict) else {}


def status(scope: str, folder: str = "", proxy_port: int = 8788) -> dict:
    expected = expected_values(proxy_port)
    result = {"scope": scope, "folder": folder, "file": "", "exists": False, "valid_json": True,
              "expected": expected, "current": {}, "certificate_exists": certificate().exists(),
              "configured": False, "problems": []}
    try:
        path = settings_file(scope, folder)
    except ConfigError as e:
        result["problems"].append(str(e))
        return result
    result["file"] = str(path)
    result["exists"] = path.exists()
    valid, data = _read(path)
    result["valid_json"] = valid
    env = data.get("env") if isinstance(data.get("env"), dict) else {}
    result["current"] = {k: env[k] for k in KEYS if k in env}
    problems = result["problems"]
    if not valid:
        problems.append("The file exists but is not valid JSON: fix it by hand, I won't touch it.")
    else:
        for k in KEYS:
            if k not in env:
                problems.append(f"The {k} line is missing.")
            elif env[k] != expected[k]:
                problems.append(f"The {k} line has a different value from the expected one.")
    if not result["certificate_exists"]:
        problems.append("The certificate does not exist yet: it is created the first time the gateway starts, wait a few seconds.")
    result["configured"] = valid and all(env.get(k) == expected[k] for k in KEYS)
    return result


def overall_status(scope: str, folders: list, proxy_port: int = 8788) -> dict:
    """Link status: the global one (all folders) and each linked folder, each on its own."""
    global_ = status("user", "", proxy_port)
    per_folder = [status("folder", c, proxy_port) for c in folders]
    everything = [global_] + per_folder
    return {"scope": scope, "global": global_, "folders": per_folder,
            "expected": global_["expected"], "certificate_exists": global_["certificate_exists"],
            "configured": any(st["configured"] for st in everything),
            "everywhere": global_["configured"],
            "problems": []}


def _backup(path: Path) -> str:
    if not path.exists():
        return ""
    BACKUP_DIR.mkdir(parents=True, exist_ok=True)
    name = f"{path.stem}-{time.strftime('%Y%m%d-%H%M%S')}.json"
    destination = BACKUP_DIR / name
    n = 1
    while destination.exists():  # two copies in the same second: they do not overwrite each other
        n += 1
        destination = BACKUP_DIR / f"{path.stem}-{time.strftime('%Y%m%d-%H%M%S')}-{n}.json"
    destination.write_bytes(path.read_bytes())
    return str(destination)


def _write(path: Path, data: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")


def _to_edit(scope: str, folder: str):
    path = settings_file(scope, folder)
    valid, data = _read(path)
    if not valid:
        raise ConfigError(
            f"The file {path} is not valid JSON. I won't modify it so as not to break it: fix it by hand and try again.")
    return path, data


def apply(scope: str, folder: str = "", proxy_port: int = 8788) -> dict:
    path, data = _to_edit(scope, folder)
    backup = _backup(path)
    env = data.get("env") if isinstance(data.get("env"), dict) else {}
    env.update(expected_values(proxy_port))
    data["env"] = env
    _write(path, data)
    return {"ok": True, "file": str(path), "backup": backup}


def remove(scope: str, folder: str = "", proxy_port: int = 8788) -> dict:
    path, data = _to_edit(scope, folder)
    if not path.exists():
        return {"ok": True, "file": str(path), "backup": "", "removed": []}
    backup = _backup(path)
    expected = expected_values(proxy_port)
    env = data.get("env") if isinstance(data.get("env"), dict) else {}
    removed = [k for k in KEYS if env.get(k) == expected[k]]  # only if they are our values
    for k in removed:
        del env[k]
    if "env" in data and not env:
        del data["env"]
    if removed:
        _write(path, data)
    return {"ok": True, "file": str(path), "backup": backup, "removed": removed}


def open_command(path: Path) -> list[str] | None:
    """Command to open the file in the system editor (None on Windows: os.startfile is used)."""
    if sys.platform == "darwin":
        return ["open", "-t", str(path)]
    if os.name == "nt":
        return None
    return ["xdg-open", str(path)]


def open_file(scope: str, folder: str = "") -> dict:
    path = settings_file(scope, folder)
    if not path.exists():
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("{}\n", encoding="utf-8")
    command = open_command(path)
    try:
        if command:
            subprocess.Popen(command, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        else:
            try:
                os.startfile(str(path))  # type: ignore[attr-defined]
            except OSError:  # no program associated with .json
                subprocess.Popen(["notepad.exe", str(path)])
    except OSError as e:
        raise ConfigError(f"I cannot open the file: open it by hand ({path}). {e}")
    return {"ok": True, "file": str(path)}
