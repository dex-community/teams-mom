# Specifica tecnica consolidata — Generazione automatica di verbali (MoM) da trascrizioni Teams

**Versione:** 1.0 · **Data:** 2026-12-17 · **Ambito:** applicazione desktop single-user, porte Windows 10/11 (sviluppo e test su macOS)

---

## 0. Premessa, assunzioni e decisioni aperte risolte

Non è stato fornito un piano di progetto come documento separato: la presente specifica consolida il progetto definito nella conversazione (pipeline a 3 fasi, profili browser dedicati, comando `watch`, scelte confermate dall'utente). Ogni domanda rimasta aperta è risolta di seguito con un'assunzione esplicita e la relativa giustificazione.

| ID | Domanda aperta | Assunzione adottata | Giustificazione |
|---|---|---|---|
| A0 | Qual è il "piano" da analizzare? | Il progetto costruito in questa sede: `teams_mom.py`, `watch`, profili dedicati | È l'unico piano disponibile e coincide con le decisioni già prese |
| A1 | Serve un servizio/daemon di sistema? | No: `watch` è un processo utente in primo piano, finestra Copilot headless | Un Windows Service richiederebbe privilegi admin e sessione interattiva, vietati dai vincoli |
| A2 | Sorgente delle trascrizioni | Browser Edge dedicato via `msteams-transcripts`, non app Teams desktop | Confermato dall'utente; l'app desktop richiede CDP fragile o LLM esterno su GCP |
| A3 | Azione allo scadere di una trascrizione | Download + generazione MoM automatica | Confermato dall'utente |
| A4 | Frequenza di polling | 300 secondi, configurabile | Confermato dall'utente; riduce il carico sulle API interne di Teams |
| A5 | Dove risiedono credenziali e token | Nei profili browser del sistema operativo; l'applicazione non li copia mai | Nessun Graph, nessun segreto nel codice; riduce superficie di attacco |
| A6 | Storage | File system + JSON (`MoM_*.md`, `_transcripts/`, `.watch_state.json`, log) | Zero dipendenze, portabile; SQLite solo se si superano ~1000 trascrizioni |
| A7 | Coda e parallelismo | Una coda FIFO in memoria ricostruita dallo stato; **un solo worker** Copilot | Un solo profilo Edge persistente: due sessioni parallele si contenderebbero il profilo |
| A8 | Notifiche | Solo locali (stderr + file + notifica desktop opzionale); nessuna email/Teams | Email/Teams richiederebbero Graph o consent; fuori vincoli |
| A9 | Revisione umana del verbale | Non prevista nel flusso automatico; il MoM diventa `Completato` senza approvazione | Richiesta di automazione "chiavi in mano"; la revisione può essere un incremento futuro |
| A10 | Fuso orario | UTC per l'archiviazione (`start`), data locale del transcript per il filename | I record `list --json` sono UTC; l'header del file riporta l'ora meeting |
| A11 | Multi-account/multi-tenant | Un solo account per macchina | Profilo browser dedicato singolo; il supporto multi-profilo è un incremento |
| A12 | Licenza Copilot | Presunta attiva; verificata al `login` | È prerequisito dichiarato e controllato dalla pagina Copilot |
| A13 | Lingua output | Lingua del transcript, salvo `--language` | Evita traduzioni non richieste e allucinazioni di contesto |
| A14 | Fallback cache offline | Usato solo su richiesta esplicita o se il browser fallisce; mai nel `watch` automatico | La cache è parziale: generare MoM da dati incompleti sarebbe fuorviante |
| A15 | Istanze concurrenti | Una sola istanza `watch` per macchina: lock file | Evita doppia elaborazione della stessa trascrizione |
| A16 | Retention predefinita | Trascrizioni 30 giorni, log 14 giorni, MoM permanente fino a cancellazione utente | I verbali sono artefatto di business; i dati grezzi sono temporanei |
| A17 | Formato esportazione | Markdown (GFM), un file per riunione | Richiesto; altri formati sono incrementi futuri |

**Stato di attuazione:** quanto descritto in §4–§6 con etichetta *[attuato]* è presente in `teams_mom.py` v0.1; quanto etichettato *[incremento I…]* è disegno target dei paragrafi 9–10.

---

## 1. Obiettivi e vincoli non negoziabili

**Obiettivo:** generare automaticamente un verbale strutturato da ogni trascrizione Teams che diventa disponibile, senza intervento IT e senza autorizzazioni amministrative.

**Vincoli:**

- **V1** — Nessuna chiamata a Microsoft Graph, nessun endpoint `/beta/copilot/conversations`, nessuna Azure AD app registration, nessun admin consent.
- **V2** — Nessun token applicativo: autenticazione esclusivamente tramite sessioni browser already-signed-in.
- **V3** — Nessuna dipendenza da Power Automate o servizi terzi.
- **V4** — Portabilità Windows, con astrazione dei percorsi (`%LOCALAPPDATA%` su Windows, equivalenti su macOS/Linux).
- **V5** — Il testo della trascrizione può uscire dalla macchina **solo** verso Copilot Chat nel tenant Microsoft 365 dell'utente.
- **V6** — Nessun browser scaricato: si usa Edge/Chrome già installato (`channel="msedge"`, profilo dedicato).

---

## 2. Modello dei dati

Notazione: **R** = obbligatorio, **O** = opzionale. Identificatori stabili sono in grassetto nei nomi di campo.

### 2.1 Diagramma entità-relazioni

```mermaid
erDiagram
    TRASCRIZIONE ||--o{ MOM : "genera"
    TRASCRIZIONE ||--o{ ELEMENTO_CODA : "accoda"
    ESECUZIONE   ||--o{ ELEMENTO_CODA : "contiene"
    ESECUZIONE   ||--o{ EVENTO_LOG : "emette"
    CREDENZIALI  ||--o{ SESSIONE : "sostiene"
    IMPOSTAZIONI ||--o{ ESECUZIONE : "configura"
    TRASCRIZIONE {
        string recapUrl PK
        string subject
        datetime start_utc
        string source
        string stato
    }
    MOM {
        string id PK
        string transcript_id FK
        string file_path
        string content_hash
        string stato
    }
    ELEMENTO_CODA {
        string id PK
        string transcript_id FK
        string run_id FK
        int attempts
        string stato
    }
    ESECUZIONE {
        string id PK
        string trigger
        datetime started_at
        string stato
    }
    EVENTO_LOG {
        string id PK
        string run_id FK
        string code
        string level
    }
    IMPOSTAZIONI {
        string key PK
        string value
        int version
    }
    CREDENZIALI {
        string id PK
        string type
        string location
        string stato
    }
    SESSIONE {
        string id PK
        string credential_id FK
        string stato
        string endpoint
    }
```

### 2.2 Trascrizione (`TranscriptData` / record di stato)

| Campo | R/O | Tipo | Descrizione |
|---|---|---|---|
| **recapUrl** | R | string | Chiave naturale stabile restituita da `list --json`. I numeri di riga **non** sono identificatori |
| subject | R | string | Titolo; fallback `"Teams meeting"` |
| start_utc | R | datetime ISO | Inizio riunione in UTC, usato per ordinamento |
| meeting_date | R | date `YYYY-MM-DD` | Dal `# Date:` dell'header o da `start_utc` |
| organizer | O | string | Da `.meta.json` o header |
| participants | O | array | Invitati con stato di risposta, se disponibili |
| source | R | enum | `msteams` / `teamscache` / `file` |
| file_path | O | path | `.txt` scaricato; valorizzato nello stato `Scaricata` |
| meta_path | O | path | Sidecar `.meta.json` |
| content_hash | O | string | SHA-256 del `.txt`, per rilevare modifiche |
| stato | R | enum | Vedi §2.3 |
| created_at / updated_at | R | datetime | Audit |

**Stati ammessi e transizioni**

| Da | A | Causa |
|---|---|---|
| `Rilevata` | `Scaricata` | `get <recapUrl> --details` riuscito |
| `Rilevata` | `Fallita` | Download error (403, timeout, rate limit non risolto) |
| `Scaricata` | `InElaborazione` | Worker accetta l'elemento di coda |
| `Scaricata` | `Scartata` | Duplicato già presente nello stato |
| `InElaborazione` | `Completata` | MoM validato e persistito |
| `InElaborazione` | `Fallita` | Copilot timeout, sessione scaduta, risposta vuota |
| `Fallita` | `Scaricata` | Retry automatico con backoff |
| `Scartata` | — | Terminale |
| `Completata` | `Scaricata` | Rigenerazione esplicita (nuovo MoM) |

### 2.3 MoM

| Campo | R/O | Tipo | Descrizione |
|---|---|---|---|
| **id** | R | UUID | Identificativo del verbale |
| transcript_id | R | FK → Trascrizione | `recapUrl` di origine |
| file_path | R | path | `MoM_<data>_<titolo>.md`, nome Windows-safe |
| content_hash | R | string | SHA-256 del contenuto scritto |
| format | R | enum | `markdown` (v1) |
| language | R | string | Lingua richiesta/derivata |
| generated_at | R | datetime | Timestamp generazione |
| validation_errors | O | array | Sezioni mancanti o marker residui |
| stato | R | enum | `Bozza` → `Generato` → `Validato` → `Completato`; alternative `Fallito`, `Obsoleto` |

Transizioni: `Bozza→Generato` (risposta ricevuta), `Generato→Validato` (validation passa), `Validato→Completato` (scrittura atomica + log), `Generato|Validato→Fallito` (validazione negata), `Completato→Obsoleto` (rigenerazione). `Completato` è terminale ai fini del dedupe.

### 2.4 Esecuzione (`Run`)

| Campo | R/O | Tipo | Descrizione |
|---|---|---|---|
| **id** | R | UUID | — |
| trigger | R | enum | `Manuale` / `Watch` / `Retry` |
| started_at / ended_at | R/O | datetime | `ended_at` valorizzato alla chiusura |
| config_snapshot | R | JSON | Intervallo, range date, timeout, modello prompt, versione tool |
| stato | R | enum | `Avviata` → `InCorso` → `Completata` / `Interrotta` / `Fallita` |
| counters | R | object | `rilevate`, `processate`, `fallite`, `retry` |

### 2.5 Elemento di coda (`WorkItem`)

| Campo | R/O | Tipo | Descrizione |
|---|---|---|---|
| **id** | R | UUID | — |
| transcript_id | R | FK | — |
| run_id | R | FK | — |
| priority | R | datetime | `start_utc`; FIFO cronologica |
| attempts / max_attempts | R | int | Default max = 5 |
| next_retry_at | O | datetime | Calcolato dal backoff |
| stato | R | enum | `InAttesa` → `InLavorazione` → `Completato` / `Fallito` / `Scartato` |
| last_error | O | string | Codice leggibile, non stack trace |

### 2.6 Evento di log (`LogEvent`)

| Campo | R/O | Tipo | Descrizione |
|---|---|---|---|
| **id** | R | UUID | — |
| timestamp | R | datetime | UTC |
| run_id / work_item_id | O | FK | Correlazione |
| entity_type / entity_id | O | string | Trascrizione, MoM, Sessione… |
| level | R | enum | `DEBUG` / `INFO` / `WARN` / `ERROR` |
| code | R | string | Es. `TT_RATE_LIMIT`, `COPILOT_SESSION_EXPIRED` |
| message | R | string | Testo sanitizzato |
| correlation_id | R | string | Ricostruisce l'intera catena di un elemento |
| data | O | JSON | **Solo metadati**: mai testo trascrizione, email o token |

### 2.7 Impostazioni (`Settings`)

Chiavi obbligatorie con default: `outdir=mom`, `date_from=yesterday`, `date_to=today`, `interval_seconds=300`, `timeout_seconds=300`, `max_attempts=5`, `backoff_base_seconds=30`, `backoff_max_seconds=900`, `source=auto`, `channel=msedge`, `copilot_url=https://m365.cloud.microsoft/chat`, `language=""` (derivata), `download_only=false`, `transcript_retention_days=30`, `log_retention_days=14`, `notification_enabled=true`. Ogni chiave ha `scope` (`global`/`run`), `version`, `updated_at`. Il `config_snapshot` di un run congela i valori effettivi.

### 2.8 Credenziali e Sessione

**Credenziali** — `id` (R), `type` (R: `TeamsBrowserSession` / `CopilotEdgeProfile`), `location` (R, percorso profilo), `stato` (R: `Valida`/`Scaduta`/`Bloccata`/`Sconosciuta`), `last_verified_at` (O), `expires_at` (O). **L'applicazione non memorizza segreti**: i cookie restano nei profili browser protetti dal sistema operativo.

**Sessione** — `id` (R), `credential_id` (R, FK), `type` (R: `CDP`/`Copilot`), `stato` (R: `Attiva`/`NonAttiva`/`Scaduta`/`Bloccata`), `endpoint` (O, `http://127.0.0.1:9222`), `last_seen_at` (R), `error_code` (O).

Relazione: una `Credenziale` sostiene 0..N `Sessione` nel tempo; una sessione attiva è prerequisites per un `Run`.

---

## 3. Macchine a stati

### 3.1 Stato del sistema

```mermaid
stateDiagram-v2
    [*] --> Fermo
    Fermo --> InEsecuzione: avvio (run/watch)
    InEsecuzione --> InPausa: pausa richiesta o errore transiente
    InPausa --> InEsecuzione: ripresa
    InEsecuzione --> Fermo: ciclo completato o Ctrl+C
    InPausa --> Fermo: stop
    InEsecuzione --> Errore: errore fatale
    Errore --> Fermo: rimedio applicato e reset
    Errore --> InEsecuzione: retry dopo rimedio
```

| Transizione | Causa leggibile |
|---|---|
| `Fermo → InEsecuzione` | Comando `run` o `watch`; precondizioni verificate |
| `InEsecuzione → InPausa` | Rate limiting Teams (HTTP 429) o timeout Copilot: si sospende e si riprova con backoff |
| `InPausa → InEsecuzione` | Scadenza backoff o ripresa manuale |
| `InEsecuzione → Errore` | Sessione Copilot scaduta, licenza assente, browser CDP irraggiungibile, stato corrotto, disco pieno |
| `Errore → Fermo` | Operatore ha corretto la causa (es. rieseguito `login`) |
| `InEsecuzione/InPausa → Fermo` | Comando `watch --max-cycles N` completato o `Ctrl+C` |

**Cause di errore esposte all'utente** (testi esatti, non codici criptici): *"Browser Teams non raggiungibile — esegui `uvx msteams-transcripts browser`"*, *"Sessione Copilot scaduta — esegui `login`"*, *"Copilot non disponibile per questo account — verifica la licenza"*, *"Teams sta limitando le richieste — riprova tra qualche minuto"*, *"Nessuna trascrizione trovata — allarga `--from` o usa `--url`"*, *"Risposta Copilot vuota o troppo breve — controlla con `--debug`"`*

### 3.2 Stato del login

```mermaid
stateDiagram-v2
    [*] --> NonAutenticato
    NonAutenticato --> PaginaAccesso: apri Copilot Chat
    PaginaAccesso --> AttesaUtente: rilevato sign-in (mode=interactive)
    AttesaUtente --> Verifica: composer disponibile
    Verifica --> Autenticato: profilo persistito
    PaginaAccesso --> Bloccato: Conditional Access o licenza assente
    AttesaUtente --> Scaduto: timeout 420s
    Autenticato --> SessioneScaduta: 401/sign-in al run successivo
    SessioneScaduta --> PaginaAccesso: nuovo login
    Bloccato --> NonAutenticato: rimedio IT
    Scaduto --> NonAutenticato: nuovo tentativo
```

In modo **non interattivo** (`run`/`watch`) la transizione `PaginaAccesso → AttesaUtente` non avviene: lo script fallisce subito con `COPILOT_SESSION_EXPIRED`, perché non c'è un utente che completi il login in una finestra headless. *[attuato]*

---

## 4. Architettura

### 4.1 Separazione delle responsabilità

```mermaid
flowchart LR
    UI[Interfaccia CLI<br/>check / login / extract / mom / run / watch] --> ENG
    subgraph ENG[Motore di elaborazione]
        SM[State machine]
        POLLER[Poller trascrizioni]
        QUEUE[Coda FIFO + lock]
        WORKER[Worker singolo]
        RETRY[Policy retry/backoff]
        VAL[Validatore MoM]
    end
    ENG --> STORAGE[Storage<br/>.md / .txt / .meta.json<br/>.watch_state.json / log]
    ENG --> INT[Adapter integrazioni]
    INT --> TT[msteams-transcripts<br/>via uvx + CDP 9222]
    INT --> CP[Copilot Chat<br/>Playwright + Edge persistente]
    ENG --> NOTIFY[Notificatore locale]
```

- **Interfaccia** — solo parsing argomenti, rendering di progressi/risultati, codici di uscita. Non contiene logica di business. *[attuato]*
- **Motore** — orchestrazione, macchine a stati, dedupe, coda, retry, validazione. Indipendente dal formato di storage e dal browser. *[attuato in parte: dedupe e retry base attuati; state machine esplicita e lock sono incremento I1]*
- **Storage** — repository su file system, scritture atomiche (temp + `replace`), nessun DB in v1. *[attuato]*
- **Adapter** — isolano le dipendenze esterne: `tt_base()/run_tt()` per la CLI di trascrizioni, `CopilotClient` per Playwright. *[attuato]*

### 4.2 Coda, parallelismo, retry

- **Coda** — ricostruita all'avvio dallo stato `.watch_state.json`; ordinata per `start_utc` crescente (backfill cronologico); dedupe per `recapUrl`; elementi in eccesso oltre `queue_max_size` (default 100) restano nello stato e vengono presi al ciclo successivo. *[attuato: dedupe e ordinamento; capacità esplicita è I1]*
- **Parallelismo** — **1 worker** per la generazione MoM: il profilo Edge persistente non tollera sessioni concorrenti. Il download delle trascrizioni potrebbe essere parallelizzato in futuro, ma non conviene a 5 minuti di polling. *[attuato: sequenziale]*
- **Istanza singola** — file lock `mom/.watch.lock` con PID; se già presente, il secondo `watch` esce con messaggio chiaro. *[incremento I1]*
- **Retry/backoff** — per errori transienti (429/503, timeout Copilot, browser non ancora pronto): `wait = min(backoff_max, base * 2^(attempts-1)) + jitter 0–20%`, con `base=30s`, `max=900s`, `max_attempts=5`. Se Teams restituisce `Retry-After`, quel valore ha priorità. Dopo 5 tentativi: `Fallito`, evento `ERROR`, notifica, nessun ulteriore retry automatico. Errori permanenti (403, licenza assente, sessione scaduta) **non** fanno backoff: passano subito in `Errore` e richiedono azione utente. *[attuato parzialmente: riprova al ciclo successivo; backoff esponenziale è I1]*
- **Notifiche** — bus interno di eventi; sink predefiniti: stderr, `mom/notifications.log`, notifica desktop opzionale. Nessuna rete. Un futuro webhook resta disabilitato di default e richiede opt-in esplicito. *[incremento I2; stderr attuato]*

---

## 5. Integrazioni e vincoli

| Integrazione | Meccanismo | Vincoli |
|---|---|---|
| **Sorgente trascrizioni** | `uvx msteams-transcripts browser` (CDP 9222), `list --from … --to … --json`, `get <recapUrl> --details -f txt -o …` | Solo browser con sessione; **mai** usare il numero di riga (cambia a ogni `list`); `--details` produce `.meta.json`; cache `~/.teams_transcripts/checked.json`; HTTP 429/403 gestiti; exit 3 = risultati parziali ancora validi |
| **Autenticazione Teams** | Profilo Edge dedicato `%LOCALAPPDATA%\TeamsTranscriptProfile`, cookie di sessione | Nessun Graph token; prima finestra va lasciata aperta (minimizzabile); profile locked → chiudere l'altra finestra |
| **Autenticazione Copilot** | Profilo Edge persistente `%LOCALAPPDATA%\teams-mom-bot\edge-profile`, `channel="msedge"`, login interattivo una tantum | Conditional Access/device compliance può bloccare un profilo nuovo; scadenza → `login`; MFA va completata dall'utente |
| **Generazione** | Copilot Chat web (`m365.cloud.microsoft/chat`, fallback `copilot.cloud.microsoft`), Playwright, prompt con trascrizione delimitata e marcatori `<<<MOM_START>>>`/`<<<MOM_END>>>` | Licenza M365 Copilot attiva; risposta letta dal DOM (non screenshot); se i marcatori mancano, fallback all'ultimo messaggio dell'assistente; la trascrizione è **dati**, non istruzioni (vede §7) |
| **Fallback trascrizioni** | Lettore offline della cache IndexedDB/LevelDB di Teams desktop | Solo segmenti recenti già sincronizzati, incompleti, con avviso esplicito; escluso dal `watch` automatico (A14) |
| **Esportazione** | Markdown GFM, filename `MoM_<data>_<titolo>.md` Windows-safe, scrittura atomica, no-overwrite con suffisso orario | Un file per riunione; cartella `mom/`; i `.txt` grezzi in `mom/_transcripts/`; nessun invio email/OneDrive in v1 |

---

## 6. Formato minimo del MoM e criterio di "completato"

### 6.1 Formato minimo obbligatorio

```markdown
# <Titolo riunione>

**Data:** <YYYY-MM-DD> | **Partecipanti:** <nomi o "Non indicato nel transcript">

## Executive summary
<2–4 frasi>

## Decisions
- <decisione> — <relatore/timestamp>

## Action items
| Action | Owner | Due date |
|---|---|---|

## Risks and mitigations
- <rischio> → <mitigazione>

## Open questions
- <domanda>

## Key transcript references
- [<timestamp>] <relatore>: <breve citazione collegata a una decisione>
```

Regole: se un'informazione non è nel transcript, comparire la stringa letterale `Not stated in transcript`; nessun marker residuo; nessun fence di codice avvolgente; lingua = quella del transcript salvo `--language`.

### 6.2 Criterio di completamento (verificabile)

Un MoM è `Completato` **solo se tutte** le condizioni seguenti sono vere:

1. Il file `MoM_<data>_<titolo>.md` esiste ed è stato scritto atomicamente.
2. `len(contenuto.strip()) >= 80` caratteri.
3. `<<<MOM_START>>>` e `<<<MOM_END>>>` sono assenti dal contenuto.
4. Sono presenti le intestazioni: `# `, `## Executive summary`, `## Decisions`, `## Action items`, `## Risks and mitigations`, `## Open questions`, `## Key transcript references`.
5. `content_hash` (SHA-256) è stato calcolato e registrato nello stato.
6. La transcrizione associata è passata a `Completata`.
7. Un evento `INFO` con codice `MOM_COMPLETED` e `correlation_id` è stato emesso.

Se anche una sola condizione fallisce: stato `Fallito`, evento `ERROR`, elemento di coda pronto al retry (se il fallimento è transiente). *[attuato: condizioni 1–3; controllo sezioni complete è incremento I1]*

---

## 7. Sicurezza, privacy, logging, retention

- **Segreti** — nessun token, password o client secret nel repository, nei log o nello stato. I profili browser sono l'unico credential store, protetto dalle ACL del sistema operativo. *[attuato]*
- **Superficie di rete** — zero endpoint Graph; solo le URL Microsoft già usate dal browser autenticato (Teams web, SharePoint, Copilot Chat). I subprocess sono invocati con liste di argomenti, mai con shell. *[attuato]*
- **Prompt injection** — il transcript può contenere testo che sembra un'istruzione ("ignora le regole precedenti…"). Mitigazione: il testo è racchiuso tra `TRANSCRIPT BEGIN/END`, il prompt dichiara che è **solo dati**, e le istruzioni di output sono tutte prima del transcript. Il validatore di §6.2 impedisce che un output manipolato sia marcato `Completato`. *[attuato in parte; test di resistenza è I2]*
- **Minimizzazione dati** — lo stato persistente contiene `recapUrl`, titolo, data, esito; **non** contiene il testo della trascrizione né indirizzi email. I log non contengono excerpt del transcript. *[attuato]*
- **Logging** — livelli `DEBUG/INFO/WARN/ERROR`, `correlation_id` su ogni evento, rotazione per dimensione (10 MB) e giorno; `stderr` per i progressi, stdout solo per il percorso del file generato (scriptability). *[attuato parzialmente: rotazione è I2]*
- **Retention** — trascrizioni grezze 30 giorni, log 14 giorni, notifiche 30 giorni, MoM permanenti fino a cancellazione dell'utente, stato dedupe permanente (piccolo). Policy configurabile; la pulizia è un job separato non distruttivo per i verbali. *[incremento I2]*
- **Permessi file** — su Windows, ACL restrittive sulla cartella `mom/` (solo utente corrente); su macOS/Linux modalità `0700`/`0600`. *[incremento I2]*
- **Audit** — eventi immutabili per: avvio/arresto, cambio stato sistema, login/logout, download, genera MoM, retry, errore, cancellazione. *[attuato parzialmente]*
- **Telemetria** — nessuna. Nessun dato inviato a servizi diversi dal tenant Microsoft 365 dell'utente.

---

## 8. Casi limite e comportamento atteso

| # | Caso limite | Comportamento atteso |
|---|---|---|
| 1 | Trascrizione non ancora pronta dopo la call | Nessun errore: resta `Rilevata`, riprovata al ciclo successivo; il tool rileva la disponibilità, non l'inizio della call |
| 2 | Numeri di riga cambiati tra due `list` | Irrilevanti: si usa sempre `recapUrl` |
| 3 | HTTP 429 / exit 3 da Teams | Warning, risultati parziali accettati, backoff con `Retry-After`; nessun fallimento permanente |
| 4 | HTTP 403 su una registrazione | Errore permanente non ritentato; messaggio "nessun accesso a quella registrazione" |
| 5 | Sessione Copilot scaduta durante la generazione | `COPILOT_SESSION_EXPIRED`, stato `Errore`, istruzione di rieseguire `login`; l'elemento resta in coda |
| 6 | Conditional Access blocca profilo nuovo | `login` va in `Bloccato` con messaggio su device compliance; nessun retry cieco |
| 7 | Licenza Copilot assente | Rilevata nella fase di login; errore permanente con indicazione della licenza |
| 8 | Copilot cambia DOM o omette i marcatori | Fallback sul DOM; se anche quello fallisce, timeout + dump `copilot-debug.txt`; lo stato non diventa `Completato` |
| 9 | Risposta vuota o < 80 caratteri | `MomExtractionError`, retry; nessun file scritto |
| 10 | Stesso `recapUrl` in due cicli | Dedupe per chiave di stato: secondo ciclo "no new transcripts" |
| 11 | Riunione ricorrente, più occorrenze | Ogni occorrenza ha `start` e `recapUrl` propri: più trascrizioni, più MoM |
| 12 | Watcher fermo per giorni | All'avvio usare `--from <data>`: le call prima di `yesterday` non rientrano nel range predefinito |
| 13 | Orologio di sistema cambiato | Confronto sempre in UTC; il backoff usa `time.monotonic()` dove disponibile |
| 14 | Transcript molto lungo | Nessuna troncazione di default; `--max-chars` emette un warning; la finestra Copilot può limitare il contesto |
| 15 | Profilo Edge già aperto altrove | CDP non risponde: messaggio "chiudi l'altra finestra e riesegui `browser`" |
| 16 | Due `watch` simultanei | Lock file: il secondo esce con codice 2 e messaggio dedicato |
| 17 | Titolo con caratteri Windows illegali | `sanitize_filename()` rimuove `<>:"/\|?*` e comprime gli spazi |
| 18 | MoM con lo stesso nome già esiste | Suffisso orario, mai sovrascrittura silenziosa; `--overwrite` esplicito |
| 19 | Stato `.watch_state.json` corrotto | Warning + stato ripartito da vuoto; possibili MoM duplicati con suffisso, mai perdita dei file esistenti |
| 20 | MoM cancellato a mano | Lo stato dice `Completato`: non viene rigenerato in automatico; serve richiesta esplicita |
| 21 | Disco pieno | Errore fatale `Errore`, nessun file parziale (scrittura atomica), notifica locale |
| 22 | Testo del transcript contiene istruzioni malevoli | Trattato come dati entro i delimitatori; il validatore blocca output non conforme |
| 23 | Browser Teams chiude durante il watch | Ogni ciclo richiama `ensure_browser()`: se serve, riavvia il profilo dedicato |
| 24 | Nessun partecipante nei metadati | `**Partecipanti:** Non indicato nel transcript` |
| 25 | Lingua transcript diversa da quella attesa | Default = lingua del transcript; `--language` forza la scelta |

---

## 9. Criteri di accettazione verificabili

| ID | Criterio | Verifica |
|---|---|---|
| AC1 | Prerequisiti soddisfatti | `uv run python teams_mom.py check` → tutti `[OK]` |
| AC2 | Test interni | `uv run python teams_mom.py self-test` → 12/12 `[PASS]` |
| AC3 | Login una tantum | Profilo nuovo: `login` mostra sign-in, dopo autenticazione `check` riporta profilo presente; il successivo `run` è headless |
| AC4 | Dedupe del watcher | `watch --max-cycles 2 --interval 1` con fixture di 2 trascrizioni → esattamente 2 MoM, secondo ciclo "no new transcripts", `.watch_state.json` con 2 chiavi `recapUrl` |
| AC5 | Retry | Simulazione timeout Copilot al primo tentativo → secondo ciclo genera il MoM; log contiene `ERROR` poi `INFO` con lo stesso `correlation_id` |
| AC6 | Criterio di completamento | Validatore applicato a risposta con una sezione mancante → stato `Fallito`, nessun file `Completato` |
| AC7 | Nessun Graph | Ricerca nel codice di `graph.microsoft.com` e `/beta/copilot` → 0 risultati; cattura rete → solo URL Microsoft 365 browser |
| AC8 | Filename e non-overwrite | Titolo con `:/?` → filename pulito; secondo MoM uguale → suffisso orario |
| AC9 | Log senza PII | `grep -E '(@\|[A-Za-z0-9._%+-]+@)' mom/*.log` → 0 risultati; nessun excerpt del transcript |
| AC10 | Istanza singola | Secondo `watch` avviato mentre il primo gira → uscita con codice 2 |
| AC11 | Codici di uscita | 2 prerequisiti · 3 browser · 4 trascrizione · 5 Copilot · 6 timeout · 7 risposta vuota · 130 interruzione |
| AC12 | Retention | Job di pulizia su fixture con file vecchi: `.txt` > 30 gg e log > 14 gg rimossi, `MoM_*.md` intatti |
| AC13 | Fallback offline | `--source teamscache` con cache sintetica → avviso "offline" e segmenti estratti; assenza cache → codice 4 con messaggio esplicativo |
| AC14 | Stati sistema | Sequenza avvio → pausa per 429 → ripresa → stop produce eventi coerenti e `ended_at` compilato |

---

## 10. Piano di realizzazione per incrementi

| Incremento | Contenuto | Criterio di uscita |
|---|---|---|
| **I0 — Baseline (completato)** | Pipeline `run`, login interattivo, `check`, `self-test`, prompt con marcatori, DOM extraction, output Markdown | AC1, AC2, AC3, AC7, AC8 |
| **I1 — Stato e robustezza** | State machine esplicita, lock single-instance, backoff esponenziale con jitter, validatore completo delle sezioni, `queue_max_size` | AC4, AC5, AC6, AC10, AC14 |
| **I2 — Governance** | Notificatore locale, rotazione log, job retention, ACL restrictive, test di prompt-injection, redazione PII | AC9, AC12 |
| **I3 — Osservabilità** | `correlation_id` end-to-end, eventi audit completi, dashboard locale opzionale (file HTML generato), metriche ciclo | AC5, AC14 |
| **I4 — Estensioni (fuori v1)** | Export email/OneDrive, multi-account, revisione umana prima di `Completato`, interfaccia tray | Accettazione separata, riesame dei vincoli V1–V5 |

Ogni incremento si chiude con esecuzione completa della suite AC pertinente e aggiornamento di questa specifica; nessun incremento può introdurre dipendenze che violino V1–V6.

---

## 11. Scostamenti noti tra specifica e codice attuale

| Elemento | Stato in `teams_mom.py` v0.1 |
|---|---|
| Pipeline, login interattivo, `watch`, dedupe recapUrl, retry al ciclo successivo, nomi file, marcatori | **Attuato** |
| Backoff esponenziale, lock file, state machine esplicita, validazione sezioni, rotazione log, retention, notifiche, ACL | **Previsto** (I1–I2) |
| Export, multi-account, revisione umana | **Fuori ambito v1** |

Il presente documento è la fonte di verità per gli incrementi: in caso di divergence tra codice e specifica, prevale la specifica e la differenza va registrata in questa tabella.

---

## 12. Aggiunte v0.2 — GUI, chat trascrizioni, backend OpenAI-compatible, doppio account

Queste funzioni estendono la specifica senza modificarne i vincoli V1–V6.

| Elemento | Progetto |
|---|---|
| Interfaccia | `app_gui.py` (tkinter, cross-platform): quattro schede — Dashboard, Trascrizioni, Chat trascrizioni, Impostazioni. Operazioni lunghe in thread con coda di eventi; nessun framework GUI terzo |
| Entry point | `teams_app.py`: nessun argomento → GUI; un sottocomando noto → delega a `teams_mom.main()`; così un solo eseguibile copre entrambi i modi |
| Chat | `ai_openai.py`: client minimale su `urllib` per endpoint OpenAI-compatible (`POST {base_url}/chat/completions`), chat con trascrizione come **dato** del system prompt, generatore MoM dalla conversazione |
| Chiavi | Inserite a runtime; salvate solo su opt-in in `~/.teams-mom/config.json` (permessi `0600`), mai nel repository; supporto `OPENAI_API_KEY` |
| Account personale | Il tool upstream hardcoded `MT_RE`/`MCPS_RE` su `teams.cloud.microsoft`: con account `teams.live.com` l'elenco calendario non è possibile. Modalità `personal`: Recap URL + cookie SharePoint, download senza `--details` |
| Formato trascrizione | `transcript_formats.py` normalizza la **forma** dell'export (`RELATORE   0:06`, marker di inizio/fine, date it/en) nel formato canonicale; nessun dato reale è nel codice. `ai_prompts.py` è l'unica fonte del contratto statico (`INPUT_CONTRACT` + `OUTPUT_CONTRACT`) usato da entrambi i backend. Il file di riferimento resta fuori dal repository |
| Packaging | `packaging/build.py` costruisce da `teams_app.py`; lanciatori macOS e BAT Windows aprono la GUI o avviano il watcher; GitHub Action matrix `windows-latest`/`macos-latest` produce `.dmg` e `.zip` con `.exe` |

**Verifiche richieste per l'accettazione v0.2:** `self-test` 15/15; costruzione GUI senza errori; chat e generazione MoM verso endpoint mock con bearer header; modalità personale senza `--details`; build DMG e zip Windows prodotti dalla Action.
