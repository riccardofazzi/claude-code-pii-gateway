"""Addon di mitmproxy: le chiamate cifrate verso api.anthropic.com vengono girate
al gateway locale (porta 8787), che anonimizza e poi inoltra ad Anthropic.

Serve per Claude Desktop, che fissa ANTHROPIC_BASE_URL e ignora quello del progetto,
ma rispetta HTTPS_PROXY. Le altre destinazioni passano senza essere aperte
(--allow-hosts in avvio.py).
"""
import os

from mitmproxy import http

PORTA_GATEWAY = int(os.environ.get("PORTA", "8787"))


def request(flow: http.HTTPFlow) -> None:
    if flow.request.pretty_host == "api.anthropic.com" and flow.request.path.startswith("/v1/"):
        flow.request.scheme = "http"
        flow.request.host = "127.0.0.1"
        flow.request.port = PORTA_GATEWAY
        flow.request.headers["host"] = "api.anthropic.com"
