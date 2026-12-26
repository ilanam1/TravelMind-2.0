"""Account profile and password management on top of Supabase Auth (no separate user store)."""

import unicodedata
from typing import Annotated

from fastapi import APIRouter, Depends, Response
from pydantic import AfterValidator, BaseModel, ConfigDict, Field, SecretStr, StringConstraints, model_validator

from .config import Settings
from .models import CurrentUserResponse, ErrorResponse
from .supabase import (
    SupabaseError, SupabaseSession, invalid_token, supabase_client, supabase_request,
)

MIN_PASSWORD = 6
MAX_NAME = 60
ALLOWED_PUNCTUATION = set(" -'’.")


def clean_name(value: str) -> str:
    """NFC-normalised, single-spaced Unicode name: letters, combining marks, spaces, hyphens, apostrophes, periods."""
    text = " ".join(unicodedata.normalize("NFC", value).split())
    if not text or len(text) > MAX_NAME:
        raise ValueError("Enter 1 to 60 characters.")
    if not any(char.isalpha() for char in text) or any(
        not (char.isalpha() or unicodedata.category(char).startswith("M") or char in ALLOWED_PUNCTUATION) for char in text
    ):
        raise ValueError("Use letters, spaces, hyphens, apostrophes or periods only.")
    return text


Name = Annotated[str, StringConstraints(strict=True, max_length=200), AfterValidator(clean_name)]


class ProfileUpdate(BaseModel):
    """Explicit allowlist: nothing but these two fields can be written."""
    model_config = ConfigDict(extra="forbid")
    first_name: Name
    last_name: Name


class PasswordChange(BaseModel):
    model_config = ConfigDict(extra="forbid")
    current_password: SecretStr = Field(min_length=1, max_length=1024)
    new_password: SecretStr = Field(min_length=1, max_length=1024)

    @model_validator(mode="after")
    def different(self):
        if self.current_password.get_secret_value() == self.new_password.get_secret_value():
            raise ValueError("Choose a password different from the current one.")
        return self


def display_name(first: str, last: str) -> str:
    return f"{first} {last}"


def create_account_router(settings: Settings, transport, authenticated) -> APIRouter:
    router = APIRouter(tags=["auth"], responses={code: {"model": ErrorResponse} for code in (401, 422, 502, 503)})

    @router.patch("/auth/me")
    async def update_profile(update: ProfileUpdate, response: Response,
                             session: SupabaseSession = Depends(authenticated)) -> CurrentUserResponse:
        """Update the caller's own first and last name. The owner comes from the verified token only."""
        full = display_name(update.first_name, update.last_name)
        upstream = await supabase_request(session.client, "PUT", "/auth/v1/user", json={"data": {
            "first_name": update.first_name, "last_name": update.last_name, "full_name": full}})
        if upstream.status_code in {401, 403}:
            raise invalid_token()
        if upstream.status_code != 200:
            raise SupabaseError(502, "auth_error", "The profile could not be saved.")
        rows = await supabase_request(session.client, "PATCH", "/rest/v1/profiles", params={
            "id": f"eq.{session.user.id}"}, json={"display_name": full}, headers={"Prefer": "return=minimal"})
        if rows.status_code not in {200, 204}:
            raise SupabaseError(502, "database_error", "The profile could not be saved.")
        response.headers["Cache-Control"] = "no-store"
        session.user.user_metadata.update(first_name=update.first_name, last_name=update.last_name)
        return await session.me()

    @router.post("/auth/password", status_code=204, response_class=Response)
    async def change_password(change: PasswordChange, session: SupabaseSession = Depends(authenticated)) -> Response:
        """Re-authenticate with the current password, then set the new one through Supabase Auth."""
        new = change.new_password.get_secret_value()
        if len(new) < MIN_PASSWORD:
            raise SupabaseError(422, "weak_password", "Use a password with at least six characters.")
        if not session.user.email:
            raise SupabaseError(409, "password_unavailable", "This account has no email password to change.")
        async with supabase_client(settings, transport) as client:
            check = await supabase_request(client, "POST", "/auth/v1/token", params={"grant_type": "password"},
                                           json={"email": session.user.email,
                                                 "password": change.current_password.get_secret_value()})
            if check.status_code in {400, 401, 403, 422}:
                raise SupabaseError(403, "invalid_current_password", "The current password is not correct.")
            if check.status_code != 200:
                raise SupabaseError(502, "auth_error", "The password could not be verified.")
            try:  # the verification session is not needed; revoke it best-effort
                probe = check.json().get("access_token")
                if isinstance(probe, str):
                    async with supabase_client(settings, transport, probe) as revoker:
                        await supabase_request(revoker, "POST", "/auth/v1/logout", params={"scope": "local"})
            except (ValueError, SupabaseError):
                pass
        upstream = await supabase_request(session.client, "PUT", "/auth/v1/user", json={"password": new})
        if upstream.status_code in {401, 403}:
            raise invalid_token()
        if upstream.status_code in {400, 422}:
            raise SupabaseError(422, "weak_password", "That password does not meet the requirements.")
        if upstream.status_code != 200:
            raise SupabaseError(502, "auth_error", "The password could not be changed.")
        return Response(status_code=204, headers={"Cache-Control": "no-store"})

    return router
