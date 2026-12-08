"""mitmproxy addon: encrypted calls to api.anthropic.com are redirected
to the local gateway (port 8787), which masks the data and then forwards to Anthropic.

Needed for Claude Desktop, which pins ANTHROPIC_BASE_URL and ignores the project's one,
but honors HTTPS_PROXY. Other destinations pass through without being opened
(--allow-hosts in __main__.py).
"""
import os

from mitmproxy import http

GATEWAY_PORT = int(os.environ.get("PORT", "8787"))


def request(flow: http.HTTPFlow) -> None:
    if flow.request.pretty_host == "api.anthropic.com" and flow.request.path.startswith("/v1/"):
        flow.request.scheme = "http"
        flow.request.host = "127.0.0.1"
        flow.request.port = GATEWAY_PORT
        flow.request.headers["host"] = "api.anthropic.com"
