"""Stage 6.23C evaluation-only query embedding step with an isolated spend guard.

THIS FILE DOES NOT RUN AUTOMATICALLY AND THE AGENT NEVER EXECUTES THE PAID MODE. The owner runs it in their own terminal:

    .\\.venv\\Scripts\\python.exe -X utf8 -m evaluation.stage_6_23.c_v1.embed_queries --plan        (offline, free)
    .\\.venv\\Scripts\\python.exe -X utf8 -m evaluation.stage_6_23.c_v1.embed_queries --execute     (paid; prompts for the
        typed confirmation phrase and a masked API key)

Authorized envelope (Stage 6.23C owner prompt): model text-embedding-3-small, 1536 dimensions, <= 180 unique valid
inputs, one batched request, <= 2 HTTP attempts in total (the second only after an HTTP 429, which is returned before any
processing), 0 generation requests, reserved and settled cost <= USD 0.05, no other network activity. A transport failure
with an unknown outcome is never resent. The key is read with getpass, kept in memory, never logged, never persisted.
Redacted accounting (counts, tokens, USD, timings; no text, no key) and the vectors are written under results/.
"""

import argparse
import getpass
import hashlib
import json
import math
import time
import unicodedata
from pathlib import Path

import numpy as np

HERE = Path(__file__).resolve().parent
MODEL = "text-embedding-3-small"
DIMENSIONS = 1536
URL = "https://api.openai.com/v1/embeddings"
PRICE_USD_PER_MILLION = 0.02      # verified 2026-12-21 on the official model page (standard, non-batch)
CAP_USD = 0.05
MAX_INPUTS = 180
MAX_ATTEMPTS = 2
MAX_QUERY_CHARS = 512
TOKEN_RESERVE_FACTOR = 1.10        # exact offline cl100k count + 10% + 64 tokens
CONFIRMATION = "ENABLE TRAVELMIND STAGE 6.23C EMBEDDINGS"
DEADLINE_SECONDS = 150.0
UNIT_TOLERANCE = 1e-3


class GuardStop(RuntimeError):
    """A hard stop condition. The message never contains the key, the request text or the response body."""


def _counter():
    from evaluation.chunking_readiness.tokenizer import OpenAITokenCounter
    return OpenAITokenCounter(HERE.parents[1] / "chunking_readiness" / "cl100k_base.tiktoken")


def digest_of(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def valid_input(text) -> bool:
    return (isinstance(text, str) and bool(text.strip()) and len(text) <= MAX_QUERY_CHARS
            and not any(unicodedata.category(c) in ("Cc", "Cf", "Cs", "Co", "Cn") and c not in "\n\t" for c in text))


def build_plan(cohort_path: Path, counter=None) -> dict:
    cohort_bytes = cohort_path.read_bytes()
    cohort = json.loads(cohort_bytes)
    counter = counter or _counter()
    by_digest: dict[str, dict] = {}
    rejected = []
    for case in cohort["cases"]:
        if not case["embed"]:
            continue
        if not valid_input(case["query"]):
            rejected.append(case["case_id"])
            continue
        entry = by_digest.setdefault(digest_of(case["query"]), dict(text=case["query"], case_ids=[]))
        entry["case_ids"].append(case["case_id"])
    inputs = [dict(digest=d, text=v["text"], case_ids=v["case_ids"], tokens=counter.count(v["text"]))
              for d, v in sorted(by_digest.items())]
    tokens = sum(i["tokens"] for i in inputs)
    reserved_tokens = math.ceil(tokens * TOKEN_RESERVE_FACTOR) + 64
    return dict(cohort_sha256=hashlib.sha256(cohort_bytes).hexdigest(), model=MODEL, dimensions=DIMENSIONS,
                inputs=inputs, unique_inputs=len(inputs), rejected_locally=rejected, tokens=tokens,
                reserved_tokens=reserved_tokens, price_usd_per_million=PRICE_USD_PER_MILLION,
                estimated_usd=tokens * PRICE_USD_PER_MILLION / 1e6,
                reserved_usd=reserved_tokens * PRICE_USD_PER_MILLION / 1e6, cap_usd=CAP_USD,
                max_requests=1, max_attempts=MAX_ATTEMPTS, generation_requests=0)


class SpendGuard:
    """Pre-request reservation, hard request and money caps, explicit settlement; keeps redacted accounting only."""

    def __init__(self, cap_usd, price_per_million, max_attempts):
        self.cap_usd, self.price, self.max_attempts = cap_usd, price_per_million, max_attempts
        self.attempts = 0
        self.reserved_tokens = 0
        self.settled_tokens = None
        self.events = []

    def reserve(self, tokens):
        if tokens * self.price / 1e6 > self.cap_usd:
            raise GuardStop("reservation exceeds the spending cap")
        self.reserved_tokens = tokens

    def attempt(self):
        if self.attempts >= self.max_attempts:
            raise GuardStop("request-attempt cap reached")
        self.attempts += 1

    def settle(self, tokens):
        if type(tokens) is not int or not 0 < tokens <= self.reserved_tokens:
            raise GuardStop("provider usage is missing or exceeds the reservation")
        self.settled_tokens = tokens

    @property
    def settled_usd(self):
        return None if self.settled_tokens is None else self.settled_tokens * self.price / 1e6


def _validate(data, plan, guard):
    try:
        if data["model"] != MODEL:
            raise GuardStop("response model identity differs")
        rows = {r["index"]: r["embedding"] for r in data["data"]}
        count = len(plan["inputs"])
        if len(data["data"]) != count or set(rows) != set(range(count)):
            raise GuardStop("response count or index mapping is inconsistent")
        guard.settle(data["usage"]["total_tokens"])
        matrix = np.asarray([rows[i] for i in range(count)], dtype=np.float64)
    except GuardStop:
        raise
    except (KeyError, TypeError, ValueError):
        raise GuardStop("unexpected response contract") from None
    if matrix.shape != (count, DIMENSIONS):
        raise GuardStop("response dimensionality differs")
    if not np.isfinite(matrix).all():
        raise GuardStop("response contains non-finite values")
    norms = np.linalg.norm(matrix, axis=1)
    if (np.abs(norms - 1.0) > UNIT_TOLERANCE).any():
        raise GuardStop("response vectors are not unit-normalised")
    return np.ascontiguousarray(matrix / norms[:, None], dtype="<f4")


def execute(plan, key, out_dir: Path, *, confirmation: str, transport=None, clock=time.monotonic, sleep=time.sleep):
    """Paid mode. ``transport`` is injectable for tests (httpx.MockTransport); production passes None."""
    import httpx

    if confirmation != CONFIRMATION:
        raise GuardStop("typed owner confirmation is missing")
    if not key:
        raise GuardStop("no API key supplied")
    if not 0 < plan["unique_inputs"] <= MAX_INPUTS:
        raise GuardStop("input count outside the authorized envelope")
    if plan["reserved_usd"] > CAP_USD or plan["model"] != MODEL or plan["dimensions"] != DIMENSIONS:
        raise GuardStop("plan outside the authorized envelope")
    out_dir.mkdir(parents=True, exist_ok=True)
    vectors_path, manifest_path = out_dir / "vectors.npz", out_dir / "embedding_manifest.json"
    if vectors_path.exists() or manifest_path.exists():
        raise GuardStop("results already exist; a second paid run is not authorized")
    guard = SpendGuard(CAP_USD, PRICE_USD_PER_MILLION, MAX_ATTEMPTS)
    guard.reserve(plan["reserved_tokens"])
    body = {"model": MODEL, "input": [i["text"] for i in plan["inputs"]], "dimensions": DIMENSIONS,
            "encoding_format": "float"}
    started = clock()
    latencies, statuses, data = [], [], None
    with httpx.Client(transport=transport, timeout=httpx.Timeout(90.0, connect=15.0), follow_redirects=False) as client:
        while data is None:
            if clock() - started > DEADLINE_SECONDS:
                raise GuardStop("deadline exhausted")
            guard.attempt()
            sent = clock()
            try:
                response = client.post(URL, headers={"Authorization": f"Bearer {key}"}, json=body)
            except httpx.HTTPError:
                raise GuardStop("transport outcome unknown; automatic resend disabled") from None
            latencies.append(round(clock() - sent, 3))
            statuses.append(response.status_code)
            if response.status_code == 429 and guard.attempts < guard.max_attempts:
                sleep(2.0)
                continue
            if response.status_code != 200:
                raise GuardStop(f"provider HTTP status {response.status_code}")
            try:
                data = response.json()
            except ValueError:
                raise GuardStop("provider response is not JSON") from None
    matrix = _validate(data, plan, guard)
    np.savez(vectors_path, **{item["digest"]: matrix[i] for i, item in enumerate(plan["inputs"])})
    accounting = dict(
        schema="travelmind.stage-6-23c.embedding-manifest/1", cohort_sha256=plan["cohort_sha256"], model=MODEL,
        dimensions=DIMENSIONS, unique_inputs=plan["unique_inputs"], rejected_locally=len(plan["rejected_locally"]),
        http_attempts=guard.attempts, http_statuses=statuses, request_latency_seconds=latencies,
        generation_requests=0, offline_token_count=plan["tokens"], reserved_tokens=plan["reserved_tokens"],
        billed_tokens=guard.settled_tokens, price_usd_per_million=PRICE_USD_PER_MILLION,
        reserved_usd=plan["reserved_usd"], settled_usd=guard.settled_usd, cap_usd=CAP_USD,
        input_digests=[i["digest"] for i in plan["inputs"]],
        vectors_sha256=hashlib.sha256(vectors_path.read_bytes()).hexdigest(), unit_normalised=True,
        secrets_recorded=False, text_recorded=False)
    manifest_path.write_text(json.dumps(accounting, indent=1) + "\n", encoding="utf-8")
    return accounting


def main(argv=None):
    parser = argparse.ArgumentParser()
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--plan", action="store_true")
    mode.add_argument("--execute", action="store_true")
    parser.add_argument("--cohort", type=Path, default=HERE / "cohort.json")
    parser.add_argument("--out", type=Path, default=HERE / "results")
    args = parser.parse_args(argv)
    plan = build_plan(args.cohort)
    summary = {k: v for k, v in plan.items() if k not in ("inputs",)}
    summary["rejected_locally"] = len(plan["rejected_locally"])
    print(json.dumps(summary, indent=1))
    if args.plan:
        return 0
    print(f"\nPaid request: 1 batched call, {plan['unique_inputs']} inputs, <= {plan['reserved_tokens']} tokens, "
          f"<= USD {plan['reserved_usd']:.6f} reserved (cap USD {CAP_USD}).")
    typed = input(f"Type exactly '{CONFIRMATION}' to continue: ")
    key = getpass.getpass("OpenAI API key (hidden input, never stored): ")
    try:
        result = execute(plan, key, args.out, confirmation=typed)
    except GuardStop as stop:
        print("STOPPED:", stop)
        return 2
    finally:
        key = None
    print(json.dumps({k: v for k, v in result.items() if k != "input_digests"}, indent=1))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
