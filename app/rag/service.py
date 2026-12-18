"""Lightweight source-aware personal RAG engine (BM25/TF-IDF, DB + in-memory)."""

from __future__ import annotations

from collections import Counter, OrderedDict
from collections.abc import Sequence
from datetime import datetime, timezone
import hashlib
import math
import re
from typing import Any
import uuid

from sqlalchemy import func, select

from app.ai.schemas import CitedKnowledgeSource
from app.database.models import KnowledgeChunkRecord, KnowledgeDocumentRecord
from app.database.session import DatabaseManager, DatabaseUnavailableError
from app.rag.schemas import (
    IngestDocumentResult,
    KnowledgeDocType,
    KnowledgeDocumentInput,
    KnowledgeDocumentSummary,
)

_TOKEN_PATTERN = re.compile(r"[a-z0-9_]{2,}")


def tokenize_text(text: str) -> list[str]:
    """Tokenize text deterministically into lowercase terms."""
    return _TOKEN_PATTERN.findall(text.lower())


def compute_content_hash(content: str) -> str:
    """Compute SHA-256 over normalized UTF-8 text for exact duplicate detection."""
    normalized = "\n".join(line.rstrip() for line in content.strip().splitlines())
    return hashlib.sha256(normalized.encode("utf-8")).hexdigest()


def chunk_document_text(
    content: str,
    *,
    chunk_size: int = 800,
    chunk_overlap: int = 120,
) -> list[str]:
    """Split text into bounded overlapping chunks preferring paragraph/line boundaries."""
    if chunk_overlap >= chunk_size:
        raise ValueError("chunk_overlap must be < chunk_size")
    cleaned = "\n".join(line.rstrip() for line in content.strip().splitlines()).strip()
    if not cleaned:
        return []
    if len(cleaned) <= chunk_size:
        return [cleaned]

    chunks: list[str] = []
    start = 0
    total_len = len(cleaned)
    while start < total_len:
        end = min(total_len, start + chunk_size)
        if end < total_len:
            # Prefer snapping back cleanly to paragraph or whitespace boundary
            break_pos = cleaned.rfind("\n\n", start + chunk_size // 2, end)
            if break_pos == -1:
                break_pos = cleaned.rfind("\n", start + chunk_size // 2, end)
            if break_pos == -1:
                break_pos = cleaned.rfind(" ", start + chunk_size // 2, end)
            if break_pos != -1 and break_pos > start:
                end = break_pos
        piece = cleaned[start:end].strip()
        if piece:
            chunks.append(piece)
        if end >= total_len:
            break
        next_start = end - chunk_overlap
        start = next_start if next_start > start else end
    return chunks


def _score_chunks_bm25(
    query_tokens: list[str],
    candidates: Sequence[dict[str, Any]],
) -> list[tuple[float, dict[str, Any]]]:
    if not query_tokens or not candidates:
        return []

    n_docs = len(candidates)
    avg_dl = sum(c["token_count"] for c in candidates) / max(1, n_docs)
    df: Counter[str] = Counter()
    unique_query = set(query_tokens)
    for term in unique_query:
        for cand in candidates:
            if term in cand["keywords"]:
                df[term] += 1

    k1 = 1.2
    b = 0.75
    scored: list[tuple[float, dict[str, Any]]] = []
    for cand in candidates:
        dl = max(1, cand["token_count"])
        keywords: dict[str, int] = cand["keywords"]
        title_tokens = cand["title_tokens"]
        score = 0.0
        for term in query_tokens:
            tf = keywords.get(term, 0)
            if tf <= 0 and term not in title_tokens:
                continue
            doc_freq = df.get(term, 0)
            idf = math.log(1.0 + (n_docs - doc_freq + 0.5) / (doc_freq + 0.5))
            if tf > 0:
                denom = tf + k1 * (1.0 - b + b * (dl / max(1.0, avg_dl)))
                score += idf * ((tf * (k1 + 1.0)) / denom)
            if term in title_tokens:
                score += idf * 0.5
        if score > 0.0:
            scored.append((score, cand))

    scored.sort(key=lambda pair: (-pair[0], pair[1]["source_key"], pair[1]["chunk_index"]))
    return scored


class RagService:
    """Versioned personal knowledge ingestion and lexical retrieval service."""

    def __init__(
        self,
        *,
        database_manager: DatabaseManager | None = None,
        chunk_size: int = 800,
        chunk_overlap: int = 120,
    ) -> None:
        self._db = database_manager
        self.chunk_size = chunk_size
        self.chunk_overlap = chunk_overlap
        self.max_memory_documents = 200
        # Bounded in-memory fallback corpus when PostgreSQL persistence is disabled
        self._memory_docs: OrderedDict[str, KnowledgeDocumentSummary] = OrderedDict()
        self._memory_chunks: dict[str, list[dict[str, Any]]] = {}

    @property
    def _use_db(self) -> bool:
        if self._db is None or not self._db.enabled:
            return False
        status = self._db.ensure_connected()
        if not status.connected:
            raise DatabaseUnavailableError(
                f"PostgreSQL unavailable ({status.last_error or status.status})"
            )
        return True

    def uses_database(self) -> bool:
        return (
            self._db is not None
            and self._db.enabled
            and self._db.ensure_connected().connected
        )

    def ingest_document(self, doc_input: KnowledgeDocumentInput) -> IngestDocumentResult:
        """Ingest or version a curated personal document without duplicating unchanged content."""
        content_hash = compute_content_hash(doc_input.content)
        chunks = chunk_document_text(
            doc_input.content,
            chunk_size=self.chunk_size,
            chunk_overlap=self.chunk_overlap,
        )
        if not chunks:
            raise ValueError("Document produced zero non-empty text chunks")

        if self._use_db:
            return self._ingest_db(doc_input, content_hash, chunks)
        return self._ingest_memory(doc_input, content_hash, chunks)

    def _ingest_db(
        self,
        doc_input: KnowledgeDocumentInput,
        content_hash: str,
        chunks: list[str],
    ) -> IngestDocumentResult:
        assert self._db is not None
        with self._db.session() as session:
            existing_latest = session.scalar(
                select(KnowledgeDocumentRecord)
                .where(KnowledgeDocumentRecord.source_key == doc_input.source_key)
                .order_by(KnowledgeDocumentRecord.version.desc())
            )
            if existing_latest is not None:
                if existing_latest.content_hash == content_hash and existing_latest.is_active:
                    chunk_count = int(
                        session.scalar(
                            select(func.count(KnowledgeChunkRecord.id)).where(
                                KnowledgeChunkRecord.document_id == existing_latest.id
                            )
                        )
                        or 0
                    )
                    return IngestDocumentResult(
                        document_id=existing_latest.id,
                        source_key=existing_latest.source_key,
                        title=existing_latest.title,
                        doc_type=existing_latest.doc_type,  # type: ignore[arg-type]
                        version=existing_latest.version,
                        content_hash=existing_latest.content_hash,
                        chunk_count=chunk_count,
                        status="duplicate_skipped",
                        created_at=existing_latest.created_at,
                    )
                existing_latest.is_active = False
                next_version = existing_latest.version + 1
                ingest_status = "new_version"
            else:
                next_version = 1
                ingest_status = "created"

            doc_record = KnowledgeDocumentRecord(
                source_key=doc_input.source_key,
                title=doc_input.title.strip(),
                doc_type=doc_input.doc_type,
                version=next_version,
                content_hash=content_hash,
                raw_content=doc_input.content,
                metadata_json=dict(doc_input.metadata),
                is_active=True,
            )
            session.add(doc_record)
            session.flush()

            for idx, chunk_text_val in enumerate(chunks):
                tokens = tokenize_text(chunk_text_val)
                counts = dict(Counter(tokens))
                session.add(
                    KnowledgeChunkRecord(
                        document_id=doc_record.id,
                        chunk_index=idx,
                        content=chunk_text_val,
                        token_estimate=max(1, len(chunk_text_val) // 4),
                        keywords_json=counts,
                        metadata_json={
                            "source_key": doc_record.source_key,
                            "version": next_version,
                            "doc_type": doc_record.doc_type,
                        },
                    )
                )
            session.flush()
            return IngestDocumentResult(
                document_id=doc_record.id,
                source_key=doc_record.source_key,
                title=doc_record.title,
                doc_type=doc_record.doc_type,  # type: ignore[arg-type]
                version=doc_record.version,
                content_hash=doc_record.content_hash,
                chunk_count=len(chunks),
                status=ingest_status,  # type: ignore[arg-type]
                created_at=doc_record.created_at,
            )

    def _ingest_memory(
        self,
        doc_input: KnowledgeDocumentInput,
        content_hash: str,
        chunks: list[str],
    ) -> IngestDocumentResult:
        now = datetime.now(timezone.utc)
        existing = self._memory_docs.get(doc_input.source_key)
        if existing is not None:
            if existing.content_hash == content_hash:
                return IngestDocumentResult(
                    document_id=existing.id,
                    source_key=existing.source_key,
                    title=existing.title,
                    doc_type=existing.doc_type,
                    version=existing.version,
                    content_hash=existing.content_hash,
                    chunk_count=existing.chunk_count,
                    status="duplicate_skipped",
                    created_at=existing.created_at,
                )
            next_version = existing.version + 1
            status_val: Any = "new_version"
        else:
            next_version = 1
            status_val = "created"

        doc_id = str(uuid.uuid4())
        summary = KnowledgeDocumentSummary(
            id=doc_id,
            source_key=doc_input.source_key,
            title=doc_input.title.strip(),
            doc_type=doc_input.doc_type,
            version=next_version,
            content_hash=content_hash,
            chunk_count=len(chunks),
            is_active=True,
            metadata=dict(doc_input.metadata),
            created_at=now,
            updated_at=now,
        )
        self._memory_docs[doc_input.source_key] = summary
        self._memory_docs.move_to_end(doc_input.source_key)
        self._memory_chunks[doc_input.source_key] = [
            {
                "document_id": doc_id,
                "source_key": doc_input.source_key,
                "title": summary.title,
                "version": next_version,
                "doc_type": doc_input.doc_type,
                "chunk_index": idx,
                "content": chunk_val,
                "keywords": dict(Counter(tokenize_text(chunk_val))),
                "title_tokens": set(tokenize_text(summary.title)),
                "token_count": max(1, len(tokenize_text(chunk_val))),
            }
            for idx, chunk_val in enumerate(chunks)
        ]
        while len(self._memory_docs) > self.max_memory_documents:
            evicted_key, _ = self._memory_docs.popitem(last=False)
            self._memory_chunks.pop(evicted_key, None)
        return IngestDocumentResult(
            document_id=doc_id,
            source_key=summary.source_key,
            title=summary.title,
            doc_type=summary.doc_type,
            version=next_version,
            content_hash=content_hash,
            chunk_count=len(chunks),
            status=status_val,
            created_at=now,
        )

    def list_documents(
        self,
        *,
        doc_type: KnowledgeDocType | None = None,
        limit: int = 50,
        offset: int = 0,
    ) -> tuple[list[KnowledgeDocumentSummary], int]:
        """List active versioned documents cleanly with bounded pagination."""
        if self._use_db:
            with self._db.session() as session:
                chunk_count_subq = (
                    select(func.count(KnowledgeChunkRecord.id))
                    .where(KnowledgeChunkRecord.document_id == KnowledgeDocumentRecord.id)
                    .scalar_subquery()
                )
                stmt = select(
                    KnowledgeDocumentRecord,
                    chunk_count_subq.label("chunk_count"),
                ).where(KnowledgeDocumentRecord.is_active.is_(True))
                count_stmt = select(func.count(KnowledgeDocumentRecord.id)).where(
                    KnowledgeDocumentRecord.is_active.is_(True)
                )
                if doc_type is not None:
                    stmt = stmt.where(KnowledgeDocumentRecord.doc_type == doc_type)
                    count_stmt = count_stmt.where(
                        KnowledgeDocumentRecord.doc_type == doc_type
                    )
                total = int(session.scalar(count_stmt) or 0)
                rows = session.execute(
                    stmt.order_by(KnowledgeDocumentRecord.updated_at.desc())
                    .limit(limit)
                    .offset(offset)
                ).all()
                items = [
                    KnowledgeDocumentSummary(
                        id=d.id,
                        source_key=d.source_key,
                        title=d.title,
                        doc_type=d.doc_type,  # type: ignore[arg-type]
                        version=d.version,
                        content_hash=d.content_hash,
                        chunk_count=int(chunk_cnt or 0),
                        is_active=d.is_active,
                        metadata=dict(d.metadata_json or {}),
                        created_at=d.created_at,
                        updated_at=d.updated_at,
                    )
                    for d, chunk_cnt in rows
                ]
                return items, total

        docs = [
            d
            for d in self._memory_docs.values()
            if doc_type is None or d.doc_type == doc_type
        ]
        docs.sort(key=lambda d: d.updated_at, reverse=True)
        return docs[offset : offset + limit], len(docs)

    def retrieve(
        self,
        query: str,
        *,
        doc_types: Sequence[KnowledgeDocType] | None = None,
        top_k: int = 5,
    ) -> list[CitedKnowledgeSource]:
        """Retrieve relevant cited source chunks using deterministic BM25 scoring."""
        query_tokens = tokenize_text(query)
        if not query_tokens or top_k <= 0:
            return []

        candidates: list[dict[str, Any]] = []
        if self._use_db:
            # P2-11: score the whole active corpus. Phase 1 streams only the light
            # per-chunk keyword counts (no text) so memory stays small; phase 2 loads
            # the text of the top-k winners only.
            with self._db.session() as session:
                stmt = (
                    select(
                        KnowledgeChunkRecord.id,
                        KnowledgeChunkRecord.chunk_index,
                        KnowledgeChunkRecord.keywords_json,
                        KnowledgeDocumentRecord.id,
                        KnowledgeDocumentRecord.source_key,
                        KnowledgeDocumentRecord.title,
                        KnowledgeDocumentRecord.version,
                        KnowledgeDocumentRecord.doc_type,
                    )
                    .join(
                        KnowledgeDocumentRecord,
                        KnowledgeChunkRecord.document_id == KnowledgeDocumentRecord.id,
                    )
                    .where(KnowledgeDocumentRecord.is_active.is_(True))
                )
                if doc_types:
                    stmt = stmt.where(
                        KnowledgeDocumentRecord.doc_type.in_(list(doc_types))
                    )
                title_cache: dict[str, set[str]] = {}
                for row in session.execute(stmt.execution_options(yield_per=2000)):
                    (chunk_id, chunk_index, kw_json, doc_id, source_key, title, version, doc_type) = row
                    kw = dict(kw_json or {})
                    if doc_id not in title_cache:
                        title_cache[doc_id] = set(tokenize_text(title))
                    candidates.append(
                        {
                            "chunk_id": chunk_id,
                            "document_id": doc_id,
                            "source_key": source_key,
                            "title": title,
                            "version": version,
                            "doc_type": doc_type,
                            "chunk_index": chunk_index,
                            "content": None,
                            "keywords": kw,
                            "title_tokens": title_cache[doc_id],
                            "token_count": max(1, sum(kw.values())),
                        }
                    )
                top = _score_chunks_bm25(query_tokens, candidates)[:top_k]
                if top:
                    ids = [item["chunk_id"] for _, item in top]
                    texts = dict(
                        session.execute(
                            select(KnowledgeChunkRecord.id, KnowledgeChunkRecord.content).where(
                                KnowledgeChunkRecord.id.in_(ids)
                            )
                        ).all()
                    )
                    for _, item in top:
                        item["content"] = texts.get(item["chunk_id"], "")
            return [
                CitedKnowledgeSource(
                    document_id=item["document_id"],
                    source_key=item["source_key"],
                    title=item["title"],
                    version=item["version"],
                    doc_type=item["doc_type"],
                    chunk_index=item["chunk_index"],
                    excerpt=item["content"] or "",
                    score=round(score, 4),
                )
                for score, item in top
            ]
        else:
            for chunk_list in self._memory_chunks.values():
                for c in chunk_list:
                    if doc_types and c["doc_type"] not in doc_types:
                        continue
                    candidates.append(c)

        scored = _score_chunks_bm25(query_tokens, candidates)[:top_k]
        return [
            CitedKnowledgeSource(
                document_id=item["document_id"],
                source_key=item["source_key"],
                title=item["title"],
                version=item["version"],
                doc_type=item["doc_type"],
                chunk_index=item["chunk_index"],
                excerpt=item["content"],
                score=round(score, 4),
            )
            for score, item in scored
        ]
