from __future__ import annotations

from unittest.mock import MagicMock, patch

from app.retrieval.keywords import FtsKeywordExtraction, extract_fts_keywords
from app.retrieval.types import SearchFilters

LONG_NVDA_QUERY = (
    "How did NVIDIA describe demand drivers and customer concentration "
    "for its Data Center business?"
)

LONG_NEUTRAL_QUERY = (
    "What did management say about operating margins and cost structure "
    "across recent fiscal years?"
)


def _mock_parse_response(terms: list[str]) -> MagicMock:
    response = MagicMock()
    response.parsed = FtsKeywordExtraction(terms=terms)
    return response


@patch("app.retrieval.keywords._client")
def test_extract_fts_keywords_returns_llm_terms(mock_client: MagicMock) -> None:
    mock_client.return_value.models.generate_content.return_value = _mock_parse_response(
        ["cloud revenue", "demand", "customer concentration"]
    )

    query = "How did Tata Consultancy Services describe demand drivers and customer concentration for its cloud business?"
    result = extract_fts_keywords(query, filters=SearchFilters(ticker="TCS"))

    words = result.split()
    assert len(words) <= 5
    assert "demand" in result.casefold()
    assert "cloud" in result.casefold()
    assert "tata" not in result.casefold()
    call_kwargs = mock_client.return_value.models.generate_content.call_args.kwargs
    user_message = call_kwargs["contents"]
    assert "Ticker filters: TCS" in user_message
    assert query in user_message


@patch("app.retrieval.keywords._client")
def test_extract_fts_keywords_fast_path_skips_llm(mock_client: MagicMock) -> None:
    short_query = "Azure AI cloud capacity"

    result = extract_fts_keywords(short_query)

    assert result == short_query
    mock_client.return_value.models.generate_content.assert_not_called()


@patch("app.retrieval.keywords._client")
def test_extract_fts_keywords_clamps_to_max_terms(mock_client: MagicMock) -> None:
    mock_client.return_value.models.generate_content.return_value = _mock_parse_response(
        ["one", "two", "three", "four", "five", "six"]
    )

    result = extract_fts_keywords(LONG_NEUTRAL_QUERY)

    assert result == "one two three four five"


@patch("app.retrieval.keywords._client")
def test_extract_fts_keywords_dedupes_terms(mock_client: MagicMock) -> None:
    mock_client.return_value.models.generate_content.return_value = _mock_parse_response(
        ["Azure", "azure", "AI", "cloud"]
    )

    result = extract_fts_keywords(LONG_NEUTRAL_QUERY)

    assert result == "Azure AI cloud"


@patch("app.retrieval.keywords._client")
def test_extract_fts_keywords_falls_back_when_llm_raises(mock_client: MagicMock) -> None:
    mock_client.return_value.models.generate_content.side_effect = RuntimeError("api down")

    result = extract_fts_keywords(LONG_NVDA_QUERY)

    assert "NVIDIA" in result
    assert "demand" in result.casefold()
    assert len(result.split()) <= 5
    assert "how" not in result.casefold().split()


@patch("app.retrieval.keywords._client")
def test_extract_fts_keywords_falls_back_when_too_few_terms(mock_client: MagicMock) -> None:
    mock_client.return_value.models.generate_content.return_value = _mock_parse_response(
        ["Azure"]
    )

    result = extract_fts_keywords(LONG_NVDA_QUERY)

    assert len(result.split()) >= 3


@patch("app.retrieval.keywords._client")
def test_extract_fts_keywords_falls_back_when_parse_is_none(mock_client: MagicMock) -> None:
    response = MagicMock()
    response.parsed = None
    mock_client.return_value.models.generate_content.return_value = response

    result = extract_fts_keywords(LONG_NVDA_QUERY)

    assert result
    assert "how" not in result.casefold().split()


@patch("app.retrieval.keywords._client")
def test_extract_fts_keywords_strips_indian_company_and_doc_type_when_filtered(
    mock_client: MagicMock,
) -> None:
    mock_client.return_value.models.generate_content.side_effect = RuntimeError("offline")
    query = "In Tata Consultancy Services quarterly results what was EBITDA margin and attrition?"
    result = extract_fts_keywords(
        query,
        filters=SearchFilters(ticker="TCS", document_types=["quarterly_results"]),
    )

    lowered = result.casefold()
    assert "tata" not in lowered
    assert "consultancy" not in lowered
    assert "services" not in lowered
    assert "quarterly" not in lowered
    assert "ebitda" in lowered
    assert "margin" in lowered
