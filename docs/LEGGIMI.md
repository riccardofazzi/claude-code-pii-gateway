# Gateway privacy (prototipo)

## Guida rapida

Il gateway sta tra Claude Code e Anthropic: i dati personali (nomi, email, telefoni, codici fiscali...) escono dal tuo computer sostituiti da segnaposto, e nelle risposte tornano veri. Tutto resta sul tuo computer.

1. **Scarica e scompatta** lo zip `gateway-privacy.zip` dove vuoi (per esempio sul Desktop).
2. **Doppio clic** su `Avvia gateway.command` (Mac) o `Avvia gateway.bat` (Windows).
   - Mac, la prima volta: clic destro sul file, poi **Apri**, poi **Apri** di nuovo nell'avviso. Dalle volte successive basta il doppio clic.
   - Windows, la prima volta: se compare "Windows ha protetto il PC", clic su **Ulteriori informazioni**, poi **Esegui comunque**.
   - Il primo avvio scarica da solo quello che serve, compresi i due motori spaCy e GLiNER2-PII (circa 2,5 GB, da qualche minuto a un quarto d'ora, serve internet). Dopo, parte in pochi secondi.
3. Si apre il **pannello** nel browser (http://localhost:8787/pannello). Lascia aperta la finestra nera: se la chiudi, il gateway si ferma.
4. Nel pannello compare la finestra **"Collega Claude Code al gateway"**. Lascia scelto **"Solo nella cartella che scelgo"** (consigliato), premi **Sfoglia...** e seleziona la cartella di lavoro nella finestra del Finder / di Esplora file (oppure scrivi o incolla il percorso nel campo; le virgolette le toglie il gateway), poi premi **Configura**: il gateway aggiunge due righe al file `.claude/settings.local.json` di *quella* cartella, dopo aver salvato una copia di riserva in `dati/backup-settings`. Puoi collegare quante cartelle vuoi: ognuna è indipendente e ha il suo pulsante **Scollega** (toglie le righe). Claude Code passa dal gateway solo quando lavori in quelle cartelle. L'altra scelta, **"In tutte le cartelle del computer"**, scrive le righe in `~/.claude/settings.json`: fa passare dal gateway *tutte* le sessioni di Claude Code del computer, e se il gateway è spento Claude Code non risponde da nessuna parte.
5. Apri una **nuova** sessione di Claude Code (anche in Claude Desktop: le sessioni già aperte non rileggono le impostazioni) e lavora come al solito. In alto nel pannello vedi "Claude Code collegato" con l'ora dell'ultima chiamata; più sotto vedi cosa viene nascosto.
6. In cima al pannello c'è la card **In diretta**: lo schema mostra ogni messaggio che passa dal gateway, fase per fase (i dati veri diventano segnaposto all'andata e tornano veri al ritorno). I cavi si accendono con una corrente che scorre a destra all'andata e a sinistra al ritorno, e il gateway "si carica" mentre nasconde i dati. Per vedere l'animazione senza usare Claude Code apri `http://localhost:8787/pannello?demo=1`.
7. **Motore di riconoscimento** (card "Cosa mascherare", in cima): di base nomi, luoghi e aziende li trova spaCy italiano (leggero, veloce). In alternativa **GLiNER2-PII multilingue** (più preciso, anche in inglese e sugli indirizzi, ma più lento: da una decina a qualche centinaio di millisecondi a testo, contro pochi ms). Il launcher lo installa insieme a spaCy e il gateway lo carica in background all'avvio (qualche secondo; intanto si usa spaCy): quando lo scegli nel pannello è già pronto. Con GLiNER si possono accendere anche date di nascita, dati sanitari e segreti (password, chiavi API), spenti di default.
8. **Reset data**, in alto: svuota storico, tabella di corrispondenza, memoria delle analisi e statistiche; configurazione e liste "mai/sempre" restano. Utile per le demo.

**Per smettere.** Nelle cartelle collegate Claude Code **non risponde** quando il gateway è spento. Prima di chiudere la finestra nera premi **Scollega** accanto a ogni cartella (card "Collegamento con Claude Code"). Poi chiudi con Ctrl+C o chiudendo la finestra. Se la chiudi senza scollegare, compare un avviso: riaccendi il gateway, oppure togli a mano le righe `HTTPS_PROXY` e `NODE_EXTRA_CA_CERTS` dal file indicato.

---

## Parte tecnica

Sta tra Claude Code e Anthropic. Nelle richieste sostituisce i dati personali con segnaposti
(`PERSONA_1`, `EMAIL_2`...); nelle risposte rimette i valori veri, anche nei file che Claude
scrive e nei comandi che lancia. Risposta raccolta per intero e poi rimandata (soluzione "a").

- `gateway.py`: il gateway (FastAPI + Presidio + spaCy `it_core_news_md`, oppure GLiNER2-PII per i nomi: config `motore` = `"spacy"` | `"gliner"`).
- `pannello.html`: pannello su http://localhost:8787/pannello
- `GET /api/eventi`: Server-Sent Events con le fasi di ogni richiesta (`ricevuta`, `analisi`, `mascherati`, `inviata`, `risposta`, `ripristino`, `consegnata`, `errore`; `secondaria` per le richieste nascoste), ciascuna con `id` e `ora` in ms; bus in memoria, una coda per pannello aperto, evento scartato se piena. Il pannello li mette in coda e mostra ogni fase almeno ~600 ms. `?demo=1` sul pannello riproduce in loop una richiesta finta (dati inventati), utile per screenshot.
- `configurazione.py`: legge/scrive il file settings di Claude Code (solo libreria standard, Mac/Windows/Linux). Ambito `utente` = `~/.claude/settings.json` (o `$CLAUDE_CONFIG_DIR/settings.json`), `cartella` = `<cartella>/.claude/settings.local.json`, per ogni cartella dell'elenco (percorso assoluto di una cartella esistente; `~` espansa, virgolette tolte). Scrive nel blocco `env` `HTTPS_PROXY=http://127.0.0.1:<PORTA_PROXY>` e `NODE_EXTRA_CA_CERTS=~/.mitmproxy/mitmproxy-ca-cert.pem`; conserva le altre chiavi, copia di riserva in `dati/backup-settings/`, un JSON non valido non viene mai sovrascritto; "rimuovi" toglie solo le due chiavi (se hanno i nostri valori).
- API: `GET /api/configurazione` restituisce `{ambito, globale, cartelle:[...], configurato, ovunque}` (uno stato per il globale e uno per ogni cartella collegata); con `?ambito=utente|cartelle` salva solo quale opzione mostrare il pannello. `POST /api/configurazione/applica|rimuovi|apri` accettano `{"ambito":"utente"}` oppure `{"ambito":"cartella","cartella":"/percorso"}` (applica aggiunge la cartella all'elenco; rimuovi toglie le righe ma la lascia nell'elenco). `POST /api/configurazione/cartelle {"azione":"aggiungi"|"togli","cartella":...}` gestisce l'elenco ("togli" toglie prima le righe). `GET /api/stato` include `configurazione` e `ultima_chiamata`. In `config.json`: `ambito_claude` (`cartelle` = default, oppure `utente`) e `cartelle_claude` (elenco); il vecchio `cartella_claude` viene migrato in automatico come prima cartella dell'elenco. Storico per cartella: `GET /api/sessioni`, `/api/rilevamenti`, `/api/statistiche`, `/api/riepilogo_sessione` accettano `?cartella=`; `GET /api/cartelle` elenca le cartelle presenti nello storico (filtro nella card "Conversazioni con Claude"). `avvio.py` passa `PORTA_PROXY` al gateway e alla chiusura avvisa se Claude Code risulta ancora configurato.
- `config.json`: scelte del pannello. `vault.json`: tabella segnaposto -> valore vero, una per sessione di Claude Code (**contiene i dati veri**, resta locale).

## Avvio

```
cd claude-code-pii-gateway
uv run --inexact avvio.py          # gateway su 8787 + proxy per Desktop su 8788 (porte: env PORTA e PORTA_PROXY)
uv run --extra gliner avvio.py     # idem, con il motore GLiNER2-PII (extra opzionale: torch + gliner2)
```
**Attenzione:** `uv run` senza `--extra gliner` sincronizza l'ambiente esatto e **disinstalla** gliner2/torch se erano gia' presenti (verificato con `uv sync --dry-run`). Per questo i launcher normali usano `--inexact`, che non toglie i pacchetti in piu'.

### Motore GLiNER2-PII (opzionale)
- Modello `fastino/gliner2-privacy-filter-PII-multi` (Apache-2.0, 7 lingue, 42 etichette), scaricato da Hugging Face alla prima selezione (circa 0,8 GB, poi in cache `~/.cache/huggingface`).
- `POST /api/config {"motore": "gliner"}` avvia il caricamento in un thread; `GET /api/stato` -> `motore` ha `scelto`, `effettivo`, `gliner` (`non installato` | `non caricato` | `caricamento` | `pronto` | `errore`) e `tempi` (ms medio per motore). Finche' non e' pronto si usa spaCy.
- Etichette interrogate = quelle dei tipi attivi: `person`->PERSON; `address`, `street_address`, `city`, `state_or_region`, `postal_code`, `country`->LOCATION; `organization`->ORGANIZATION; `email`, `phone_number`; e tre tipi nuovi, spenti di default: DATE_OF_BIRTH, HEALTH_DATA (`medical condition`, `medication`), SECRET (`password`, `api_key`, `access_token`, `secret`). I riconoscitori a regole restano attivi con entrambi i motori; il SpacyRecognizer e' tolto dal registry.
- Testi lunghi: pezzi da 800 caratteri con 150 di sovrapposizione, offset rimappati. Con GLiNER non si applica il filtro "parola maiuscola" di spaCy.
- `POST /api/riparti`: svuota storico, vault, memoria delle analisi, registro e tempi (pulsante "Reset data").
L'ambiente (`.venv`) lo crea `uv` da `pyproject.toml`/`uv.lock`. Log in `dati/`. Lo zip si crea con `./crea-zip.sh`.
Il gateway inoltra il login del client: funziona con l'abbonamento, senza chiave API.
(`UPSTREAM_API_KEY=sk-ant-...` resta possibile se si vuole usare una chiave della Console.)

## Da CLI (provato 2026-12-03, Claude Code 2.1.335, login abbonamento)

```
ANTHROPIC_BASE_URL=http://127.0.0.1:8787 claude
```
oppure `"env": {"ANTHROPIC_BASE_URL": "http://127.0.0.1:8787"}` in `.claude/settings.json` del progetto.

## Da Claude Desktop, scheda Code, con abbonamento (provato 2026-12-03 simulando Desktop)

Desktop impone `ANTHROPIC_BASE_URL=https://api.anthropic.com` e ignora quello del progetto,
ma rispetta il proxy. Quindi si passa da mitmproxy, che apre solo il traffico verso
api.anthropic.com e lo gira al gateway.

1. `uv run --inexact avvio.py` (o doppio clic su `Avvia gateway`)
2. Dalla finestra di configurazione del pannello ("Solo nella cartella che scelgo" → "Sfoglia..." → "Configura"), oppure a mano, nella cartella del progetto, `.claude/settings.local.json`:
   ```json
   {"env": {"HTTPS_PROXY": "http://127.0.0.1:8788",
            "NODE_EXTRA_CA_CERTS": "/Users/<utente>/.mitmproxy/mitmproxy-ca-cert.pem"}}
   ```
   (il certificato lo crea mitmproxy al primo avvio; vale solo per Claude Code, non per il sistema)
3. In Desktop apri una **nuova** sessione locale su quella cartella (le sessioni già aperte non rileggono le impostazioni).
4. Nel pannello, la tabella "Scambi con Anthropic" mostra ogni chiamata (una per la domanda, una per ogni risultato di strumento). Clic su una riga: richiesta/risposta, prima e dopo il gateway, in vista leggibile o raw. Nella vista leggibile il testo dell'utente è in azzurro, il contesto aggiunto da Claude Code (CLAUDE.md, elenco skill, hook...) è in riquadri chiusi con etichetta; la barra a destra di ogni colonna segna dove sono le parti evidenziate (clic per andarci). `?passo=N` nell'indirizzo apre un passo preciso. Dati anche su `GET /api/scambi` e `GET /api/scambio/{numero}`.

Le due righe pronte (con il percorso giusto per il tuo computer) sono in `dati/impostazioni-per-claude.json`.
Per tornare normale: pulsante "Scollega" nel pannello, o togliere le due righe dal file settings.
Se il gateway è spento con il proxy attivo, Claude Code non risponde: spegnere tutti e due o togliere le righe.

## Limiti noti
- Il contorno di Claude Code non viene mai toccato (né riconoscimento né sostituzione): istruzioni di sistema, messaggi con ruolo `system`, parti tra tag come `<system-reminder>` (CLAUDE.md, elenco skill, output degli hook). Il riconoscimento (modello NER) e la sostituzione gira sul testo scritto dall'utente (fuori dai tag), sui risultati degli strumenti e sulle risposte di Claude; negli input degli strumenti solo i valori già noti. Ogni testo viene analizzato una sola volta (memoria azzerata quando cambia la configurazione). Le opzioni `anonimizza_system` e `analizza_promemoria` (spente di default) rimettono istruzioni di sistema e tag nel trattamento completo.
- Il modello italiano sbaglia sull'inglese: le parti `<system-reminder>` (CLAUDE.md, elenco skill) di default non vengono toccate.
- Restano falsi positivi su singole parole maiuscole ("Sonnet", "However"): lista "Non mascherare mai".
- Immagini e PDF passano così come sono.
- I blocchi di ragionamento (thinking) non vengono toccati: possono mostrare segnaposti.
- Codice fiscale e partita IVA vengono riconosciuti solo se il carattere di controllo è valido.
- Telefoni italiani: si mascherano con +39/0039, con una parola come "tel" o "cell" vicina, o scritti a gruppi (`333 1234567`). Una fila di cifre senza contesto resta in chiaro, e un numero vicino a "fattura", "ordine", "codice", "iva"... non viene trattato come telefono.
- Le istruzioni fisse di Claude Code (blocchi di sistema con cache "global") non vengono mai toccate: Anthropic rifiuta la richiesta se cambiano.
- Il gateway aggiunge in fondo alle istruzioni una nota che spiega i segnaposti, altrimenti Claude li scambia per dati mancanti.
- Nei passi successivi di un thread (`thread.type: "continue"`) il gateway non tocca le istruzioni di sistema: Anthropic le ha salvate al primo passo e rifiuta (400) se cambiano.
