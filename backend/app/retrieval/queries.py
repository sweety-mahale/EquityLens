"""pgvector semantic search and Postgres full-text search over document_chunks."""

from __future__ import annotations

import re
from dataclasses import dataclass
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.orm import Session

from app.config import settings
from app.retrieval.types import RankedChunkHit, SearchFilters

_FY_YEAR_RE = re.compile(r"(\d{4})$")
_FTS_TOKEN_RE = re.compile(r"[A-Za-z0-9]+")


@dataclass(frozen=True, slots=True)
class _FilterClause:
    sql: str
    params: dict[str, object]


def _vector_literal(values: list[float]) -> str:
    return "[" + ",".join(str(v) for v in values) + "]"


def _extract_fy_year(fy: str) -> int | None:
    match = _FY_YEAR_RE.search(fy.strip())
    return int(match.group(1)) if match else None


def _build_filters(filters: SearchFilters | None) -> _FilterClause:
    if filters is None:
        return _FilterClause("", {})

    clauses: list[str] = []
    params: dict[str, object] = {}

    # --- Indian-market filters ---

    # Multi-company support: tickers list takes precedence over single ticker
    resolved_tickers: list[str] = []
    if filters.tickers:
        resolved_tickers = [t.upper() for t in filters.tickers]
    elif filters.ticker:
        resolved_tickers = [filters.ticker.upper()]

    if len(resolved_tickers) == 1:
        clauses.append("sd.ticker = :ticker")
        params["ticker"] = resolved_tickers[0]
    elif len(resolved_tickers) > 1:
        clauses.append("sd.ticker = ANY(:tickers)")
        params["tickers"] = resolved_tickers

    # Exact financial year (e.g. "FY2025" or "Q3FY2024")
    if filters.financial_year is not None:
        clauses.append("sd.financial_year = :financial_year")
        params["financial_year"] = filters.financial_year

    # Financial year range — extract 4-digit year so both FY2024 and Q1FY2024 match
    if filters.financial_year_range is not None:
        from_fy, to_fy = filters.financial_year_range
        from_year = _extract_fy_year(from_fy)
        to_year = _extract_fy_year(to_fy)
        if from_year is not None and to_year is not None:
            clauses.append(
                "CAST(substring(sd.financial_year from '(\\d{4})$') AS INTEGER) "
                "BETWEEN :fy_from_year AND :fy_to_year"
            )
            params["fy_from_year"] = from_year
            params["fy_to_year"] = to_year
        else:
            clauses.append("sd.financial_year >= :fy_from AND sd.financial_year <= :fy_to")
            params["fy_from"] = from_fy
            params["fy_to"] = to_fy

    # Document type filter (cast enum to text so ANY(:text[]) works cleanly)
    if filters.document_types:
        clauses.append("sd.document_type::text = ANY(:document_types)")
        params["document_types"] = filters.document_types

    # Industry filter (case-insensitive prefix match)
    if filters.industry is not None:
        clauses.append("sd.industry ILIKE :industry")
        params["industry"] = f"{filters.industry}%"

    # --- Legacy SEC filters (preserved for backward compat) ---
    if filters.fiscal_years:
        clauses.append("sd.fiscal_year = ANY(:fiscal_years)")
        params["fiscal_years"] = filters.fiscal_years

    if filters.form is not None:
        clauses.append("sd.form = :form")
        params["form"] = filters.form

    if not clauses:
        return _FilterClause("", {})

    return _FilterClause(" AND " + " AND ".join(clauses), params)


def _rows_to_hits(rows: list) -> list[RankedChunkHit]:
    return [
        RankedChunkHit(
            chunk_id=UUID(str(row.id)),
            rank=index,
            score=float(row.score) if row.score is not None else None,
        )
        for index, row in enumerate(rows, start=1)
    ]


def _semantic_sql_template(filter_clause: _FilterClause) -> str:
    return f"""
        SELECT dc.id,
               1 - (dc.embedding <=> CAST(:query_vec AS vector)) AS score
        FROM document_chunks dc
        JOIN source_documents sd ON sd.id = dc.document_id
        WHERE dc.embedding IS NOT NULL
        {filter_clause.sql}
        ORDER BY dc.embedding <=> CAST(:query_vec AS vector)
        LIMIT :limit
    """


def _fts_sql_template(fts_config: str, filter_clause: _FilterClause) -> str:
    return f"""
        SELECT dc.id,
               ts_rank_cd(dc.search_vector, query) AS score
        FROM document_chunks dc
        JOIN source_documents sd ON sd.id = dc.document_id,
             plainto_tsquery('{fts_config}', :query_text) query
        WHERE dc.search_vector @@ query
        {filter_clause.sql}
        ORDER BY score DESC
        LIMIT :limit
    """


def _fts_or_sql_template(fts_config: str, filter_clause: _FilterClause) -> str:
    return f"""
        SELECT dc.id,
               ts_rank_cd(dc.search_vector, query) AS score
        FROM document_chunks dc
        JOIN source_documents sd ON sd.id = dc.document_id,
             to_tsquery('{fts_config}', :or_query) query
        WHERE dc.search_vector @@ query
        {filter_clause.sql}
        ORDER BY score DESC
        LIMIT :limit
    """


def _or_tsquery_literal(query_text: str) -> str | None:
    tokens = _FTS_TOKEN_RE.findall(query_text)
    unique = list(dict.fromkeys(tokens))
    if len(unique) < 2:
        return None
    return " | ".join(unique)


def semantic_search(
    session: Session,
    query_vec: list[float],
    *,
    limit: int,
    filters: SearchFilters | None = None,
) -> list[RankedChunkHit]:
    filter_clause = _build_filters(filters)
    sql = _semantic_sql_template(filter_clause)
    params: dict[str, object] = {
        "query_vec": _vector_literal(query_vec),
        "limit": limit,
        **filter_clause.params,
    }
    rows = session.execute(text(sql), params).all()
    return _rows_to_hits(rows)


def full_text_search(
    session: Session,
    query_text: str,
    *,
    limit: int,
    filters: SearchFilters | None = None,
) -> list[RankedChunkHit]:
    fts_config = settings.retrieval_fts_config
    filter_clause = _build_filters(filters)
    sql = _fts_sql_template(fts_config, filter_clause)
    params: dict[str, object] = {
        "query_text": query_text,
        "limit": limit,
        **filter_clause.params,
    }
    rows = list(session.execute(text(sql), params).all())

    # If strict AND (plainto_tsquery) yields few results, backfill with OR query
    if len(rows) < min(limit, 10):
        or_query = _or_tsquery_literal(query_text)
        if or_query is not None:
            seen_ids = {row.id for row in rows}
            or_sql = _fts_or_sql_template(fts_config, filter_clause)
            or_params: dict[str, object] = {
                "or_query": or_query,
                "limit": limit,
                **filter_clause.params,
            }
            for row in session.execute(text(or_sql), or_params).all():
                if row.id not in seen_ids:
                    seen_ids.add(row.id)
                    rows.append(row)
                    if len(rows) >= limit:
                        break

    return _rows_to_hits(rows)


def build_semantic_search_sql(filters: SearchFilters | None = None) -> str:
    """Expose SQL shape for unit tests."""
    return _semantic_sql_template(_build_filters(filters))


def build_full_text_search_sql(filters: SearchFilters | None = None) -> str:
    """Expose SQL shape for unit tests."""
    fts_config = settings.retrieval_fts_config
    return _fts_sql_template(fts_config, _build_filters(filters))
