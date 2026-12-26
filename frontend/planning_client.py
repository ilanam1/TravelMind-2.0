from dataclasses import dataclass
from datetime import datetime
from os import environ
import re
from uuid import UUID, uuid4

from backend.planning.models import PlanningRequest

from frontend.api import APIError


def _id(value) -> str:
    try:
        return str(UUID(value))
    except (ValueError, AttributeError, TypeError):
        raise APIError(502) from None


def aware_time(value: str) -> datetime:
    try:
        parsed = datetime.fromisoformat(value)
        if parsed.utcoffset() is not None:
            return parsed
    except (ValueError, TypeError):
        pass
    raise APIError(502)


def _timeout(operation: str) -> float:
    try:
        value = float(environ.get(f"TRAVELMIND_PLANNING_{operation}_TIMEOUT", "30"))
        if 5 <= value <= 180:
            return value
    except ValueError:
        pass
    raise APIError(503, f"Set TRAVELMIND_PLANNING_{operation}_TIMEOUT to 5–180 seconds.")


@dataclass(frozen=True)
class ApprovalAttempt:
    proposal_id: str
    digest: str
    key: str
    acknowledged: bool
    review_digest: str | None = None

    @classmethod
    def start(cls, preview: dict, acknowledged: bool):
        proposal = preview["proposal"]
        return cls(proposal["proposal_id"], proposal["input_sha256"], str(uuid4()), acknowledged)

    @classmethod
    def replan(cls, preview: dict, acknowledged: bool):
        candidate = preview["candidate"]
        return cls(candidate["proposal_id"], candidate["input_sha256"], str(uuid4()), acknowledged,
                   preview["approval"]["review_sha256"])


class PlanningClient:
    def __init__(self, request, trip_id: str):
        self.request, self.trip_id = request, _id(trip_id)
        self.trip_path = f"/trips/{self.trip_id}"

    def _preview(self, data: dict, *, destination=None, proposal_id=None) -> dict:
        proposal = data.get("proposal")
        if not isinstance(proposal, dict) or proposal.get("trip_id") != self.trip_id:
            raise APIError(502)
        identity = _id(proposal.get("proposal_id"))
        center = proposal.get("destination")
        digest = proposal.get("input_sha256")
        if (identity != proposal.get("proposal_id") or (proposal_id is not None and identity != proposal_id)
                or not isinstance(center, dict) or (destination is not None and center.get("geonameid") != destination)
                or not isinstance(digest, str) or not re.fullmatch("[a-f0-9]{64}", digest)
                or type(data.get("approvable")) is not bool or type(data.get("acknowledgment_required")) is not bool
                or not isinstance(proposal.get("schedules"), list)):
            raise APIError(502)
        aware_time(data.get("created_at"))
        if data["approvable"]:
            aware_time(data.get("expires_at"))
        return data

    def generate(self, inputs: PlanningRequest) -> dict:
        return self._preview(self.request(
            "POST", self.trip_path + "/planning/proposals", payload=inputs.model_dump(mode="json"),
            timeout=_timeout("PREVIEW"), loading="Preparing and optimizing your itinerary…",
        ), destination=inputs.geonameid)

    def refresh(self, proposal_id: str) -> dict:
        identity = _id(proposal_id)
        return self._preview(self.request("GET", self.trip_path + f"/planning/proposals/{identity}"), proposal_id=identity)

    def approve(self, attempt: ApprovalAttempt) -> dict:
        payload = {"input_sha256": attempt.digest, "idempotency_key": attempt.key,
                   "acknowledge_assumptions": attempt.acknowledged}
        if attempt.review_digest is not None:
            payload["review_sha256"] = attempt.review_digest
        result = self.request(
            "POST", self.trip_path + f"/planning/proposals/{_id(attempt.proposal_id)}/approve",
            payload=payload,
            timeout=_timeout("APPROVAL"), loading="Confirming and saving this itinerary…",
        )
        self._version(result.get("version"), detail=True)
        snapshot = result["version"]["plan_snapshot"]
        proposal = snapshot.get("proposal") if isinstance(snapshot, dict) else None
        if (not isinstance(proposal, dict) or proposal.get("proposal_id") != attempt.proposal_id
                or proposal.get("input_sha256") != attempt.digest or type(result.get("replayed")) is not bool):
            raise APIError(502)
        return result

    def _version(self, version, *, detail=False, expected=None) -> dict:
        if (not isinstance(version, dict) or version.get("trip_id") != self.trip_id
                or version.get("status") not in {"draft", "active", "superseded"}
                or type(version.get("version_number")) is not int or type(version.get("is_current")) is not bool
                or (detail and (not isinstance(version.get("items"), list) or "plan_snapshot" not in version))):
            raise APIError(502)
        identity = _id(version.get("id"))
        if expected is not None and expected != identity:
            raise APIError(502)
        return version

    def versions(self, *, limit: int, offset: int) -> list[dict]:
        results = self.request("GET", self.trip_path + "/itinerary/versions", params={"limit": limit, "offset": offset})
        if not isinstance(results.get("results"), list):
            raise APIError(502)
        return [self._version(version) for version in results["results"]]

    def version(self, version_id: str) -> dict:
        identity = _id(version_id)
        return self._version(self.request("GET", self.trip_path + f"/itinerary/versions/{identity}"),
                             detail=True, expected=identity)
