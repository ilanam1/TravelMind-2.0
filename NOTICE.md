# NOTICE — third-party data, software and assets

TravelMind 2.0 is a graduation project by Ilan Amuev. **Copyright © 2026 Ilan Amuev. All rights reserved** for the author's original source code and documentation. The repository is published for portfolio, educational review and professional demonstration purposes only; **no general licence is granted** to use, modify or redistribute that code, and the project is not open source.

The author does **not** own, and makes no claim to, the third-party datasets, libraries, text, images or services listed below. They remain subject to their own licences and terms, which are preserved here. "Verified" means the licence name and version were read on the publisher's own page on 2026-12-26 or checked in the project's metadata. Items marked **UNKNOWN** or **NOT VERIFIED** are stated as such; no dates, versions or provenance were invented.

## 1. Data sources

None of the datasets, embeddings, indexes or corpora are distributed in this repository. The notebooks contain only aggregate statistics, plots and a few short value excerpts (see section 4).

| Source | Use in the project | Licence | Attribution | Status |
|---|---|---|---|---|
| OpenStreetMap | Italy, Spain, Thailand extracts; 878,508 catalog records of OSM origin | **ODbL 1.0** (Open Data Commons Open Database Licence); documentation CC BY-SA 2.0 | "© OpenStreetMap contributors"; adapted databases made public must be offered under ODbL | Licence and version **verified** on openstreetmap.org/copyright. **Snapshot date of the extracts: UNKNOWN** (not recorded in the project). Publishing the integrated catalog would trigger ODbL share-alike obligations, which is one reason it is not published. |
| Wikivoyage (English) | Listings, section text, RAG chunks, `listing_type`, hours/price strings | Text: **CC BY-SA 4.0** (stated on en.wikivoyage.org/wiki/Wikivoyage:Copyleft); the project's corpus metadata also records CC BY-SA 4.0. Images are licensed per file. The page notes that some content derives from CC BY-SA 3.0 works from other sites. | Credit contributors, link to the licence, keep derivatives under the same licence | Version **verified** for current text. **Dump date: UNKNOWN** (the file name is `…-latest-…`; the dump's MediaWiki build string suggests a recent dump, but that is not a date). Per-article licence (4.0 vs legacy 3.0) is **not tracked** in the catalog. No article text or chunks are included. |
| GeoNames | `cities15000.txt` → 34,210 populated places | **CC BY 4.0** (stated in GeoNames' `export/dump/readme.txt`; the readme gives no attribution wording beyond the licence) | Credit GeoNames with a link to geonames.org | Licence and version **verified** on the publisher's readme. **Download date: UNKNOWN.** Data is provided "as is". |
| Natural Earth | 10 m country boundaries for validation | **Public domain** (naturalearthdata.com terms of use) | None required ("Made with Natural Earth" suggested); some source datasets carry third-party release terms | **Verified.** Version/date of the file used: **UNKNOWN**. |
| Wikidata | Identifiers carried by OSM/Wikivoyage; live identity checks | **CC0 1.0** for structured data (other namespaces CC BY-SA 4.0) | None | **Verified** on wikidata.org/wiki/Wikidata:Licensing. |
| Wikimedia Commons / Wikipedia | Attraction thumbnails and extracts **fetched live at runtime** by `backend/attraction_images.py`; nothing is stored in the repository | **Per file**: each file page states its own licence (CC0, CC BY, CC BY-SA, public domain …; NC/ND not accepted on Commons) | Author and licence of each displayed image | Policy **verified** on commons.wikimedia.org/wiki/Commons:Licensing. The code only shows a thumbnail when Commons returns a licence name, and the UI displays the author, licence and licence link (`thumbnail.tsx`); this was read in code, not tested live. Screenshots that include fetched images should keep that credit line visible. |
| Open-Meteo | 7-day weather forecasts fetched live (nothing stored) | **CC BY 4.0** for the API data per open-meteo.com/en/terms; the dedicated licence page returned an empty body, so the exact attribution wording is **NOT VERIFIED**. The free API is for **non-commercial use only** (commercial use needs a paid plan). | Credit Open-Meteo.com; the application's weather card links to open-meteo.com | Licence name **verified** on the terms page. This portfolio is a non-commercial showcase; any commercial use would need Open-Meteo's paid plan. |

## 2. Models and services

* **OpenAI** Responses API and Embeddings are used through the operator's own API key and are governed by OpenAI's terms. The vectors of the (unpublished) RAG artifacts were produced by that service from Wikivoyage text. No model was trained or fine-tuned.

## 3. Software dependencies

Licence metadata was read locally (no packages were installed for this review): Python distributions through `importlib.metadata` in the author's development environment, JavaScript packages from the `license` fields of `package-lock.json`. Summary (details in [docs/dependency-licenses.md](docs/dependency-licenses.md)):

* **Python (82 distributions in the dependency closure of the declared requirements; 2 version-conditional ones are not installed locally):** permissive licences (MIT, BSD, Apache-2.0, PSF-2.0, MIT-CMU). Weak-copyleft **MPL-2.0** appears in `certifi` and `meteorjson` (a JSON library, MPL-2.0 AND Apache-2.0 OR MIT); both are used unmodified and are not redistributed here. `python-dateutil` reports a "Dual License" (Apache/BSD).
* **JavaScript (364 locked packages for the web app, 15 for the root Supabase CLI):** 287 MIT, 22 Apache-2.0, 21 ISC, 14 MPL-2.0, 7 BSD-2-Clause, 4 BSD-3-Clause, plus a few BlueOak-1.0.0, 0BSD, MIT-0, Python-2.0, CC-BY-4.0 and `(MIT OR CC0-1.0)`. **Every MPL-2.0 package (`lightningcss`, `axe-core`, `@axe-core/playwright`) and every BlueOak, 0BSD, Python-2.0 and CC-BY-4.0 package (`caniuse-lite`) is development-only** (build tooling or tests). Runtime dependencies are `react`, `react-dom`, `react-router`, `@tanstack/react-query` (MIT) and `lucide-react` (ISC).
* No GPL, LGPL or AGPL licence was found in either ecosystem. Metadata is self-declared by each package and was not independently audited. This is not legal advice.
* `evaluation/chunking_readiness/TIKTOKEN_LICENSE.txt` is the licence text of the `tiktoken` tokenizer used for chunk-size accounting.

## 4. Content included in this repository

* **No datasets, embeddings, article text, chunks or image assets are included.** The only image content is the plots embedded in the notebooks (charts derived from the author's own analysis).
* `backend/knowledge/data/district_parent_overlay_v1.json` is a small mapping (district title → parent settlement, page ids, GeoNames ids): facts about Wikivoyage page titles and GeoNames identifiers produced by the author's pipeline, with no article prose.
* `tests/fixtures/attraction_eval/*.html` are tiny (under 600 bytes) test pages. The author's test harness (`tests/attraction_eval_harness.py`) and Stage 6.18 report describe them as synthetic, hand-written pages with hand-written ground truth; they are not copies of operator websites. The hours and prices in them are test data, not authoritative facts about those attractions.
* Notebook outputs may still show short excerpts of OpenStreetMap, Wikivoyage or GeoNames values (names, counts). Row-level preview tables were removed. The attribution above applies, and the share-alike terms of OSM and Wikivoyage apply to such excerpts.
* The final-assistant evaluation dataset contains the author's own test prompts. Raw assistant answers (which may quote retrieved Wikivoyage passages) are **not** included.
* The sign-in and dashboard background is drawn with CSS only. The original photograph/illustration was removed because its publication rights could not be established.
* Icons come from `lucide-react` (ISC).

## 5. AI-assisted development

Code, tests and documentation were produced with AI coding assistants (OpenAI Codex and Claude Code) directed and reviewed by the author. Part of the evaluation judging was AI-assisted; see [docs/evaluation.md](docs/evaluation.md).

## 6. Status of earlier open points

* **Repository licence:** decided. All rights reserved, no open-source licence (see the top of this file and the README).
* **Snapshot dates** of the OSM, Wikivoyage, GeoNames and Natural Earth files remain **unknown** and are not recorded anywhere in the project.
* **Wikivoyage ShareAlike:** no Wikivoyage article text, chunks or corpus are included. The reports under `docs/reports/` and the evaluation dataset contain at most short example phrases and the author's own prompts. The author should keep this in mind if more material is ever added.
* **Open-Meteo attribution wording** could not be read (empty licence page); the terms page names CC BY 4.0.
