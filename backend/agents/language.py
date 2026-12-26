"""Reply-language policy for the conversational assistant.

The server decides the reply language (the model only follows it) from, in order:
1. an explicit request in the latest message ("answer in English", "תענה באנגלית", "ответь по-русски");
2. the dominant script of the latest message, counted by word so long Latin place names do not flip a Hebrew sentence;
3. for a very short, ambiguous message ("and the price?", "12:30"), the language of the conversation so far.
The model's own answer is then checked against the decision (`reply_matches`), so a carry-over from earlier turns is
corrected by the server instead of relying only on an instruction.
"""

import re
import unicodedata
from collections.abc import Sequence

from .contracts import HistoryMessage, Language

AMBIGUOUS_WORDS = 1  # a single word (a name, a number, "?!") does not identify a language
MIN_CHECK_WORDS = 5  # shorter answers are not checked
MIN_SHARE = 0.25     # an answer in language X must have at least this share of X-script words

_NAMES = {
    "hebrew": "he", "עברית": "he", "иврит": "he", "иврите": "he",
    "english": "en", "אנגלית": "en", "английски": "en", "английском": "en", "английский": "en",
    "russian": "ru", "רוסית": "ru", "русски": "ru", "русском": "ru", "русский": "ru",
}
_NAME = r"(hebrew|english|russian|עברית|אנגלית|רוסית|иврит[е]?|английск\w+|русск\w+)"
EXPLICIT = re.compile(
    r"(?:\b(?:answer|reply|respond|write|speak|talk|continue|switch|translate)\b[^.?!\n]{0,30}?\b(?:in|to|into)\s+" + _NAME + r"\b"
    r"|\bin\s+" + _NAME + r"\s+(?:please|from now on|only)\b"
    r"|(?:תענ\w+|ענ\w+|תשיב\w*|השב\w*|תכתוב|תכתבי|כתוב|תדבר|דבר|תעבור|עבור|תמשיך)\s+(?:לי\s+)?(?:\S+\s+)?ב" + _NAME +
    r"|(?:отвечай|ответь|ответьте|пиши|напиши|говори|переключись)[^.?!\n]{0,25}?(?:по-|на\s+)" + _NAME + r")",
    re.IGNORECASE,
)


def _script(word: str) -> str:
    return unicodedata.name(word[0], "").split(" ", 1)[0]


def script_counts(text: str) -> dict[str, int]:
    counts = {"he": 0, "ru": 0, "en": 0}
    for word in re.findall(r"[^\W\d_]+", text):
        script = _script(word)
        if script == "HEBREW":
            counts["he"] += 1
        elif script == "CYRILLIC":
            counts["ru"] += 1
        elif script == "LATIN":
            counts["en"] += 1
    return counts


def dominant(counts: dict[str, int], previous: Language | None = None) -> Language:
    if not any(counts.values()):
        return previous or "en"
    if counts["he"] and counts["he"] >= max(counts["en"], counts["ru"]):
        return "he"
    if counts["ru"] and counts["ru"] >= counts["en"]:
        return "ru"
    return "en"


def explicit_language(text: str) -> Language | None:
    """The language the user explicitly asked for in this message, if any (the last such request wins)."""
    found = None
    for match in EXPLICIT.finditer(text):
        name = next((group for group in match.groups() if group), "").lower()
        language = _NAMES.get(name) or next((code for key, code in _NAMES.items() if name.startswith(key[:5])), None)
        if language:
            found = language
    return found  # type: ignore[return-value]


def conversation_language(history: Sequence[HistoryMessage]) -> Language | None:
    """Language of the conversation so far: the latest recorded answer language, else the latest user message."""
    for item in reversed(history):
        if item.role == "assistant" and item.language in ("en", "he", "ru"):
            return item.language  # type: ignore[return-value]
    for item in reversed(history):
        if item.role == "user":
            counts = script_counts(item.content)
            if any(counts.values()):
                return dominant(counts)
    return None


def resolve_reply_language(message: str, history: Sequence[HistoryMessage] = ()) -> tuple[Language, str]:
    """Return the required reply language and why (explicit | message | conversation)."""
    explicit = explicit_language(message)
    if explicit:
        return explicit, "explicit"
    counts = script_counts(message)
    previous = conversation_language(history)
    # a lone Latin word (a place name, a unit) or no letters at all does not identify a language; Hebrew/Cyrillic words do
    if counts["he"] == counts["ru"] == 0 and counts["en"] <= AMBIGUOUS_WORDS and previous:
        return previous, "conversation"
    return dominant(counts, previous), "message"


def reply_matches(text: str, required: Language) -> bool:
    """True when the answer is plausibly written in the required language (short answers always pass)."""
    counts = script_counts(text)
    total = sum(counts.values())
    if total < MIN_CHECK_WORDS:
        return True
    return counts[required] / total >= MIN_SHARE
