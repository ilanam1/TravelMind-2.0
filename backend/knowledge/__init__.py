"""Destination-scoped Wikivoyage knowledge retrieval (Stage 6.23B). Not wired into the assistant or any route.

Importing this package is free; retrieval code (SQLite, DuckDB, NumPy) is imported only from ``backend.knowledge.retrieval``.
"""

from .config import KnowledgeSettings
from .contracts import DestinationIdentity, RetrievalRequest, RetrievalResult

__all__ = ["DestinationIdentity", "KnowledgeSettings", "RetrievalRequest", "RetrievalResult"]
