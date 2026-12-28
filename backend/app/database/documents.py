"""Chunk and source-document lookups for retrieval and agent tools."""

from __future__ import annotations

from uuid import UUID

from sqlalchemy import select, tuple_
from sqlalchemy.orm import Session, joinedload

from app.database.models import DocumentChunk, SourceDocument


def get_chunks_by_ids(
    session: Session,
    chunk_ids: list[UUID],
) -> dict[UUID, DocumentChunk]:
    if not chunk_ids:
        return {}

    rows = session.scalars(
        select(DocumentChunk)
        .options(joinedload(DocumentChunk.document))
        .where(DocumentChunk.id.in_(chunk_ids))
    ).all()
    return {row.id: row for row in rows}


def get_chunk_with_document(
    session: Session,
    chunk_id: UUID,
) -> tuple[DocumentChunk, SourceDocument] | None:
    chunk = session.scalar(
        select(DocumentChunk)
        .options(joinedload(DocumentChunk.document))
        .where(DocumentChunk.id == chunk_id)
    )
    if chunk is None or chunk.document is None:
        return None
    return chunk, chunk.document


def get_surrounding_chunks(
    session: Session,
    chunk_id: UUID,
    radius: int,
) -> list[DocumentChunk]:
    if radius < 1:
        return []

    anchor = session.scalar(
        select(DocumentChunk).where(DocumentChunk.id == chunk_id)
    )
    if anchor is None:
        return []

    min_index = anchor.chunk_index - radius
    max_index = anchor.chunk_index + radius
    return list(
        session.scalars(
            select(DocumentChunk)
            .where(
                DocumentChunk.document_id == anchor.document_id,
                DocumentChunk.chunk_index >= min_index,
                DocumentChunk.chunk_index <= max_index,
                DocumentChunk.id != chunk_id,
            )
            .order_by(DocumentChunk.chunk_index)
        ).all()
    )


def get_surrounding_chunks_batch(
    session: Session,
    anchors: list[DocumentChunk],
    radius: int,
) -> dict[UUID, list[DocumentChunk]]:
    """Fetch surrounding neighbor chunks for multiple anchors in a single SQL query."""
    if radius < 1 or not anchors:
        return {}

    needed_pairs: set[tuple[UUID, int]] = set()
    anchor_ids = {anchor.id for anchor in anchors}
    for anchor in anchors:
        for offset in range(-radius, radius + 1):
            if offset == 0:
                continue
            target_idx = anchor.chunk_index + offset
            if target_idx >= 0:
                needed_pairs.add((anchor.document_id, target_idx))

    if not needed_pairs:
        return {}

    rows = session.scalars(
        select(DocumentChunk)
        .options(joinedload(DocumentChunk.document))
        .where(
            tuple_(DocumentChunk.document_id, DocumentChunk.chunk_index).in_(
                list(needed_pairs)
            )
        )
        .order_by(DocumentChunk.document_id, DocumentChunk.chunk_index)
    ).all()

    by_doc_idx: dict[tuple[UUID, int], DocumentChunk] = {
        (row.document_id, row.chunk_index): row
        for row in rows
        if row.id not in anchor_ids
    }

    result: dict[UUID, list[DocumentChunk]] = {}
    for anchor in anchors:
        neighbors: list[DocumentChunk] = []
        for offset in range(-radius, radius + 1):
            if offset == 0:
                continue
            neighbor = by_doc_idx.get((anchor.document_id, anchor.chunk_index + offset))
            if neighbor is not None:
                neighbors.append(neighbor)
        result[anchor.id] = neighbors
    return result


def get_chunk_context(
    session: Session,
    chunk_id: UUID,
    radius: int,
) -> list[DocumentChunk] | None:
    anchor = session.scalar(
        select(DocumentChunk)
        .options(joinedload(DocumentChunk.document))
        .where(DocumentChunk.id == chunk_id)
    )
    if anchor is None:
        return None

    min_index = anchor.chunk_index - radius
    max_index = anchor.chunk_index + radius
    return list(
        session.scalars(
            select(DocumentChunk)
            .options(joinedload(DocumentChunk.document))
            .where(
                DocumentChunk.document_id == anchor.document_id,
                DocumentChunk.chunk_index >= min_index,
                DocumentChunk.chunk_index <= max_index,
            )
            .order_by(DocumentChunk.chunk_index)
        ).all()
    )
