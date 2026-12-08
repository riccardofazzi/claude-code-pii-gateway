"""Starts the privacy gateway + the proxy for Claude Desktop. Works on Mac and Windows.

Ports (environment variables): PORT (gateway, default 8787), PROXY_PORT (proxy, default 8788).
Ctrl+C or closing the window stops everything.
"""
import json
import os
import signal
import subprocess
import sys
import time
import webbrowser
from pathlib import Path

from . import claude_config
from .settings import CONFIG_FILE, DATA_DIR, PORT, PROXY_PORT

MITM_ADDON = Path(__file__).resolve().parent / "mitm_addon.py"
WINDOWS = os.name == "nt"
CERT = claude_config.certificate()

children: list[subprocess.Popen] = []
open_logs = []


def launch(name: str, command: list[str]) -> subprocess.Popen:
    log = open(DATA_DIR / f"{name}.log", "w", encoding="utf-8")
    open_logs.append(log)
    extra = {}
    if WINDOWS:
        extra["creationflags"] = subprocess.CREATE_NEW_PROCESS_GROUP
    else:
        extra["start_new_session"] = True  # its own group: we stop it as a whole
    p = subprocess.Popen(command, cwd=DATA_DIR, stdout=log, stderr=subprocess.STDOUT,
                         stdin=subprocess.DEVNULL, **extra)
    children.append(p)
    return p


def stop_all(*_args) -> None:
    for p in children:
        if p.poll() is not None:
            continue
        try:
            if WINDOWS:
                subprocess.run(["taskkill", "/T", "/F", "/PID", str(p.pid)],
                               capture_output=True, check=False)
            else:
                os.killpg(p.pid, signal.SIGTERM)
        except (ProcessLookupError, PermissionError, OSError):
            pass
    deadline = time.time() + 5
    for p in children:
        try:
            p.wait(timeout=max(0.1, deadline - time.time()))
        except subprocess.TimeoutExpired:
            try:
                if WINDOWS:
                    p.kill()
                else:
                    os.killpg(p.pid, signal.SIGKILL)
            except OSError:
                pass
    for log in open_logs:
        log.close()


def quit_now(*_args) -> None:
    stop_all()
    warn_on_exit()
    os._exit(0)


def settings_for_claude() -> dict:
    cert = str(CERT)  # on Windows it already has the right backslashes
    return {"env": {"HTTPS_PROXY": f"http://127.0.0.1:{PROXY_PORT}",
                    "NODE_EXTRA_CA_CERTS": cert}}


def warn_on_exit() -> None:
    """If Claude Code is configured to go through here, warn that without the gateway it will not respond."""
    try:
        cfg = json.loads(CONFIG_FILE.read_text(encoding="utf-8"))
        folders = list(cfg.get("claude_folders", []))
        everything = [claude_config.status("user", "", PROXY_PORT)] + [claude_config.status("folder", c, PROXY_PORT) for c in folders]
        active = [st for st in everything if st["configured"]]
    except Exception:
        return
    if not active:
        return
    print()
    print("  WARNING: Claude Code is still configured to go through the gateway.")
    print("  The gateway is now off, so Claude Code WILL NOT RESPOND until you fix it:")
    print("    - turn the gateway back on (double-click the start launcher), or")
    print("    - turn it back on and use the 'Disable' button in the panel, or")
    print("    - remove the HTTPS_PROXY and NODE_EXTRA_CA_CERTS lines by hand from:")
    for st in active:
        print(f"        {st['file']}")
    print()


def main() -> int:
    sys.stdout.reconfigure(line_buffering=True)
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    env = os.environ.copy()
    env["PORT"] = str(PORT)
    env["PROXY_PORT"] = str(PROXY_PORT)  # the gateway uses it to know whether Claude Code is configured
    os.environ.update(env)

    # clean shutdown: Ctrl+C, termination, window closing
    signal.signal(signal.SIGINT, quit_now)
    signal.signal(signal.SIGTERM, quit_now)
    if WINDOWS:
        signal.signal(signal.SIGBREAK, quit_now)
        try:
            import ctypes
            from ctypes import wintypes

            handler_type = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.DWORD)

            def handler(_event):  # CTRL_CLOSE_EVENT, logoff, shutdown
                stop_all()
                return False

            globals()["_handler"] = handler_type(handler)  # keep it alive
            ctypes.windll.kernel32.SetConsoleCtrlHandler(globals()["_handler"], True)
        except Exception:
            pass
    else:
        signal.signal(signal.SIGHUP, quit_now)

    print("Starting the gateway (the first time it loads the Italian model, it takes a few seconds)...")
    gateway = launch("gateway", [sys.executable, "-u", "-m", "pii_gateway.server"])
    proxy = launch("proxy", [
        sys.executable, "-c", "from mitmproxy.tools.main import mitmdump; mitmdump()",
        "--listen-host", "127.0.0.1", "-p", str(PROXY_PORT),
        "--allow-hosts", r"^api\.anthropic\.com(:443)?$",
        "-s", str(MITM_ADDON), "--set", "flow_detail=0",
    ])

    # wait for the certificate (created by mitmproxy on first launch)
    for _ in range(120):
        if CERT.exists() or proxy.poll() is not None:
            break
        time.sleep(0.5)

    settings = settings_for_claude()
    (DATA_DIR / "claude-settings.json").write_text(
        json.dumps(settings, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")

    url = f"http://localhost:{PORT}/panel"
    print()
    print(f"  Panel:     {url}")
    print(f"  Gateway:   port {PORT}    Proxy for Claude Desktop: port {PROXY_PORT}")
    print()
    print("  To use it with Claude Code follow the setup window that opens in the panel")
    print("  (the lines to add are also in " + str(DATA_DIR / "claude-settings.json") + ").")
    print("  Then open a NEW Claude Code session.")
    print("  To stop everything: Ctrl+C or close this window.")
    print()

    # open the browser when the gateway responds
    import urllib.request
    for _ in range(240):
        if gateway.poll() is not None:
            break
        try:
            urllib.request.urlopen(f"http://127.0.0.1:{PORT}/panel", timeout=1).close()
            if not os.environ.get("NO_BROWSER"):
                webbrowser.open(url)
            break
        except Exception:
            time.sleep(0.5)

    # wait; if a child dies, stop everything
    try:
        while True:
            for name, p in (("gateway", gateway), ("proxy", proxy)):
                if p.poll() is not None:
                    print(f"The {name} stopped (see {DATA_DIR / (name + '.log')}). Stopping everything.")
                    stop_all()
                    warn_on_exit()
                    return 1
            time.sleep(1)
    finally:
        stop_all()


if __name__ == "__main__":
    sys.exit(main())
