"""
Citation-enforced generation layer.

Builds a prompt with numbered source chunks, calls the configured LLM provider,
and validates that every factual claim in the response references a source.

The provider and model are both selected from the `generation:` block of
config.yaml (via ``settings.generation``). Supported providers: openai,
anthropic, gemini. Each reads its API key from the matching env var
(OPENAI_API_KEY / ANTHROPIC_API_KEY / GEMINI_API_KEY).
"""

from __future__ import annotations

from dotenv import load_dotenv
import logging
import os
import re

from src.config import settings
from src.models import CitationReport, ScoredChunk

load_dotenv()


logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Provider factory
# ---------------------------------------------------------------------------
# Each supported provider reads its key from the matching env var. SDKs are
# imported lazily inside each branch so you only need the one you configure.
_ENV_VAR = {
    "openai": "OPENAI_API_KEY",
    "anthropic": "ANTHROPIC_API_KEY",
    "gemini": "GEMINI_API_KEY",
}


def _require_key(provider: str) -> str:
    env_var = _ENV_VAR[provider]
    api_key = os.environ.get(env_var)
    if not api_key:
        raise EnvironmentError(
            f"{env_var} environment variable is required for generation.provider "
            f"'{provider}'."
        )
    return api_key


def llm_complete(
    system: str,
    user: str,
    *,
    max_tokens: int,
    temperature: float,
    model: str | None = None,
) -> str:
    """
    Call the configured LLM provider with a system + user message and return the
    response text. Provider and (by default) model come from ``settings.generation``.

    This is the single dispatch point used by both answer generation and the
    eval LLM-judge, so the provider switch lives in exactly one place.
    """
    provider = settings.generation.provider.lower()
    if provider not in _ENV_VAR:
        raise ValueError(
            f"Unknown generation.provider: {provider!r}. "
            f"Expected one of: {', '.join(_ENV_VAR)}."
        )
    model = model or settings.generation.model
    api_key = _require_key(provider)

    if provider == "openai":
        from openai import OpenAI

        client = OpenAI(api_key=api_key)
        response = client.chat.completions.create(
            model=model,
            max_tokens=max_tokens,
            temperature=temperature,
            messages=[
                {"role": "system", "content": system},
                {"role": "user", "content": user},
            ],
        )
        text = response.choices[0].message.content or ""

    elif provider == "anthropic":
        import anthropic

        client = anthropic.Anthropic(api_key=api_key)
        # NOTE: the newest Claude models reject a non-default `temperature`
        # (400). If you point this provider at such a model, drop `temperature`
        # here. The default provider is Gemini, so this is not hit by default.
        response = client.messages.create(
            model=model,
            max_tokens=max_tokens,
            temperature=temperature,
            system=system,
            messages=[{"role": "user", "content": user}],
        )
        text = "".join(
            block.text for block in response.content if block.type == "text"
        )

    else:  # gemini
        from google import genai
        from google.genai import types

        client = genai.Client(api_key=api_key)
        response = client.models.generate_content(
            model=model,
            contents=user,
            config=types.GenerateContentConfig(
                system_instruction=system,
                max_output_tokens=max_tokens,
                temperature=temperature,
            ),
        )
        text = response.text or ""

    logger.info(
        f"Generated via provider={provider} model={model}: {len(text)} chars"
    )
    return text


# ---------------------------------------------------------------------------
# Prompt construction
# ---------------------------------------------------------------------------
SYSTEM_PROMPT = """You are a precise technical assistant that answers questions using ONLY the provided sources.

CITATION RULES — follow these exactly:
1. Every factual claim MUST end with a citation: [Source N].
2. If multiple sources support one claim, cite all: [Source 2][Source 5].
3. If no source supports the answer, respond with: "I don't have enough information in the provided documents to answer this question."
4. NEVER fabricate information that is not present in the sources.
5. NEVER invent source numbers that don't exist.
6. Use direct, specific answers. Avoid hedging when sources are clear.
7. If sources partially answer the question, answer what you can and note what's missing.

FORMATTING RULES:
- Use clear, organized prose.
- When listing steps or items, use numbered lists.
- Keep answers concise but complete."""


def _build_user_message(query: str, chunks: list[ScoredChunk]) -> str:
    """Build the numbered-source user message (provider-agnostic)."""
    sources_block = "\n\n".join(
        f"[Source {i + 1}] "
        f"(section: {c.chunk.section_path})\n"
        f"{c.chunk.text}"
        for i, c in enumerate(chunks)
    )

    return (
        f"SOURCES:\n{sources_block}\n\n"
        f"QUESTION: {query}\n\n"
        f"Answer the question using only the sources above. "
        f"Cite every claim with [Source N]."
    )


def build_prompt(query: str, chunks: list[ScoredChunk]) -> list[dict]:
    """Build a [system, user] messages array including the system prompt."""
    return [
        {"role": "system", "content": SYSTEM_PROMPT},
        {"role": "user", "content": _build_user_message(query, chunks)},
    ]


# ---------------------------------------------------------------------------
# LLM call
# ---------------------------------------------------------------------------
def generate_answer(query: str, chunks: list[ScoredChunk]) -> str:
    """Call the configured LLM provider with the RAG prompt and return the answer."""
    if not chunks:
        return (
            "I don't have enough information in the provided documents "
            "to answer this question."
        )

    user_message = _build_user_message(query, chunks)

    answer = llm_complete(
        SYSTEM_PROMPT,
        user_message,
        max_tokens=settings.generation.max_tokens,
        temperature=settings.generation.temperature,
    )

    if not answer:
        return "I don't have enough information in the provided documents to answer this question."

    return answer


# ---------------------------------------------------------------------------
# Citation validation
# ---------------------------------------------------------------------------
def validate_citations(response: str, num_sources: int) -> CitationReport:
    """
    Parse the LLM response and check citation integrity.

    Validates:
    - All [Source N] references point to actual provided sources
    - Most factual sentences have at least one citation
    - No hallucinated source numbers
    """
    # Extract all cited source numbers
    cited_indices = set(int(m) for m in re.findall(r"\[Source (\d+)\]", response))
    valid = {i for i in cited_indices if 1 <= i <= num_sources}
    invalid = cited_indices - valid

    # Split into sentences and check each for citations
    sentences = re.split(r"(?<=[.!?])\s+", response.strip())
    sentences = [s for s in sentences if len(s.split()) > 3]  # skip tiny fragments

    uncited = []
    for sentence in sentences:
        has_citation = bool(re.search(r"\[Source \d+\]", sentence))
        is_disclaimer = "don't have enough information" in sentence.lower()
        is_transitional = len(sentence.split()) < 8  # short intro/transition

        if not has_citation and not is_disclaimer and not is_transitional:
            uncited.append(sentence)

    total_substantive = max(len(sentences), 1)
    cited_count = total_substantive - len(uncited)
    density = cited_count / total_substantive

    # Pass criteria: no invalid citations, and at most 2 uncited sentences
    # (allowing for intro and conclusion sentences)
    passed = len(invalid) == 0 and len(uncited) <= 2

    report = CitationReport(
        valid_citations=valid,
        invalid_citations=invalid,
        uncited_sentences=uncited,
        citation_density=density,
        passed=passed,
    )

    if not passed:
        logger.warning(
            f"Citation validation FAILED: "
            f"invalid_refs={invalid}, uncited_count={len(uncited)}"
        )
    else:
        logger.info(f"Citation validation passed: density={density:.2f}")

    return report


# ---------------------------------------------------------------------------
# Build source metadata for the response
# ---------------------------------------------------------------------------
def build_source_metadata(chunks: list[ScoredChunk]) -> list[dict]:
    """Create the source list that accompanies the answer in the API response."""
    return [
        {
            "source_index": i + 1,
            "chunk_id": c.chunk.chunk_id,
            "doc_id": c.chunk.doc_id,
            "source_url": c.chunk.source_url,
            "section_path": c.chunk.section_path,
            "heading": c.chunk.page_or_heading,
            "relevance_score": round(c.score, 4),
        }
        for i, c in enumerate(chunks)
    ]