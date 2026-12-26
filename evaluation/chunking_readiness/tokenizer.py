"""Offline adapter for counting text sent to the hosted embedding candidate."""
from hashlib import sha256
from importlib.metadata import version

from evaluation.chunking_pilot.core import canonical

RELEASE = "0.12.0"
ASSET_SHA256 = "223921b76ee99bde995b7ff738513eef100fb51d18c93597a113bcffe865b2a7"
ASSET_URL = "https://openaipublic.blob.core.windows.net/encodings/cl100k_base.tiktoken"
ADAPTER = "travelmind-cl100k-offline.1"
# cl100k_base pretokenizer from openai/tiktoken 0.12.0, MIT.
PATTERN = r"'(?i:[sdmt]|ll|ve|re)|[^\r\n\p{L}\p{N}]?+\p{L}++|\p{N}{1,3}+| ?[^\s\p{L}\p{N}]++[\r\n]*+|\s++$|\s*[\r\n]|\s+(?!\S)|\s"


class OpenAITokenCounter:
    def __init__(self, asset):
        from tiktoken import Encoding
        from tiktoken.load import load_tiktoken_bpe

        release = version("tiktoken")
        if release != RELEASE:
            raise ValueError(f"Expected tiktoken {RELEASE}, found {release}")
        if sha256(asset.read_bytes()).hexdigest() != ASSET_SHA256:
            raise ValueError("cl100k_base asset fingerprint mismatch")
        self.encoding = Encoding(
            name="cl100k_base", pat_str=PATTERN,
            mergeable_ranks=load_tiktoken_bpe(str(asset), expected_hash=ASSET_SHA256),
            special_tokens={},
        )
        self.options = dict(
            package=release, adapter=ADAPTER, pretokenizer=PATTERN,
            specials="no injected tokens, literal markers are ordinary text",
            document_format="as assembled", query_format="as supplied",
            padding=False, truncation=False,
        )
        self.identity = dict(
            identifier="OpenAI/cl100k_base", version=f"{release}+{ADAPTER}",
            asset_sha256=bytes.fromhex(ASSET_SHA256),
            options_sha256=sha256(canonical(self.options)).digest(),
        )

    def count(self, text, *, special=True):
        # Both modes deliberately count the same payload. No special wrappers are added.
        text.encode("utf-8", errors="strict")
        return len(self.encoding.encode_ordinary(text))
