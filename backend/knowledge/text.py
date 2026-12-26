"""Query text normalisation that matches the accepted FTS5 index, and safe MATCH construction.

``terms`` reproduces ``evaluation.chunking_readiness.embedding_r3.ranking.terms`` (NFKC, casefold, then the regex
``[\\p{L}\\p{N}]+[\\p{L}\\p{M}\\p{N}]*``) with the standard library only, so production code needs no ``regex`` package.
A token starts with a letter or number and continues through letters, marks and numbers. Every token therefore contains
only characters of Unicode categories L, M or N: it can never contain a quote, operator or FTS5 syntax character.
"""

import unicodedata

MAX_TERMS = 64
# Optional (off by default: the accepted retriever did not drop stop words). A short English function-word list.
STOPWORDS = frozenset("a an and are as at be been by can could did do does for from had has have how i if in into is it its "
                      "me my of on or our s should so than that the their them then there these they this those to us "
                      "was we were what when where which who whom why will with would you your".split())


def terms(text: str) -> list[str]:
    folded = unicodedata.normalize("NFKC", text).casefold()
    tokens: list[str] = []
    current: list[str] = []
    for char in folded:
        category = unicodedata.category(char)[0]
        if current:
            if category in "LMN":
                current.append(char)
                continue
            tokens.append("".join(current))
            current = []
        if category in "LN":
            current.append(char)
    if current:
        tokens.append("".join(current))
    return tokens


def match_expression(text: str, *, phrase: bool = False, drop_stopwords: bool = False) -> str:
    """Literal-token FTS5 expression, or "" when there is nothing safe to search for.

    Terms are de-duplicated in order and capped at ``MAX_TERMS`` (the historical retriever rejected longer queries; the
    cap here keeps the earliest terms instead, which is deterministic and bounded). ``phrase`` requires adjacency.
    ``drop_stopwords`` removes English function words from non-phrase queries (kept if nothing else remains).
    """
    if not isinstance(text, str):
        return ""
    words = terms(text[:4096])
    if drop_stopwords and not phrase:
        words = [w for w in words if w not in STOPWORDS] or words
    words = list(dict.fromkeys(words))[:MAX_TERMS] if not phrase else words[:MAX_TERMS]
    if not words:
        return ""
    if phrase:
        return '"' + " ".join(words) + '"'
    return " OR ".join('"' + word + '"' for word in words)
