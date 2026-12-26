"""Bounded OpenAI transport and an isolated, durable pilot request journal."""

from hashlib import sha256
import json
import os
import sqlite3

import httpx
import numpy as np

from evaluation.exact_retrieval import store as exact
from evaluation.chunking_readiness.embedding_r3.runner import input_key

MODEL = "gpt-5.4-mini-2026-03-17"
EMBEDDING = "text-embedding-3-small"
RATES = {"responses": (750, 4500), "responses/input_tokens": (750, 0), "embeddings": (20, 0)}


class ProviderError(RuntimeError):
    """Contains a fixed diagnostic code only."""


def check(condition, code):
    if not condition:
        raise ProviderError(code)


def encoded(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False)


def strict_json(text):
    def object_pairs(pairs):
        result = dict(pairs)
        check(len(result) == len(pairs), "duplicate_json_key")
        return result
    def invalid_constant(_):
        raise ProviderError("nonfinite_json_constant")
    try:
        return json.loads(text, object_pairs_hook=object_pairs, parse_constant=invalid_constant)
    except (ValueError, TypeError):
        raise ProviderError("malformed_json") from None


class HTTPTransport:
    def __call__(self, endpoint, payload):
        key = os.environ.get("OPENAI_API_KEY")
        check(bool(key) and endpoint in RATES, "provider_credentials_or_endpoint")
        try:
            with httpx.Client(timeout=httpx.Timeout(45, connect=10), follow_redirects=False,
                              trust_env=False) as client:
                with client.stream("POST", f"https://api.openai.com/v1/{endpoint}", json=payload,
                                   headers={"Authorization": f"Bearer {key}"}) as response:
                    if response.status_code == 429:
                        raise ProviderError("provider_rate_limited")
                    check(response.status_code == 200, "provider_http_error")
                    raw = bytearray()
                    for piece in response.iter_bytes():
                        raw.extend(piece)
                        check(len(raw) <= 2**20, "provider_response_too_large")
                    return strict_json(raw)
        except httpx.TimeoutException:
            raise ProviderError("provider_timeout") from None
        except httpx.HTTPError:
            raise ProviderError("provider_transport_failure") from None


class Journal:
    """One plan per local file. Ambiguous sends remain reserved and cannot be replayed."""

    def __init__(self, db, pin, limits, transport):
        self.db, self.limits, self.transport = db, limits, transport
        db.executescript("""create table if not exists run(pin text primary key);
            create table if not exists attempt(key text, n integer, endpoint text, state text,
              input integer, output integer, cost integer, result text,
              primary key(key,n));
            create table if not exists cases(id text primary key, result text);""")
        with db:
            db.execute("insert or ignore into run values (?)", (pin,))
            check(db.execute("select pin from run").fetchall() == [(pin,)], "pilot_binding_changed")

    def send(self, case, endpoint, payload, input_cap, output_cap=0):
        key = sha256(encoded([case, endpoint, payload]).encode()).hexdigest()
        in_rate, out_rate = RATES[endpoint]
        cost = input_cap * in_rate + output_cap * out_rate
        while True:
            self.db.execute("begin immediate")
            with self.db:
                prior = self.db.execute(
                    "select n,state,result from attempt where key=? order by n desc limit 1", (key,)).fetchone()
                if prior and prior[1] == "complete":
                    return strict_json(prior[2])
                attempt = prior[0] + 1 if prior else 1
                check(not prior or (prior[1] == "provider_rate_limited"
                                    and attempt <= self.limits["attempts_per_request"]), "pilot_retry_blocked")
                used = self.db.execute("""select count(*),coalesce(sum(input),0),coalesce(sum(output),0),
                    coalesce(sum(cost),0),coalesce(sum(endpoint='embeddings'),0) from attempt""").fetchone()
                caps = ("requests","input_tokens","output_tokens","nanodollars","embedding_requests")
                add = (1, input_cap, output_cap, cost, int(endpoint == "embeddings"))
                check(all(a+b <= self.limits[c] for a,b,c in zip(used,add,caps)), "pilot_budget_exhausted")
                self.db.execute("insert into attempt values (?,?,?,?,?,?,?,null)",
                                (key,attempt,endpoint,"reserved",input_cap,output_cap,cost))
            try:
                reply = self.transport(endpoint, payload)
                check(isinstance(reply, dict), "provider_invalid_envelope")
                if endpoint != "responses/input_tokens":
                    usage = reply.get("usage")
                    check(isinstance(usage,dict),"provider_usage_missing")
                    actual_in = usage.get("prompt_tokens" if endpoint == "embeddings" else "input_tokens")
                    actual_out = 0 if endpoint == "embeddings" else usage.get("output_tokens")
                    check(type(actual_in) is int and 0 <= actual_in <= input_cap
                          and type(actual_out) is int and 0 <= actual_out <= output_cap, "provider_usage_outside_reservation")
                result = encoded(reply)
            except ProviderError as exc:
                with self.db:
                    self.db.execute("update attempt set state=? where key=? and n=?",
                                    (str(exc),key,attempt))
                if str(exc) == "provider_rate_limited" and attempt < self.limits["attempts_per_request"]:
                    continue
                raise
            with self.db:
                self.db.execute("update attempt set state='complete',result=? where key=? and n=?",
                                (result,key,attempt))
            return reply


class Provider:
    def __init__(self, send, case, *, output_limits=(900, 3000)):
        check(len(output_limits) == 2 and all(type(n) is int and 1 <= n <= cap
              for n, cap in zip(output_limits,(900,3000))), "invalid_output_limit")
        self.send, self.case, self.output_limits = send, case, output_limits

    def structured(self, name, schema, instructions, data, *, assessment=False):
        common = dict(model=MODEL, instructions=instructions, input=encoded(data),
                      text={"format": {"type":"json_schema", "name":name, "strict":True, "schema":schema}})
        count = self.send(self.case,"responses/input_tokens",common,8192).get("input_tokens")
        check(type(count) is int and 0 < count <= 8128, "invalid_provider_input_count")
        max_output = self.output_limits[int(assessment)]
        reply = self.send(self.case,"responses",common | dict(store=False, max_output_tokens=max_output,
                                      reasoning={"effort":"none"}),count+64,max_output)
        check(reply.get("model") == MODEL and reply.get("status") == "completed",
              "structured_response_incomplete_or_wrong_model")
        output = reply.get("output")
        check(isinstance(output,list) and len(output)==1 and isinstance(output[0],dict)
              and output[0].get("type") == "message" and output[0].get("role") == "assistant",
              "unexpected_structured_output")
        content = output[0].get("content")
        check(isinstance(content,list) and len(content)==1 and isinstance(content[0],dict)
              and content[0].get("type") == "output_text" and isinstance(content[0].get("text"),str),
              "provider_refusal_or_invalid_output")
        return strict_json(content[0]["text"])

    def vector(self, text, count_tokens=None):
        if count_tokens is None:
            from evaluation.chunking_readiness.compatibility import HERE
            from evaluation.chunking_readiness.embedding_r3.adapters import HostedCounter
            count_tokens = HostedCounter(HERE / "cl100k_base.tiktoken").count
        limit = count_tokens(text)
        check(type(limit) is int and 0 < limit <= 512, "embedding_input_limit")
        response = self.send(self.case,"embeddings",dict(model=EMBEDDING, input=text,
            dimensions=exact.DIM,encoding_format="float"),limit)
        data = response.get("data")
        check(response.get("model")==EMBEDDING and isinstance(data,list) and len(data)==1
              and isinstance(data[0],dict) and data[0].get("index")==0,"embedding_identity_mismatch")
        raw = data[0].get("embedding")
        check(isinstance(raw,list) and len(raw)==exact.DIM and
              all(type(x) in (float,int) for x in raw),"invalid_embedding_shape")
        try:
            v = np.asarray(raw,dtype=np.float64)
        except (ValueError, OverflowError):
            raise ProviderError("invalid_embedding_values") from None
        norm = np.linalg.norm(v)
        check(np.isfinite(v).all() and abs(norm-1)<=.001, "invalid_embedding_values_or_norm")
        result = (v/norm).astype(np.float32)
        check(abs(np.linalg.norm(result.astype(np.float64))-1)<=2e-6,"stored_query_norm")
        return input_key(exact.MODEL,"query",text), result
