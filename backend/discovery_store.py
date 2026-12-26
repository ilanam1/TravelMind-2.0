"""Durable public attraction facts kept alongside the local POI catalog."""

import json
import re
import sqlite3
from contextlib import closing
from datetime import UTC, datetime, timedelta
from math import asin, cos, radians, sin, sqrt
from pathlib import Path
from typing import Literal
from urllib.parse import urlsplit

from pydantic import BaseModel, ConfigDict, Field, field_validator

from .pois import EARTH_RADIUS_KM

ExternalCategory = Literal["activities", "food_drink", "nature", "nightlife", "shopping", "sightseeing"]


def public_https_url(value: str) -> str:
    parsed = urlsplit(value)
    host = parsed.hostname or ""
    if (parsed.scheme != "https" or not re.fullmatch(r"(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z]{2,63}", host)
            or parsed.username is not None or parsed.password is not None or parsed.port not in {None, 443}
            or host.endswith((".local", ".localhost", ".internal")) or "\\" in value or any(ord(c) < 33 for c in value)):
        raise ValueError("A public HTTPS source is required.")
    return value


def km_between(lat: float, lon: float, other_lat: float, other_lon: float) -> float:
    a = (sin(radians(other_lat - lat) / 2) ** 2
         + cos(radians(lat)) * cos(radians(other_lat)) * sin(radians(other_lon - lon) / 2) ** 2)
    return 2 * EARTH_RADIUS_KM * asin(sqrt(min(1.0, max(0.0, a))))


class VerifiedPlace(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    wikidata_id: str = Field(pattern=r"^Q[1-9][0-9]{0,11}$")
    name: str = Field(min_length=1, max_length=200)
    category: ExternalCategory
    country_code: str = Field(pattern=r"^[A-Z]{2}$")
    latitude: float = Field(ge=-90, le=90)
    longitude: float = Field(ge=-180, le=180)
    address: str | None = Field(default=None, max_length=200)
    multilingual_reference: bool = False
    aliases: tuple[str, ...] = Field(default=(), max_length=24)

    @property
    def catalog_id(self) -> str:
        return f"ext:wd:{self.wikidata_id}"


class DiscoveryEvidence(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    source_url: str = Field(max_length=1000)
    source_name: str = Field(min_length=1, max_length=180)
    retrieved_at: datetime
    wikidata_id: str | None = Field(default=None, pattern=r"^Q[1-9][0-9]{0,11}$")
    source_summary: str = Field(min_length=1, max_length=400)
    address: str | None = Field(default=None, max_length=200)
    popularity_quote: str | None = Field(default=None, max_length=300)
    prominence: Literal["multilingual_reference", "destination_guide"] | None = None
    opening_hours: None = None

    _source_url = field_validator("source_url")(public_https_url)


class DiscoveryOffer(BaseModel):
    catalog_id: str
    evidence: DiscoveryEvidence
    external_place: VerifiedPlace | None = None


class DiscoveryOverlay:
    def __init__(self, path: Path):
        self.path = path

    def _write_connection(self) -> sqlite3.Connection:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        return sqlite3.connect(self.path, timeout=2)

    def _read_connection(self) -> sqlite3.Connection:
        return sqlite3.connect(self.path.resolve().as_uri() + "?mode=ro", uri=True, timeout=2)

    def claim(self, context: str, now: int, lease: int) -> tuple[bool, str | None]:
        """Claim an expired context atomically across processes; null represents an active lease."""
        with closing(self._write_connection()) as db, db:
            db.execute("""CREATE TABLE IF NOT EXISTS refresh_context (
                       context TEXT PRIMARY KEY, deadline INTEGER NOT NULL, response TEXT)""")
            claimed = db.execute("""
                INSERT INTO refresh_context VALUES (?, ?, NULL)
                ON CONFLICT(context) DO UPDATE SET deadline=excluded.deadline, response=NULL
                WHERE refresh_context.deadline<=?
            """, (context, now + lease, now))
            if claimed.rowcount:
                db.execute("DELETE FROM refresh_context WHERE deadline<=?", (now,))
                return True, None
            row = db.execute("SELECT response FROM refresh_context WHERE context=?", (context,)).fetchone()
            return False, row[0]

    def finish(self, context: str, lease_deadline: int, deadline: int, response: str) -> None:
        with closing(self._write_connection()) as db, db:
            db.execute("""UPDATE refresh_context SET deadline=?, response=?
                          WHERE context=? AND deadline=? AND response IS NULL""",
                       (deadline, response, context, lease_deadline))

    def has_context(self, context: str, now: int) -> bool:
        if not self.path.is_file():
            return False
        with closing(self._read_connection()) as db:
            if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='refresh_context'").fetchone():
                return False
            return db.execute("SELECT 1 FROM refresh_context WHERE context=? AND deadline>?",
                              (context, now)).fetchone() is not None

    def in_progress(self, contexts: tuple[str, ...], now: int) -> bool:
        """True while any context is claimed by a running refresh (active lease, no stored response yet)."""
        if not contexts or not self.path.is_file():
            return False
        with closing(self._read_connection()) as db:
            if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='refresh_context'").fetchone():
                return False
            marks = ",".join("?" for _ in contexts)
            return db.execute(f"SELECT 1 FROM refresh_context WHERE context IN ({marks}) AND response IS NULL AND deadline>?",
                              (*contexts, now)).fetchone() is not None

    def attempts_left(self, operation: str, now: int, limit: int) -> bool:
        """True while today's cap still has room; never consumes an attempt."""
        if not self.path.is_file():
            return True
        with closing(self._read_connection()) as db:
            if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='provider_attempt'").fetchone():
                return True
            row = db.execute("SELECT day, attempts FROM provider_attempt WHERE operation=?", (operation,)).fetchone()
            return row is None or row[0] < now // 86_400 or row[1] < limit

    def take_attempt(self, operation: str, now: int, limit: int) -> bool:
        """Enforce a shared UTC-day cap, including failures, across app restarts."""
        with closing(self._write_connection()) as db, db:
            db.execute("""CREATE TABLE IF NOT EXISTS provider_attempt (
                       operation TEXT PRIMARY KEY, day INTEGER NOT NULL, attempts INTEGER NOT NULL)""")
            result = db.execute("""INSERT INTO provider_attempt VALUES (?, ?, 1)
                                  ON CONFLICT(operation) DO UPDATE SET day=excluded.day,
                                  attempts=CASE WHEN provider_attempt.day=excluded.day
                                                THEN provider_attempt.attempts+1 ELSE 1 END
                                  WHERE provider_attempt.day<excluded.day
                                     OR (provider_attempt.day=excluded.day AND provider_attempt.attempts<?)""",
                                (operation, now // 86_400, limit))
            return result.rowcount == 1

    # ---- Paid-request ledger -------------------------------------------------------------------------------------

    LEDGER = """CREATE TABLE IF NOT EXISTS usage_ledger (
                id INTEGER PRIMARY KEY AUTOINCREMENT, at INTEGER NOT NULL, day INTEGER NOT NULL, month TEXT NOT NULL,
                subject TEXT, identity TEXT, kind TEXT NOT NULL, reserved_usd REAL NOT NULL, actual_usd REAL)"""

    def reserve_spend(self, operation: str, now: int, limits: dict, *, subject: str | None, identity: str | None,
                      kind: str, estimate: float) -> tuple[int | None, str | None]:
        """Atomically reserve one paid request against every configured limit, before it is dispatched.

        One IMMEDIATE transaction covers the daily counter, the ledger sums and the insert, so concurrent requests
        (threads or processes) can never both consume the same remaining allowance. The reservation stays charged at
        its conservative estimate until `settle_spend` replaces it with the provider-reported cost."""
        day, month = now // 86_400, datetime.fromtimestamp(now, UTC).strftime("%Y-%m")
        db = self._write_connection()
        db.isolation_level = None
        try:
            db.execute("BEGIN IMMEDIATE")
            try:
                db.execute("""CREATE TABLE IF NOT EXISTS provider_attempt (
                           operation TEXT PRIMARY KEY, day INTEGER NOT NULL, attempts INTEGER NOT NULL)""")
                db.execute(self.LEDGER)
                row = db.execute("SELECT day, attempts FROM provider_attempt WHERE operation=?", (operation,)).fetchone()
                today = row[1] if row and row[0] == day else 0
                cost = "COALESCE(actual_usd, reserved_usd)"

                def total(where: str, *args) -> tuple[int, float]:
                    count, spent = db.execute(f"SELECT COUNT(*), COALESCE(SUM({cost}), 0) FROM usage_ledger WHERE {where}", args).fetchone()
                    return count, spent

                _, spent_today = total("day=?", day)
                month_count, spent_month = total("month=?", month)
                refusal = None
                if today >= limits["daily_requests"]:
                    refusal = "global_daily_requests"
                elif spent_today + estimate > limits["daily_usd"]:
                    refusal = "global_daily_budget"
                elif month_count >= limits["monthly_requests"]:
                    refusal = "global_monthly_requests"
                elif spent_month + estimate > limits["monthly_usd"]:
                    refusal = "global_monthly_budget"
                elif subject and total("day=? AND subject=?", day, subject)[0] >= limits["user_daily_requests"]:
                    refusal = "user_daily_limit"
                elif identity and total("day=? AND identity=?", day, identity)[0] >= limits["attraction_daily_requests"]:
                    refusal = "attraction_daily_limit"
                if refusal:
                    db.execute("ROLLBACK")
                    return None, refusal
                db.execute("""INSERT INTO provider_attempt VALUES (?, ?, 1)
                              ON CONFLICT(operation) DO UPDATE SET day=excluded.day,
                              attempts=CASE WHEN provider_attempt.day=excluded.day THEN provider_attempt.attempts+1 ELSE 1 END""",
                           (operation, day))
                reservation = db.execute(
                    "INSERT INTO usage_ledger (at, day, month, subject, identity, kind, reserved_usd) VALUES (?,?,?,?,?,?,?)",
                    (now, day, month, subject, identity, kind, estimate)).lastrowid
                db.execute("COMMIT")
                return reservation, None
            except BaseException:
                if db.in_transaction:
                    db.execute("ROLLBACK")
                raise
        finally:
            db.close()

    def settle_spend(self, reservation: int, actual_usd: float | None) -> None:
        """Replace a reservation's estimate by the reported cost; an unknown cost keeps the conservative estimate."""
        if actual_usd is None or not actual_usd >= 0:
            return
        with closing(self._write_connection()) as db, db:
            db.execute("UPDATE usage_ledger SET actual_usd=? WHERE id=?", (float(actual_usd), reservation))

    def usage_summary(self, now: int) -> dict:
        """Counters for operators: paid requests and charged cost today and this month (read-only)."""
        empty = {"day_requests": 0, "day_usd": 0.0, "month_requests": 0, "month_usd": 0.0}
        if not self.path.is_file():
            return empty
        day, month = now // 86_400, datetime.fromtimestamp(now, UTC).strftime("%Y-%m")
        with closing(self._read_connection()) as db:
            if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='usage_ledger'").fetchone():
                return empty
            cost = "COALESCE(actual_usd, reserved_usd)"
            d = db.execute(f"SELECT COUNT(*), COALESCE(SUM({cost}),0) FROM usage_ledger WHERE day=?", (day,)).fetchone()
            m = db.execute(f"SELECT COUNT(*), COALESCE(SUM({cost}),0) FROM usage_ledger WHERE month=?", (month,)).fetchone()
        return {"day_requests": d[0], "day_usd": round(d[1], 4), "month_requests": m[0], "month_usd": round(m[1], 4)}

    def operational_records(self, identities: tuple[str, ...]) -> list[tuple[str, str]]:
        if not identities or not self.path.is_file():
            return []
        placeholders = ",".join("?" for _ in identities)
        with closing(self._read_connection()) as db:
            if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='operational_record'").fetchone():
                return []
            return db.execute(f"""SELECT identity, record FROM operational_record
                              WHERE identity IN ({placeholders}) ORDER BY identity, field, source""", identities).fetchall()

    def store_operational(self, records: list[tuple[str, str, str, int, str]]) -> None:
        if not records:
            return
        with closing(self._write_connection()) as db, db:
            db.execute("""CREATE TABLE IF NOT EXISTS operational_record (
                       identity TEXT NOT NULL, field TEXT NOT NULL, source TEXT NOT NULL,
                       retrieved INTEGER NOT NULL, record TEXT NOT NULL, PRIMARY KEY(identity, field, source))""")
            db.executemany("""INSERT INTO operational_record VALUES (?,?,?,?,?)
                           ON CONFLICT(identity, field, source) DO UPDATE
                           SET retrieved=excluded.retrieved, record=excluded.record
                           WHERE operational_record.retrieved <= excluded.retrieved""", records)
            for identity in {record[0] for record in records}:
                db.execute("""DELETE FROM operational_record WHERE identity=? AND rowid NOT IN
                              (SELECT rowid FROM operational_record WHERE identity=?
                               ORDER BY retrieved DESC, rowid DESC LIMIT 72)""", (identity, identity))

    def store(self, geonameid: str, offers: list[DiscoveryOffer]) -> list[DiscoveryOffer]:
        accepted = []
        with closing(self._write_connection()) as db, db:
            db.executescript("""
                CREATE TABLE IF NOT EXISTS place (catalog_id TEXT PRIMARY KEY, record TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS offer (
                    geonameid TEXT NOT NULL, catalog_id TEXT NOT NULL, evidence TEXT NOT NULL,
                    PRIMARY KEY (geonameid, catalog_id)
                );
            """)
            for offer in offers:
                place = offer.external_place
                if place is not None:
                    db.execute("INSERT OR IGNORE INTO place VALUES (?,?)", (place.catalog_id, place.model_dump_json()))
                    row = db.execute("SELECT record FROM place WHERE catalog_id=?", (place.catalog_id,)).fetchone()
                    saved = VerifiedPlace.model_validate_json(row[0])
                    if (saved.country_code != place.country_code
                            or km_between(saved.latitude, saved.longitude, place.latitude, place.longitude) > .05):
                        continue
                    offer = offer.model_copy(update={"external_place": saved})
                existing = db.execute("SELECT evidence FROM offer WHERE geonameid=? AND catalog_id=?",
                                      (geonameid, offer.catalog_id)).fetchone()
                if existing:
                    prior = DiscoveryEvidence.model_validate_json(existing[0])
                    current = offer.evidence
                    quality = lambda evidence: (bool(evidence.popularity_quote), bool(evidence.wikidata_id),
                                                evidence.prominence is not None)
                    if (prior.retrieved_at >= datetime.now(UTC) - timedelta(days=30)
                            and (quality(prior) > quality(current)
                                 or quality(prior) == quality(current) and prior.retrieved_at > current.retrieved_at)):
                        offer = offer.model_copy(update={"evidence": prior})
                db.execute("""INSERT INTO offer VALUES (?,?,?)
                    ON CONFLICT (geonameid, catalog_id) DO UPDATE SET evidence=excluded.evidence""",
                           (geonameid, offer.catalog_id, offer.evidence.model_dump_json()))
                accepted.append(offer)
        return accepted

    def place(self, catalog_id: str, geonameid: str | None) -> VerifiedPlace | None:
        if not geonameid or not self.path.is_file():
            return None
        with closing(self._read_connection()) as db:
            if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='offer'").fetchone():
                return None
            row = db.execute("""SELECT place.record FROM place JOIN offer USING(catalog_id)
                WHERE place.catalog_id=? AND offer.geonameid=?""", (catalog_id, geonameid)).fetchone()
        return VerifiedPlace.model_validate_json(row[0]) if row else None

    def images(self, keys: tuple[str, ...], now: int) -> dict[str, str]:
        """Unexpired cached image resolutions by Wikidata identity (successes and failures alike)."""
        if not keys or not self.path.is_file():
            return {}
        placeholders = ",".join("?" for _ in keys)
        with closing(self._read_connection()) as db:
            if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='attraction_image'").fetchone():
                return {}
            return dict(db.execute(f"SELECT key, record FROM attraction_image WHERE expires>? AND key IN ({placeholders})",
                                   (now, *keys)).fetchall())

    def store_images(self, rows: list[tuple[str, int, str]]) -> None:
        """Rows are (key, expires, record). Only small metadata is stored, never image bytes."""
        if not rows:
            return
        with closing(self._write_connection()) as db, db:
            db.execute("""CREATE TABLE IF NOT EXISTS attraction_image (
                       key TEXT PRIMARY KEY, expires INTEGER NOT NULL, record TEXT NOT NULL)""")
            db.executemany("""INSERT INTO attraction_image VALUES (?,?,?)
                           ON CONFLICT(key) DO UPDATE SET expires=excluded.expires, record=excluded.record""", rows)
            db.execute("DELETE FROM attraction_image WHERE key NOT IN "
                       "(SELECT key FROM attraction_image ORDER BY expires DESC LIMIT 20000)")

    def offer_wikidata(self, catalog_ids: tuple[str, ...]) -> dict[str, set[str]]:
        """Wikidata identities attached to catalog ids by verified discovery evidence."""
        if not catalog_ids or not self.path.is_file():
            return {}
        placeholders = ",".join("?" for _ in catalog_ids)
        found: dict[str, set[str]] = {}
        with closing(self._read_connection()) as db:
            if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='offer'").fetchone():
                return {}
            for catalog_id, evidence in db.execute(
                    f"SELECT catalog_id, evidence FROM offer WHERE catalog_id IN ({placeholders})", catalog_ids):
                try:
                    qid = DiscoveryEvidence.model_validate_json(evidence).wikidata_id
                except ValueError:
                    continue
                if qid:
                    found.setdefault(catalog_id, set()).add(qid)
        return found

    def record_diagnostic(self, now: int, identities: list[str], outcome: str, record: str) -> None:
        """Keep the most recent sanitized operation diagnostics (counts, hosts and codes, never credentials)."""
        with closing(self._write_connection()) as db, db:
            db.execute("""CREATE TABLE IF NOT EXISTS diagnostic (
                       id INTEGER PRIMARY KEY AUTOINCREMENT, at INTEGER NOT NULL, identity TEXT NOT NULL,
                       outcome TEXT NOT NULL, record TEXT NOT NULL)""")
            db.executemany("INSERT INTO diagnostic (at, identity, outcome, record) VALUES (?,?,?,?)",
                           [(now, identity, outcome, record) for identity in identities or [""]])
            db.execute("DELETE FROM diagnostic WHERE id NOT IN (SELECT id FROM diagnostic ORDER BY id DESC LIMIT 500)")

    def latest_diagnostics(self, identities: tuple[str, ...], since: int, limit: int = 2) -> list[tuple[int, str]]:
        if not identities or not self.path.is_file():
            return []
        placeholders = ",".join("?" for _ in identities)
        with closing(self._read_connection()) as db:
            if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='diagnostic'").fetchone():
                return []
            return db.execute(f"""SELECT at, outcome FROM diagnostic WHERE identity IN ({placeholders}) AND at>=?
                              ORDER BY id DESC LIMIT ?""", (*identities, since, limit)).fetchall()

    def latest_limit_reason(self, identities: tuple[str, ...], since: int) -> str | None:
        """Which usage limit stopped the newest budget-limited refresh of these identities (a code, never page text)."""
        if not identities or not self.path.is_file():
            return None
        placeholders = ",".join("?" for _ in identities)
        with closing(self._read_connection()) as db:
            if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='diagnostic'").fetchone():
                return None
            row = db.execute(f"""SELECT record FROM diagnostic WHERE identity IN ({placeholders}) AND at>=?
                              AND outcome='budget_exhausted' ORDER BY id DESC LIMIT 1""", (*identities, since)).fetchone()
        try:
            reason = json.loads(row[0]).get("limit_reason") if row else None
        except (ValueError, AttributeError):
            return None
        return reason if isinstance(reason, str) else None

    def destination_wikidata_ids(self, geonameid: str) -> dict[str, str]:
        try:
            return {offer.catalog_id: qid for offer in self.offers(geonameid, limit=64)
                    if (qid := offer.evidence.wikidata_id)}
        except (OSError, sqlite3.Error, ValueError):
            return {}

    def offers(self, geonameid: str, limit: int = 32) -> list[DiscoveryOffer]:
        if not self.path.is_file():
            return []
        with closing(self._read_connection()) as db:
            if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='offer'").fetchone():
                return []
            rows = db.execute("""SELECT offer.catalog_id, offer.evidence, place.record FROM offer
                LEFT JOIN place USING(catalog_id) WHERE geonameid=? ORDER BY catalog_id LIMIT ?""",
                              (geonameid, limit)).fetchall()
        offers = [DiscoveryOffer(catalog_id=identifier, evidence=DiscoveryEvidence.model_validate_json(evidence),
                                 external_place=VerifiedPlace.model_validate_json(record) if record else None)
                  for identifier, evidence, record in rows]
        matched = {offer.evidence.wikidata_id for offer in offers if offer.external_place is None and offer.evidence.wikidata_id}
        return [offer for offer in offers if offer.external_place is None or offer.evidence.wikidata_id not in matched]
