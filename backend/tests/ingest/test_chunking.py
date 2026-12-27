from __future__ import annotations

from ingest.chunking import (
    CHUNK_MAX_TOKENS,
    build_tokenizer,
    chunk_markdown,
)

FILING_METADATA = {
    "ticker": "RELIANCE",
    "company_name": "Reliance Industries Ltd.",
    "document_type": "quarterly_results",
    "financial_year": "Q1FY2025",
    "industry": "Energy",
    "source": "NSE",
    "filing_date": "2024-07-19",
}

SAMPLE_MARKDOWN = """<!-- page: 1 -->

## Financial Results
Reliance Industries Ltd. reported standalone revenue of ₹2,35,000 crore for Q1FY2025.
Growth was driven by strong consumer demand in retail and steady digital services growth.

<!-- page: 2 -->

## Segment Performance
The following table shows gross revenue by segment for the quarter ended June 30, 2024:

| Segment | Q1FY2025 (₹ Cr) | Q1FY2024 (₹ Cr) |
| --- | --- | --- |
| Oil to Chemicals (O2C) | 1,57,109 | 1,52,714 |
| Oil and Gas | 6,179 | 4,632 |
| Retail | 75,615 | 69,948 |
| Digital Services (Jio) | 34,547 | 30,640 |

Operating profit margin remained resilient at 17.8% across segments.
"""


def test_build_tokenizer_counts_tokens() -> None:
    tokenizer = build_tokenizer()
    count = tokenizer.count_tokens("Hello world from EquityLens financial chunker")
    assert count > 0
    assert count < 20


def test_chunk_markdown_extracts_pages_and_headings_with_context_prefix() -> None:
    records = chunk_markdown(SAMPLE_MARKDOWN, FILING_METADATA)
    assert len(records) >= 2

    chunk_p1 = records[0]
    assert chunk_p1.page == "1"
    assert chunk_p1.section == "Financial Results"
    assert chunk_p1.text.startswith("[RELIANCE | Q1FY2025 | quarterly_results | Financial Results]\n")
    assert "₹2,35,000 crore" in chunk_p1.text
    assert not chunk_p1.chunk_metadata["raw_text"].startswith("[RELIANCE")

    chunk_p2 = records[1]
    assert chunk_p2.page == "2"
    assert chunk_p2.section == "Segment Performance"
    assert "| Segment | Q1FY2025 (₹ Cr) | Q1FY2024 (₹ Cr) |" in chunk_p2.text


def test_chunk_markdown_enriches_metadata() -> None:
    records = chunk_markdown(SAMPLE_MARKDOWN, FILING_METADATA)
    assert records
    meta = records[0].chunk_metadata

    assert meta["ticker"] == "RELIANCE"
    assert meta["company_name"] == "Reliance Industries Ltd."
    assert meta["document_type"] == "quarterly_results"
    assert meta["financial_year"] == "Q1FY2025"
    assert meta["industry"] == "Energy"
    assert meta["source"] == "NSE"
    assert meta["filing_date"] == "2024-07-19"
    assert meta["chunk_kind"] == "narrative"


def test_chunk_markdown_respects_token_limit() -> None:
    repeated_paras = "\n\n".join(
        f"Paragraph {i}: The Indian economic landscape demonstrates resilience with capital expenditures increasing."
        for i in range(100)
    )
    large_md = f"<!-- page: 1 -->\n\n## Overview\n{repeated_paras}"
    records = chunk_markdown(large_md, FILING_METADATA)

    assert len(records) > 1
    assert all(r.token_count <= CHUNK_MAX_TOKENS for r in records)


def test_chunk_markdown_repeats_table_headers_on_split() -> None:
    header = "| Line Item | FY2025 (₹ Cr) | FY2024 (₹ Cr) |\n| --- | --- | --- |"
    rows = "\n".join(
        f"| Operating Expense Category Number {i} Detailed Description | {1000 + i} | {900 + i} |"
        for i in range(60)
    )
    large_table_md = f"<!-- page: 5 -->\n\n## Consolidated P&L\n{header}\n{rows}"
    records = chunk_markdown(large_table_md, FILING_METADATA)

    assert len(records) > 1
    assert all(r.token_count <= CHUNK_MAX_TOKENS for r in records)
    for r in records:
        assert r.chunk_metadata["chunk_kind"] == "table"
        assert "| Line Item | FY2025 (₹ Cr) | FY2024 (₹ Cr) |" in r.text
        assert "| --- | --- | --- |" in r.text


def test_chunk_markdown_splits_oversized_single_line() -> None:
    huge_line = " ".join(f"tokenword{i}" for i in range(700))
    md = f"<!-- page: 1 -->\n\n## Notes\n{huge_line}"
    records = chunk_markdown(md, FILING_METADATA)

    assert len(records) > 1
    assert all(r.token_count <= CHUNK_MAX_TOKENS for r in records)


def test_chunk_markdown_carries_section_across_pages() -> None:
    md = (
        "<!-- page: 1 -->\n\n## Risk Factors\n"
        + " ".join(["Supply chain volatility affects margins."] * 10)
        + "\n\n<!-- page: 2 -->\n\n"
        + " ".join(["Currency fluctuations also impact export realizations."] * 10)
    )
    records = chunk_markdown(md, FILING_METADATA)
    assert len(records) == 2
    assert records[0].page == "1"
    assert records[0].section == "Risk Factors"
    assert records[1].page == "2"
    assert records[1].section == "Risk Factors"


def test_chunk_markdown_empty_returns_empty_list() -> None:
    assert chunk_markdown("", FILING_METADATA) == []
