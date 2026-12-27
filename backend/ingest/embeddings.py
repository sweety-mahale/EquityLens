"""Gemini embedding generation for document chunks."""

from __future__ import annotations

import random
import re
import time
from functools import lru_cache

from google import genai
from google.genai import types

from app.config import settings

EMBED_BATCH_SIZE = 20
EMBED_BATCH_MAX_TOKENS = 10_000
_TRANSIENT_STATUS_CODES = {429, 500, 502, 503, 504}
_RETRY_IN_RE = re.compile(r"retry in (\d+(?:\.\d+)?)s", re.IGNORECASE)
_RETRY_DELAY_RE = re.compile(r"'retryDelay':\s*'(\d+)s'", re.IGNORECASE)


@lru_cache(maxsize=1)
def _client() -> genai.Client:
    """Return a cached Gemini client reused across batches and documents."""
    return genai.Client(api_key=settings.gemini_api_key)


def _is_retryable_error(exc: Exception) -> bool:
    """Return True for rate-limit (429) and transient server/network failures."""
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


def _extract_retry_delay(exc: Exception) -> float | None:
    """Parse server-suggested retry delay in seconds from Gemini error text."""
    msg = str(exc)
    for pattern in (_RETRY_IN_RE, _RETRY_DELAY_RE):
        match = pattern.search(msg)
        if match:
            return float(match.group(1))
    return None


def _iter_token_bounded_batches(
    texts: list[str],
    *,
    max_items: int = EMBED_BATCH_SIZE,
    max_tokens: int = EMBED_BATCH_MAX_TOKENS,
) -> list[list[str]]:
    """Group texts into batches bounded by both item count and estimated tokens."""
    batches: list[list[str]] = []
    current: list[str] = []
    current_tokens = 0

    for text in texts:
        # Conservative estimate (~3 chars/token) so a single batch never exceeds 30k TPM
        est_tokens = max(len(text) // 3, 1)
        if current and (len(current) >= max_items or current_tokens + est_tokens > max_tokens):
            batches.append(current)
            current = [text]
            current_tokens = est_tokens
        else:
            current.append(text)
            current_tokens += est_tokens

    if current:
        batches.append(current)
    return batches


def embed_texts(
    texts: list[str],
    *,
    batch_size: int = EMBED_BATCH_SIZE,
    inter_batch_delay: float = 0.5,
) -> list[list[float]]:
    """Embed document chunks in token-bounded batches with adaptive rate-limit retries."""
    if not texts:
        return []

    client = _client()
    expected_dims = settings.gemini_embedding_dimensions
    vectors: list[list[float]] = []
    batches = _iter_token_bounded_batches(texts, max_items=batch_size)

    for idx, batch in enumerate(batches):
        if idx > 0 and inter_batch_delay > 0:
            time.sleep(inter_batch_delay)

        contents = [types.Content(parts=[types.Part(text=s)]) for s in batch]

        max_retries = 8
        delay = 5.0
        response = None

        for attempt in range(max_retries):
            try:
                response = client.models.embed_content(
                    model=settings.gemini_embedding_model,
                    contents=contents,
                    config=types.EmbedContentConfig(
                        task_type="RETRIEVAL_DOCUMENT",
                        output_dimensionality=expected_dims,
                    ),
                )
                break
            except Exception as exc:
                if _is_retryable_error(exc) and attempt < max_retries - 1:
                    suggested = _extract_retry_delay(exc)
                    sleep_for = (suggested + 2.0) if suggested is not None else delay
                    sleep_for += random.uniform(0.2, 1.0)
                    print(
                        f"  [WARN] Rate limit / transient error. "
                        f"Sleeping {sleep_for:.1f}s before retry (attempt {attempt + 1}/{max_retries})..."
                    )
                    time.sleep(sleep_for)
                    delay = min(delay * 2.0, 65.0)
                else:
                    raise

        if not response or not response.embeddings:
            raise ValueError("No embeddings returned by Gemini API")

        for item in response.embeddings:
            embedding = item.values
            if len(embedding) != expected_dims:
                raise ValueError(
                    f"Expected embedding dimension {expected_dims}, got {len(embedding)}"
                )
            vectors.append(embedding)

    return vectors
