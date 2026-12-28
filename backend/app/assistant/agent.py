"""PydanticAI document agent definition."""

from __future__ import annotations

from pathlib import Path

from pydantic_ai import Agent, UsageLimits
from pydantic_ai.models.google import GoogleModel
from pydantic_ai.providers.google import GoogleProvider
from pydantic_ai.settings import ModelSettings

from app.assistant.deps import DocumentAgentDeps
from app.assistant.outputs import GroundedAnswer
from app.assistant.status import emit_agent_done, emit_agent_start
from app.assistant.tools import (
    read_chunk,
    read_chunks,
    read_surrounding_chunks,
    search_filings,
)
from app.config import settings

_INSTRUCTIONS_PATH = Path(__file__).with_name("instructions.md")
INSTRUCTIONS = _INSTRUCTIONS_PATH.read_text(encoding="utf-8")

_document_agent: Agent[DocumentAgentDeps, GroundedAnswer] | None = None


def get_document_agent() -> Agent[DocumentAgentDeps, GroundedAnswer]:
    global _document_agent
    if _document_agent is None:
        model = GoogleModel(
            settings.gemini_chat_model,
            provider=GoogleProvider(api_key=settings.gemini_api_key),
        )
        _document_agent = Agent(
            model,
            deps_type=DocumentAgentDeps,
            output_type=GroundedAnswer,
            instructions=INSTRUCTIONS,
            model_settings=ModelSettings(temperature=settings.gemini_agent_temperature),
            tools=[search_filings, read_chunks, read_chunk, read_surrounding_chunks],
        )
    return _document_agent


def run_document_agent(query: str, deps: DocumentAgentDeps) -> GroundedAnswer:
    emit_agent_start(
        deps,
        model=settings.gemini_chat_model,
        request_limit=settings.gemini_agent_request_limit,
    )
    prompt = query
    if deps.validation_feedback:
        prompt = (
            f"{query}\n\n"
            f"[CRITICAL RETRY INSTRUCTION: A previous draft answer was rejected by the grounding validator "
            f"due to: {deps.validation_feedback}.\n"
            f"To pass verification on this retry attempt:\n"
            f"1. Cite ONLY statements directly supported by the retrieved chunk text.\n"
            f"2. Remove or qualify any unsupported extrapolations or unverified claims.\n"
            f"3. If the retrieved documents do not contain evidence for a specific part of the user's question, "
            f"explicitly state that disclosures on that specific aspect were not found in the indexed corpus, "
            f"rather than summarizing or guessing without direct evidence.]"
        )
    result = get_document_agent().run_sync(
        prompt,
        deps=deps,
        usage_limits=UsageLimits(request_limit=settings.gemini_agent_request_limit),
    )
    usage = result.usage
    emit_agent_done(
        deps,
        requests=usage.requests or 0,
        tool_calls=usage.tool_calls or 0,
        input_tokens=usage.input_tokens,
        output_tokens=usage.output_tokens,
    )
    return result.output
