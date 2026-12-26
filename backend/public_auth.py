from typing import Annotated

import httpx
from fastapi import APIRouter, Depends, Response
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from pydantic import BaseModel, ConfigDict, Field, SecretStr, StringConstraints, ValidationError, model_validator

from .account import Name
from .config import Settings
from .models import ErrorResponse
from .supabase import SupabaseError, invalid_token, supabase_client, supabase_request, user_token_claims


class Credentials(BaseModel):
    model_config = ConfigDict(extra="forbid")
    email: Annotated[str, StringConstraints(
        strip_whitespace=True, max_length=254, pattern=r"^[^\s@]+@[^\s@]+\.[^\s@]+$",
    )]
    password: SecretStr = Field(min_length=1, max_length=1024)


class SignupRequest(Credentials):
    """Names are optional only for older clients (the Streamlit fallback); when given, both are required."""
    first_name: Name | None = None
    last_name: Name | None = None

    @model_validator(mode="after")
    def both_names(self):
        if (self.first_name is None) != (self.last_name is None):
            raise ValueError("Provide both first and last name.")
        return self


class RefreshRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    refresh_token: SecretStr = Field(min_length=1, max_length=4096)


class AuthSession(BaseModel):
    access_token: str = Field(min_length=1, max_length=8192, repr=False)
    refresh_token: str = Field(min_length=1, max_length=4096, repr=False)
    expires_in: int = Field(gt=0)


class SignupResponse(BaseModel):
    session: AuthSession | None = None
    confirmation_required: bool


def _auth_error() -> SupabaseError:
    return SupabaseError(502, "auth_error", "The local authentication service returned an unexpected response.")


def _session(response: httpx.Response) -> AuthSession:
    try:
        session = AuthSession.model_validate_json(response.content)
        user_token_claims(session.access_token)
        return session
    except (ValidationError, SupabaseError):
        raise _auth_error() from None


def create_public_auth_router(settings: Settings, transport: httpx.AsyncBaseTransport | None) -> APIRouter:
    router = APIRouter(prefix="/auth", tags=["auth"])
    bearer = HTTPBearer(auto_error=False)
    errors = {status: {"model": ErrorResponse} for status in (401, 403, 422, 502, 503)}

    async def token(grant: str, payload: dict[str, str]) -> AuthSession:
        async with supabase_client(settings, transport) as client:
            upstream = await supabase_request(
                client, "POST", "/auth/v1/token", params={"grant_type": grant}, json=payload,
            )
        if upstream.status_code in {400, 401, 403, 422}:
            if grant == "password":
                raise SupabaseError(401, "invalid_credentials", "Could not sign in with those credentials.")
            raise SupabaseError(401, "invalid_session", "Your session expired. Please sign in again.")
        if upstream.status_code != 200:
            raise _auth_error()
        return _session(upstream)

    @router.post("/signup", response_model=SignupResponse, responses=errors)
    async def signup(credentials: SignupRequest, response: Response) -> SignupResponse:
        """Create an account through local Supabase Auth."""
        password = credentials.password.get_secret_value()
        if len(password) < 6:
            raise SupabaseError(422, "weak_password", "Use a password with at least six characters.")
        payload: dict = {"email": credentials.email, "password": password}
        if credentials.first_name and credentials.last_name:
            # `full_name` feeds the existing profile-creation trigger (profiles.display_name).
            payload["data"] = {"first_name": credentials.first_name, "last_name": credentials.last_name,
                               "full_name": f"{credentials.first_name} {credentials.last_name}"}
        async with supabase_client(settings, transport) as client:
            upstream = await supabase_request(client, "POST", "/auth/v1/signup", json=payload)
        if upstream.status_code in {400, 409, 422}:
            raise SupabaseError(422, "signup_rejected", "Could not create an account with the supplied details.")
        if upstream.status_code == 403:
            raise SupabaseError(403, "signup_unavailable", "Account creation is unavailable.")
        if upstream.status_code not in {200, 201}:
            raise _auth_error()
        try:
            body = upstream.json()
        except ValueError:
            raise _auth_error() from None
        if not isinstance(body, dict):
            raise _auth_error()
        response.headers["Cache-Control"] = "no-store"
        if "access_token" in body or "refresh_token" in body:
            return SignupResponse(session=_session(upstream), confirmation_required=False)
        if not isinstance(body.get("id"), str):
            raise _auth_error()
        return SignupResponse(confirmation_required=True)

    @router.post("/login", response_model=AuthSession, responses=errors)
    async def login(credentials: Credentials, response: Response) -> AuthSession:
        """Exchange user credentials for a local Supabase session."""
        response.headers["Cache-Control"] = "no-store"
        return await token("password", {
            "email": credentials.email, "password": credentials.password.get_secret_value(),
        })

    @router.post("/refresh", response_model=AuthSession, responses=errors)
    async def refresh(request: RefreshRequest, response: Response) -> AuthSession:
        """Rotate a local Supabase refresh token."""
        response.headers["Cache-Control"] = "no-store"
        return await token("refresh_token", {"refresh_token": request.refresh_token.get_secret_value()})

    @router.post("/logout", status_code=204, response_class=Response, responses=errors)
    async def logout(credentials: HTTPAuthorizationCredentials | None = Depends(bearer)) -> Response:
        """Revoke refresh access for the caller's current session."""
        if credentials is None:
            raise invalid_token()
        user_token_claims(credentials.credentials)
        async with supabase_client(settings, transport, credentials.credentials) as client:
            upstream = await supabase_request(client, "POST", "/auth/v1/logout", params={"scope": "local"})
        if upstream.status_code in {400, 401, 403}:
            raise invalid_token()
        if upstream.status_code != 204:
            raise _auth_error()
        return Response(status_code=204, headers={"Cache-Control": "no-store"})

    return router
