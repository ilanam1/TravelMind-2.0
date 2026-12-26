"""Safe evaluation-only observations around the normal production Responses adapter."""

import asyncio
import re

import httpx

from backend.agents.contracts import ExecutionFailure
from backend.agents.provider import CANDIDATE_MODEL, INPUT_TOKEN_LIMIT, OpenAIProvider, ProviderOutputFailure

from .input_count_diagnostic import DiagnosticTransport, STATUS_CATEGORY, error_metadata
from .r2_input_count_launcher import scoped_env
from .runner import append


class ObservedOpenAIProvider(OpenAIProvider):
    def __init__(self, budget, *, case_id, credential, evidence, before_attempt, transport, reasoning="none"):
        self.observed_transport = DiagnosticTransport(transport)
        super().__init__(CANDIDATE_MODEL, budget, authorize_live=True, reasoning=reasoning,
                         transport=self.observed_transport)
        self.case_id = case_id
        self.credential = credential
        self.evidence = evidence
        self.before_attempt = before_attempt
        self.turn = 0
        self.pending = None

    def finish(self, category):
        event, self.pending = self.pending, None
        if event is None:
            event = {"stage": "turn_preflight", "http_status": None, "attempt_recorded": False}
        try:
            append(self.evidence, {"case_id": self.case_id, "turn": self.turn, "category": category,
                                   "upstream_response_confirmed": event["http_status"] is not None, **event})
        except OSError:
            self.budget.stopped = True
            raise ExecutionFailure("provider_budget") from None

    async def respond(self, request):
        self.turn += 1
        try:
            with scoped_env(OPENAI_API_KEY=self.credential, TRAVELMIND_AGENT_ALLOW_LIVE="1"):
                response = await super().respond(request)
        except ExecutionFailure as error:
            event = self.pending or {}
            status = event.get("http_status")
            transport_failure = self.observed_transport.failure
            if "category" in event:
                category = event.pop("category")
            elif error.code == "provider_budget":
                category = "accounting_rejection"
            elif transport_failure or error.code == "provider_timeout":
                category = "transport_failure"
                event["transport_category"] = transport_failure or "timeout"
            elif status is not None and status != 200:
                category = STATUS_CATEGORY.get(status, "provider_failure" if status >= 500 else "http_rejection")
            elif error.code == "invalid_model_output":
                category = "response_parsing_failure"
                if isinstance(error, ProviderOutputFailure):
                    event["parse_stage"] = error.stage
            else:
                category = "provider_gate"
            self.finish(category)
            raise
        except asyncio.CancelledError:
            self.finish("execution_cancelled_or_deadline")
            raise
        except Exception:
            self.finish("local_execution_failure")
            raise ExecutionFailure("provider_unavailable") from None
        self.finish("generation_accepted")
        return response

    async def _post(self, client, path, payload, *, generation=False):
        stage = "generation" if generation else "input_count"
        event = self.pending = {"endpoint": "/v1/" + path, "stage": stage, "http_status": None,
                                "attempt_recorded": False}
        try:
            self.before_attempt()
        except Exception:
            event["category"] = "authorization_or_fixture_rejection"
            raise ExecutionFailure("provider_budget") from None

        async def observe(response):
            event["http_status"] = response.status_code
            request_id = response.headers.get("x-request-id", "")
            if re.fullmatch(r"req_[a-fA-F0-9]{16,64}", request_id) and self.credential not in request_id:
                event["provider_request_id"] = request_id
            if response.status_code != 200:
                try:
                    event.update(await error_metadata(response))
                except httpx.HTTPError:
                    event["error_metadata_unavailable"] = True

        attempted = self.budget.api_requests
        hooks = client.event_hooks["response"]
        hooks.append(observe)
        try:
            result = await super()._post(client, path, payload, generation=generation)
        finally:
            hooks.remove(observe)
            event["attempt_recorded"] = self.budget.api_requests > attempted
            if event["attempt_recorded"]:
                event["attempt"] = sum(self.budget.ledger.counts.values())
        if not generation:
            count = result.get("input_tokens")
            if type(count) is int and 0 < count <= INPUT_TOKEN_LIMIT - 64:
                event["input_tokens"] = count
                self.finish("count_accepted")
            else:
                event["category"] = ("input_token_limit" if type(count) is int and count > INPUT_TOKEN_LIMIT - 64
                                     else "response_parsing_failure")
        return result
