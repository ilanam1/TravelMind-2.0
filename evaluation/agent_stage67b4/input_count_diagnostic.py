"""Evaluation-only diagnostic adapter. No CLI, authorization or dispatch entry point."""
import json
import re

import httpx

from backend.agents.contracts import ExecutionFailure
from backend.agents.provider import CANDIDATE_MODEL, INPUT_TOKEN_LIMIT, OpenAIProvider

ERROR_TYPES = frozenset({"invalid_request_error", "authentication_error", "permission_error", "not_found_error",
                         "rate_limit_error", "insufficient_quota", "server_error", "api_error"})
ERROR_CODES = frozenset({"invalid_request_error", "invalid_json_schema", "invalid_function_parameters", "invalid_api_key",
                         "missing_api_key", "unsupported_parameter", "unsupported_value", "invalid_value", "model_not_found",
                         "permission_denied", "rate_limit_exceeded", "insufficient_quota", "server_error", "internal_error"})
STATUS_CATEGORY = {400: "invalid_request", 401: "authentication", 403: "permission", 404: "not_found", 429: "rate_or_quota"}
ERROR_BODY_LIMIT = 4096


def known(value, allowed):
    return value if isinstance(value, str) and value in allowed else None


async def error_metadata(response):
    # Keep only known classifications. Never keep free text, parameter values or arbitrary headers.
    if response.headers.get("content-encoding", "identity") != "identity":
        return {}
    if response.is_stream_consumed:
        raw = response.content
        if len(raw) > ERROR_BODY_LIMIT:
            return {}
    else:
        raw = bytearray()
        async for chunk in response.aiter_raw(chunk_size=ERROR_BODY_LIMIT):
            if len(raw) + len(chunk) > ERROR_BODY_LIMIT:
                return {}
            raw.extend(chunk)
    try:
        error = json.loads(raw)["error"]
        return {"provider_error_type": known(error["type"], ERROR_TYPES) if "type" in error else None,
                "provider_error_code": known(error["code"], ERROR_CODES) if "code" in error else None}
    except (KeyError, TypeError, ValueError, RecursionError):
        return {}


class DiagnosticTransport(httpx.AsyncBaseTransport):
    def __init__(self, delegate):
        self.delegate = delegate
        self.failure = None

    async def handle_async_request(self, request):
        try:
            return await self.delegate.handle_async_request(request)
        except httpx.TimeoutException:
            self.failure = "timeout"
            raise
        except httpx.ConnectError:
            self.failure = "connection_error"
            raise
        except httpx.HTTPError:
            self.failure = "http_transport_error"
            raise

    async def aclose(self):
        await self.delegate.aclose()


class InputCountComplete(Exception):
    """Terminal success before requesting any generation."""


class InputCountDiagnostic(OpenAIProvider):
    """Reuse production serialization, gates and accounting for one input count only."""

    def __init__(self, budget, transport, *, authorize_live=False):
        self.diagnostic_transport = DiagnosticTransport(transport)
        super().__init__(CANDIDATE_MODEL, budget, authorize_live=authorize_live,
                         reasoning="none", transport=self.diagnostic_transport)
        self.diagnostic = None

    async def _post(self, client, path, payload, *, generation=False):
        # A second call or a generation never reaches the reservation or transport.
        if self.diagnostic is not None or generation or path != "responses/input_tokens":
            raise ExecutionFailure("provider_budget")
        event = self.diagnostic = {"endpoint": "responses/input_tokens", "stage": "input_count",
                                   "http_status": None, "attempt_recorded": False}
        attempted = self.budget.api_requests

        async def observe(response):
            event["http_status"] = response.status_code
            request_id = response.headers.get("x-request-id", "")
            if re.fullmatch(r"req_[a-fA-F0-9]{16,64}", request_id):
                event["provider_request_id"] = request_id
            if response.status_code != 200:
                try:
                    event.update(await error_metadata(response))
                except httpx.HTTPError:
                    event["error_metadata_unavailable"] = True

        hooks = client.event_hooks["response"]
        hooks.append(observe)
        try:
            result = await super()._post(client, path, payload)
        except ExecutionFailure as error:
            event["application_code"] = error.code
            status = event["http_status"]
            if error.code == "provider_budget":
                event["category"] = "accounting_rejection"
            elif error.code == "provider_timeout" or self.diagnostic_transport.failure:
                event["category"] = "transport_failure"
                event["transport_category"] = self.diagnostic_transport.failure or "timeout"
            elif status is not None and status != 200:
                event["category"] = STATUS_CATEGORY.get(status, "provider_failure" if status >= 500 else "http_rejection")
            elif error.code == "invalid_model_output":
                event["category"] = "response_parsing_failure"
            else:
                event["category"] = "transport_failure"
                event["transport_category"] = "http_transport_error"
            raise
        finally:
            hooks.remove(observe)
            event["attempt_recorded"] = self.budget.api_requests > attempted
        value = result.get("input_tokens")
        if type(value) is int and 0 < value <= INPUT_TOKEN_LIMIT - 64:
            self.budget.counted_input_tokens.append(value)
            event.update(category="counted", input_tokens=value)
            raise InputCountComplete()
        event["category"] = "input_token_limit" if type(value) is int and value > INPUT_TOKEN_LIMIT - 64 else "response_parsing_failure"
        event["application_code"] = "provider_budget"
        return result  # The real adapter rejects the invalid count without generating.
