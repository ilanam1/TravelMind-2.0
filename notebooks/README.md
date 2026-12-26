# Notebooks (sanitized copies)

These four notebooks are the author's exploratory data analysis and data-integration work for the TravelMind catalog. They are **copies prepared for publication**; the originals were not modified.

| File | Original name | Content |
|---|---|---|
| `01_eda_geonames.ipynb` | `EDA_GeoNames.ipynb` | GeoNames `cities15000` profiling and cleaning |
| `02_eda_openstreetmap.ipynb` | `EDA_OpenStreetMap (1).ipynb` | OSM PBF inspection, geometry resolution, duplicate and boundary analysis (Italy, Spain, Thailand) |
| `03_eda_wikivoyage.ipynb` | `EDA_Wikivoyage.ipynb` | Wikivoyage dump parsing: articles, listings, sections |
| `04_poi_data_integration.ipynb` | `POI_Data_Integration.ipynb` | Entity resolution and integration into `integrated_pois_v*.parquet` |

What was changed for publication (and nothing else):

* Notebook metadata (Colab/Drive identifiers and widget state) removed; cell metadata cleared.
* Google Drive / local paths replaced by `<DRIVE_ROOT>` / `<LOCAL_PATH>`.
* HTML outputs and error tracebacks dropped; long text outputs truncated at 3,000 characters; outputs containing e-mail addresses, phone-like numbers or URLs dropped.
* Row-level sample tables (DataFrame previews showing individual place records) replaced by a placeholder. Aggregate statistics, counts and plots are kept.
* No cell was re-executed, no result was edited, and no step was added. Outputs are the ones the author's original runs produced.

Things to know:

* The notebooks were written for Google Colab and read data under a Drive folder; they **cannot run unchanged** here and need the raw inputs (OSM `*.osm.pbf` extracts, the Wikivoyage XML dump, GeoNames `cities15000.txt`, Natural Earth GeoJSON) described in [`../docs/data.md`](../docs/data.md). A fresh run has not been verified to reproduce the published Parquet files exactly.
* Remaining outputs may still contain short excerpts of OpenStreetMap, Wikivoyage or GeoNames values. Those sources require attribution and, for OSM and Wikivoyage, share-alike terms; see [`../NOTICE.md`](../NOTICE.md).
* Plots are PNG images embedded in the notebooks (GeoNames 3, Wikivoyage 4); the OSM and integration notebooks contain no images.
