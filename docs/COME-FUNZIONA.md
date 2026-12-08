# Gateway privacy per Claude Code: come funziona

Note di progetto (in italiano). La panoramica in inglese è nel [README](../README.md).

## Cosa fa, in una frase

Un programma locale che si mette tra Claude Code e Anthropic.
- **Prima dell'invio** sostituisce i dati personali (nomi, email, telefoni, codici fiscali, IBAN...) con segnaposto come `PERSONA_1` o `EMAIL_2`.
- **Nelle risposte** rimette i valori veri, anche nei file che Claude scrive e nei comandi che lancia.

Ad Anthropic arrivano solo i segnaposto; l'utente vede e ottiene sempre i dati veri.

## Perché è diverso dalle alternative

- Funziona con l'**abbonamento** Claude (Pro/Max/Team) e da **Claude Desktop**, senza chiave API: inoltra ad Anthropic il login del client così com'è.
- Le alternative sul mercato funzionano tutte con chiave API, a consumo, e richiedono `ANTHROPIC_BASE_URL`, che Desktop ignora:
  - gateway come LiteLLM + Presidio, Kong, Portkey, WSO2;
  - Bedrock Guardrails.
- I plugin/hook di Claude Code non bastano, perché un hook può **bloccare** il messaggio dell'utente ma non **riscriverlo**:
  - sensitive-canary e Privacy Guard bloccano;
  - noirdoc e pii-redaction-guard mascherano solo i file letti dagli strumenti;
  - nessuno rimette i valori veri nelle risposte.

## Architettura

```
Claude Code (CLI o Desktop)
   │  HTTPS verso api.anthropic.com
   ▼
mitmproxy  127.0.0.1:8788   (apre solo api.anthropic.com, il resto passa cifrato)
   │  dirotta.py gira le chiamate /v1/* al gateway
   ▼
gateway.py 127.0.0.1:8787   (FastAPI + Presidio + spaCy it_core_news_md, oppure GLiNER2-PII)
   │  maschera la richiesta, inoltra con gli header di login originali
   ▼
api.anthropic.com           ← risposta raccolta per intero, valori veri rimessi, restituita
```

Due modi di collegare Claude Code:
- **Desktop (e CLI)**: nel blocco `env` di un settings di Claude Code si mettono `HTTPS_PROXY=http://127.0.0.1:8788` e `NODE_EXTRA_CA_CERTS=<home>/.mitmproxy/mitmproxy-ca-cert.pem`. Le due righe vanno in `<cartella>/.claude/settings.local.json` (è il default: si collegano solo le cartelle scelte, anche più di una, ognuna indipendente) oppure in `~/.claude/settings.json` (vale per tutte le cartelle del computer: sconsigliato, ogni sessione di Claude Code passerebbe dal gateway). Lo storico si può filtrare per cartella. Desktop impone `ANTHROPIC_BASE_URL`, ma rispetta il proxy.
- **Solo CLI**: `ANTHROPIC_BASE_URL=http://127.0.0.1:8787 claude`.

Sul certificato:
- `NODE_EXTRA_CA_CERTS` è una variabile standard di Node.js, citata anche nella documentazione di Claude Code per i proxy aziendali.
- mitmproxy crea da solo una sua autorità di certificazione in `~/.mitmproxy/` al primo avvio.
- Di quell'autorità si fida solo Claude Code, non il sistema né il browser.
- La chiave privata `mitmproxy-ca.pem` non va mai condivisa.

Le sessioni di Claude Code già aperte non rileggono il settings: dopo la modifica serve una **nuova** sessione. Se il settings punta al proxy e il gateway è spento, Claude Code non risponde.

## Cosa viene mascherato e cosa no

Il riconoscimento usa Presidio:
- un **motore** per i nomi di persone, luoghi e aziende, a scelta dal pannello:
  - **spaCy italiano** (`it_core_news_md`): di default, leggero, qualche ms a testo;
  - **GLiNER2-PII multilingue** (opzionale): più preciso, anche in inglese e sugli indirizzi; da ~100 ms a oltre 1 s a testo su CPU. Trova anche date di nascita, dati sanitari e segreti (password, chiavi API), spenti di default;
- pattern con verifica del carattere di controllo per CF, P.IVA, IBAN, carte, email e telefoni: restano attivi con entrambi i motori.

In sintesi, sui testi di prova (email, fattura, CV, verbale, inglese, indirizzi) GLiNER trova quasi tutto dove spaCy sbaglia tipo o salta (inglese, indirizzi, dati sanitari) e ha molti meno falsi positivi, ma costa 10-20 volte più tempo.

**GLiNER è un extra:** i launcher lo installano già (`uv run --extra gliner avvio.py`, prima volta ~1,5 GB in più). Il modello si carica in un thread alla prima selezione (stati: non installato / caricamento / pronto / errore) e finché non è pronto il gateway usa spaCy. Attenzione: `uv run` semplice **disinstalla** gliner2 e torch dall'ambiente; i launcher normali usano `uv run --inexact`, che li lascia.

Le categorie si attivano dal pannello. Di default sono attive persone, email, telefono, CF, P.IVA, IBAN, carte e documenti. Sono **spenti** luoghi, aziende, IP, URL e date. Soglia di confidenza regolabile (default 0.6).

**Dove si cerca:**
- testo scritto dall'utente, ma non le parti tra tag;
- risultati degli strumenti, cioè i file letti e l'output dei comandi;
- risposte precedenti di Claude.

Negli input degli strumenti si sostituiscono solo i valori già noti.

**Dove NON si cerca**, perché è il contorno di Claude Code e non contiene dati dell'utente:
- istruzioni di sistema;
- messaggi con ruolo `system`, tra cui l'output degli hook;
- blocchi `<system-reminder>`, cioè CLAUDE.md, memoria ed elenco delle skill.

Restano intatti byte per byte. Due opzioni li riattivano: `anonimizza_system` e `analizza_promemoria`.

**Vincoli imposti da Anthropic:**
- I blocchi di sistema con cache "global" non si toccano mai.
- Nei passi successivi di una conversazione (`thread.type: "continue"`) non si toccano le istruzioni di sistema.

In entrambi i casi Anthropic risponde 400 se cambiano.

Il gateway aggiunge in fondo alle istruzioni una nota che spiega a Claude che i segnaposto sono dati veri, da usare così come sono. Senza la nota Claude li scambia per dati mancanti.

**Vault:** `dati/vault.json` contiene la tabella segnaposto → valore vero, **una per ogni sessione** di Claude Code: in una conversazione nuova (anche dopo `/clear`) i segnaposti ripartono da 1 e i nomi visti in altre conversazioni non contano. Contiene i **dati reali**, quindi resta sul computer; il vault di una sessione non usata da più di `conserva_giorni` viene tolto. Le richieste senza sessione (conteggio token) usano il vault dell'ultima sessione vista.

Dentro una sessione lo stesso valore riceve sempre lo stesso segnaposto. Conta la parola, non le maiuscole: «MARIO ROSSI» e «Mario Rossi» hanno lo stesso segnaposto. Nome e cognome di un nome completo vengono nascosti anche da soli, solo se scritti con la maiuscola.

**Regola «contenuto in un altro»** (solo nomi di persona): un nome le cui parole sono tutte dentro un nome più lungo della stessa sessione prende il segnaposto di quello, se il nome più lungo è **uno solo**. «Bellini» con «Marco Bellini» → stesso segnaposto; «Bellini» con «Marco Bellini» e «Luca Bellini» → ambiguo, segnaposto suo. Le iniziali non contano: «M. Bellini» resta a parte e non fa da candidato. Al ritorno un segnaposto unito torna come nome completo («Bellini» → «Marco Bellini»). Somiglianze, errori di battitura e soprannomi non sono coperti: è il limite discusso nell'esercizio 5.

Liste utili dal pannello:
- "Non mascherare mai", per i falsi positivi come "Claude" o "Sonnet";
- "Maschera sempre", per codici cliente e nomi di progetto.

**Limiti noti:**
- falsi positivi su parole maiuscole ("Cordiali", "Tel", "Recapito" riconosciuti come persone);
- con spaCy: il modello italiano sbaglia sull'inglese (GLiNER molto meno);
- con GLiNER: numeri a 4-5 cifre vicini a un indirizzo possono essere presi per CAP (i CAP a 5 cifre si mascherano come luogo), e "la Croce Rossa" viene mascherata con l'articolo;
- immagini e PDF passano così come sono;
- i blocchi di ragionamento (thinking) non vengono toccati;
- CF e P.IVA vengono riconosciuti solo se il carattere di controllo è valido;
- telefoni: riconoscitore italiano nostro (cellulari 3xx, fissi con 0, anche con +39). Con +39, con parola come "tel" vicina o scritti a gruppi (333 1234567) si mascherano; una fila di cifre senza contesto no. Vicino a "fattura", "ordine", "codice"... non si mascherano, quindi un telefono scritto così può restare in chiaro.

## Il compromesso: privacy contro utilità

Mascherare toglie informazione al modello. Se Claude ha bisogno di un dato per rispondere e quel dato è mascherato, non può rispondere bene. Esempio:
- con i **luoghi** mascherati, alla domanda "quali clienti sono vicini al Veneto?" Claude vede solo `LUOGO_3`, `LUOGO_7`: o allucina o dice che non può saperlo;
- con le **aziende** mascherate perde il settore o il gruppo di appartenenza.

Più si maschera, più si protegge e meno il modello è utile: la scelta delle categorie è una decisione di trattamento dei dati, non solo tecnica.

## Pannello (http://localhost:8787/pannello)

- **Finestra di configurazione bloccante** finché il settings di Claude Code non è a posto. Ha i pulsanti "Apri settings.json", "Configura da solo" (con copia di riserva) e "Ricontrolla". C'è anche il pulsante "Disattiva" per togliere le righe.
- **Spia in alto**: collegato / ultima chiamata / non configurato. Accanto, il pulsante temporaneo **Riparti da zero** (con conferma): svuota storico, vault, memoria delle analisi e statistiche; configurazione e liste restano.
- **Motore di riconoscimento**, in cima alla card "Cosa mascherare": scelta spaCy / GLiNER con stato e tempo medio di analisi per motore. In "Prova un testo" si vedono motore usato e millisecondi.
- **Conversazioni**:
  - si naviga sessione → turno → passo; un turno è una domanda con tutta la risposta, un passo è una chiamata HTTP;
  - per ogni passo si vede la richiesta e la risposta, prima e dopo il gateway, in vista leggibile o raw;
  - il testo dell'utente è evidenziato e il contorno di Claude Code è in riquadri chiusi con etichetta;
  - la barra laterale segna le parti mascherate.
- **Dati trovati in diretta**: le entità man mano che vengono intercettate.
- **Statistiche** su un periodo a scelta: turni, sessioni, media di entità per turno, ripartizione per tipo e per giorno, entità più frequenti.
- **Prova un testo**: per vedere al volo cosa verrebbe mascherato.
- **In diretta**: animazione delle fasi (ricevo → cerco dati → nascondo → invio → risposta → rimetto i dati veri → consegnato) come un flusso di elettricità: i cavi a riposo hanno un debole bagliore, durante l'invio la corrente scorre a destra, al ritorno a sinistra; il gateway si carica e fa scintille quando nasconde un dato. Niente pulsanti: `?demo=1` nell'indirizzo la fa girare in loop con dati inventati (serve per gli screenshot). Rispetta `prefers-reduced-motion`.

## Dati e archivio

L'archivio è `dati/archivio.db` (SQLite) con quattro tabelle: sessioni, turni, passi, rilevamenti. Il contenuto completo delle richieste è compresso e viene tenuto 7 giorni (modificabile), mentre le statistiche restano per sempre. I valori veri non sono nel database: stanno solo nel vault della sessione. Ogni sessione ha i suoi segnaposti, quindi le statistiche contano la coppia sessione + segnaposto.

Nella stessa cartella `dati/` ci sono anche i log (`gateway.log`, `proxy.log`) e le copie di riserva dei settings (`backup-settings/`).

## Distribuzione

Lo zip pesa circa 100 KB e si crea con `./crea-zip.sh`. Non contiene l'ambiente Python, i dati o la configurazione personale.

Si avvia con un doppio clic: `Avvia gateway.command` su Mac, `Avvia gateway.bat` su Windows. Il launcher usa `--extra gliner`: torch e il modello si scaricano al primo avvio, lo zip resta di ~100 KB. Il launcher installa `uv` se manca, poi `uv run avvio.py` scarica Python 3.12 e le dipendenze (circa 250 MB, solo la prima volta). Avvia gateway e proxy e apre il pannello.

Mac la prima volta: clic destro → Apri. Windows non è ancora stato provato.

## File

| File | Ruolo |
|---|---|
| `gateway.py` | gateway FastAPI: mascheramento, inoltro, ripristino, API del pannello |
| `archivio.py` | archivio SQLite |
| `configurazione.py` | lettura e scrittura del settings di Claude Code, con copie di riserva |
| `dirotta.py` | addon di mitmproxy che gira le chiamate al gateway |
| `avvio.py` | avvia e ferma tutto, porte da env `PORTA` (8787) e `PORTA_PROXY` (8788) |
| `pannello.html` | pannello web, JS senza librerie, funziona offline |
| `config.json` | scelte del pannello (generato) |
| `pyproject.toml`, `uv.lock` | dipendenze |
| `docs/LEGGIMI.md` | guida rapida e parte tecnica |

## API principali

| Endpoint | A cosa serve |
|---|---|
| `/v1/*` | proxy verso Anthropic |
| `GET /api/stato` | vault della sessione più recente, configurazione, versione dell'archivio, stato del collegamento, `motore` (scelto, effettivo, stato di GLiNER, tempo medio per motore) |
| `GET /api/sessioni`, `/api/turni`, `/api/turno/{id}`, `/api/passo/{id}` | navigazione delle conversazioni; `/api/turno` dà per ogni segnaposto anche le `varianti` unite (per evidenziarle) |
| `GET /api/rilevamenti` | entità intercettate |
| `GET /api/statistiche?da&a` | statistiche sul periodo |
| `GET/POST /api/configurazione[/applica\|rimuovi\|apri]` | configurazione di Claude Code |
| `POST /api/config`, `/api/azzera`, `/api/azzera_storico`, `/api/prova` | impostazioni (anche `motore`) e pulizia; `/api/prova` maschera come in una conversazione nuova (vault temporaneo) e restituisce anche motore e ms |
| `POST /api/riparti` | "Riparti da zero": storico + vault + memoria + statistiche, config e liste restano |
| `GET /api/eventi` | eventi in diretta per l'animazione (in costruzione) |
