import re


PASTED_CREDENTIAL = re.compile(r"\b(?:eyJ[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+"
                               r"|sk-[A-Za-z0-9_-]{20,}|sb_(?:secret|publishable)_[A-Za-z0-9_-]{12,})")


def redact_credentials(text: str, *known: str) -> str:
    for secret in known:
        if secret:
            text = text.replace(secret, "[redacted]")
    return PASTED_CREDENTIAL.sub("[redacted]", text)
