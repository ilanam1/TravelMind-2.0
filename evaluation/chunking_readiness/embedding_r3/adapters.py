"""Exact candidate formatting and bounded embedding adapters for the R3 pilot."""
from hashlib import sha256
from importlib.metadata import version
from pathlib import Path
import shutil
from time import perf_counter

import numpy as np

from evaluation.chunking_pilot.core import canonical
from evaluation.corpus_full.__main__ import windows_memory
from evaluation.corpus_pilot.source import digest
from ..tokenizer import OpenAITokenCounter

HOSTED = "text-embedding-3-small"
LOCAL = "intfloat/multilingual-e5-small"
REVISION = "fd1525a9fd15316a2d503bf26ab031a61d056e98"
ASSETS = Path(__file__).resolve().parent / "assets"
MIN_RAM = 3 * 1024 ** 3
PRICE_NANODOLLARS = 20  # USD 0.02 per 1M tokens


class Blocked(RuntimeError):
    pass


def memory_gate():
    available = windows_memory()
    if available < MIN_RAM:
        raise Blocked(f"Local execution needs 3 GiB available physical RAM; measured {available} bytes")
    if shutil.disk_usage(ASSETS.parent).free < 1024 ** 3:
        raise Blocked("Local trial needs at least 1 GiB free disk space")
    return available


def unit_vectors(vectors, count, dimension):
    matrix = np.asarray(vectors, dtype=np.float32)
    if matrix.shape != (count, dimension) or not np.isfinite(matrix).all():
        raise ValueError("Invalid vector shape or nonfinite value")
    norms = np.linalg.norm(matrix, axis=1)
    if not np.isfinite(norms).all() or (norms < 1e-10).any():
        raise ValueError("Invalid vector norm")
    return np.ascontiguousarray(matrix / norms[:, None], dtype="<f4")


class HostedCounter(OpenAITokenCounter):
    @staticmethod
    def format(text, role):
        return text


class E5Counter:
    def __init__(self, asset):
        from tokenizers import Tokenizer

        self.tokenizer = Tokenizer.from_file(str(asset))
        self.tokenizer.no_truncation()
        self.tokenizer.no_padding()
        package = version("tokenizers")
        options = dict(adapter="e5-role.1", package=package, document="passage: ",
                       query="query: ", truncation=False, padding=False, special="asset post-processor")
        self.identity = dict(identifier=LOCAL, version=package + "+e5-role.1",
                             asset_sha256=bytes.fromhex(digest(asset)),
                             options_sha256=sha256(canonical(options)).digest())

    @staticmethod
    def format(text, role):
        return {"document": "passage: ", "query": "query: "}[role] + text

    def count(self, text, *, special=True):
        # The accepted splitter measures document bodies with model wrappers on its fit checks.
        if special:
            text = self.format(text, "document")
        return len(self.tokenizer.encode(text, add_special_tokens=special).ids)

    def ids(self, text):
        return self.tokenizer.encode(text, add_special_tokens=True).ids


class RequestFailure(Blocked):
    def __init__(self, message, *, retryable=False):
        super().__init__(message)
        self.retryable = retryable


class HostedAdapter:
    dimension = 1536

    def __init__(self, key, post=None):
        import requests
        if not key:
            raise Blocked("OPENAI_API_KEY is absent from the process environment")
        self._key = key
        self._post = post or requests.post

    def encode(self, payloads, reserved_tokens):
        import requests
        try:
            response = self._post("https://api.openai.com/v1/embeddings",
                                  headers={"Authorization": f"Bearer {self._key}"},
                                  json={"model": HOSTED, "input": payloads, "dimensions": self.dimension,
                                        "encoding_format": "float"},
                                  allow_redirects=False, timeout=(15, 90))
        except requests.RequestException:
            raise RequestFailure("Hosted transport outcome unknown; automatic resend disabled") from None
        if response.status_code != 200:
            raise RequestFailure(f"Hosted HTTP status {response.status_code}",
                                 retryable=response.status_code == 429)
        try:
            data = response.json()
            indexed = {r["index"]: r["embedding"] for r in data["data"]}
            if (data["model"] != HOSTED or len(data["data"]) != len(payloads)
                    or set(indexed) != set(range(len(payloads)))):
                raise ValueError
            usage = data.get("usage", {}).get("total_tokens")
            if usage is not None and (type(usage) is not int or not 0 < usage <= reserved_tokens):
                raise ValueError
            return unit_vectors([indexed[i] for i in range(len(payloads))], len(payloads), self.dimension), usage
        except (KeyError, ValueError, TypeError, OverflowError):
            raise RequestFailure("Unexpected hosted response contract; automatic resend disabled") from None


class MockAdapter:
    """Deterministic offline vectors for recovery and mapping tests."""
    dimension = 4

    def encode(self, payloads, reserved_tokens):
        rows = [[float(n) for n in sha256(s.encode()).digest()[:4]] for s in payloads]
        return unit_vectors(rows, len(rows), self.dimension), reserved_tokens


class LocalAdapter:
    dimension = 384

    def __init__(self, asset_dir, counter):
        self.available_before = memory_gate()
        for name in ("config.json", "model.safetensors", "tokenizer.json"):
            if not (asset_dir / name).is_file():
                raise Blocked(f"Pinned E5 asset missing: {name}")
        start = perf_counter()
        import torch
        from transformers import AutoModel

        torch.set_num_threads(1)
        self.torch = torch
        self.model = AutoModel.from_pretrained(str(asset_dir), local_files_only=True,
                                               trust_remote_code=False, use_safetensors=True).cpu().eval()
        self.counter = counter
        self.load_seconds = perf_counter() - start

    def encode(self, payloads, reserved_tokens):
        ids = [self.counter.ids(text) for text in payloads]
        width = max(map(len, ids))
        if width > 512 or len(ids) > 8 or width * len(ids) > 4096:
            raise ValueError("E5 padded batch exceeds its limit")
        if windows_memory() < 512 * 1024 ** 2:
            raise Blocked("Local execution paused under memory pressure")
        torch = self.torch
        # Mask padded positions with the pinned model's pad token ID.
        pad = self.model.config.pad_token_id
        features = torch.tensor([row + [pad] * (width - len(row)) for row in ids])
        mask = torch.tensor([[1] * len(row) + [0] * (width - len(row)) for row in ids])
        with torch.inference_mode():
            hidden = self.model(input_ids=features, attention_mask=mask).last_hidden_state
            means = (hidden * mask.unsqueeze(-1)).sum(dim=1) / mask.sum(dim=1, keepdim=True)
        return unit_vectors(means.numpy(), len(payloads), self.dimension), None
