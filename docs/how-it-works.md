# Privacy gateway for Claude Code: how it works

Design notes. The overview is in the [README](../README.md); the user guide is in [getting-started.md](getting-started.md).

## What it does, in one sentence

A local program that sits between Claude Code and Anthropic.
- **Before sending**, it replaces personal data (names, emails, phone numbers, fiscal codes, IBANs...) with placeholders such as `PERSON_1` or `EMAIL_2`.
- **In the responses**, it puts the real values back, including in the files Claude writes and the commands it runs.

Anthropic only receives placeholders; the user always sees and gets the real data.

## Why it is different from the alternatives

- It sits in front of the official Claude Code client and covers **Claude Desktop** too: it forwards the client's own authentication headers to Anthropic unchanged.
- API-side gateways rely on a custom `ANTHROPIC_BASE_URL`, which Desktop ignores, and usually don't restore values inside tool calls:
  - gateways such as LiteLLM + Presidio, Kong, Portkey, WSO2;
  - Bedrock Guardrails.
- Claude Code plugins and hooks are not enough, because a hook can **block** the user's message but cannot **rewrite** it:
  - sensitive-canary and Privacy Guard block;
  - noirdoc and pii-redaction-guard only mask the files read by tools;
  - none of them puts the real values back in the responses.

## Architecture

```
Claude Code (CLI or Desktop)
   |  HTTPS to api.anthropic.com
   v
mitmproxy  127.0.0.1:8788   (opens only api.anthropic.com, everything else passes encrypted)
   |  mitm_addon.py routes /v1/* calls to the gateway
   v
server.py  127.0.0.1:8787   (FastAPI + Presidio + spaCy it_core_news_md, or GLiNER2-PII)
   |  masks the request, forwards it with the original login headers
   v
api.anthropic.com           <- response collected in full, real values restored, returned
```

Two ways to connect Claude Code:
- **Desktop (and CLI)**: in the `env` block of a Claude Code settings file, set `HTTPS_PROXY=http://127.0.0.1:8788` and `NODE_EXTRA_CA_CERTS=<home>/.mitmproxy/mitmproxy-ca-cert.pem`. The two lines go either in `<folder>/.claude/settings.local.json` (the default: only the folders you choose are connected, any number of them, each independent) or in `~/.claude/settings.json` (applies to every folder on the computer: not recommended, every Claude Code session would go through the gateway). The history can be filtered by folder. Desktop forces `ANTHROPIC_BASE_URL`, but it respects the proxy.
- **CLI only**: `ANTHROPIC_BASE_URL=http://127.0.0.1:8787 claude`.

About the certificate:
- `NODE_EXTRA_CA_CERTS` is a standard Node.js variable, also mentioned in the Claude Code documentation for corporate proxies.
- mitmproxy creates its own certificate authority in `~/.mitmproxy/` on first start.
- Only Claude Code trusts that authority, not the operating system or the browser.
- The private key `mitmproxy-ca.pem` must never be shared.

Claude Code sessions that are already open do not re-read the settings: after the change you need a **new** session. If the settings point to the proxy and the gateway is off, Claude Code does not respond.

## What is masked and what is not

Detection uses Presidio:
- one **engine** for names of people, places and companies, selectable from the panel:
  - **spaCy Italian** (`it_core_news_md`): the default, light, a few ms per text;
  - **GLiNER2-PII multilingual** (optional): more accurate, also on English and on addresses; from ~100 ms to over 1 s per text on CPU. It also finds dates of birth, health data and secrets (passwords, API keys), which are off by default;
- pattern recognizers with check-digit validation for fiscal codes, VAT numbers, IBANs, cards, emails and phone numbers: they stay active with both engines.

In short, on the test texts (email, invoice, CV, minutes, English, addresses) GLiNER finds almost everything where spaCy gets the type wrong or misses (English, addresses, health data) and has far fewer false positives, but takes 10-20 times longer.

**GLiNER is an extra:** the launchers already install it (`uv run --extra gliner pii-gateway`, about 1.5 GB more on the first run). The model is loaded in a thread the first time it is selected (states: not installed / loading / ready / error) and until it is ready the gateway uses spaCy. Note: a plain `uv run pii-gateway` syncs the exact environment and **uninstalls** gliner2 and torch if they were present; use `uv run --inexact pii-gateway` to keep them.

Categories are switched on from the panel. By default people, emails, phone numbers, fiscal codes, VAT numbers, IBANs, cards and identity documents are on. Places, companies, IPs, URLs and dates are **off**. The confidence threshold is adjustable (default 0.6).

**Where it looks:**
- text written by the user, except the parts between tags;
- tool results, that is the files read and the command output;
- earlier responses from Claude.

In tool inputs only already-known values are replaced.

**Where it does NOT look**, because it is Claude Code's scaffolding and holds no user data:
- system instructions;
- messages with the `system` role, including hook output;
- `<system-reminder>` blocks, that is CLAUDE.md, memory and the skill list.

They are left intact byte for byte. Two options switch them back on: `mask_system` and `scan_reminders`.

**Constraints imposed by Anthropic:**
- System blocks with `global` cache scope are never touched.
- In the later steps of a conversation (`thread.type: "continue"`) the system instructions are not touched.

In both cases Anthropic answers 400 if they change.

The gateway appends a note to the instructions that tells Claude the placeholders are real data, to be used as they are. Without the note Claude mistakes them for missing data.

**Vault:** `vault.json` in the data directory holds the placeholder -> real value table, **one per Claude Code session**: in a new conversation (also after `/clear`) the placeholders restart from 1 and names seen in other conversations do not count. It holds the **real data**, so it stays on the computer; the vault of a session unused for more than `retention_days` is removed. Requests without a session (token counting) use the vault of the last session seen.

Within a session the same value always gets the same placeholder. The word counts, not the capitalisation: "MARIO ROSSI" and "Mario Rossi" get the same placeholder. The first and last name of a full name are also hidden on their own, only when capitalised.

**"Contained in another" rule** (person names only): a name whose words are all inside a longer name from the same session gets the placeholder of that name, if there is **exactly one** longer name. "Rossi" with "Mario Rossi" -> same placeholder; "Rossi" with "Mario Rossi" and "Luca Rossi" -> ambiguous, its own placeholder. Initials do not count: "M. Rossi" stays separate and is not a candidate. On the way back, a merged placeholder returns as the full name ("Rossi" -> "Mario Rossi"). Similarities, typos and nicknames are not covered: that is a known limit.

Useful lists from the panel:
- "Never mask", for false positives such as "Claude" or "Sonnet";
- "Always mask", for customer codes and project names.

**Known limits:**
- false positives on capitalised words (Italian words such as "Cordiali", "Tel", "Recapito" recognised as people);
- with spaCy: the Italian model gets English wrong (GLiNER much less so);
- with GLiNER: 4-5 digit numbers next to an address can be taken for postal codes (5-digit postal codes are masked as a location), and "la Croce Rossa" is masked together with the article;
- images and PDFs pass through unchanged;
- thinking blocks are not touched;
- fiscal codes and VAT numbers are recognised only if the check digit is valid;
- phone numbers: a custom Italian recognizer (mobiles 3xx, landlines starting with 0, also with +39). With +39, with a word like "tel" nearby, or written in groups (333 1234567) they are masked; a bare run of digits with no context is not. Next to "invoice", "order", "code"... they are not masked, so a phone number written that way can stay in clear.

## The trade-off: privacy against usefulness

Masking removes information from the model. If Claude needs a piece of data to answer and that data is masked, it cannot answer well. Example:
- with **places** masked, asked "which customers are close to Veneto?" Claude only sees `LOCATION_3`, `LOCATION_7`: it either hallucinates or says it cannot know;
- with **companies** masked it loses the industry or the group a customer belongs to.

The more you mask, the more you protect and the less useful the model is: choosing the categories is a data-processing decision, not only a technical one.

## The panel (http://localhost:8787/panel)

- **"Connect Claude Code to the gateway" dialog**, shown until the Claude Code settings are in order. Choose "Only in the folder I choose" or "In all folders on this computer", pick the folder with **Browse...** and press **Configure** (a backup copy is made first). Connected folders are listed under "Already connected", each with a **Disconnect** button that removes the lines.
- **Indicator at the top**: connected / last call / not configured. Next to it, the temporary **Reset data** button (with confirmation): clears history, vault, analysis cache and statistics; configuration and lists stay.
- **Recognition engine**, at the top of the "What to mask" card: spaCy / GLiNER choice with status and average analysis time per engine. In "Try a text" you see the engine used and the milliseconds.
- **Conversations**:
  - you navigate session -> turn -> step; a turn is one question with its whole answer, a step is one HTTP call;
  - for each step you see the request and the response, before and after the gateway, in a readable view or raw;
  - the user's text is highlighted and Claude Code's scaffolding sits in collapsed, labelled boxes;
  - the side bar marks the masked parts.
- **Live detections**: entities as they are intercepted.
- **Statistics** over a chosen period: turns, sessions, average entities per turn, breakdown by type and by day, most frequent entities.
- **Try a text**: see at a glance what would be masked.
- **Live**: animation of the phases (receiving -> looking for data -> hiding -> sending -> answering -> putting the real data back -> delivered) as a flow of electricity: idle cables have a faint glow, while sending the current flows to the right, on the way back to the left; the gateway charges up and sparks when it hides a value. No buttons: `?demo=1` in the address runs it in a loop with invented data (used for screenshots). It respects `prefers-reduced-motion`.

## Data and history

By default everything the gateway writes lives in `~/.claude-code-pii-gateway` (override with the `PII_GATEWAY_DATA_DIR` environment variable). The history is `history.db` (SQLite) with four tables: sessions, turns, steps, detections. The full content of requests is compressed and kept for 7 days (configurable), while the statistics are kept forever. The real values are not in the database: they live only in the session vault. Each session has its own placeholders, so statistics count the pair session + placeholder.

The same directory also holds `config.json` (panel settings), `vault.json`, the logs (`gateway.log`, `proxy.log`), `claude-settings.json` (the two ready-made settings lines, with the right path for the computer) and the settings backups (`settings-backups/`).

## Distribution

The zip is about 100 KB and is built with `./scripts/build-zip.sh`. It does not contain the Python environment, data or personal configuration.

It starts with a double click: `launchers/start-macos.command` on Mac, `launchers/start-windows.bat` on Windows. The launcher uses `--extra gliner`: torch and the model are downloaded on first start, the zip stays at ~100 KB. The launcher installs `uv` if missing, then `uv run --extra gliner pii-gateway` downloads Python 3.12 and the dependencies (about 250 MB, first time only). It starts the gateway and the proxy and opens the panel.

On Mac the first time: right-click -> Open. Windows has not been tested yet.

## Files

| File | Role |
|---|---|
| `src/pii_gateway/server.py` | FastAPI gateway: forwarding, restoring, panel API |
| `src/pii_gateway/settings.py` | ports, data directory, entity catalogue, panel config |
| `src/pii_gateway/vault.py` | per-session placeholder vault |
| `src/pii_gateway/detection.py` | Presidio setup, spaCy and GLiNER engines, custom recognizers |
| `src/pii_gateway/redaction.py` | masking and restoring of requests and responses |
| `src/pii_gateway/sse.py` | streaming (SSE) handling |
| `src/pii_gateway/history.py` | SQLite history |
| `src/pii_gateway/claude_config.py` | reads and writes Claude Code settings, with backups |
| `src/pii_gateway/mitm_addon.py` | mitmproxy addon that routes calls to the gateway |
| `src/pii_gateway/__main__.py` | starts and stops everything (`pii-gateway` entry point); ports from env `PORT` (8787) and `PROXY_PORT` (8788) |
| `src/pii_gateway/static/panel.html` | web panel, plain JS, works offline |
| `pyproject.toml`, `uv.lock` | dependencies |
| `launchers/`, `scripts/build-zip.sh` | double-click launchers and zip builder |
| `docs/getting-started.md` | quick user guide |

## Main API

| Endpoint | Purpose |
|---|---|
| `/v1/*` | proxy to Anthropic |
| `GET /api/state` | vault of the most recent session, config, connection state, `engine` (selected, effective, GLiNER state, average time per engine) |
| `GET /api/sessions`, `/api/turns`, `/api/turn/{id}`, `/api/step/{id}` | conversation navigation; `/api/turn` also returns the merged `variants` of each placeholder (to highlight them) |
| `GET /api/detections` | intercepted entities |
| `GET /api/statistics?since&until` | statistics over the period |
| `GET /api/claude-config`, `POST /api/claude-config/apply`, `/remove`, `/open`, `/folders` | Claude Code configuration |
| `POST /api/config`, `/api/clear-vault`, `/api/clear-history`, `/api/try` | settings (including `engine`) and cleanup; `/api/try` masks as in a new conversation (temporary vault) and also returns the engine and ms |
| `POST /api/reset` | "Reset data": history + vault + cache + statistics; config and lists stay |
| `GET /api/events` | live events for the animation (Server-Sent Events) |
