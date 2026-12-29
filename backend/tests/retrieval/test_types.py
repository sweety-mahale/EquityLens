from __future__ import annotations

from datetime import date
from uuid import UUID

from app.retrieval.types import RetrievedPassage, format_passages_for_agent

CHUNK_ID = UUID("00000000-0000-0000-0000-000000000001")


def _passage(**overrides: object) -> RetrievedPassage:
    defaults = {
        "chunk_id": CHUNK_ID,
        "document_id": UUID("00000000-0000-0000-0000-000000000100"),
        "chunk_index": 3,
        "text": "Digital Services and Retail revenue increased year over year.",
        "page": "24",
        "section": "MD&A",
        "fusion_score": 0.032,
        "ticker": "RELIANCE",
        "company_name": "Reliance Industries Ltd.",
        "document_type": "annual_report",
        "financial_year": "FY2024",
        "filing_date": date(2024, 7, 19),
        "neighbors": [],
    }
    defaults.update(overrides)
    return RetrievedPassage(**defaults)  # type: ignore[arg-type]


def test_format_passages_for_agent_includes_metadata_and_chunk_id() -> None:
    output = format_passages_for_agent([_passage()])
    assert "RELIANCE annual_report FY2024 p.24 (MD&A)" in output
    assert str(CHUNK_ID) in output
    assert "Digital Services and Retail revenue" in output


def test_format_passages_for_agent_empty() -> None:
    assert format_passages_for_agent([]) == "No matching passages found in the corporate filing corpus."
