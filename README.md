# teams-mom — Minutes of Meeting automatici da una call Teams

Genera un verbale strutturato (Markdown, pronto per email) dall'ultima trascrizione Teams disponibile, **senza Microsoft Graph, senza Azure AD app registration e senza admin consent**.

Usa solo ciò che è già sulla macchina:

- il browser Edge/Chrome **con sessione Microsoft 365 già effettuata**;
- `msteams-transcripts` (PyPI, via `uvx`) per leggere le trascrizioni che l'utente può già aprire nel tab **Recap**;
- **Microsoft 365 Copilot Chat** sul web, automatizzato con Playwright, per produrre il verbale.

> Nota privacy: il testo della trascrizione viene inviato a **Copilot Chat nel tenant dell'utente** (servizio Microsoft 365 già licenziato). Non è previsto alcun servizio di terze parti. Verifica le policy interne prima dell'uso su meeting riservati.

## Architettura (3 fasi)

| Fase | Componente | Cosa fa | Autenticazione |
|---|---|---|---|
| 1. Estrazione | `uvx msteams-transcripts` | Elenca le trascrizioni, scarica l'ultima con `--details` (testo + `meta.json`) | Cookie della sessione browser in un profilo dedicato, CDP porta 9222 |
| 2. Generazione | Playwright + Copilot Chat web | Incolla prompt + trascrizione, legge la risposta dal **DOM** | Profilo Edge persistente, login interattivo **una sola volta** |
| 3. Salvataggio | `teams_mom.py` | Pulisce la risposta e scrive `MoM_<data>_<titolo>.md` | — |

Il tool usa `list --json` e passa a `get` il **recapUrl** della riga, non il numero di riga: i numeri cambiano a ogni esecuzione, l'URL no.

## Prerequisiti

- Windows 10/11 (lo script è portatile e gira anche su macOS/Linux), **Python ≥ 3.10**, [uv](https://docs.astral.sh/uv/)
- Edge o Chrome installato
- Account Microsoft 365 con **licenza Microsoft 365 Copilot attiva** (Chat)
- La riunione deve avere la trascrizione già disponibile nel tab Recap

## Setup — 3 comandi

Da PowerShell (o terminale) nella cartella del repository:

```powershell
uv sync
uvx msteams-transcripts browser
uv run python teams_mom.py login
```

1. `uv sync` crea `.venv` e installa Playwright. **Non** eseguire `playwright install`: il browser di sistema viene riutilizzato.
2. `uvx msteams-transcripts browser` apre Edge con un profilo dedicato (unanime: `%LOCALAPPDATA%\TeamsTranscriptProfile`). Se compare la pagina di login, accedi **una volta** in quella finestra e lasciala aperta (puoi minimizzarla). Il primo avvio può richiedere 30–60 secondi.
3. `uv run python teams_mom.py login` apre una finestra Edge con profilo persistente in `%LOCALAPPDATA%\teams-mom-bot\edge-profile`: **completa il login nella finestra che si apre**. Lo script rileva la pagina di accesso, stampa un messaggio in terminale e attende automaticamente che la chat sia pronta (fino a 7 minuti); poi chiude la finestra e salva la sessione. Le esecuzioni successive sono `headless` (background).

Se il tenant applica **Conditional Access / device compliance**, verifica subito che un profilo Edge nuovo possa accedere a Copilot Chat; in caso contrario il comando `login` mostrerà la pagina di sign-in e lo script segnalerà il blocco.

## Esecuzione: sorgente o app confezionata

**Dal sorgente** (sviluppo):

```powershell
uv run python teams_mom.py check
uv run python teams_mom.py watch --interval 300
```

**App pronta all'uso** — PyInstaller produce un bundle con bytecode, Playwright e copie di `uv`/`uvx`: l'utente non vede i sorgenti e non deve installare uv.

- **macOS** (già costruita in `dist/teams-mom-macos-arm64.dmg`, 86 MB, arm64): apri il DMG, trascina `teams-mom.app` in Applicazioni, doppio clic. Compare un menu con *Controlla*, *Esegui una volta*, *Avvia watch*. Output e log finiscono in `~/teams-mom/`. Per fermare il watcher: `pkill -f "teams_mom watch"`.
- **Windows**: PyInstaller non cross-compila, quindi l'`.exe` va creato su Windows. Usa il workflow `.github/workflows/build.yml` (si avvia manualmente o con un tag `v*`) oppure, su un PC Windows, `uv run python packaging/build.py`. Ottieni `dist/teams-mom-windows-x64.zip` con `teams_mom.exe` e `Avvia teams-mom.bat` (watcher in background; log in `%USERPROFILE%\teams-mom\app.log`).

Per ricostruire il DMG su questa macchina: `uv run python packaging/build.py`.

**Prerequisiti che restano anche nel bundle**: Edge o Chrome installato, Teams autenticato nel profilo dedicato, licenza Copilot con login iniziale e connessione internet alla prima esecuzione (l'`uvx` incluso scarica `msteams-transcripts` nella cache dell'utente). Il bundle nasconde il codice alla vista, ma non è una protezione crittografica: il bytecode è decompilabile.

**Firma e distribuzione**: il DMG non è firmato né notarizzato; Gatekeeper può richiedere "Apri comunque" oppure `xattr -cr "/Applicazioni/teams-mom.app"`. Per una distribuzione aziendale servono Apple Developer ID + notarizzazione e, su Windows, la firma del codice per evitare SmartScreen.

## Interfaccia grafica, chat trascrizioni e backend AI

Avvia il pannello di controllo:

```powershell
uv run python teams_app.py
```

Nell'app confezionata scegli **Apri interfaccia** dal menu macOS, oppure `Apri interfaccia.bat` nel zip Windows. Il pannello ha quattro schede:

- **Dashboard** — avvia/ferma il watcher, esegue una pipeline una volta, controlla i prerequisiti, fa il login Copilot, apre la cartella output e mostra il log.
- **Trascrizioni** — incolla un **Recap URL**, scarica, importa `.txt`/`.docx`, genera il MoM con il backend scelto.
- **Chat trascrizioni** — seleziona una trascrizione, fai domande in linguaggio naturale e genera il verbale direttamente dalla conversazione.
- **Impostazioni** — cartella output, tipo account, intervallo, timeout, lingua, backend, Base URL, modello e API key.

### Backend OpenAI-compatible

La chat e il generatore MoM usano un endpoint compatibile con `POST /chat/completions`. La chiave la inserisci tu nell'interfaccia (campo mascherato) oppure via `OPENAI_API_KEY`; **non è mai nel repository**. Di default resta solo in memoria; se spunti "Salva la API key", viene scritta in `~/.teams-mom/config.json` con permessi `0600` (fuori dal repo).

Da riga di comando:

```powershell
uv run python teams_mom.py run --backend openai --base-url "https://api.openai.com/v1" --model "gpt-4o-mini"
```

### Account aziendale e personale

- `--account business` (o `auto`): elenco calendario via `teams.cloud.microsoft`, `--details` completo.
- `--account personal`: il tool upstream cerca i token solo su `teams.cloud.microsoft`, quindi **l'elenco automatico non è disponibile**; incolla il link **Recap** della riunione nel campo dedicato. Il download usa i cookie SharePoint e non richiede `--details`.

### Formato trascrizione di riferimento

Un export di account personale (file `_Teams meeting.docx`, **non incluso nel repository**) contiene: titolo con data/ora UTC, data locale, marker `trascrizione avviata/arrestata` e righe `RELATORE   0:06` seguite dal testo. `transcript_formats.py` riconosce **la forma**, non il contenuto, e la converte in un formato canonicale fisso; gestisce date italiane e inglesi.

Il formato canonicale e le istruzioni per l'AI sono definiti una sola volta in **`ai_prompts.py`** (`INPUT_CONTRACT`, `OUTPUT_CONTRACT`, `MOM_SYSTEM`). Sia Copilot sia il backend OpenAI-compatible ricevono sempre questo contratto statico: l'AI sa leggere l'input e cosa produrre indipendentemente dalla riunione. Nessun nome, testo o dato del tuo esempio è incluso nel codice: i docstring e i test usano solo segnaposto generici.

## Utilizzo

```powershell
# Verifica rapida dei prerequisiti
uv run python teams_mom.py check

# Pipeline completa: ultima trascrizione di ieri/oggi -> Copilot -> MoM
uv run python teams_mom.py run

# Solo la call di oggi, con filtro sul titolo
uv run python teams_mom.py run --from today --title "steering group"

# Un recap specifico (salta l'elenco)
uv run python teams_mom.py run --url "https://teams.cloud.microsoft/l/meetingrecap?driveId=..."

# Da un file .txt già scaricato, senza toccare Teams
uv run python teams_mom.py mom --transcript .\mom\_transcripts\call.txt --language Italian

# Diagnostica: finestra visibile + dump del testo della pagina
uv run python teams_mom.py run --headed --debug --timeout 600
```

### Modalità watch (in ascolto)

Tieni il tool in ascolto delle nuove trascrizioni e genera il verbale appena diventano disponibili:

```powershell
uv run python teams_mom.py watch --interval 300
```

Ogni 5 minuti (`--interval`, secondi) controlla l'elenco delle trascrizioni, confronta i `recapUrl` con `mom/.watch_state.json` e processa **solo le novità**, dal più vecchio al più recente. Per ogni novità scarica il testo con `--details` e chiama Copilot, esattamente come `run`. Lo stato viene aggiornato dopo ogni MoM riuscito, quindi un riavvio non rifà il lavoro già completato; se un passaggio fallisce, la trascrizione viene riprovata al ciclo successivo. `Ctrl+C` ferma il loop.

```powershell
# Solo download, senza Copilot
uv run python teams_mom.py watch --download-only

# Prova controllata: 2 cicli poi esce (utile per verificare la configurazione)
uv run python teams_mom.py watch --max-cycles 2 --interval 10

# Recupera anche le call di qualche giorno fa all'avvio
uv run python teams_mom.py watch --from 2026-12-10
```

Nota: non è possibile rilevare l'*inizio* di una call senza Graph/presence (escluso dai vincoli); il watcher rileva il momento in cui la **trascrizione diventa disponibile**, di norma pochi minuti dopo la fine della riunione. Con `--from` troppo recente, una trascrizione pubblicata dopo un lungo fermo del watcher potrebbe non rientrare nell'intervallo: allarga la data per il recupero iniziale.

Lo stdout contiene **solo** il percorso del file MoM generato (comodo per scriptare); progressi e errori vanno su stderr.

### Opzioni principali

| Opzione | Default | Significato |
|---|---|---|
| `--from`, `--to` | `yesterday`, `today` | Intervallo date; accetta `YYYY-MM-DD`, `today`, `yesterday` |
| `--title`, `--exclude` | — | Regex case-insensitive sul titolo (filtrano anche lato Teams, riducendo le richieste) |
| `--url` | — | Recap URL: scarica direttamente quella call |
| `--transcript` | — | Usa un file `.txt` locale |
| `--source` | `auto` | `auto`, `msteams` o `teamscache` (offline) |
| `--outdir` | `mom` | Cartella di output; i `.txt` finiscono in `mom/_transcripts` |
| `--language` | lingua del transcript | Es. `Italian`, `English` |
| `--headed` | no | Mostra la finestra Copilot invece del modo headless |
| `--timeout` | `300` | Secondi di attesa della risposta Copilot |
| `--interval` (watch) | `300` | Secondi tra due controlli |
| `--max-cycles` (watch) | `0` | Fermati dopo N cicli; 0 = in eterno |
| `--download-only` (watch) | no | Scarica le trascrizioni senza chiamare Copilot |
| `--overwrite` | no | Sostituisce un MoM esistente; di default viene aggiunto un suffisso orario |
| `--debug` | no | Scrive `mom/copilot-debug.txt` con il testo della pagina |

Il prompt inviato a Copilot contiene la trascrizione integrale e l'istruzione collaudata:

> *Summarise this meeting transcript into structured minutes including decisions, action items (with owner), risks, and open questions. Keep it professional and email-ready.*

...più il formato richiesto: titolo, data/partecipanti, executive summary, decisioni, action item (con owner e scadenza), rischi, domande aperte e riferimenti puntuali al transcript (timestamp + relatore). L'output è delimitato da marcatori `<<<MOM_START>>>` / `<<<MOM_END>>>`: lo script legge il testo **dal DOM**, non da screenshot, e usa i marcatori per distinguere la risposta dall'echo del prompt. Se i marcatori non compaiono, usa come fallback l'ultimo messaggio dell'assistente rilevato nel DOM.

## Fallback offline (`teamscache`)

Se `msteams-transcripts` non è utilizzabile, `--source teamscache` (oppure il fallback automatico) legge la **cache locale di Teams desktop** senza rete: cerca segmenti con timestamp e relatore nei file IndexedDB/LevelDB sotto `%LOCALAPPDATA%\Microsoft\Teams` (recenti, già sincronizzati).

Non esiste un pacchetto PyPI mantenuto chiamato `teamscache`; il reader è implementato direttamente nello script, senza dipendenze native. **Limite reale**: la cache contiene solo conversazioni recenti e spesso parziali — il verbale può essere incompleto. Il percorso consigliato resta il browser autenticato.

## Risoluzione problemi

| Sintomo | Causa | Azione |
|---|---|---|
| *browser did not expose its debugging port* | Un'altra finestra usa lo stesso profilo senza CDP | Chiudi quella finestra, poi `uvx msteams-transcripts browser` |
| *Could not capture a Teams token* | Teams non è autenticato nella finestra dedicata | Accedi in quella finestra e riprova |
| HTTP 403 | Nessun accesso a quella registrazione | Il tab Recap sarebbe vuoto anche per te: non c'è workaround |
| HTTP 429 / exit 3 | Rate limiting di Teams | Attendi qualche minuto e riprova; i risultati già verificati sono in cache |
| *Sign in to your account* in Copilot | Sessione scaduta o profilo nuovo bloccato da Conditional Access | Riesegui `login` e accedi nella finestra Edge; se il login non passa, verifica il device compliance del tenant |
| Copilot response timeout | Risposta lunga o app non disponibile | Aumenta `--timeout`; con `--headed --debug` controlla cosa vedi |
| Risposta vuota / formato cambiato | Mutamento DOM del web app | `--debug`, controlla `mom/copilot-debug.txt`, aggiorna i selettori in `teams_mom.py` |
| Nessun transcript trovato | Trascrizione non ancora pronta o fuori intervallo | Allarga `--from`, oppure passa `--url` con il link Recap |

### Cosa NON fare

- Non chiamare `/beta/copilot/conversations` o gli endpoint Graph delle trascrizioni: con `GraphAccessToTranscriptsDisabled` ottieni un 403.
- Non usare il profilo Edge predefinito per Playwright (si blocca su `about:blank`): lo script usa `%LOCALAPPDATA%\teams-mom-bot\edge-profile`.
- Non eseguire `playwright install`.
- Non dipendere da Power Automate.

## Verifica rapida

```powershell
uv run python teams_mom.py self-test
uv run python teams_mom.py check
```

`self-test` è offline e verifica parsing, marker, filename e fallback; `check` verifica uv, Playwright, browser, profilo Copilot e il CDP di Teams.

## Codici di uscita

`0` ok · `2` prerequisito mancante · `3` sessione browser/Teams · `4` trascrizione non trovata · `5` sessione/licenza Copilot · `6` timeout Copilot · `7` risposta vuota · `130` interrotto.

## File del repository

- `teams_mom.py` — script unico con i comandi `check`, `login`, `extract`, `mom`, `run`, `watch`, `self-test`
- `pyproject.toml` — metadati per `uv run` / `uv sync`
- `requirements.txt` — dipendenze minime (Playwright)
- `README.md` — questa guida
- `SPEC_TECNICA.md` — specifica consolidata: modello dati, macchine a stati, architettura, sicurezza, accettazione e incrementi
