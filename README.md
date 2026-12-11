# Claude Code PII Gateway

[![tests](https://github.com/riccardofazzi/claude-code-pii-gateway/actions/workflows/tests.yml/badge.svg)](https://github.com/riccardofazzi/claude-code-pii-gateway/actions/workflows/tests.yml)

**Keep personal data out of the prompts your coding agent sends to the cloud.** A local gateway between Claude Code and Anthropic: names, emails, phone numbers, fiscal codes and IBANs leave your machine as placeholders like `PERSON_1` or `EMAIL_2`, and come back as the real values in Claude's answers, in the files it writes and in the commands it runs.

Built for teams that handle customer data under GDPR: detection runs on your machine (Presidio with spaCy or GLiNER2), the real values never leave it, and every request can be inspected side by side in a local panel.

![Live flow: the gateway masks personal data on the way out and restores it on the way back](docs/screenshots/live-flow.gif)

---

## Why

Coding agents read everything: your files, command output, logs, the CSV export you asked them to clean up. Under GDPR, sending customer personal data to a third-party model provider is a data-processing decision. Many teams would rather it never left the laptop.

The existing options did not fit:

| Approach | Problem |
|---|---|
| API-side gateways (LiteLLM + Presidio, Kong, Portkey, Bedrock Guardrails…) | Sit behind a custom `ANTHROPIC_BASE_URL`. Claude Desktop ignores it, and most of them mask the outgoing prompt but don't put the real values back into tool calls. |
| Claude Code hooks / plugins | A hook can **block** a prompt but cannot **rewrite** it. Tools that redact files don't touch what you type, and nothing puts the real values back in the answers. |

This gateway works at the HTTP layer, in front of Claude Code's own client. It forwards the client's authentication headers untouched and also covers Claude Desktop through a proxy scoped to `api.anthropic.com`.

## What it does

![Left: what Claude Code sends. Right: what Anthropic receives.](docs/screenshots/request-masked.png)

- **Masks before sending.** It scans what you type, tool results (files read, command output) and previous assistant turns, then replaces each detected value with a typed placeholder.
- **Restores after receiving.** It puts the real values back in the text and also **inside tool calls**. When Claude writes `clients.csv` or runs a `curl`, the file on disk and the command contain the real data, while Anthropic only ever saw placeholders.
- **Keeps placeholders consistent within a conversation.** The same value always maps to the same placeholder, matching is case-insensitive, and a surname alone resolves to the full name it belongs to (when that is unambiguous).
- **Unlinkable across conversations.** Each Claude Code session has its own vault and the numbering restarts at 1. `PERSON_1` in two chats can be two different people, so Anthropic cannot join conversations through the placeholders.
- **Stays local.** The real values live only in a local vault that expires after N days (default 7). The SQLite history stores placeholders only.
- **No change to how you sign in.** It runs in front of the official Claude Code client and passes its credentials through as they are, so it works with the same login you already use, in the CLI and in Claude Desktop.

![Claude asks to write a file: Anthropic's response contains placeholders, Claude Code receives the real data](docs/screenshots/tool-call-restored.png)

## How it works

```mermaid
flowchart LR
    CC["Claude Code<br/>(CLI or Desktop)"] -- "HTTPS_PROXY" --> MP["mitmproxy :8788<br/>opens only api.anthropic.com"]
    CC -. "or ANTHROPIC_BASE_URL (CLI)" .-> GW
    MP -- "/v1/*" --> GW["Gateway :8787<br/>FastAPI + Presidio<br/>spaCy / GLiNER2"]
    GW -- "placeholders only,<br/>original auth headers" --> A["api.anthropic.com"]
    A -- "response with placeholders" --> GW
    GW -- "real values restored" --> CC
    GW --- V[("vault.json<br/>per-session map<br/>stays local")]
    GW --- P["Web panel<br/>localhost:8787"]
```

Two ways to connect:

- **Claude Desktop and CLI (default).** Add two lines to a project's `.claude/settings.local.json`, or let the panel write them for you: `HTTPS_PROXY=http://127.0.0.1:8788` and `NODE_EXTRA_CA_CERTS=~/.mitmproxy/mitmproxy-ca-cert.pem`. mitmproxy decrypts **only** `api.anthropic.com`; all other traffic passes through still encrypted. The local CA is trusted only by Claude Code (through `NODE_EXTRA_CA_CERTS`), not by the OS or the browser.
- **CLI only.** `ANTHROPIC_BASE_URL=http://127.0.0.1:8787 claude`

You can connect folders one at a time (only the projects you choose go through the gateway) or connect globally.

### Detection

Built on [Microsoft Presidio](https://github.com/microsoft/presidio), with a choice of NER engines that you can switch live from the panel:

| Engine | Strengths | Cost on CPU |
|---|---|---|
| **spaCy** `it_core_news_md` (default) | light, fast | a few ms per text |
| **[GLiNER2-PII](https://huggingface.co/fastino/gliner2-privacy-filter-PII-multi)** multilingual (optional) | multilingual: steady on English and Italian, handles street addresses, adds dates of birth, health data and secrets (passwords, API keys) | ~50 ms per short text, up to ~1 s on long ones |
| **[bards.ai EU PII](https://huggingface.co/bardsai/eu-pii-anonimization-multilang-v3)** (optional, `bardsai` fp32 and `bardsai-int8`) | ModernBERT token classifier (Apache-2.0), 24 EU languages incl. Italian; best on names, phones and addresses in our benchmark; finds dates of birth and secrets, but not health data. `bardsai-int8` is the same weights with dynamically quantized Linear layers (about the same speed on Apple Silicon) | ~45 ms per text, ~1 GB RAM |

Structured identifiers are matched by pattern **and checksum-validated**, whichever engine is selected: Italian *codice fiscale*, *partita IVA*, IBAN, credit cards and emails. Phone numbers use a custom Italian recognizer that relies on context, so an invoice or order number is not mistaken for a phone. You choose which categories to mask, and you can add "never mask" and "always mask" lists for project names or customer codes.

### Evaluation

The engines measured through the gateway's real detection path, default configuration, on 164 synthetic texts (82 Italian, 82 English: client emails, CSV rows, tickets, logs, code snippets, with hard negatives such as invoice and order numbers) and 400 gold spans. Overlap match, micro-averaged:

| Engine | Precision | Recall | F1 | F1 Italian | F1 English | Latency per text |
|---|---|---|---|---|---|---|
| spaCy `it_core_news_md` | 0.900 | 0.789 | 0.841 | 0.921 | 0.746 | ~2 ms |
| GLiNER2-PII | 0.883 | 0.951 | 0.916 | 0.915 | 0.916 | ~70 ms |
| bards.ai EU PII (fp32) | 0.949 | 0.972 | 0.960 | 0.979 | 0.941 | ~44 ms |
| bards.ai EU PII (int8) | 0.939 | 0.965 | 0.952 | 0.966 | 0.937 | ~45 ms |

The Italian spaCy model is as good as GLiNER on Italian text but misses about a third of the entities in English; GLiNER is steady across both languages at roughly 25x the latency. With every category switched on (locations, dates of birth, health data, secrets), GLiNER reaches F1 0.948, bards.ai 0.923 (int8 0.919), spaCy 0.719; bards.ai misses health data entirely and confuses some Italian fiscal codes with other ids. Latencies were measured on an Apple Silicon laptop (CPU, 4 threads); the model loads in 1 to 7 s. Dataset generator, per-type tables, error analysis and limitations are in [docs/evaluation.md](docs/evaluation.md); reproduce with `uv run --extra gliner --extra bardsai python benchmarks/run.py`.

### Engineering notes

A few things that turned out to matter when proxying a real agent rather than a chat box:

- **Leave the agent's scaffolding byte-for-byte intact.** System prompts, `<system-reminder>` blocks (CLAUDE.md, memory, skill list) and hook output are never scanned. This avoids false positives on the agent's own instructions and keeps Anthropic's **prompt cache** working.
- **Respect the API's invariants.** System blocks with `global` cache scope, and the system prompt on continuation turns (`thread.type: "continue"`), must not change. Anthropic returns `400` if they do.
- **Tell the model what placeholders are.** A short note is appended to the system prompt. Without it, Claude treats `PERSON_1` as missing data and asks for the real name.
- **Buffer, then restore.** Streaming responses (SSE) are collected in full before the values are restored, because a placeholder can be split across two chunks. Keep-alive pings stay flowing to the client while the gateway waits.
- **Restore everywhere the agent acts:** text blocks and `tool_use` inputs (file contents, shell commands). When those values come back in the next request, they are masked again with the same placeholders.

## The panel

A web panel at `http://localhost:8787` shows what happened on every call. It is plain HTML and JavaScript, with no framework and no build step, and works offline.

| | |
|---|---|
| ![Detections and correspondence table](docs/screenshots/detections.png) **Detections:** every value found and the placeholder that replaced it. | ![Settings](docs/screenshots/settings.png) **Settings:** engine, categories, never/always lists, connected folders. |
| ![Statistics](docs/screenshots/statistics.png) **Statistics:** volume by type and by day, and the most frequent values across conversations. | ![Try a text](docs/screenshots/try-a-text.png) **Try a text:** see what would be masked, with confidence scores, without calling Claude. |

The **Conversations** tab shows each session, turn and HTTP step, with request and response before and after the gateway, in a readable view or as raw JSON.

### Plain-text trace

Masking only covers what the engine recognises and what is switched on, so the panel also tells you what left in clear. The **Sent in plain text** section of a session lists every value that reached Anthropic unmasked: the value, its type, why it was not masked (`type off`, `below threshold` or `not masked`), the first step where it went out, the tool call that produced it (for example the `grep` command or file path) and whether the model repeated it in its answers. Steps where something left in clear for the first time carry an "in clear" marker. The same data is at `GET /api/plaintext?session=<id>`. Only content that is new in each step is checked, with every type enabled, using the current engine and settings: a value the engine does not recognise is not listed, so an empty list is not a guarantee.

### Values inside file names

Names often appear in paths such as `fatture/01-termoidraulica-bellotto-s-n-c.txt` or `mario_rossi_cv.pdf`. For people, companies and places that are switched on, the gateway also masks these slug forms (any case, words joined by `-`, `_` or `.`, legal forms such as `S.n.c.` written `s-n-c`, and the name without its legal form), and shows the model a readable same-length copy of file names so that unseen names can be detected. Each distinct spelling gets its own placeholder, so a path the model writes back (`Read fatture/01-COMPANY_2.txt`) is restored byte for byte.

## Quick start

Requirements: macOS, Linux or Windows. [uv](https://docs.astral.sh/uv/) is installed automatically by the launchers if missing.

```bash
git clone https://github.com/riccardofazzi/claude-code-pii-gateway.git
cd claude-code-pii-gateway
uv sync
uv run pii-gateway                    # spaCy engine only; gateway on :8787, proxy for Desktop on :8788, opens the panel
uv run --extra gliner pii-gateway     # also installs the optional GLiNER2-PII engine
uv run --extra bardsai pii-gateway    # optional bards.ai EU PII engine (torch + transformers); extras can be combined
```

Or double-click `launchers/start-macos.command` (macOS) or `launchers/start-windows.bat` (Windows). Both use the GLiNER extra. For a step-by-step guide aimed at non-technical users, see [docs/getting-started.md](docs/getting-started.md).

The first run downloads the Python dependencies and the models (about 2.5 GB with GLiNER). After that, startup takes a few seconds. Note that `uv run pii-gateway` without `--extra gliner` removes GLiNER from the environment if it was installed; add `--inexact` to keep it.

Then:

1. In the panel, pick the project folder to connect (**Browse...**, then **Configure**). The panel writes the two settings lines and keeps a backup of the previous file.
2. Open a **new** Claude Code session in that folder (open sessions do not re-read their settings) and work as usual.
3. Before stopping the gateway, click **Disconnect**. While the proxy lines are present and the gateway is down, Claude Code cannot reach Anthropic.

Environment variables: `PORT` (default 8787), `PROXY_PORT` (8788), `NO_BROWSER=1`, `PII_GATEWAY_DATA_DIR` (default `~/.claude-code-pii-gateway`, where the vault, history, config and logs live), and optionally `UPSTREAM_API_KEY` to use a Console API key instead of the client's login.

## The trade-off

Masking removes information. If the place names are masked, Claude cannot answer "which customers are close to Venice?". If the company names are masked, it loses the industry context. Choosing which categories to mask is a **data-processing decision, not only a technical one**, and the panel makes that choice explicit and visible.

## Limitations

- This is a prototype. It reduces exposure but does not guarantee anonymisation, and it is **not a compliance certification**.
- Images and PDFs pass through unchanged, and thinking blocks are not touched.
- NER makes mistakes: false positives on capitalised words (fixed with the "never mask" list) and misses on unusual names. GLiNER is much better than spaCy, especially on English.
- Tax codes and VAT numbers are recognised only when their check digit is valid.
- Built for Italian teams first, which is why it ships Italian-specific recognisers (fiscal code, VAT number, phone formats) and defaults to the Italian spaCy model. The Windows launcher has not been tested yet.

## Tests

```bash
uv run --group dev pytest -q
```

53 tests, no network and no GPU: masking of Italian and English text, placeholder consistency within a session, restore in plain responses and inside tool calls, placeholders split across two SSE deltas or across `input_json_delta` chunks, the upstream SSE stream cut at arbitrary byte offsets (mid-line, mid-event, CRLF), a full mask, respond and restore round trip, and API smoke tests. They run on every push in GitHub Actions.

## Project layout

| Path | Role |
|---|---|
| `src/pii_gateway/server.py` | FastAPI gateway: forwarding, restoring, panel API |
| `src/pii_gateway/detection.py` | Presidio setup, spaCy and GLiNER engines, custom recognisers |
| `src/pii_gateway/redaction.py` | masking and restoring of requests and responses |
| `src/pii_gateway/vault.py` | per-session placeholder vault |
| `src/pii_gateway/sse.py` | streaming (SSE) handling |
| `src/pii_gateway/settings.py` | ports, data directory, entity catalogue, panel config |
| `src/pii_gateway/plaintext.py` | plain-text trace: values that left unmasked, by step |
| `src/pii_gateway/history.py` | SQLite history (placeholders only) and statistics |
| `src/pii_gateway/claude_config.py` | reads and writes Claude Code settings files, with backups |
| `src/pii_gateway/mitm_addon.py` | mitmproxy addon that routes only `api.anthropic.com/v1/*` to the gateway |
| `src/pii_gateway/__main__.py` | `pii-gateway` entry point: starts and stops the gateway and the proxy |
| `src/pii_gateway/static/panel.html` | the web panel |
| `launchers/` | double-click launchers for macOS and Windows |
| `tests/` | pytest suite (masking, restore, streaming, API) |
| `benchmarks/` | dataset generator, evaluation script and results |
| `scripts/build-zip.sh` | builds the distributable zip |
| [`docs/how-it-works.md`](docs/how-it-works.md) | detailed design notes |
| [`docs/evaluation.md`](docs/evaluation.md) | benchmark method, results and error analysis |
| [`docs/getting-started.md`](docs/getting-started.md) | user guide for non-technical users |

## License

No open-source license is granted. The source is published for reference and portfolio purposes only; all rights are reserved. To use, copy or redistribute any part of it, contact the author.

Not affiliated with or endorsed by Anthropic. "Claude" and "Claude Code" are trademarks of Anthropic.
