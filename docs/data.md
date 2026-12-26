# Data, reproducibility and external artifacts

**This repository does not contain the datasets, embeddings or indexes.** Together they are several GB. Some are also derived from sources whose licences impose conditions (see [NOTICE.md](../NOTICE.md)). This page says what each artifact is, how it was produced, what you need to run which part of the system, and what can and cannot be reproduced from this repository.

## 1. Sources and sizes (as recorded in the author's reports)

| Source | What was used | Result | Licence (see NOTICE.md) |
|---|---|---|---|
| OpenStreetMap | Country extracts for **Italy, Spain, Thailand** (`*.osm.pbf`); tourism, historic, leisure, natural and amenity objects | 878,508 catalog records of OSM origin (IT 431,419 · ES 368,327 · TH 78,762) | ODbL 1.0 |
| Wikivoyage (English) | `enwikivoyage-latest-pages-articles.xml.bz2` dump | 34,821 non-redirect articles; 445,316 parsed listings; 561,866 section records | CC BY-SA (text), per-file for images |
| GeoNames | `cities15000.txt` (cities with population > 15,000) | 34,210 populated places in 244 country codes | CC BY 4.0 |
| Natural Earth | 10 m countries (GeoJSON) | Country-boundary validation of catalog points | Public domain |
| Wikidata | Identifiers carried by OSM/Wikivoyage; live identity checks | 160,832 catalog rows with a Wikidata id (12.2 %) | CC0 |
| Wikimedia Commons | Thumbnails fetched at runtime by the app | Not stored | Per-file |

Snapshot dates of the OSM and GeoNames files are **not recorded** in the repository. The Wikivoyage dump used is the "latest" dump of the day it was downloaded; the project's chunk metadata stores per-article revisions inside the (excluded) corpus artifacts.

## 2. The integrated catalog

`data/processed/integrated/integrated_pois_v4.parquet` (path configured in `backend/config.py`):

* **1,320,273 rows**, 59 columns: 874,957 `osm_only`, 441,765 `wikivoyage_only`, 3,551 `matched`.
* Matching was conservative (Wikidata ≤ 100 m, exact name ≤ 25 m, fuzzy name within 100 m); everything else stays separate. **The row count is a count of records, not of verified unique attractions.** Near-duplicates are additionally collapsed at query time (`backend/recommendations/near_duplicates.py`).
* Coverage is uneven: Italy and Spain dominate, Thailand is third, Wikivoyage adds worldwide breadth but 164,015 rows (all Wikivoyage-only) lack coordinates.
* Categories include accommodation (166,315 rows) but accommodation is never recommended.
* Companion files: `data/processed/geonames/geonames_clean.parquet` (34,210 rows, destination search) and `data/processed/integrated/poi_interest_features_v2.parquet` (interest evidence, 11 columns).

The notebooks in [`../notebooks`](../notebooks) show how each source was explored and how the catalog was built. **There is no script that regenerates the Parquet files**: the integration logic exists only in `notebooks/04_poi_data_integration.ipynb` (originally a Colab-style notebook using `/content/drive/...` paths, which were replaced by `<DRIVE_ROOT>` in the published copy). Re-running it requires the raw inputs and adapting paths; the author has not verified that a fresh run reproduces the exact v4 file.

## 3. Expected folder structure

The application expects (relative to the repository root unless overridden through `backend/config.py` or environment variables):

```text
data/
  processed/
    integrated/integrated_pois_v4.parquet
    integrated/poi_interest_features_v2.parquet
    geonames/geonames_clean.parquet
  external/
    poi_identity_registry.duckdb              # identity registry (see backend/config.py REGISTRY_PATH)
    poi_identity_registry.discovery.sqlite3   # discovery overlay, created at runtime
  diagnostics/                                # traces and ledgers (git-ignored, created at runtime)
<KNOWLEDGE_ARTIFACT_ROOT>/                    # RAG artifacts, outside the repo (default C:\TravelMindBuilds)
```

`C:\TravelMindBuilds` is only the **default** for the knowledge artifact root in `scripts/start-demo.ps1` (parameter `-KnowledgeArtifactRoot`), in `TRAVELMIND_KNOWLEDGE_ARTIFACT_ROOT`, and in a few evaluation scripts and tests. It is not a requirement; point it at any directory.

## 4. RAG artifacts (not included)

Pipeline implemented by the code in `evaluation/` (corpus, chunking, embedding, indexes) and consumed by `backend/knowledge/`:

1. Parse Wikivoyage into documents (narratives + listings) → 1,106,046 occurrences; 643,672 index-eligible.
2. Chunk to ≤ 384 tokens (cl100k) → **664,983 chunks** (53.6 M tokens).
3. Embed with OpenAI `text-embedding-3-small` (1,536 dims) → **661,712 unique vectors**. This was a **paid** OpenAI Batch job (recorded spend USD 0.534). It was not re-run for this repository, and no embeddings were regenerated.
4. Build the SQLite FTS lexical index and the geographic registry.

These artifacts are large (hundreds of MB each), derived from Wikivoyage (CC BY-SA ShareAlike applies to the text), and are intentionally not published here. Without them `TRAVELMIND_KNOWLEDGE_ENABLED` must stay off; the assistant then answers without destination retrieval.

## 5. What needs what

| Capability | Local catalog | Local Supabase | OpenAI key (paid) | Other |
|---|---|---|---|---|
| Python unit tests (most of `tests/`) | no (fixtures are synthetic) | no | no | Python deps |
| Tests marked "local"/"integration" | some | **yes** | no | Docker, `TRAVELMIND_RUN_SUPABASE_INTEGRATION=1` |
| Sign-in, trips, drafts | yes | yes | no | |
| Recommendations, Manual and Smart Planning (Greedy + CP-SAT) | yes | yes | **no** | |
| Personalized memory (ratings) | yes | yes | no | |
| Weather | no | yes | no | Open-Meteo (free, no key) |
| Frontend unit tests (Vitest, MSW) | no | no | no | Node |
| Assistant chat | yes | yes | **yes** | |
| RAG answers | yes | yes | **yes (assistant + query embedding)** | RAG artifacts |
| Visitor information refresh, live discovery | yes | yes | **yes** (budget-capped) | Operator sites, Wikidata |

`scripts/start-demo.ps1 -NoLive` starts the complete application with every paid capability off. It still requires the catalog files.

## 6. Synthetic fixtures

The test-suite builds small synthetic catalogs on the fly (`tests/conftest.py`, e.g. `write_identity_parquet`, `fixture_settings`). **No separate demo dataset was added to this repository**: a faithful reduced catalog would need the full 59-column schema, the interest-feature file and the SQLite registry to agree, and a hand-made one risks being mistaken for real data. If you need a smoke-test catalog, build it from `tests/conftest.py` fixtures or from your own data following the schema above.

## 7. Data excluded from this repository

Raw dumps, processed Parquet files, DuckDB/SQLite files, embeddings, lexical indexes, chunk corpora, raw evaluation transcripts and traces, the local database, per-account credentials and any file containing user conversations.
