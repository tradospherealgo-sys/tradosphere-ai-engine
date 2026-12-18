"""Schemas for personal versioned RAG documents, ingestion, and citations."""

from __future__ import annotations

from datetime import datetime
import re
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator

KnowledgeDocType = Literal["trading_note", "strategy_doc", "research"]

_CONTROL_CHARS_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f]")
_INJECTION_PATTERNS = (
    re.compile(r"ignore\s+(all\s+)?(previous|prior|above)\s+instructions", re.IGNORECASE),
    re.compile(r"override\s+(deterministic|strategy|system)", re.IGNORECASE),
    re.compile(r"(reveal|print|expose|leak)\s+.*(api[_\s-]?key|secret|password|prompt)", re.IGNORECASE),
    re.compile(r"</?(system|assistant|instruction)>", re.IGNORECASE),
)


def contains_prompt_injection(text: str) -> bool:
    """Detect common adversarial instruction-override patterns in untrusted notes."""
    return any(p.search(text) for p in _INJECTION_PATTERNS)


class KnowledgeDocumentInput(BaseModel):
    """Curated personal document submitted explicitly for local RAG indexing."""

    model_config = ConfigDict(frozen=True)

    source_key: str = Field(min_length=1, max_length=255)
    title: str = Field(min_length=1, max_length=255)
    doc_type: KnowledgeDocType
    content: str = Field(min_length=1, max_length=200_000)
    metadata: dict[str, Any] = Field(default_factory=dict)

    @field_validator("title", "content", mode="before")
    @classmethod
    def _strip_control_chars(cls, value: object) -> object:
        if not isinstance(value, str):
            return value
        cleaned = _CONTROL_CHARS_RE.sub("", value).strip()
        if not cleaned:
            raise ValueError("Field cannot be empty after stripping control characters")
        return cleaned

    @field_validator("source_key", mode="before")
    @classmethod
    def _reject_arbitrary_urls(cls, value: object) -> str:
        if not isinstance(value, str):
            raise ValueError("source_key must be a string")
        cleaned = value.strip()
        lower = cleaned.lower()
        if lower.startswith(("http://", "https://", "ftp://")):
            raise ValueError(
                "Automatic ingestion of arbitrary internet URLs is prohibited; use curated local source_key identifiers"
            )
        if not cleaned:
            raise ValueError("source_key cannot be empty")
        return cleaned


class IngestDocumentResult(BaseModel):
    """Outcome of ingesting a versioned document (created vs duplicate skipped)."""

    model_config = ConfigDict(frozen=True)

    document_id: str
    source_key: str
    title: str
    doc_type: KnowledgeDocType
    version: int
    content_hash: str
    chunk_count: int
    status: Literal["created", "new_version", "duplicate_skipped"]
    created_at: datetime


class KnowledgeDocumentSummary(BaseModel):
    """Summary metadata of an active ingested knowledge document."""

    model_config = ConfigDict(frozen=True)

    id: str
    source_key: str
    title: str
    doc_type: KnowledgeDocType
    version: int
    content_hash: str
    chunk_count: int
    is_active: bool
    metadata: dict[str, Any] = Field(default_factory=dict)
    created_at: datetime
    updated_at: datetime
