---
name: brescia-daily-sync
description: Esegue la sincronizzazione giornaliera autonoma dell'Albo Pretorio del Comune di Brescia verso i feed Waze CIFS v2, analizzando semanticamente le ordinanze stradali, verificando lo snapping su OpenStreetMap e pubblicando gli aggiornamenti su GitHub.
---

# Brescia Daily Waze CIFS Sync (Antigravity Agent)

Usa questa skill per eseguire in autonomia l'aggiornamento giornaliero dei feed **Waze CIFS v2** del Comune di Brescia nel repository `1cman/brescia-waze-cifs-feed`, sostituendo le chiamate API esterne a Gemini con l'analisi semantica diretta dell'Agente e mantenendo al 100% deterministici estrazione PDF, snapping OpenStreetMap, gestione stato, generazione XML/JSON e validazione XSD.

## Regole inviolabili

1. **Non scrivere mai a mano** i file in `docs/` (`waze-cifs-*.xml`, `waze-cifs-*.json`, `wme-closures-draft.json`, `status.json`, `review_needed.json`, `index.html`) né `state/events.json` o `state/processed_acts.json`. Tutto deve passare attraverso `python3 -m brescia_waze.cli apply-analyses` per preservare ID, `starttime` congelati su chiusure attive, polilinee OSM e conformità a `schemas/cifsv2.xsd`. Eventuali eccezioni persistenti (strade pedonali su WME o soppressioni/correzioni puntuali) si gestiscono solo in `state/manual_overrides.json`.
2. **Non inventare mai** date, orari, numeri civici o intersezioni non presenti nel testo dell'ordinanza. Se un dato essenziale manca o è ambiguo, assegna `confidence < 0.70` (o lascia la misura senza estremi inventati) in modo che finisca in `docs/review_needed.json`.
3. **Non inserire `[skip ci]`** nel messaggio di commit: il workflow `.github/workflows/deploy-pages.yml` si attiva su `push` in `docs/**` su `main` per pubblicare GitHub Pages.

---

## Procedura operativa passo-passo

### Passo 1 — Aggiornamento repository e verifica ambiente

```bash
git pull --ff-only origin main
test -f schemas/cifsv2.xsd
python3 -m brescia_waze.cli --help >/dev/null
```

Se la CLI o `xmllint` non risultassero disponibili (es. ambiente non inizializzato), esegui i comandi definiti in `.agents/environment.json`. Se `schemas/cifsv2.xsd` mancasse, scaricalo da `https://www.gstatic.com/road-incidents/cifsv2.xsd`.

### Passo 2 — Scaricamento ordinanze pendenti ed estrazione PDF

```bash
python3 -m brescia_waze.cli fetch-pending \
  --state-dir state \
  --max-pages 3 \
  --max-acts 40 \
  --output /tmp/pending_ordinances.json
```

Leggi `/tmp/pending_ordinances.json`. Contiene:
- `pending_items`: lista di nuove ordinanze (o atti `retry_osm`) con `ordinance` (`source_id`, `act_number`, `act_year`, `act_date`, `pub_start`, `title`, `detail_url`, `raw_text` già estratto da PDF/`.pdf.p7m`/OCR) e `pdf_url`.
- `active_events`: riepilogo degli eventi attualmente in `state/events.json` (`id`, `source_id`, `act_number`, `street`, `type`, `starttime`, `endtime`, `status`, `description`), utile per collegare **proroghe (`EXTENSION`)** e **revoche (`REVOCATION`)**.

Se `pending_items` è **vuoto**, scrivi `{}` in `/tmp/analyses.json` e vai direttamente al **Passo 5** (in modo da aggiornare/potare eventuali eventi scaduti nelle ultime 24 ore).

> **Resilienza DNS/HTTP automatica:** `fetch-pending` esegue automaticamente retry multi-round (~5 minuti, superiore al TTL negativo di 300s di `comune.brescia.it`), fallback IPv4 (`AF_INET`) e retry su errori HTTP transitori `429/500/502/503/504` contro eventuali glitch DNS/Radware su `albopretorio.comune.brescia.it`. Se fallisse comunque dopo tutti i round, verifica `dig albopretorio.comune.brescia.it A` per distinguere un disservizio DNS del Comune (`aemcom.net`) da un blocco di rete locale e ritenta `fetch-pending` una seconda volta prima di dichiarare blocco (per saltare l'attesa nei test usare `--no-portal-wait`).

### Passo 3 — Analisi semantica e creazione di `/tmp/analyses.json`

Per **ogni** elemento in `pending_items`, analizza `ordinance.title` + `ordinance.raw_text` e produci una voce nella mappa JSON `/tmp/analyses.json` indicizzata per `ordinance.source_id`:

```json
{
  "<source_id>": {
    "relevant": true,
    "reason": "Breve motivazione della classificazione",
    "measures": [
      {
        "street_name": "Via Solferino",
        "from_landmark": "Via Romanino",
        "to_landmark": "Via XX Settembre",
        "measure_type": "ROAD_CLOSED",
        "subtype": "ROAD_CLOSED_CONSTRUCTION",
        "direction_hint": "BOTH_DIRECTIONS",
        "direction_description": null,
        "start_datetime": "2026-12-18T08:30:00+01:00",
        "end_datetime": "2026-12-22T17:30:00+01:00",
        "schedules": [
          {
            "days": ["monday", "tuesday", "wednesday", "thursday", "friday"],
            "start_hhmm": "08:30",
            "end_hhmm": "17:30"
          }
        ],
        "short_description": "Lavori - Ord. 4188/2026",
        "confidence": 0.92,
        "action_type": "NEW",
        "referenced_act_number": null,
        "notes": ""
      }
    ]
  }
}
```

#### Regole semantiche e toponomastiche obbligatorie

1. **Pertinenza (`relevant`)**:
   - `true` solo se l'ordinanza modifica la circolazione veicolare automobilistica sulla carreggiata stradale (chiusure totali, divieti di transito veicolare, sensi unici temporanei, sensi unici alternati, restringimenti di carreggiata, lavori in sede stradale veicolare).
   - **Non deve mai essere applicata alcuna chiusura** se l'ordinanza (o una singola misura) riguarda **corsie o piste ciclabili, ciclovie, strade/piste/percorsi ciclopedonali, sentieri/boschi, marciapiedi o strade/aree pedonali**:
     - Se l'ordinanza interessa **solo** tali infrastrutture (anche con formule come `"divieto d'accesso e transito carraio, pedonale e ciclabile al bosco ... e alla ciclopedonale tra Via A e Via B"`), oppure **solo** divieti di sosta / rimozione forzata o provvedimenti non stradali / annullati (`[Annullato]`), imposta `relevant: false` e `measures: []` (non trasformare mai le vie citate come estremi geografici del percorso ciclopedonale in chiusure per le auto).
     - Se un'ordinanza mista chiude/sopprime una pista o corsia ciclabile insieme a un distinto provvedimento sulla carreggiata automobilistica (es. chiusura controstrada o senso unico auto), ometti completamente la misura sulla pista/corsia ciclabile ed estrai **solo** il provvedimento sulla carreggiata per le auto.
2. **Regola UNA STRADA = UN ELEMENTO**: se un'ordinanza interessa più vie distinte, genera un oggetto `RoadMeasure` separato per **ciascuna** singola via/strada. Non unire due vie diverse nello stesso `street_name`.
3. **Tipo e sottotipo** (`measure_type` / `subtype`):
   - `ROAD_CLOSED` + `ROAD_CLOSED_CONSTRUCTION`: chiusura totale al transito di tutte le corsie per lavori/scavi/cantieri (anche con eccezione "eccetto residenti" o "mezzi di soccorso").
   - `ROAD_CLOSED` + `ROAD_CLOSED_EVENT`: chiusura totale al transito per manifestazioni, mercati, gare o eventi pubblici.
   - `HAZARD` + `HAZARD_ON_ROAD_LANE_CLOSED`: senso unico alternato, chiusura parziale di corsia o carreggiata ridotta.
   - `HAZARD` + `HAZARD_ON_ROAD_CONSTRUCTION`: lavori stradali o cantiere con circolazione consentita / restringimento senza chiusura totale.
4. **Direzione (`direction_hint`)**:
   - `BOTH_DIRECTIONS` se chiusura/impatto su entrambi i sensi di marcia.
   - `ONE_DIRECTION` se chiusura di un solo senso di marcia o strada a senso unico (indica in `direction_description` da quale via verso quale via).
5. **Date, orari e `schedules`**:
   - Formatta `start_datetime` ed `end_datetime` in **ISO-8601 completo con fuso `Europe/Rome`** (`+01:00` ora solare, `+02:00` ora legale).
   - Se il cantiere è attivo solo in una fascia oraria quotidiana ripetuta su più giorni (es. `08:30-17:30`), popola `schedules` usando i nomi giorno inglesi minuscoli (`monday`..`sunday`) e `start_hhmm`/`end_hhmm` in formato `HH:MM`.
   - Se l'ordinanza indica solo una data di inizio senza fine esplicita, lascia `end_datetime: null`.
6. **`short_description`**: massimo **40 caratteri**, includendo causale sintetica e numero ordinanza (es. `"Lavori - Ord. 4188/2026"`, `"Chiusura - Ord. 9383/2026"`).
7. **Estremi (`from_landmark`, `to_landmark`)**: estraili sempre quando espliciti (es. incrocio `"Via XX Settembre"` o civico formattato come `"civico 28a"` / `"civico 102"` senza parole come `"altezza"` o `"fronte"`).
8. **`confidence` (`0.0–1.0`)**: `>= 0.85` se strada, tratto e date sono espliciti; `< 0.70` se il tratto stradale o le date sono ambigui o mancanti.
9. **Proroghe e revoche (`action_type`, `referenced_act_number`)**:
   - Controlla `active_events` in `/tmp/pending_ordinances.json`.
   - Per revoche o proroghe di un'ordinanza precedente, imposta `action_type` su `"REVOCATION"` o `"EXTENSION"` e `referenced_act_number` uguale al campo `act_number` (es. `"507433"`) dell'ordinanza originale.
10. **Toponomastica bresciana e uffici comunali**:
    - Mantieni **sempre** quartiere, frazione o villaggio ed espandi le abbreviazioni: `"Vill. Badia"` → `"Villaggio Badia"`, `"Q.re Abba"` → `"Quartiere Giuseppe Cesare Abba"`, `"Vill. Sereno"` → `"Villaggio Sereno"`, `"Vill. Prealpino"` → `"Villaggio Prealpino"`, `"Vill. Violino"` → `"Villaggio Violino"`, `"Vill. la Famiglia"` → `"Villaggio la Famiglia"`, `"V.le"` → `"Viale"`, `"P.zza"` → `"Piazza"`, `"C.so"` → `"Corso"`, `"F.lli"` → `"Fratelli"`. Non accorciare mai `"Via Quinta Vill. Badia"` in `"Via Quinta"`.
    - Escludi gli indirizzi degli uffici comunali in intestazione/piè di pagina (`Via Marconi 12`, `Via Donegani`, `Piazza Loggia`) **solo** quando compaiono come recapiti d'ufficio, mai quando la strada è oggetto dell'ordinanza.

### Passo 4 — Dry-run e 1 passaggio di auto-verifica OSM

Esegui una simulazione senza scrivere file nel repository:

```bash
python3 -m brescia_waze.cli apply-analyses \
  --pending /tmp/pending_ordinances.json \
  --analyses /tmp/analyses.json \
  --docs-dir docs \
  --state-dir state \
  --xsd schemas/cifsv2.xsd \
  --dry-run \
  --analyzer-model "Antigravity Agent (Flash)"
```

Controlla `resolutions` e `review_items` nell'output JSON:
- Se una misura fallisce per un evidente **refuso** o **variante di prefisso** nel nome della strada rispetto a OpenStreetMap Brescia (es. `"Via Brigida Avogardo"` vs `"Via Brigida Avogadro"`, `"Via Rua Sovera"` vs `"Rua Sovera"`), controlla `osm_suggestions` e verifica il nome ufficiale con:
  ```bash
  python3 -m brescia_waze.cli lookup-osm-street --query "<nome candidato>" --state-dir state
  ```
- Correggi `street_name` / `from_landmark` / `to_landmark` in `/tmp/analyses.json` **solo** se `lookup-osm-street` restituisce una corrispondenza esatta in `exact_matches` nel Comune di Brescia ed è chiaramente la stessa strada citata nel testo dell'ordinanza.
- Non inventare mai estremi mancanti su vie lunghe senza civici/incroci nel testo: quei casi devono restare in `review_needed.json`.
- Esegui al massimo **1 solo passaggio** di raffinamento prima del Passo 5.

### Passo 5 — Generazione definitiva e validazione rigorosa

Applica le analisi e genera feed, stato e anteprima HTML:

```bash
python3 -m brescia_waze.cli apply-analyses \
  --pending /tmp/pending_ordinances.json \
  --analyses /tmp/analyses.json \
  --docs-dir docs \
  --state-dir state \
  --xsd schemas/cifsv2.xsd \
  --analyzer-model "Antigravity Agent (Flash)"
```

Esegui la doppia validazione XSD e semantica:

```bash
xmllint --noout --schema schemas/cifsv2.xsd \
  docs/waze-cifs-closures.xml \
  docs/waze-cifs-incidents.xml \
  docs/waze-cifs-all.xml

python3 -m brescia_waze.cli validate --docs-dir docs --xsd schemas/cifsv2.xsd
```

> **Nota Waze Reverse Geocoding:** se la variabile d'ambiente `WAZE_REVERSE_GEOCODING_TOKEN` è impostata (endpoint ROW Partner Hub `streetsInfo`), `apply-analyses`, `sync` e `refine-geometries` verificano e riallineano automaticamente gli estremi delle polilinee ai confini reali delle vie sulla mappa Waze salvando la cache in `state/waze_streets_cache.json` (usare `--no-waze-geocode` solo per disabilitarlo temporaneamente). In assenza del token, la pipeline usa la sola geometria OSM.

### Passo 6 — Commit e push su GitHub

Verifica che siano cambiati solo file in `state/` e `docs/`:

```bash
git status --short
```

Se ci sono modifiche in `state/` o `docs/`:

1. Verifica l'autenticazione GitHub come comando separato (configura il credential helper `git`):

```bash
gh auth status
```

2. Esegui commit e push su `main` (comando `git` separato da `gh`). Nota: il push diretto su `main` richiede il preset Remote Agents **Always proceed (Turbo)** (oppure `git.update` su `main`):

```bash
git add state/ docs/
git commit -m "chore: aggiorna feed Waze CIFS Brescia (Antigravity Agent)"
```

```bash
git push origin main
```

3. **Fallback se `git push origin main` restituisce `HTTP 403`**: esegui il push su un branch giornaliero univoco (`feed-update/*`) e apri una Pull Request (con fallback REST API se GraphQL restituisce `HTTP 403`):

```bash
BRANCH="feed-update/$(date -u +%Y-%m-%d-%H%M%S)"
git checkout -b "$BRANCH"
git push -u origin "$BRANCH"
```

```bash
gh pr create --base main --head "$BRANCH" \
  --title "chore: aggiorna feed Waze CIFS Brescia ($(date -u +%Y-%m-%d))" \
  --body "Aggiornamento giornaliero automatico dei feed Waze CIFS v2 tramite Antigravity Agent." \
|| gh api -X POST repos/1cman/brescia-waze-cifs-feed/pulls \
  -f title="chore: aggiorna feed Waze CIFS Brescia ($(date -u +%Y-%m-%d))" \
  -f body="Aggiornamento giornaliero automatico dei feed Waze CIFS v2 tramite Antigravity Agent." \
  -f head="$BRANCH" -f base=main
```

> **Auto-merge e deploy automatici:** una volta aperta la PR `feed-update/*`, il workflow `.github/workflows/auto-merge-feed-pr.yml` si attiva automaticamente al termine positivo di `CI`, verifica che siano modificati solo file in `docs/` e `state/`, effettua il merge su `main`, elimina il branch temporaneo e avvia `.github/workflows/deploy-pages.yml` su `main` senza richiedere intervento manuale.

Se `state/` e `docs/` non hanno modifiche, non creare commit vuoti.

### Passo 7 — Riepilogo giornaliero

Rispondi in italiano con un riepilogo sintetico:
- Candidati letti dall'Albo Pretorio e nuovi atti analizzati oggi
- Eventi attivi nel feed (`closures_count` chiusure `ROAD_CLOSED` + `incidents_count` cantieri `HAZARD`)
- Eventuali ordinanze rimaste in `docs/review_needed.json` (con numero atto, via e motivo)
- Esito validazione XSD e stato del `git push` (su `main` attiva `.github/workflows/deploy-pages.yml`; in caso di fallback PR `feed-update/*`, auto-merge e deploy su GitHub Pages procedono automaticamente dopo il passaggio di `CI`).
