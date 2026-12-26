"""Bounded exact-name catalog evidence for English development runtime."""

from dataclasses import dataclass

import duckdb

from backend.config import Settings
from evaluation.geographic_hybrid.dense import stamp
from ..provider import check
from ..robust_v4.interpretation import lookup_form


def name_key(text):
    return lookup_form(text).replace("’","'").casefold()


@dataclass(frozen=True)
class Listing:
    identity: str
    source_listing: str
    page: str
    name: str
    article: str
    address: str
    boundary_country: str
    boundary_status: str
    source_country: str | None

    def places_itself(self):
        city = name_key(self.article)
        return bool(city and any(name_key(part)==city for part in self.address.split(",")))


class Catalog:
    """Use accepted source listings. Nearest-place and inferred coordinates confer no city identity."""

    def __init__(self,path=Settings.pois_path):
        self.path = path
        self.identity = stamp(path)

    def listings(self, *, names=(), ids=()):
        check(len(names)+len(ids)<=32,"english_catalog_lookup_limit")
        if not names and not ids:
            return ()
        check(stamp(self.path)==self.identity,"english_catalog_changed")
        with duckdb.connect(config={"threads":"1","memory_limit":"128MB"}) as db:
            rows = db.execute("""select poi_id,wv_source_id,article_id,wv_name,article_title,
                coalesce(address,''),boundary_iso2,country_boundary_status,source_country_iso2
                from read_parquet(?) where wv_source_id is not null and article_id is not null
                and wv_name is not null and article_title is not null and
                (replace(lower(trim(wv_name)), '’', chr(39)) in (select unnest(?)) or
                 poi_id in (select unnest(?))) order by poi_id limit 33""",
                [str(self.path),[name_key(n) for n in names],list(ids)]).fetchall()
        check(stamp(self.path)==self.identity,"english_catalog_changed")
        if len(rows)>32:
            return ()  # The exact-name inventory is too ambiguous to corroborate.
        check(len({row[0] for row in rows})==len(rows),"english_catalog_duplicate_identity")
        return tuple(Listing(*row) for row in rows)
