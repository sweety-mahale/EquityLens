"""Gemini query embedding for live retrieval."""

from __future__ import annotations

import random
import time
from functools import lru_cache

from google import genai
from google.genai import types

from app.config import settings

_TRANSIENT_STATUS_CODES = {429, 500, 502, 503, 504}


@lru_cache(maxsize=1)
def _client() -> genai.Client:
    """Return a cached Gemini client for query embeddings."""
    return genai.Client(api_key=settings.gemini_api_key)


def _is_retryable_error(exc: Exception) -> bool:
    status_code = getattr(exc, "status_code", None)
    if status_code in _TRANSIENT_STATUS_CODES:
        return True
    if isinstance(exc, (TimeoutError, ConnectionError, OSError)):
        return True
    msg = str(exc).upper()
    return any(
        token in msg
        for token in ("429", "RESOURCE_EXHAUSTED", "500", "502", "503", "504", "UNAVAILABLE", "TIMEOUT")
    )


def embed_query(text: str) -> list[float]:
    """Embed a search query using RETRIEVAL_QUERY task type."""
    client = _client()
    expected_dims = settings.gemini_embedding_dimensions

    max_retries = 5
    delay = 1.0
    response = None

    for attempt in range(max_retries):
        try:
            response = client.models.embed_content(
                model=settings.gemini_embedding_model,
                contents=text,
                config=types.EmbedContentConfig(
                    task_type="RETRIEVAL_QUERY",
                    output_dimensionality=expected_dims,
                ),
            )
            break
        except Exception as exc:
            if _is_retryable_error(exc) and attempt < max_retries - 1:
                time.sleep(delay + random.uniform(0.0, 0.3))
                delay *= 2.0
            else:
                raise

    if not response or not response.embeddings:
        raise ValueError("No embeddings returned by Gemini API")

    embedding = response.embeddings[0].values
    if len(embedding) != expected_dims:
        raise ValueError(
            f"Expected embedding dimension {expected_dims}, got {len(embedding)}"
        )
    return embedding
