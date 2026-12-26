import os
from dataclasses import dataclass
from math import isfinite
from pathlib import Path

from pydantic import SecretStr

from .recommendations.ranking import DEFAULT_CANDIDATE_COUNT, MAX_CANDIDATE_COUNT

DATA_ROOT = Path(__file__).resolve().parents[1] / "data" / "processed"
REGISTRY_PATH = DATA_ROOT.parent / "external" / "poi_identity_registry.duckdb"


@dataclass(frozen=True)
class Settings:
    geonames_path: Path = DATA_ROOT / "geonames" / "geonames_clean.parquet"
    pois_path: Path = DATA_ROOT / "integrated" / "integrated_pois_v4.parquet"
    supabase_url: str = "http://127.0.0.1:54321"
    supabase_publishable_key: SecretStr | None = None
    supabase_server_secret: SecretStr | None = None
    poi_registry_path: Path = REGISTRY_PATH
    recommendation_candidate_limit: int = DEFAULT_CANDIDATE_COUNT
    planning_solver_seconds: float = 5.0

    def __post_init__(self) -> None:
        limit = self.recommendation_candidate_limit
        if type(limit) is not int or not 1 <= limit <= MAX_CANDIDATE_COUNT:
            raise ValueError(f"Configure between 1 and {MAX_CANDIDATE_COUNT} recommendation candidates.")
        if not isfinite(self.planning_solver_seconds) or not 0 < self.planning_solver_seconds <= 60:
            raise ValueError("Configure a positive planning solver limit of at most 60 seconds.")

    @classmethod
    def from_env(cls) -> "Settings":
        publishable_key = os.environ.get("TRAVELMIND_SUPABASE_PUBLISHABLE_KEY")
        server_secret = os.environ.get("TRAVELMIND_SUPABASE_SECRET_KEY")
        return cls(
            geonames_path=Path(os.environ.get("TRAVELMIND_GEONAMES_PARQUET", cls.geonames_path)).expanduser().resolve(),
            pois_path=Path(os.environ.get("TRAVELMIND_POIS_PARQUET", cls.pois_path)).expanduser().resolve(),
            supabase_url=os.environ.get("TRAVELMIND_SUPABASE_URL", cls.supabase_url),
            supabase_publishable_key=SecretStr(publishable_key) if publishable_key else None,
            supabase_server_secret=SecretStr(server_secret) if server_secret else None,
            poi_registry_path=Path(os.environ.get("TRAVELMIND_POI_REGISTRY", REGISTRY_PATH)).expanduser().resolve(),
            recommendation_candidate_limit=int(os.environ.get(
                "TRAVELMIND_RECOMMENDATION_CANDIDATE_LIMIT", DEFAULT_CANDIDATE_COUNT,
            )),
            planning_solver_seconds=float(os.environ.get("TRAVELMIND_PLANNING_SOLVER_SECONDS", "5")),
        )
