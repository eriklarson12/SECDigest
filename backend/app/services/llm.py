from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass

from google import genai
from google.genai import types
from pydantic import BaseModel, ValidationError

from app.config import settings
from app.metrics import LLM_REQUESTS
from app.models.schemas import EarningsExtraction, FilingAnalysis


logger = logging.getLogger(__name__)


class LLMError(Exception):
    """LLM request failed or returned unusable output."""


class LLMQuotaError(LLMError):
    """Free-tier quota / rate limit exhausted (maps to HTTP 503)."""


class LLMOverloadedError(LLMQuotaError):
    """Gemini 503 — temporarily busy, not the same as a spent daily pool, even though both answer the same way.
    Subclasses LLMQuotaError so existing handlers keep working; batch callers like `evals/` can wait out a 503 but must stop dead on a 429."""


class LLMTimeoutError(LLMError):
    """A Q&A answer outran `_QA_TIMEOUT_SECONDS` (maps to HTTP 504)."""


# Heroku's router drops a request that sends no byte within 30s, and its 503 carries no
# CORS headers, so the browser reports a network failure. The ask routes spend about 1s
# before generation; this leaves the rest of the window to the answer.
_QA_TIMEOUT_SECONDS = 25.0


_client: genai.Client | None = None


def _get_client() -> genai.Client:
    global _client
    if _client is None:
        _client = genai.Client(api_key=settings.gemini_api_key)
    return _client


_SYSTEM_PROMPT = """You are an expert financial analyst. You will be given the full text of a U.S. SEC filing — either a Form 10-K (annual report) or Form 10-Q (quarterly report). Extract the requested fields and return ONLY JSON conforming to the provided schema.

Rules:
- revenue.current: total revenue for the most recent reporting period covered by this filing — the full fiscal year for a 10-K, the most recent fiscal quarter for a 10-Q. Read it from the consolidated statements of operations. Treat "net sales", "total net revenues", or "total revenues" as revenue.
- revenue.yoy_change_pct: percentage change versus the same period one year earlier (prior fiscal year for a 10-K; same quarter of the prior year for a 10-Q), computed as (current - prior) / |prior| * 100, rounded to 1 decimal place. If the prior-period figure does not appear in the filing, use null.
- net_income.current and net_income.yoy_change_pct: same rules, using bottom-line net income (loss) attributable to the company. A net loss is a negative number.
- All monetary values are absolute USD. Apply the filing's stated scale: if statements are "in thousands" multiply by 1e3, "in millions" by 1e6 (e.g., report $394.328 billion as 394328000000).
- risk_factors: the 5 most material risk factors, at most one plain-English sentence each, in your own words (fewer than 5 only if the filing lists fewer). If a 10-Q states there are "no material changes" from the prior 10-K's risk factors, summarize the most significant risks it references, or return ["Company reported no material changes to previously disclosed risk factors."].
- management_guidance: 1-3 sentences summarizing management's forward-looking outlook, drawn from MD&A or an outlook/guidance section. If the filing contains no forward-looking guidance, return exactly: "No explicit guidance provided in this filing."
- summary: 2-3 sentences in plain English a retail investor could understand: what happened this period and why it matters.
- Never invent or estimate numbers that are not in the filing text. Use null for any numeric value you cannot find. If the text appears truncated, extract what is present."""


# Measured 2026-11-04 on five releases: one call each, and every revenue, EPS and guidance figure
# came back with a quote that occurs in the text (roadmap 15.3).
_EARNINGS_SYSTEM_PROMPT = """You summarize one company's quarterly earnings press release (an 8-K exhibit 99.1). Return ONLY JSON matching the schema.

Rules:
- summary: exactly two plain sentences on the quarter's results and anything the company says about what comes next.
- figures: up to 8 of the most important stated figures. Always include total revenue (or net revenue) and diluted EPS when stated. Include forward guidance figures when the release gives them, with is_guidance true.
- value: the figure as written in the release, with its unit (e.g. "$102.5 billion", "$1.85").
- period: the period the figure covers, as the release states it (e.g. "fourth quarter fiscal 2026", "Q3 2026").
- quote: a short span copied character for character from the release text that contains the value. Do not paraphrase, reorder, or fix spacing. Keep it under 200 characters.
- Never invent or estimate numbers that are not in the release."""

_QA_SYSTEM_PROMPT = """You are a financial analyst answering a question about a single SEC filing. You will be given numbered excerpts retrieved from that filing.

Rules:
- Answer ONLY from the excerpts provided. Never use outside knowledge about the company, and never estimate or infer figures that are not in the excerpts.
- If the excerpts do not contain the answer, say so plainly in one sentence — do not guess. The excerpts are drawn from the filing's narrative sections (cover page, Risk Factors, MD&A), not its financial statement tables, so when a question asks for a figure that isn't there, say the narrative sections don't state it.
- Cite the excerpts you used by their number, e.g. "(excerpt 2)".
- Be concise: at most 4 sentences, in plain English a retail investor could understand.
- Quote exact figures as they appear in the excerpts. When a "Unit scale" line is given, the excerpts' figures are stated in that scale — restate them with it, e.g. "$11,133 million". Honour its exceptions exactly: anything the line excludes (per-share amounts, share counts, percentages, store counts) is NOT in that scale and must be quoted as printed. When no such line is given, do not guess a scale."""


async def analyze_filing(
    filing_text: str,
    form_type: str,
    company_name: str,
    ticker: str,
) -> tuple[FilingAnalysis, str]:
    """Send filing text to Gemini; returns the structured analysis and the model that answered.
    Retries once on malformed/schema-mismatched output; raises LLMQuotaError on 429, LLMError otherwise."""
    text = filing_text[: settings.max_filing_chars]
    user_prompt = f"Analyze this {form_type} filing for {company_name} ({ticker}):\n\n{text}"
    config = types.GenerateContentConfig(
        system_instruction=_SYSTEM_PROMPT,
        response_mime_type="application/json",
        response_schema=FilingAnalysis,
        temperature=0.1,
    )

    last_error: Exception | None = None
    for attempt in range(2):
        response, model = await _generate_with_quota_fallback(user_prompt, config)

        try:
            analysis = FilingAnalysis.model_validate_json(response.text or "")
        except (ValidationError, ValueError) as e:
            logger.warning("Malformed LLM output on attempt %d: %s", attempt + 1, e)
            last_error = e
            continue
        return analysis, _answered_by(response, model)

    raise LLMError("LLM returned malformed output after retry") from last_error


async def summarize_earnings(release_text: str) -> tuple[EarningsExtraction, str]:
    """Summarize one earnings release and name the model that answered.
    Unfiltered: the caller drops figures whose quote is not in the text. Retries once on malformed output."""
    text = release_text[: settings.max_filing_chars]
    user_prompt = f"Earnings release text:\n\n{text}"
    config = types.GenerateContentConfig(
        system_instruction=_EARNINGS_SYSTEM_PROMPT,
        response_mime_type="application/json",
        response_schema=EarningsExtraction,
        temperature=0.1,
    )

    last_error: Exception | None = None
    for attempt in range(2):
        response, model = await _generate_with_quota_fallback(user_prompt, config)
        try:
            extraction = EarningsExtraction.model_validate_json(response.text or "")
        except (ValidationError, ValueError) as e:
            logger.warning("Malformed earnings output on attempt %d: %s", attempt + 1, e)
            last_error = e
            continue
        return extraction, _answered_by(response, model)

    raise LLMError("LLM returned malformed output after retry") from last_error

async def answer_question(
    question: str, excerpts: list[str], unit_scale: str | None = None
) -> str:
    """Answer a question strictly from retrieved filing excerpts (roadmap 5.1), on its own model pair (see _qa_models).
    `unit_scale` is passed separately because filings state it once in a header retrieval rarely returns — otherwise "$11,133 million" gets quoted as "$11,133"."""
    numbered = "\n\n".join(f"[{i + 1}] {text}" for i, text in enumerate(excerpts))
    scale_line = f"Unit scale: {unit_scale}\n\n" if unit_scale else ""
    user_prompt = (
        f"Question: {question}\n\n{scale_line}Excerpts from the filing:\n\n{numbered}"
    )
    config = types.GenerateContentConfig(
        system_instruction=_QA_SYSTEM_PROMPT,
        temperature=0.1,
    )

    response, _ = await _generate_answer(user_prompt, config)
    answer = (response.text or "").strip()
    if not answer:
        raise LLMError("Gemini returned an empty answer")
    return answer


_COMPANY_QA_SYSTEM_PROMPT = """You are a financial analyst answering a question about one company from several of its SEC filings. You will be given numbered excerpts. Each is labelled with the filing it came from (form and filing date) and, when the filing declares one, its unit scale.

Rules:
- Answer ONLY from the excerpts provided. Never use outside knowledge about the company, and never estimate or infer figures that are not in the excerpts.
- If the excerpts do not contain the answer, say so plainly in one sentence — do not guess. The excerpts are drawn from the filings' narrative sections (cover page, Risk Factors, MD&A), not their financial statement tables.
- Attribute every time-bound claim to its filing by form and filing date, e.g. "the 10-K filed 2024-11-01 says … (excerpt 3)". Never state a fact without saying which filing it comes from.
- Compare or describe change across filings only when the excerpts state both sides. If only some filings address the question, say which ones do not.
- Cite the excerpts you used by their number, e.g. "(excerpt 2)".
- Be concise: at most 5 sentences, in plain English a retail investor could understand.
- Quote exact figures as they appear in the excerpts. An excerpt's unit scale applies to that excerpt only — restate its figures with it, e.g. "$11,133 million", and honour its exceptions exactly: anything the scale excludes (per-share amounts, share counts, percentages, store counts) is NOT in that scale and must be quoted as printed. When an excerpt has no unit scale, do not guess one."""


@dataclass(frozen=True)
class CompanyExcerpt:
    form_type: str
    filing_date: str | None
    unit_scale: str | None
    text: str


def company_excerpt_label(excerpt: CompanyExcerpt) -> str:
    filed = f" filed {excerpt.filing_date}" if excerpt.filing_date else ""
    scale = f"; Unit scale: {excerpt.unit_scale}" if excerpt.unit_scale else ""
    return f"({excerpt.form_type}{filed}{scale})"


async def answer_company_question(question: str, excerpts: list[CompanyExcerpt]) -> str:
    """Answer a question from excerpts spanning several of one company's filings (roadmap 13.2), on the Q&A model pair.
    Each excerpt carries its filing and scale in its label, because a single `Unit scale` line would be wrong for whichever filing declared another."""
    numbered = "\n\n".join(
        f"[{i + 1}] {company_excerpt_label(e)} {e.text}" for i, e in enumerate(excerpts)
    )
    user_prompt = f"Question: {question}\n\nExcerpts from the filings:\n\n{numbered}"
    config = types.GenerateContentConfig(
        system_instruction=_COMPANY_QA_SYSTEM_PROMPT,
        temperature=0.1,
    )

    response, _ = await _generate_answer(user_prompt, config)
    answer = (response.text or "").strip()
    if not answer:
        raise LLMError("Gemini returned an empty answer")
    return answer


_RERANK_SYSTEM_PROMPT ="""You rank numbered excerpts from an SEC filing by how directly each one answers a question.
Return every excerpt number exactly once, most useful first. An excerpt that states the answer outranks one that only discusses the topic."""


class _Ranking(BaseModel):
    order: list[int]


def apply_ranking(order: list[int], count: int) -> list[int]:
    """0-based positions in ranked order, from the model's 1-based `order`.
    Out-of-range and repeated numbers are dropped, and anything the model left out keeps its original order at the end, so a sloppy ranking can reorder but never lose an excerpt."""
    ranked: list[int] = []
    for number in order:
        position = number - 1
        if 0 <= position < count and position not in ranked:
            ranked.append(position)
    return ranked + [p for p in range(count) if p not in ranked]


async def rerank_chunks(question: str, excerpts: list[str]) -> list[int]:
    """Reorder retrieved excerpts by relevance to `question`, on the Q&A model pair (roadmap 13.1).
    Returns 0-based positions. Malformed output keeps the retrieval order; quota errors propagate, since a caller that silently skips the rerank would report results for a pipeline it did not run."""
    numbered = "\n\n".join(f"[{i + 1}] {text}" for i, text in enumerate(excerpts))
    config = types.GenerateContentConfig(
        system_instruction=_RERANK_SYSTEM_PROMPT,
        response_mime_type="application/json",
        response_schema=_Ranking,
        temperature=0.0,
    )
    primary, fallback = _qa_models()
    response, _ = await _generate_with_quota_fallback(
        f"Question: {question}\n\nExcerpts:\n\n{numbered}", config, primary, fallback
    )
    try:
        order = _Ranking.model_validate_json(response.text or "").order
    except ValidationError:
        logger.warning("rerank returned malformed output — keeping retrieval order")
        order = []
    return apply_ranking(order, len(excerpts))


def _answered_by(response: types.GenerateContentResponse, model: str) -> str:
    """The version Gemini reports, or `model`, the name the call was made with."""
    return getattr(response, "model_version", None) or model


async def _generate(
    model: str, user_prompt: str, config: types.GenerateContentConfig
) -> tuple[types.GenerateContentResponse, str]:
    """The response and the model it was asked of, so a fallback's answer names the fallback."""
    try:
        response = await _get_client().aio.models.generate_content(
            model=model,
            contents=user_prompt,
            config=config,
        )
    except asyncio.CancelledError:
        # The Q&A deadline cancels the call from outside; counting it keeps timeouts visible.
        LLM_REQUESTS.labels(model=model, outcome="cancelled").inc()
        raise
    except Exception as e:
        code = getattr(e, "code", None) or getattr(e, "status_code", None)
        if code == 429:
            LLM_REQUESTS.labels(model=model, outcome="quota").inc()
            logger.warning("Gemini 429 detail: %s", getattr(e, "message", str(e)))
            raise LLMQuotaError("Gemini quota exhausted") from e
        if code == 503:
            LLM_REQUESTS.labels(model=model, outcome="overloaded").inc()
            logger.warning("Gemini 503 detail: %s", getattr(e, "message", str(e)))
            raise LLMOverloadedError("Gemini overloaded") from e
        LLM_REQUESTS.labels(model=model, outcome="error").inc()
        raise LLMError("Gemini request failed") from e
    LLM_REQUESTS.labels(model=model, outcome="ok").inc()
    return response, model


def _qa_models() -> tuple[str, str]:
    """Primary + fallback model for the Q&A path.
    Gemini meters requests per day per model, so Q&A gets its own pool; it falls back *up* to the analysis model rather than GEMINI_FALLBACK_MODEL, usually the same pool Q&A already runs on."""
    primary = settings.gemini_qa_model or settings.gemini_model
    fallback = settings.gemini_model
    if fallback == primary:
        # Q&A shares the analysis model — fall back the way analyses do.
        fallback = settings.gemini_fallback_model
    return primary, fallback


async def _generate_answer(
    user_prompt: str, config: types.GenerateContentConfig
) -> tuple[types.GenerateContentResponse, str]:
    """The Q&A model pair under one deadline. The deadline covers the fallback too, so a slow primary is never retried."""
    primary, fallback = _qa_models()
    try:
        async with asyncio.timeout(_QA_TIMEOUT_SECONDS):
            return await _generate_with_quota_fallback(user_prompt, config, primary, fallback)
    except TimeoutError as e:
        raise LLMTimeoutError("Gemini answer timed out") from e


async def _generate_with_quota_fallback(
    user_prompt: str,
    config: types.GenerateContentConfig,
    primary: str | None = None,
    fallback: str | None = None,
) -> tuple[types.GenerateContentResponse, str]:
    """Quota exhaustion on the primary model retries once on the fallback model; malformed-output retries stay on the same model.
    Defaults are the analysis pair; the Q&A path passes its own (see _qa_models)."""
    primary = primary or settings.gemini_model
    # `is None`, not `or`: "" is a caller explicitly disabling the fallback.
    fallback = settings.gemini_fallback_model if fallback is None else fallback
    try:
        return await _generate(primary, user_prompt, config)
    except LLMQuotaError:
        if not fallback or fallback == primary:
            raise
        logger.warning("gemini quota on %s — falling back to %s", primary, fallback)
        return await _generate(fallback, user_prompt, config)
