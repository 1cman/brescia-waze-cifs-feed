# Brescia Waze CIFS v2 Feed

Pipeline automatica gratuita (GitHub Actions + GitHub Pages + Gemini API) che ogni giorno interroga l'**Albo Pretorio ufficiale del Comune di Brescia**, analizza le ordinanze di viabilità/lavori stradali e pubblica feed **Waze CIFS v2** conformi allo schema ufficiale (`cifsv2.xsd`) insieme a una mappa interattiva di controllo.

## Come funziona

1. **Raccolta giornaliera (`06:00 UTC`, ~07:00/08:00 ora italiana)** da `https://albopretorio.comune.brescia.it/lo/web/trasparenza/albo-pretorio`.
2. **Estrazione testo PDF / `.pdf.p7m`** con `pdfplumber`, `pypdf`, rimozione busta CAdES (`openssl cms`) e fallback OCR italiano (`tesseract-ocr-ita`).
3. **Analisi semantica con Gemini API** (`gemini-3.5-flash-lite` con Structured Outputs Pydantic) per separare chiusure totali (`ROAD_CLOSED`) da cantieri/restringimenti (`HAZARD`), suddividere ordinanze multi-strada in eventi distinti per singola via ed escludere i soli divieti di sosta.
4. **Snapping stradale su OpenStreetMap (Overpass + Nominatim)**: genera polilinee dense aderenti al grafo stradale veicolare di Brescia (30 m – 20 km), esclude aree pedonali/rotatorie e rispetta i sensi unici.
5. **Gestione stato e validazione rigorosa**: congela `id` e `starttime` degli eventi già attivi, verifica il feed XML contro `https://www.gstatic.com/road-incidents/cifsv2.xsd` e pubblica su **GitHub Pages**.

## Configurazione iniziale (1 minuto)

### 1. Aggiungi `GEMINI_API_KEY` nei Secrets del repository
Per abilitare l'estrazione AI ad alta precisione (consigliata rispetto al fallback deterministico):
1. Vai su **Settings → Secrets and variables → Actions** del repository su GitHub.
2. Clicca **New repository secret**.
3. Nome: `GEMINI_API_KEY` — Valore: la tua chiave API di Google AI Studio / Gemini.
4. Esegui manualmente il workflow **Actions → Daily Brescia Waze CIFS Feed → Run workflow** (`probe_only = false`).

### 2. Collega gli URL nel Waze Partner Hub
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

### 3. Mappa di anteprima e coda di revisione
- Mappa visiva Leaflet: `https://1cman.github.io/brescia-waze-cifs-feed/`
- Coda revisione manuale (ordinanze ambigue o con confidenza bassa): `https://1cman.github.io/brescia-waze-cifs-feed/review_needed.json`

## Sviluppo e test locali

```bash
pip install -r requirements.txt
pip install -e .
pytest -v
```
