"""Stage 6.15: name validation, explicit profile allowlist and password-change contract (offline)."""
import pytest
from pydantic import ValidationError

from backend.account import PasswordChange, ProfileUpdate
from backend.public_auth import SignupRequest


@pytest.mark.parametrize("first, last", [("Alex", "Morgan"), ("דנה", "כהן-לוי"), ("Zoë", "O’Brien-Smith"),
                                          ("ทิพย์", "สมัย"), ("  Mary   Ann ", "van der Berg Jr.")])
def test_legitimate_unicode_names_are_accepted_and_normalised(first, last):
    update = ProfileUpdate(first_name=first, last_name=last)
    assert update.first_name == " ".join(first.split()) and update.last_name == " ".join(last.split())


@pytest.mark.parametrize("bad", ["", "   ", "A1", "<b>", "x" * 61, "a\x00b", "---", "😀"])
def test_invalid_names_are_rejected(bad):
    with pytest.raises(ValidationError):
        ProfileUpdate(first_name=bad, last_name="Valid")


def test_profile_update_is_an_explicit_allowlist():
    for extra in ({"id": "x"}, {"email": "a@b.cc"}, {"role": "admin"}, {"display_name": "x"}):
        with pytest.raises(ValidationError):
            ProfileUpdate(first_name="A", last_name="B", **extra)


def test_signup_names_are_optional_for_legacy_clients_but_come_as_a_pair():
    assert SignupRequest(email="a@b.cc", password="secret1").first_name is None
    with pytest.raises(ValidationError):
        SignupRequest(email="a@b.cc", password="secret1", first_name="A")


def test_password_change_rejects_reuse_and_never_echoes_secrets():
    with pytest.raises(ValidationError):
        PasswordChange(current_password="samesame", new_password="samesame")
    change = PasswordChange(current_password="old-secret", new_password="new-secret")
    assert "old-secret" not in repr(change) and "new-secret" not in repr(change)
