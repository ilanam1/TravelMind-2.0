from dataclasses import dataclass, field
from time import time

from .api import APIClient, APIError


@dataclass(frozen=True)
class Session:
    access_token: str = field(repr=False)
    refresh_token: str = field(repr=False)
    expires_at: float


class SessionManager:
    def __init__(self, api: APIClient, state) -> None:
        self.api = api
        self.state = state

    @property
    def current(self) -> Session | None:
        return self.state.get("tm_auth")

    def store(self, data: dict) -> Session:
        access, refresh, lifetime = (data.get(key) for key in ("access_token", "refresh_token", "expires_in"))
        if (
            not isinstance(access, str) or not access or not isinstance(refresh, str) or not refresh
            or type(lifetime) is not int or not 0 < lifetime <= 31_536_000
        ):
            raise APIError(502)
        session = Session(access, refresh, time() + lifetime)
        self.state["tm_auth"] = session
        return session

    def _clear_state(self, *, keep_auth: bool = False) -> None:
        for key in list(self.state):
            if key.startswith("tm_") and not (keep_auth and key == "tm_auth"):
                del self.state[key]

    def sign_in(self, data: dict) -> None:
        self.store(data)
        self._clear_state(keep_auth=True)

    def bind_account(self, identity: str | None) -> None:
        previous = self.state.get("tm_account")
        if previous is not None and previous != identity:
            self._clear_state(keep_auth=True)
        self.state["tm_account"] = identity

    def clear(self, notice: str) -> None:
        self._clear_state()
        self.state["tm_notice"] = notice

    def refresh(self) -> Session:
        current = self.current
        if current is None:
            raise APIError(401)
        try:
            data = self.api.request("POST", "/auth/refresh", payload={"refresh_token": current.refresh_token})
            return self.store(data)
        except APIError as error:
            if error.status == 401:
                self.clear("Your session expired. Sign in again.")
            raise

    def request(self, method: str, path: str, **options) -> dict:
        session = self.current
        if session is None:
            raise APIError(401)
        refreshed = session.expires_at <= time() + 30
        if refreshed:
            session = self.refresh()
        try:
            return self.api.request(method, path, token=session.access_token, **options)
        except APIError as error:
            if error.status != 401:
                raise
            if not refreshed:
                session = self.refresh()
                try:
                    return self.api.request(method, path, token=session.access_token, **options)
                except APIError as retry_error:
                    if retry_error.status != 401:
                        raise
            self.clear("Your session expired. Sign in again.")
            raise APIError(401) from None

    def logout(self) -> None:
        notice = "You signed out."
        try:
            if self.current is not None:
                session = self.current
                if session.expires_at <= time() + 30:
                    session = self.refresh()
                self.api.request("POST", "/auth/logout", token=session.access_token)
        except APIError:
            notice = "Signed out here. TravelMind could not confirm session revocation."
        finally:
            self.clear(notice)
