"""Chunk corporate filings from source_documents, embed chunks, and store in document_chunks."""

from __future__ import annotations

import argparse
from dataclasses import dataclass

from sqlalchemy import create_engine, delete, func, select
from sqlalchemy.orm import Session

from app.config import settings
from app.database.models import DocumentChunk, DocumentTable, MessageCitation, SourceDocument
from ingest.chunking import CHUNK_MAX_TOKENS, ChunkRecord, chunk_markdown
from ingest.embeddings import EMBED_BATCH_SIZE, embed_texts


@dataclass(frozen=True, slots=True)
class IngestCounts:
    processed: int = 0
    skipped: int = 0
    failed: int = 0
    chunks_written: int = 0


def _get_engine():
    return create_engine(
        settings.sqlalchemy_database_url,
        connect_args={"prepare_threshold": None},
    )


def _doc_ident(document: SourceDocument) -> str:
    doc_type = getattr(document.document_type, "value", document.document_type)
    return (
        document.accession_number
        or f"{document.ticker} {document.financial_year or ''} {doc_type or ''}".strip()
    )


def _filing_metadata(document: SourceDocument) -> dict:
    doc_type = getattr(document.document_type, "value", document.document_type)
    return {
        "ticker": document.ticker,
        "company_name": document.company_name,
        "document_type": doc_type,
        "financial_year": document.financial_year,
        "industry": document.industry,
        "source": document.source,
        "filing_date": document.filing_date.isoformat() if document.filing_date else None,
        "cik": document.cik,
        "form": document.form,
        "report_date": document.report_date.isoformat() if document.report_date else None,
        "fiscal_year": document.fiscal_year,
        "accession_number": document.accession_number,
        "primary_document": document.primary_document,
        "source_url": document.source_url,
    }


def _document_has_chunks(session: Session, document_id) -> bool:
    count = session.scalar(
        select(func.count())
        .select_from(DocumentChunk)
        .where(DocumentChunk.document_id == document_id)
    )
    return bool(count)


def _embedded_document_ids(session: Session) -> set:
    return set(session.scalars(select(DocumentChunk.document_id).distinct()).all())


def _delete_chunks(session: Session, document_id) -> None:
    chunk_ids = select(DocumentChunk.id).where(DocumentChunk.document_id == document_id)
    session.execute(
        delete(MessageCitation).where(MessageCitation.chunk_id.in_(chunk_ids))
    )
    session.execute(
        delete(DocumentChunk).where(DocumentChunk.document_id == document_id)
    )
    session.execute(
        delete(DocumentTable).where(DocumentTable.document_id == document_id)
    )


def _document_tables_from_records(
    document_id,
    records: list[ChunkRecord],
) -> list[DocumentTable]:
    tables_by_index: dict[int, DocumentTable] = {}
    for record in records:
        metadata = record.chunk_metadata
        if metadata.get("chunk_kind") != "table_row":
            continue
        table_data = metadata.get("table")
        table_index = metadata.get("table_index")
        if not isinstance(table_data, dict) or not isinstance(table_index, int):
            continue
        if table_index in tables_by_index:
            continue
        tables_by_index[table_index] = DocumentTable(
            document_id=document_id,
            table_index=table_index,
            title=table_data.get("title"),
            units=table_data.get("units"),
            markdown=table_data["markdown"],
            table_data=table_data,
            source_html_hash=table_data["source_html_hash"],
        )
    return list(tables_by_index.values())


def ingest_document(
    session: Session,
    document: SourceDocument,
    *,
    max_chunks: int | None = None,
    dry_run: bool = False,
    skip_existing: bool = True,
    force: bool = False,
    check_existing: bool = True,
) -> int:
    doc_ident = _doc_ident(document)

    if force and not dry_run:
        _delete_chunks(session, document.id)
    elif check_existing and skip_existing and _document_has_chunks(session, document.id):
        print(f"Skipping existing chunks for {doc_ident}")
        return 0

    print(f"Chunking {doc_ident} from database markdown_content...")
    records = chunk_markdown(
        document.markdown_content or "",
        _filing_metadata(document),
        max_chunks=max_chunks,
    )

    if not records:
        print(f"No chunks produced for {doc_ident}")
        return 0

    max_tokens = max(record.token_count for record in records)
    print(
        f"  {len(records)} chunk(s), max_tokens={max_tokens}, "
        f"limit={CHUNK_MAX_TOKENS}"
    )

    if dry_run:
        sample = records[0]
        print(f"  sample section={sample.section!r} page={sample.page!r}")
        print(f"  sample preview={sample.text[:120]!r}")
        return len(records)

    texts = [record.text for record in records]
    print(f"  Embedding {len(texts)} chunk(s) (batch_size={EMBED_BATCH_SIZE})...")
    vectors = embed_texts(texts)

    document_tables = _document_tables_from_records(document.id, records)
    if document_tables:
        session.add_all(document_tables)
        session.flush()
    table_ids_by_index = {table.table_index: str(table.id) for table in document_tables}

    chunk_rows: list[DocumentChunk] = []
    for record, embedding in zip(records, vectors, strict=True):
        metadata = dict(record.chunk_metadata)
        table_index = metadata.get("table_index")
        if isinstance(table_index, int) and table_index in table_ids_by_index:
            metadata["table_id"] = table_ids_by_index[table_index]
        chunk_rows.append(
            DocumentChunk(
                document_id=document.id,
                chunk_index=record.chunk_index,
                page=record.page,
                section=record.section,
                text=record.text,
                embedding=embedding,
                token_count=record.token_count,
                chunk_metadata=metadata,
            )
        )

    session.add_all(chunk_rows)
    session.commit()
    print(f"  Wrote {len(records)} chunk(s) for {doc_ident}")
    return len(records)


def _ingest_document_ids(
    doc_rows: list[tuple],
    *,
    max_chunks: int | None = None,
    dry_run: bool = False,
    skip_existing: bool = True,
    force: bool = False,
) -> IngestCounts:
    """Process each document in its own short-lived DB session with error isolation."""
    engine = _get_engine()
    counts = IngestCounts()

    with Session(engine) as session:
        existing_ids = _embedded_document_ids(session) if (skip_existing and not force) else set()

    for doc_id, ticker, fy, doc_type in doc_rows:
        doc_type_str = getattr(doc_type, "value", doc_type)
        ident = f"{ticker} {fy or ''} {doc_type_str or ''}".strip()
        if not dry_run and not force and skip_existing and doc_id in existing_ids:
            print(f"Skipping existing chunks for {ident}")
            counts = IngestCounts(
                processed=counts.processed,
                skipped=counts.skipped + 1,
                failed=counts.failed,
                chunks_written=counts.chunks_written,
            )
            continue

        with Session(engine) as session:
            try:
                document = session.get(SourceDocument, doc_id)
                if document is None:
                    continue
                written = ingest_document(
                    session,
                    document,
                    max_chunks=max_chunks,
                    dry_run=dry_run,
                    skip_existing=skip_existing,
                    force=force,
                    check_existing=False,
                )
                counts = IngestCounts(
                    processed=counts.processed + 1,
                    skipped=counts.skipped,
                    failed=counts.failed,
                    chunks_written=counts.chunks_written + written,
                )
            except Exception as exc:
                session.rollback()
                print(f"  [ERROR] Failed to ingest {ident}: {exc}")
                counts = IngestCounts(
                    processed=counts.processed,
                    skipped=counts.skipped,
                    failed=counts.failed + 1,
                    chunks_written=counts.chunks_written,
                )

    return counts


def ingest_ticker(
    ticker: str,
    *,
    max_chunks: int | None = None,
    dry_run: bool = False,
    skip_existing: bool = True,
    force: bool = False,
) -> IngestCounts:
    engine = _get_engine()
    with Session(engine) as session:
        doc_rows = session.execute(
            select(
                SourceDocument.id,
                SourceDocument.ticker,
                SourceDocument.financial_year,
                SourceDocument.document_type,
            )
            .where(SourceDocument.ticker == ticker.upper())
            .order_by(SourceDocument.financial_year, SourceDocument.document_type)
        ).all()

    if not doc_rows:
        print(f"No documents found for ticker {ticker}")
        return IngestCounts()

    return _ingest_document_ids(
        doc_rows,
        max_chunks=max_chunks,
        dry_run=dry_run,
        skip_existing=skip_existing,
        force=force,
    )


def ingest_all(
    *,
    max_chunks: int | None = None,
    dry_run: bool = False,
    skip_existing: bool = True,
    force: bool = False,
) -> IngestCounts:
    engine = _get_engine()
    with Session(engine) as session:
        doc_rows = session.execute(
            select(
                SourceDocument.id,
                SourceDocument.ticker,
                SourceDocument.financial_year,
                SourceDocument.document_type,
            ).order_by(
                SourceDocument.ticker,
                SourceDocument.financial_year,
                SourceDocument.document_type,
            )
        ).all()

    return _ingest_document_ids(
        doc_rows,
        max_chunks=max_chunks,
        dry_run=dry_run,
        skip_existing=skip_existing,
        force=force,
    )


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    target = parser.add_mutually_exclusive_group(required=True)
    target.add_argument("--ticker", help="Process filings for a specific company ticker")
    target.add_argument("--all", action="store_true", help="Process all source_documents")
    parser.add_argument(
        "--max-chunks",
        type=int,
        default=None,
        help="Cap chunks per document (use 1 for smoke test)",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Chunk only; no embeddings or database writes",
    )
    parser.add_argument(
        "--skip-existing",
        action=argparse.BooleanOptionalAction,
        default=True,
        help="Skip documents that already have chunks (default: true)",
    )
    parser.add_argument(
        "--force",
        action="store_true",
        help="Delete existing chunks for target document(s) before re-ingesting",
    )
    return parser


def main() -> None:
    parser = _build_parser()
    args = parser.parse_args()

    if args.all:
        result = ingest_all(
            max_chunks=args.max_chunks,
            dry_run=args.dry_run,
            skip_existing=args.skip_existing,
            force=args.force,
        )
    else:
        result = ingest_ticker(
            args.ticker,
            max_chunks=args.max_chunks,
            dry_run=args.dry_run,
            skip_existing=args.skip_existing,
            force=args.force,
        )

    print(
        "Done: "
        f"{result.processed} document(s) processed, "
        f"{result.skipped} skipped, "
        f"{result.failed} failed, "
        f"{result.chunks_written} chunk(s) written"
    )


if __name__ == "__main__":
    main()

#uv run python -m ingest.chunk_and_embed --all