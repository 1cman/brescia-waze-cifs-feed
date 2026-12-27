# Brescia Waze CIFS v2 Feed

Pipeline automatica (**Antigravity Cloud Automation** + GitHub + GitHub Pages) che ogni giorno interroga l'**Albo Pretorio ufficiale del Comune di Brescia**, analizza semanticamente le ordinanze di viabilità/lavori stradali tramite Agente Antigravity e pubblica feed **Waze CIFS v2** conformi allo schema ufficiale (`cifsv2.xsd`) insieme a una mappa interattiva di controllo.

## Come funziona

1. **Raccolta giornaliera (`07:30 Europe/Rome`)** da `https://albopretorio.comune.brescia.it/lo/web/trasparenza/albo-pretorio` tramite `python3 -m brescia_waze.cli fetch-pending`.
2. **Estrazione testo PDF / `.pdf.p7m`** deterministica con `pdfplumber`, `pypdf`, rimozione busta CAdES (`openssl cms`) e fallback OCR italiano (`tesseract-ocr-ita`).
3. **Analisi semantica con Agente Antigravity (modello Flash)** guidata dalla skill versionata [`.agents/skills/brescia-daily-sync/SKILL.md`](.agents/skills/brescia-daily-sync/SKILL.md):
   - separa chiusure totali (`ROAD_CLOSED`) da cantieri/restringimenti (`HAZARD`),
   - suddivide ordinanze multi-strada in eventi distinti per singola via ed esclude i soli divieti di sosta,
   - esegue un passaggio `--dry-run` e verifica eventuali refusi toponomastici su OpenStreetMap Brescia tramite `lookup-osm-street` prima di applicare l'aggiornamento definitivo.
4. **Snapping stradale su OpenStreetMap (Overpass + Nominatim)**: `apply-analyses` genera polilinee dense aderenti al grafo stradale veicolare di Brescia (30 m – 20 km), esclude aree pedonali/rotatorie e rispetta i sensi unici.
5. **Gestione stato, validazione rigorosa e deploy**: congela `id` e `starttime` degli eventi già attivi, verifica il feed XML contro [`schemas/cifsv2.xsd`](schemas/cifsv2.xsd), esegue commit e push su `main`, attivando il workflow leggero [`.github/workflows/deploy-pages.yml`](.github/workflows/deploy-pages.yml) che ri-valida con `xmllint` e pubblica su **GitHub Pages**. Se il push diretto su `main` viene bloccato, l'agente apre una PR `feed-update/*` che viene mergiata automaticamente da [`.github/workflows/auto-merge-feed-pr.yml`](.github/workflows/auto-merge-feed-pr.yml) al termine positivo di `CI`, avviando poi il deploy su GitHub Pages.

## Configurazione su Antigravity (Cloud Automation)

Il repository include già [`.agents/environment.json`](.agents/environment.json) (installa `libxml2-utils`, `poppler-utils`, `tesseract-ocr-ita` e le dipendenze Python all'avvio della VM cloud) e la skill `brescia-daily-sync`.

1. Apri il progetto su **Antigravity Web** (`antigravity.google.com`) o nell'**Antigravity App** (con runtime **Remote**) collegato a `1cman/brescia-waze-cifs-feed` e con il plugin **GitHub** connesso.
2. Verifica nelle impostazioni Remote Agents che il preset permessi consenta i comandi CLI e la rete verso Albo Pretorio/OSM (**Always proceed (Turbo)**, default su Remote Agents, oppure approvazione durante il test run).
3. Lancia il comando `/automation` in chat:

```text
/automation every day at 7:30 AM Europe/Rome, in /home/antigravity/1cman/brescia-waze-cifs-feed follow the brescia-daily-sync skill to fetch pending Brescia Albo Pretorio ordinances, analyze them semantically, run dry-run and up to 1 OSM street verification pass, apply and validate the Waze CIFS v2 feeds, commit and push changes in state/ and docs/ to main, and report a short Italian summary.
```

4. Apri la scheda **Automations** nella sidebar sinistra, verifica che il modello selezionato sia **Flash**, esegui il test run iniziale se richiesto e attiva il toggle dell'automazione (puoi testarla subito con **Run Now**).

## Fallback manuale con GitHub Actions + `GEMINI_API_KEY` (opzionale)

Il workflow [`.github/workflows/daily-feed.yml`](.github/workflows/daily-feed.yml) resta disponibile come **fallback manuale** (`workflow_dispatch`, senza `schedule`) qualora volessi eseguire una sincronizzazione direttamente su GitHub Actions usando la chiave API di Google AI Studio:

1. Vai su **Settings → Secrets and variables → Actions** del repository su GitHub e aggiungi `GEMINI_API_KEY`.
2. Avvia manualmente **Actions → Daily Brescia Waze CIFS Feed → Run workflow** (`probe_only = false`).

## Collega gli URL nel Waze Partner Hub

Una volta pubblicato il sito su GitHub Pages (`https://1cman.github.io/brescia-waze-cifs-feed/`):

- **Per `Road Closures`** (chiusure totali al traffico):
  - Formato: `CIFS` (`XML`)
  - URL: `https://1cman.github.io/brescia-waze-cifs-feed/waze-cifs-closures.xml`
- **Per `Disruptions and incidents`** (restringimenti, sensi unici alternati, lavori senza chiusura totale):
  - Formato: `CIFS` (`XML`)
  - URL: `https://1cman.github.io/brescia-waze-cifs-feed/waze-cifs-incidents.xml`
- **Feed combinato** (se preferisci un unico dataset):
  - XML: `https://1cman.github.io/brescia-waze-cifs-feed/waze-cifs-all.xml`
  - JSON: `https://1cman.github.io/brescia-waze-cifs-feed/waze-cifs-all.json`

### Mappa di anteprima, bozze WME e coda di revisione
- Mappa visiva Leaflet (con frecce direzionali e link **"Apri in WME"**): `https://1cman.github.io/brescia-waze-cifs-feed/`
- Coda revisione manuale (ordinanze ambigue o con confidenza bassa, persistente fino a 14 giorni): `https://1cman.github.io/brescia-waze-cifs-feed/review_needed.json`
- Bozze arricchite per l'assistente WME SDK: `https://1cman.github.io/brescia-waze-cifs-feed/wme-closures-draft.json`

## Assistente WME SDK (Tampermonkey) & Override manuali

Per verificare e applicare le chiusure direttamente sui **veri segmenti e sensi di marcia di WME** (conforme al WME JavaScript SDK ufficiale e alla categoria *Closure Assistance*):

1. Installa in Tampermonkey lo userscript open-source:
   `https://raw.githubusercontent.com/1cman/brescia-waze-cifs-feed/main/wme-userscript/brescia-albo-closures.user.js`
2. Apri il **Waze Map Editor** (`https://www.waze.com/editor`) → tab laterale **"Brescia Albo"**.
3. Clicca **"Centra e trova segmenti WME"** su un'ordinanza per evidenziare i segmenti reali, rilevare eventuali strade pedonali in WME o chiusure già presenti e scegliere il verso (`A → B`, `B → A`, `Entrambi`).
4. Premi **"Applica chiusura in WME"** e verifica visivamente prima di cliccare **Salva** in WME (nessun salvataggio automatico).

Per escludere permanentemente dal feed `ROAD_CLOSED` strade mappate come pedonali su WME (es. `Via Dieci Giornate`, `Via della Posta`) o sopprimere/correggere singoli `event_id`, modifica [`state/manual_overrides.json`](state/manual_overrides.json) (`wme_pedestrian_streets` ed `event_overrides`).

### Configurare `WAZE_REVERSE_GEOCODING_TOKEN`

1. Recupera il token da **Waze Partner Hub → Toolbox → Partner feed**.
2. **Antigravity (automazione giornaliera)**: vai su **Settings → Environment** e aggiungi la variabile d'ambiente `WAZE_REVERSE_GEOCODING_TOKEN`.
3. **GitHub Actions (fallback manuale `daily-feed.yml`)**: vai su **Settings → Secrets and variables → Actions → New repository secret** con nome `WAZE_REVERSE_GEOCODING_TOKEN`.

Con il token attivo, la pipeline verifica anche i punti intermedi delle polilinee lunghe (> 500 m) e invia in `docs/review_needed.json` i segmenti non riconosciuti da Waze (`WAZE_STRICT_MATCH = True`).

## Sviluppo e test locali

```bash
pip install -r requirements.txt
pip install -e .
pytest -v
# oppure senza pytest:
PYTHONPATH=src python3 -m unittest discover -s tests -v
```
