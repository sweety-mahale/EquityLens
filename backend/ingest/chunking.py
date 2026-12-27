"""Structure-aware chunking for corporate filings (Markdown).

Custom domain-specific chunking for Indian and corporate disclosures:
- Extracts page numbers deterministically from ``<!-- page: N -->`` markers.
- Tracks section hierarchy via Markdown headings (``## Heading``).
- Prepends filing & section context to each chunk for sharper semantic retrieval.
- Preserves Markdown table headers when large tables are split across chunks.
- Enforces token budgeting using tiktoken cl100k_base (CHUNK_MAX_TOKENS = 512).
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import tiktoken

CHUNK_MAX_TOKENS = 512
CHUNK_MIN_TOKENS = 8

_PAGE_SPLIT_RE = re.compile(r"(<!--\s*page:\s*(\d+)\s*-->)")
_TABLE_SEP_RE = re.compile(r"^\|\s*:?-{3,}:?\s*(\|\s*:?-{3,}:?\s*)+\|?$")


class Tokenizer:
    """Token counting and budgeting using tiktoken cl100k_base."""

    def __init__(self, encoding_name: str = "cl100k_base", max_tokens: int = CHUNK_MAX_TOKENS) -> None:
        self.tokenizer = tiktoken.get_encoding(encoding_name)
        self.max_tokens = max_tokens

    def count_tokens(self, text: str) -> int:
        return len(
            self.tokenizer.encode(
                text=text,
                allowed_special=set(),
                disallowed_special=(),
            )
        )

    def split_to_token_limit(self, text: str, max_tokens: int) -> list[str]:
        """Split a single oversized line on token boundaries."""
        tokens = self.tokenizer.encode(
            text=text,
            allowed_special=set(),
            disallowed_special=(),
        )
        if len(tokens) <= max_tokens:
            return [text]
        return [
            self.tokenizer.decode(tokens[i : i + max_tokens]).strip()
            for i in range(0, len(tokens), max_tokens)
            if tokens[i : i + max_tokens]
        ]


def build_tokenizer(max_tokens: int = CHUNK_MAX_TOKENS) -> Tokenizer:
    return Tokenizer(max_tokens=max_tokens)


@dataclass(frozen=True, slots=True)
class ChunkRecord:
    chunk_index: int
    text: str
    page: str | None
    section: str | None
    token_count: int
    chunk_metadata: dict[str, Any]


def _base_chunk_metadata(filing_metadata: dict[str, Any]) -> dict[str, Any]:
    """Build standardized chunk metadata dictionary with enriched market fields."""
    return {
        # Core Indian market & filing identification
        "ticker": filing_metadata.get("ticker"),
        "company_name": filing_metadata.get("company_name"),
        "document_type": filing_metadata.get("document_type"),
        "financial_year": filing_metadata.get("financial_year"),
        "industry": filing_metadata.get("industry"),
        "source": filing_metadata.get("source", "NSE"),
        "filing_date": filing_metadata.get("filing_date"),
    }


def _split_pages(markdown: str) -> list[tuple[int | None, str]]:
    """Split markdown into (page_number, page_text) tuples."""
    parts = _PAGE_SPLIT_RE.split(markdown)
    if len(parts) == 1:
        return [(1, parts[0])]

    pages: list[tuple[int | None, str]] = []
    if parts[0].strip():
        pages.append((1, parts[0]))

    i = 1
    while i < len(parts):
        page_num = int(parts[i + 1])
        text = parts[i + 2]
        pages.append((page_num, text))
        i += 3
    return pages


def _context_prefix(filing_metadata: dict[str, Any], section: str | None) -> str:
    """Build a concise header prefix so embeddings retain filing & section identity."""
    doc_type = filing_metadata.get("document_type")
    doc_type = getattr(doc_type, "value", doc_type)
    parts = [
        str(filing_metadata.get("ticker") or "").strip(),
        str(filing_metadata.get("financial_year") or "").strip(),
        str(doc_type or "").strip(),
        str(section or "").strip(),
    ]
    non_empty = [p for p in parts if p]
    return f"[{' | '.join(non_empty)}]" if non_empty else ""


def _extract_table_header(block: str) -> list[str] | None:
    """Return [header_row, separator_row] if block is a Markdown table."""
    lines = [ln.strip() for ln in block.splitlines() if ln.strip()]
    if len(lines) >= 2 and lines[0].startswith("|") and _TABLE_SEP_RE.match(lines[1]):
        return [lines[0], lines[1]]
    return None


def _build_chunk_record(
    *,
    chunk_index: int,
    body: str,
    prefix: str,
    page_num: int | None,
    section: str | None,
    tokenizer: Tokenizer,
    base_meta: dict[str, Any],
    chunk_kind: str = "narrative",
) -> ChunkRecord:
    text = f"{prefix}\n{body}" if prefix else body
    return ChunkRecord(
        chunk_index=chunk_index,
        text=text,
        page=str(page_num) if page_num else None,
        section=section,
        token_count=tokenizer.count_tokens(text),
        chunk_metadata={
            **base_meta,
            "chunk_kind": chunk_kind,
            "raw_text": body,
        },
    )


def _group_page_paragraphs(page_text: str) -> list[tuple[str | None, str]]:
    """Group page lines into (section_at_block, block_text) pairs."""
    blocks: list[tuple[str | None, str]] = []
    current_para: list[str] = []
    current_section: str | None = None

    for line in page_text.splitlines():
        stripped = line.strip()
        if stripped.startswith("#"):
            if current_para:
                blocks.append((current_section, "\n".join(current_para)))
                current_para = []
            current_section = stripped.lstrip("#").strip()
            blocks.append((current_section, stripped))
        elif not stripped:
            if current_para:
                blocks.append((current_section, "\n".join(current_para)))
                current_para = []
        else:
            current_para.append(line)

    if current_para:
        blocks.append((current_section, "\n".join(current_para)))
    return blocks


def chunk_markdown(
    markdown: str,
    filing_metadata: dict[str, Any],
    *,
    max_chunks: int | None = None,
) -> list[ChunkRecord]:
    """Chunk raw markdown text by page boundaries, tables, and token budget.

    Extracts page numbers from <!-- page: N --> markers.
    Preserves heading context and repeats Markdown table headers across splits.
    """
    if not markdown or not markdown.strip():
        return []

    pages = _split_pages(markdown)
    records: list[ChunkRecord] = []
    tokenizer = build_tokenizer()
    last_section: str | None = None
    base_meta = _base_chunk_metadata(filing_metadata)

    def flush_chunk(
        parts: list[str],
        page_num: int | None,
        section: str | None,
        chunk_kind: str = "narrative",
        *,
        force_keep: bool = False,
    ) -> bool:
        """Emit a ChunkRecord if non-empty; return True if max_chunks reached."""
        if not parts:
            return False
        body = "\n".join(parts).strip()
        if not body:
            return False
        if not force_keep and tokenizer.count_tokens(body) < CHUNK_MIN_TOKENS:
            # Skip tiny isolated noise/heading-only fragments
            return False

        prefix = _context_prefix(filing_metadata, section)
        record = _build_chunk_record(
            chunk_index=len(records),
            body=body,
            prefix=prefix,
            page_num=page_num,
            section=section,
            tokenizer=tokenizer,
            base_meta=base_meta,
            chunk_kind=chunk_kind,
        )
        records.append(record)
        return max_chunks is not None and len(records) >= max_chunks

    for page_num, page_text in pages:
        raw_blocks = _group_page_paragraphs(page_text)
        # Carry forward section from previous page when a page starts without a heading
        blocks: list[tuple[str | None, str]] = []
        for sec, blk in raw_blocks:
            if sec is not None:
                last_section = sec
            blocks.append((sec if sec is not None else last_section, blk))

        chunk_parts: list[str] = []
        chunk_section: str | None = last_section

        for block_section, para in blocks:
            prefix = _context_prefix(filing_metadata, block_section)
            prefix_tokens = tokenizer.count_tokens(f"{prefix}\n") if prefix else 0
            effective_budget = max(CHUNK_MAX_TOKENS - prefix_tokens, 64)

            table_header = _extract_table_header(para)
            para_tokens = tokenizer.count_tokens(para)

            if para_tokens > effective_budget:
                # Flush accumulated narrative before splitting an oversized block
                if chunk_parts:
                    if flush_chunk(chunk_parts, page_num, chunk_section):
                        return records
                    chunk_parts = []

                sub_lines = [ln.strip() for ln in para.splitlines() if ln.strip()]
                repeat_header: list[str] | None = None
                header_tokens = 0
                if table_header:
                    candidate_header_tokens = tokenizer.count_tokens("\n".join(table_header))
                    if candidate_header_tokens < effective_budget - 64:
                        repeat_header = table_header
                        header_tokens = candidate_header_tokens
                        sub_lines = sub_lines[2:]
                        chunk_parts = list(repeat_header)

                piece_budget = max(effective_budget - header_tokens - 16, 32)
                for sub in sub_lines:
                    for piece in tokenizer.split_to_token_limit(sub, piece_budget):
                        candidate = "\n".join(chunk_parts + [piece]) if chunk_parts else piece
                        if tokenizer.count_tokens(candidate) > effective_budget:
                            if chunk_parts:
                                kind = "table" if table_header else "narrative"
                                if flush_chunk(chunk_parts, page_num, block_section, chunk_kind=kind, force_keep=True):
                                    return records
                            chunk_parts = list(repeat_header) + [piece] if repeat_header else [piece]
                        else:
                            chunk_parts.append(piece)

                if chunk_parts:
                    kind = "table" if table_header else "narrative"
                    if flush_chunk(chunk_parts, page_num, block_section, chunk_kind=kind, force_keep=True):
                        return records
                    chunk_parts = []
                chunk_section = block_section
                continue

            candidate = "\n".join(chunk_parts + [para]) if chunk_parts else para
            if tokenizer.count_tokens(candidate) > effective_budget:
                if chunk_parts:
                    if flush_chunk(chunk_parts, page_num, chunk_section):
                        return records
                chunk_parts = [para]
                chunk_section = block_section
            else:
                if not chunk_parts:
                    chunk_section = block_section
                chunk_parts.append(para)

        if chunk_parts:
            if flush_chunk(chunk_parts, page_num, chunk_section, force_keep=not records):
                return records

    return records


# ---------------------------------------------------------------------------
# Compatibility stubs for legacy callers
# ---------------------------------------------------------------------------

def chunk_document(
    path: Path,
    filing_metadata: dict[str, Any],
    *,
    max_chunks: int | None = None,
) -> list[ChunkRecord]:
    """Compatibility wrapper: read text file and chunk via chunk_markdown."""
    text = path.read_text(encoding="utf-8", errors="replace")
    return chunk_markdown(text, filing_metadata, max_chunks=max_chunks)


def html_path_for_accession(accession_number: str) -> Path:
    raise NotImplementedError(
        "Legacy SEC HTML accessions are deprecated. Documents are loaded from source_documents."
    )


def iter_all_html_paths():
    return iter([])
