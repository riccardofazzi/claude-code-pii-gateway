# Privacy gateway (prototype): getting started

## Quick guide

The gateway sits between Claude Code and Anthropic: personal data (names, emails, phone numbers, fiscal codes...) leaves your computer replaced by placeholders, and comes back as the real values in the responses. Everything stays on your computer.

1. **Download and unzip** `claude-code-pii-gateway.zip` wherever you like (for example on the Desktop).
2. **Double-click** `launchers/start-macos.command` (Mac) or `launchers/start-windows.bat` (Windows).
   - Mac, the first time: right-click the file, then **Open**, then **Open** again in the warning. From then on a double click is enough.
   - Windows, the first time: if "Windows protected your PC" appears, click **More info**, then **Run anyway**.
   - The first start downloads everything it needs by itself, including the two engines spaCy and GLiNER2-PII (about 2.5 GB, from a few minutes to a quarter of an hour, internet required). After that it starts in a few seconds.
3. The **panel** opens in the browser (http://localhost:8787/panel). Leave the black window open: if you close it, the gateway stops.
4. In the panel the dialog **"Connect Claude Code to the gateway"** appears. Keep **"Only in the folder I choose"** selected (recommended), press **Browse...** and select your working folder in the Finder / File Explorer window (or type or paste the path in the field; the gateway strips the quotes), then press **Configure**: the gateway adds two lines to the `.claude/settings.local.json` file of *that* folder, after saving a backup copy in `~/.claude-code-pii-gateway/settings-backups`. You can connect as many folders as you like: each is independent and has its own **Disconnect** button (it removes the lines). Claude Code goes through the gateway only when you work in those folders. The other choice, **"In all folders on this computer"**, writes the lines to `~/.claude/settings.json`: it sends *every* Claude Code session on the computer through the gateway, and if the gateway is off Claude Code does not respond anywhere.
5. Open a **new** Claude Code session (also in Claude Desktop: sessions that are already open do not re-read the settings) and work as usual. At the top of the panel you see "Claude Code: connected" with the time of the last call; further down you see what gets hidden.
6. At the top of the panel there is the **Live** card: the diagram shows every message that goes through the gateway, phase by phase (the real data becomes placeholders on the way out and real again on the way back). The cables light up with a current that flows to the right on the way out and to the left on the way back, and the gateway "charges up" while it hides data. To see the animation without using Claude Code open `http://localhost:8787/panel?demo=1`.
7. **Recognition engine** (card "What to mask", at the top): by default names, places and companies are found by spaCy Italian (light, fast). Alternatively **GLiNER2-PII multilingual** (more accurate, also on English and on addresses, but slower: from about ten to a few hundred milliseconds per text, against a few ms). The launcher installs it together with spaCy and the gateway loads it in the background at startup (a few seconds; meanwhile spaCy is used): by the time you choose it in the panel it is already ready. With GLiNER you can also switch on dates of birth, health data and secrets (passwords, API keys), which are off by default.
8. **Reset data**, at the top: clears history, mapping table, analysis cache and statistics; configuration and the "never/always" lists stay. Handy for demos.

**To stop.** In the connected folders Claude Code **does not respond** while the gateway is off. Before closing the black window press **Disconnect** next to each folder (card "Connection with Claude Code"). Then quit with Ctrl+C or by closing the window. If you close it without disconnecting, a warning appears: start the gateway again, or remove the `HTTPS_PROXY` and `NODE_EXTRA_CA_CERTS` lines by hand from the file shown.

---

## Technical part

It sits between Claude Code and Anthropic. In requests it replaces personal data with placeholders
(`PERSON_1`, `EMAIL_2`...); in responses it puts the real values back, including in the files Claude
writes and the commands it runs. The response is collected in full and then sent on.

- `src/pii_gateway/server.py`: the gateway (FastAPI + Presidio + spaCy `it_core_news_md`, or GLiNER2-PII for names: config `engine` = `"spacy"` | `"gliner"` | `"bardsai"` | `"bardsai-int8"`). Detection, masking and the vault are in the neighbouring modules; see [how-it-works.md](how-it-works.md).
- `src/pii_gateway/static/panel.html`: the panel at http://localhost:8787/panel
- `GET /api/events`: Server-Sent Events with the phases of each request (`received`, `analysis`, `masked`, `sent`, `response`, `restored`, `delivered`, `error`; `secondary` for hidden requests), each with `id` and `ts` in ms; in-memory bus, one queue per open panel, event dropped if full. The panel queues them and shows each phase for at least ~600 ms. `?demo=1` on the panel replays a fake request in a loop (invented data), useful for screenshots.
- `src/pii_gateway/claude_config.py`: reads/writes the Claude Code settings file (standard library only, Mac/Windows/Linux). Scope `user` = `~/.claude/settings.json` (or `$CLAUDE_CONFIG_DIR/settings.json`), `folder` = `<folder>/.claude/settings.local.json`, for each folder in the list (absolute path of an existing folder; `~` expanded, quotes stripped). It writes `HTTPS_PROXY=http://127.0.0.1:<PROXY_PORT>` and `NODE_EXTRA_CA_CERTS=~/.mitmproxy/mitmproxy-ca-cert.pem` into the `env` block; other keys are kept, a backup copy goes to `settings-backups/` in the data directory, and invalid JSON is never overwritten; "remove" only removes the two keys (if they hold our values).
- API: `GET /api/claude-config` returns `{scope, global, folders:[...], configured, everywhere}` (one status for the global file and one for each connected folder); with `?scope=user|folders` it only saves which option the panel shows. `POST /api/claude-config/apply|remove|open` accept `{"scope":"user"}` or `{"scope":"folder","folder":"/path"}` (apply adds the folder to the list; remove removes the lines but leaves it in the list). `POST /api/claude-config/folders {"action":"add"|"remove","folder":...}` manages the list ("remove" removes the lines first). `GET /api/state` includes `claude_config` and `last_call`. In `config.json`: `claude_scope` (`folders` = default, or `user`) and `claude_folders` (the list). History by folder: `GET /api/sessions`, `/api/detections`, `/api/statistics`, `/api/session-summary` accept `?folder=`; `GET /api/folders` lists the folders present in the history (filter in the "Conversations with Claude" card). The launcher passes `PROXY_PORT` to the gateway and on shutdown warns if Claude Code is still configured.
- Data directory `~/.claude-code-pii-gateway` (override with `PII_GATEWAY_DATA_DIR`): `config.json` holds the panel settings; `vault.json` the placeholder -> real value table, one per Claude Code session (**it holds the real data**, stays local).

## Starting from the command line

```
cd claude-code-pii-gateway
uv run pii-gateway                  # gateway on 8787 + proxy for Desktop on 8788 (ports: env PORT and PROXY_PORT)
uv run --extra gliner pii-gateway   # same, with the GLiNER2-PII engine (optional extra: torch + gliner2)
```
**Note:** `uv run` without `--extra gliner` syncs the exact environment and **uninstalls** gliner2/torch if they were already present. To keep them, add `--inexact`.

### GLiNER2-PII engine (optional)
- Model `fastino/gliner2-privacy-filter-PII-multi` (Apache-2.0, 7 languages, 42 labels), downloaded from Hugging Face on first selection (about 0.8 GB, then cached in `~/.cache/huggingface`).
- `POST /api/config {"engine": "gliner"}` starts loading in a thread; `GET /api/state` -> `engine` has `selected`, `effective`, `gliner` (`not_installed` | `not_loaded` | `loading` | `ready` | `error`) and `timings` (average ms per engine). Until it is ready, spaCy is used.
- Labels queried = those of the active types: `person`->PERSON; `address`, `street_address`, `city`, `state_or_region`, `postal_code`, `country`->LOCATION; `organization`->ORGANIZATION; `email`, `phone_number`; and three new types, off by default: DATE_OF_BIRTH, HEALTH_DATA (`medical condition`, `medication`), SECRET (`password`, `api_key`, `access_token`, `secret`). The rule-based recognizers stay active with both engines; the SpacyRecognizer is removed from the registry.
- Long texts: 800-character chunks with 150 of overlap, offsets remapped. With GLiNER the spaCy "capitalised word" filter does not apply.
- `POST /api/reset`: clears history, vault, analysis cache, log and timings ("Reset data" button).

The environment (`.venv`) is created by `uv` from `pyproject.toml`/`uv.lock`. Logs are in the data directory. The zip is built with `./scripts/build-zip.sh`.
The gateway forwards the client's authentication headers unchanged, so Claude Code keeps using the login it already has.
(`UPSTREAM_API_KEY=sk-ant-...` is still possible if you want to use a Console key.)

## From the CLI (tested 2026-12-03, Claude Code 2.1.335)

```
ANTHROPIC_BASE_URL=http://127.0.0.1:8787 claude
```
or `"env": {"ANTHROPIC_BASE_URL": "http://127.0.0.1:8787"}` in the project's `.claude/settings.json`.

## From Claude Desktop, Code tab (tested 2026-12-03 by simulating Desktop)

Desktop forces `ANTHROPIC_BASE_URL=https://api.anthropic.com` and ignores the project's one,
but it respects the proxy. So traffic goes through mitmproxy, which opens only the traffic to
api.anthropic.com and routes it to the gateway.

1. `uv run --extra gliner pii-gateway` (or double-click the launcher)
2. From the panel's connect dialog ("Only in the folder I choose" -> "Browse..." -> "Configure"), or by hand, in the project folder's `.claude/settings.local.json`:
   ```json
   {"env": {"HTTPS_PROXY": "http://127.0.0.1:8788",
            "NODE_EXTRA_CA_CERTS": "/Users/<user>/.mitmproxy/mitmproxy-ca-cert.pem"}}
   ```
   (mitmproxy creates the certificate on first start; it is trusted only by Claude Code, not by the system)
3. In Desktop open a **new** local session on that folder (sessions already open do not re-read the settings).
4. In the panel, the "Requests" table shows every call (one for the question, one for each tool result). Click a row: request/response, before and after the gateway, in a readable view or raw. In the readable view the user's text is in blue, the context added by Claude Code (CLAUDE.md, skill list, hooks...) is in collapsed, labelled boxes; the bar to the right of each column marks where the highlighted parts are (click to jump there). `?step=N` in the address opens a specific step. The data is also available at `GET /api/turns` and `GET /api/step/{n}`.

The two ready-made lines (with the right path for your computer) are in `~/.claude-code-pii-gateway/claude-settings.json`.
To go back to normal: the "Disconnect" button in the panel, or remove the two lines from the settings file.
If the gateway is off while the proxy is active, Claude Code does not respond: stop both or remove the lines.

## Known limits
- Claude Code's scaffolding is never touched (neither detection nor replacement): system instructions, messages with the `system` role, tagged parts such as `<system-reminder>` (CLAUDE.md, skill list, hook output). Detection (the NER model) and replacement run on the text written by the user (outside the tags), on tool results and on Claude's responses; in tool inputs only already-known values. Each text is analysed only once (cache cleared when the configuration changes). The `mask_system` and `scan_reminders` options (off by default) put system instructions and tags back into full processing.
- The Italian model gets English wrong: the `<system-reminder>` parts (CLAUDE.md, skill list) are not touched by default.
- False positives remain on single capitalised words ("Sonnet", "However"): use the "Never mask" list.
- Images and PDFs pass through unchanged.
- Thinking blocks are not touched: they may show placeholders.
- Fiscal codes and VAT numbers are recognised only if the check digit is valid.
- Italian phone numbers: they are masked with +39/0039, with a word like "tel" or "cell" nearby, or written in groups (`333 1234567`). A bare run of digits stays in clear, and a number next to "invoice", "order", "code", "VAT"... is not treated as a phone number.
- Claude Code's fixed instructions (system blocks with `global` cache scope) are never touched: Anthropic rejects the request if they change.
- The gateway appends a note to the instructions that explains the placeholders, otherwise Claude mistakes them for missing data.
- In later steps of a thread (`thread.type: "continue"`) the gateway does not touch the system instructions: Anthropic stored them at the first step and rejects (400) if they change.
