# IVF Longitudinal Protocol & Cycle Monitoring Database

A structured public database, interactive dashboard, and crawling pipeline for longitudinal IVF controlled ovarian stimulation (COS) cycles—linking **scan-by-scan follicle tracking (`mm`)**, **daily gonadotropin dosages**, **serial hormone curves (`E2`, `LH`, `P4`)**, **baseline ovarian reserve (`AFC`, `AMH`, `FSH`)**, and **embryology funnel outcomes (`ER -> MII -> 2PN -> Blasts`)** in the same record.

## Repository Structure

* `app.py` & `app_pages/` — Interactive **Streamlit** dashboard (Cohort Overview Table with multi-parameter filtering, Synchronized 3-Panel Longitudinal Visualization & Multi-Mode Follicle Growth Table, and Side-by-Side Multi-Cycle Comparison).
* `./crawl` & `crawl_cli.py` — **Interactive Terminal Crawler Application & CLI** (live countdown progress bar, graceful `Ctrl+C` checkpointing, custom keyword/subreddit search, single-URL/user stitcher, outcome backfill, and batch LLM extraction + SQLite sync).
* `environment-local.yml` & `requirements.txt` — Conda (local dev) and pip (Streamlit Cloud) environment specifications (`IVF_protocol_database`).
* `schema/`
  * `cycle_schema.json` — JSON Schema (Draft 2020-12) for longitudinal IVF cycle records.
  * `init_db.sql` — Relational SQLite schema (`cases`, `daily_monitoring`, `daily_medications`).
* `src/ivf_db/`
  * `pipeline.py` — Strict longitudinal completeness gate (`evaluate_completeness_gate`) and SQLite ingestion (`upsert_cycle_record`).
  * `extractor.py` — Zero-dependency multi-provider LLM extractor (`Gemini`, `OpenAI`/compatible, `Anthropic`, `Ollama`), clinical timeline pruner, and schema normalizer.
  * `analytics.py` — Dosing trajectory classifier (`steady`, `step_up`, `step_down`, `mixed`), daily medication swimlane expander with dose-change markers, multi-mode (`fixed_rank`, `tertile`, `size_band`) follicle growth velocity calculator, and multi-cycle comparison summarizer.
* `scripts/`
  * `pilot_crawl.py` — Crawls Reddit (`r/IVF`, `r/infertility`) via the Arctic Shift archive API with **±28-day author-timeline stitching**, plus open-web IVF forum/blog cycle journals.
  * `extract_with_llm.py` — Batch-parses stitched candidates in `data/raw/*.json` via LLM into `data/extracted/*.json`, tracks idempotent state, and loads passing records into SQLite.
  * `ingest_and_report.py` — Validates extracted JSON records against the completeness gate, loads passing cycles into `data/ivf_cycles.db`, and prints a comparative cohort table.
* `data/`
  * `extracted/*.json` — Structured public longitudinal cycle JSONs.
  * `ivf_cycles.db` — Queryable SQLite database (public cycles only).
  * `crawl_saturation_log.xlsx` & `crawl_saturation_log.csv` — Automatically updated **Crawled Hours vs. New Entries** spreadsheet.
* `notebooks/` — Statistical modeling and matched-comparison analysis notebooks.

## Usage

### Terminal Crawler App (`./crawl`)
```bash
# Launch the interactive menu-driven terminal crawler app (no conda activate required)
./crawl

# Or run direct one-line CLI commands anytime:
./crawl status                                              # Inspect DB + pending raw queue
./crawl run --duration 30m                                  # Timed multi-wave crawl (Ctrl+C safe)
./crawl run --duration 2h --wave dor --extract              # Target specific wave + auto-extract
./crawl custom -s IVF,DOR -q "dual trigger,omnitrope" -n 10 # Custom subreddit + keyword crawl
./crawl fetch https://www.reddit.com/r/IVF/comments/...     # Stitch a single post URL or u/handle
./crawl backfill --limit 40                                 # Check existing entries for euploid/LB updates
./crawl extract --dry-run                                   # Preview pending LLM extraction queue
./crawl extract --provider auto --min-score 20 --limit 25   # Extract & upsert into SQLite
./crawl sync-db                                             # Re-sync all data/extracted/*.json -> SQLite
./crawl saturation                                          # View saturation report & refresh .xlsx/.csv
```

### Underlying Pipeline Scripts & Dashboard
```bash
# 1. Crawl and stitch candidate longitudinal logs (targets Cycle 2 levers by default)
python3 scripts/pilot_crawl.py --preset cycle2_levers --max-stitch 25

# 2. Preview candidate queue, Cycle 2 lever tags & token estimates (no API key needed)
python3 scripts/extract_with_llm.py --dry-run
python3 scripts/extract_with_llm.py --dry-run --lever dual_trigger

# 3. Run automated LLM extraction + SQLite ingestion (set key in .env or env)
cp .env.example .env  # add GEMINI_API_KEY, OPENAI_API_KEY, ANTHROPIC_API_KEY, or use --provider ollama
python3 scripts/extract_with_llm.py --min-score 20

# 4. Re-validate all JSON records and print cohort comparison table
python3 scripts/ingest_and_report.py

# 5. Launch the Streamlit Dashboard (using the Conda environment)
conda activate IVF_protocol_database
streamlit run app.py

# 3. Query longitudinal curves directly in SQLite
sqlite3 -header -column data/ivf_cycles.db "
SELECT c.case_id, m.stim_day, m.e2_pg_ml, m.measured_follicle_count, m.follicles_ge_18mm, m.follicles_ge_14mm
FROM daily_monitoring m
JOIN cases c ON c.case_id = m.case_id
WHERE m.stim_day > 0
ORDER BY c.case_id, m.stim_day;
"
```
