"""P2-11: DB retrieval scores the whole active corpus, not only the newest 1,000 chunks."""

from __future__ import annotations

from pathlib import Path

from alembic import command
from alembic.config import Config as AlembicConfig

from app.database.session import DatabaseManager
from app.rag.schemas import KnowledgeDocumentInput
from app.rag.service import RagService


def test_oldest_document_is_still_retrievable_beyond_1000_chunks(tmp_path: Path) -> None:
    db_url = f"sqlite:///{(tmp_path / 'rag.db').as_posix()}"
    cfg = AlembicConfig("alembic.ini")
    cfg.set_main_option("sqlalchemy.url", db_url)
    command.upgrade(cfg, "head")
    db = DatabaseManager(enabled=True, database_url=db_url)
    db.connect()
    try:
        rag = RagService(database_manager=db, chunk_size=200, chunk_overlap=20)
        rag.ingest_document(KnowledgeDocumentInput(
            source_key="notes/oldest", title="Funding Arbitrage Notes", doc_type="trading_note",
            content="Quasimodo reversal after a funding flip is the rare setup worth noting.",
        ))
        filler = " ".join(f"routine market commentary line {i} with ordinary words." for i in range(40))
        for n in range(40):  # ~40 docs x ~10 chunks: well past the old 1,000-chunk cap
            rag.ingest_document(KnowledgeDocumentInput(
                source_key=f"notes/filler-{n}", title=f"Daily log {n}", doc_type="trading_note",
                content=filler * 2,
            ))
        with db.session() as s:
            from sqlalchemy import func, select

            from app.database.models import KnowledgeChunkRecord

            assert s.scalar(select(func.count()).select_from(KnowledgeChunkRecord)) > 1000

        hits = rag.retrieve("quasimodo funding flip", top_k=3)
        assert hits and hits[0].source_key == "notes/oldest"
        assert "Quasimodo" in hits[0].excerpt
        assert rag.retrieve("quasimodo", top_k=3, doc_types=["research"]) == []
    finally:
        db.dispose() if hasattr(db, "dispose") else None
