"""The analysis pipeline behind `POST /api/analysis`: cache -> fetch -> LLM -> store.

One pipeline, two response shapes. `run_analysis` returns the stored row for JSON clients;
`stream_analysis` wraps it in SSE stage frames. Failures are `HTTPException`s either way."""

import asyncio
import json
import logging
from collections.abc import AsyncGenerator, Awaitable, Callable
from dataclasses import dataclass
from typing import NamedTuple

import httpx
from fastapi import BackgroundTasks, HTTPException

from app.cache import single_flight, unstored_cache
from app.metrics import ANALYSIS_CACHE
from app.models.schemas import (
    AnalysisRequest,
    AnalysisResponse,
    CompanyProfile,
    FilingAnalysis,
    RedFlag,
    SegmentRevenue,
)
from app.routers.filings import cached_filings
from app.routers.llm_guards import llm_errors, require_quota
from app.services import database, edgar, embeddings, indexing, red_flags, segments
from app.services.llm import analyze_filing

logger = logging.getLogger(__name__)

# Streamed stage names, in pipeline order. The frontend checklist mirrors this list.
CACHE_CHECK = "cache_check"
FETCHING_FILING = "fetching_filing"
EXTRACTING = "extracting"
STORING = "storing"

# Heroku's router closes a connection idle for more than 30s, and `extracting` is a
# single await that regularly runs most of a minute. A comment frame resets that clock.
_KEEPALIVE_SECONDS = 20.0

# Generous for a cache hit, and short enough to abandon a throttled cold fetch rather than
# hold a finished analysis hostage to a badge.
_PROFILE_TIMEOUT_SECONDS = 10.0

# Producer tasks outlive the generator that reads them when a client disconnects mid-run;
# without a strong reference the loop is free to collect one and lose a paid-for analysis.
_producers: set[asyncio.Task] = set()

# One pipeline run per accession in flight; concurrent requests for the same filing join it.
_inflight: dict[str, asyncio.Task[AnalysisResponse]] = {}

# Waits between the store attempts: 3 tries in all.
_STORE_RETRY_DELAYS = (0.5, 1.0)


@dataclass(frozen=True)
class _Unstored:
    """A paid-for analysis whose insert failed, parked in `unstored_cache` for the retry."""

    row_data: dict
    filing_text: str


def _parse_segments(html: str, form_type: str, accession_number: str) -> SegmentRevenue | None:
    """Swallowed like the profile lookup: the daily cap is spent by the time this result is
    stored, and a missing revenue breakdown must never cost a finished analysis."""
    try:
        return segments.parse_segments(html, form_type, accession_number)
    except Exception:
        logger.warning("Segment parse failed for %s", accession_number, exc_info=True)
        return None


# The descriptive request fields _verified replaces with EDGAR's, in log order.
_VERIFIED_FIELDS = (
    "cik",
    "ticker",
    "company_name",
    "form_type",
    "filing_date",
    "primary_document",
)


async def _verified(payload: AnalysisRequest) -> AnalysisRequest:
    """The request with EDGAR's answer in every field EDGAR has one for.

    The stored row is the permanent cache entry for its accession, so a ticker, name or
    form type taken on trust would be served to everyone, forever. Runs before the quota,
    so a wrong field never costs a unit. Corrections are logged, never refused: the shipped
    frontend sends the same values EDGAR does."""
    cik = edgar.unpad_cik(payload.cik)
    try:
        filings = await cached_filings(cik, edgar.ANALYZED_FORM_TYPES, edgar.SUBMISSIONS_LIMIT)
    except httpx.HTTPStatusError as exc:
        if exc.response.status_code == 404:
            raise HTTPException(status_code=404, detail="Filing not found for this company")
        raise HTTPException(status_code=502, detail="Failed to fetch filings from EDGAR")
    except httpx.HTTPError:
        logger.warning("EDGAR filings fetch failed for CIK %s", cik, exc_info=True)
        raise HTTPException(status_code=502, detail="Failed to fetch filings from EDGAR")

    filing = next(
        (f for f in filings if f.accession_number.replace("-", "") == payload.accession_number),
        None,
    )
    if filing is None:
        raise HTTPException(status_code=404, detail="Filing not found for this company")

    # GOOG and GOOGL are both honest for CIK 1652044, so a ticker that belongs to this CIK is
    # kept. An unlisted filer is absent from the map and keeps the request's validated values.
    ticker, company_name = payload.ticker, payload.company_name
    await edgar.ensure_ticker_map()
    listed = edgar.company_by_ticker(payload.ticker)
    if listed is not None and edgar.unpad_cik(listed.cik) == cik:
        company_name = listed.name
    elif (by_cik := edgar.company_by_cik(cik)) is not None:
        ticker, company_name = by_cik.ticker, by_cik.name

    verified = payload.model_copy(
        update={
            "cik": cik,
            "ticker": ticker,
            "company_name": company_name,
            "form_type": filing.form_type,
            "filing_date": filing.filing_date,
            "primary_document": filing.primary_document,
        }
    )
    changed = [
        f"{field} {getattr(payload, field)!r} -> {getattr(verified, field)!r}"
        for field in _VERIFIED_FIELDS
        if getattr(payload, field) != getattr(verified, field)
    ]
    if changed:
        logger.warning(
            "Analysis request for %s corrected from EDGAR: %s",
            payload.accession_number,
            "; ".join(changed),
        )
    return verified


async def _fetch_html(payload: AnalysisRequest) -> str:
    try:
        return await edgar.fetch_filing_html(
            cik=payload.cik,
            accession_number=payload.accession_number,
            primary_document=payload.primary_document,
        )
    except httpx.HTTPError:
        logger.warning("EDGAR fetch failed for %s", payload.accession_number, exc_info=True)
        raise HTTPException(status_code=502, detail="Failed to fetch filing from EDGAR")


class _FilingText(NamedTuple):
    capped: str
    flags: list[RedFlag]
    segments: SegmentRevenue | None


async def _read_filing(payload: AnalysisRequest, html: str) -> _FilingText:
    # Uncapped: Item 9A and the auditor's report can sit past the LLM cap (roadmap 12.4).
    full_text = edgar.html_to_text(html)

    if not full_text.strip():
        raise HTTPException(status_code=422, detail="Filing document was empty")
    # Same document, so no EDGAR request of its own (roadmap 12.8). A thread, because a 13 MB
    # JPM parse is most of a second on the one worker's event loop.
    segment_revenue = await asyncio.to_thread(
        _parse_segments, html, payload.form_type, payload.accession_number
    )
    flags = red_flags.detect_text_flags(
        full_text, payload.form_type, payload.filing_date, payload.accession_number
    )
    return _FilingText(edgar.cap_filing_text(full_text), flags, segment_revenue)


async def _company_profile(cik: str) -> CompanyProfile:
    """Normally free: the /filings request that listed this filing parsed the same submissions
    document seconds ago and left the profile in profile_cache. Bounded *and* swallowed —
    the daily cap is already spent by here, and a throttled EDGAR does not raise, it
    succeeds ~95s later (3 attempts x 30s + backoff), which no except clause would catch."""
    try:
        return await asyncio.wait_for(
            edgar.get_company_profile(cik), timeout=_PROFILE_TIMEOUT_SECONDS
        )
    except Exception:
        logger.warning("Company profile lookup failed for CIK %s", cik, exc_info=True)
        return CompanyProfile(cik=cik)


def _row_data(
    payload: AnalysisRequest,
    analysis: FilingAnalysis,
    model: str,
    profile: CompanyProfile,
    flags: list[RedFlag],
    segment_revenue: SegmentRevenue | None,
    chunks_expected: int,
) -> dict:
    return {
        "accession_number": payload.accession_number,
        "cik": payload.cik,
        "ticker": payload.ticker,
        "company_name": payload.company_name,
        "form_type": payload.form_type,
        "filing_date": payload.filing_date,
        "revenue_current": analysis.revenue.current,
        "revenue_yoy_change_pct": analysis.revenue.yoy_change_pct,
        "net_income_current": analysis.net_income.current,
        "net_income_yoy_change_pct": analysis.net_income.yoy_change_pct,
        "risk_factors": analysis.risk_factors,
        "management_guidance": analysis.management_guidance,
        "summary": analysis.summary,
        "model": model,
        "chunks_expected": chunks_expected,
        "sic": profile.sic,
        "sic_description": profile.sic_description,
        "owner_org": profile.owner_org,
        "flags": [flag.model_dump() for flag in flags],
        "segments": segment_revenue.model_dump() if segment_revenue else None,
    }


async def _store(row_data: dict, filing_text: str) -> AnalysisResponse:
    """Retried, because the analysis is already paid for. On the last failure the row is
    parked for the user's retry and the exception goes on to the global 500 handler."""
    accession_number = row_data["accession_number"]
    for delay in _STORE_RETRY_DELAYS:
        try:
            return await database.create_analysis(row_data)
        except Exception:
            logger.warning("Store attempt failed for %s", accession_number, exc_info=True)
            await asyncio.sleep(delay)
    try:
        return await database.create_analysis(row_data)
    except Exception:
        unstored_cache.set(accession_number, _Unstored(row_data, filing_text))
        logger.exception("Failed to store analysis for %s", accession_number)
        raise


def _schedule_index(
    stored: AnalysisResponse,
    chunks_expected: int,
    filing_text: str,
    background_tasks: BackgroundTasks,
) -> None:
    # Scheduled, never awaited: a full index takes minutes against the 30k tokens/minute cap, so it
    # runs after the response while the Ask card polls /index-status; a shared lock serializes jobs.
    indexing.mark_scheduled(stored.accession_number, chunks_expected)
    background_tasks.add_task(indexing.run_index, stored.accession_number, filing_text)


async def run_analysis(
    payload: AnalysisRequest,
    background_tasks: BackgroundTasks,
    on_stage: Callable[[str], Awaitable[None]] | None = None,
) -> AnalysisResponse:
    """The pipeline both response shapes share: cache -> fetch -> LLM -> store.

    Raises `HTTPException` exactly as the JSON endpoint always has. The streaming
    wrapper catches those and re-emits them as `error` frames, so there is one
    error-status contract rather than two that can drift.

    A cache miss joins any run already in flight for the same accession, so concurrent and
    retried requests spend one unit and one LLM call. A joiner emits no further stages and
    schedules no index: the leader's `background_tasks` does. An in-process map is enough
    only because `Dockerfile` pins `--workers 1`."""

    async def stage(name: str) -> None:
        if on_stage is not None:
            await on_stage(name)

    await stage(CACHE_CHECK)
    # accession_number is UNIQUE — one analysis per filing, ever.
    cached = await database.get_by_accession(payload.accession_number)
    ANALYSIS_CACHE.labels(result="hit" if cached else "miss").inc()
    if cached:
        return cached

    await stage(FETCHING_FILING)
    payload = await _verified(payload)

    return await single_flight(
        _inflight,
        payload.accession_number,
        lambda: _analyze(payload, background_tasks, stage),
    )


async def _analyze(
    payload: AnalysisRequest,
    background_tasks: BackgroundTasks,
    stage: Callable[[str], Awaitable[None]],
) -> AnalysisResponse:
    parked: _Unstored | None = unstored_cache.get(payload.accession_number)
    if parked is not None:
        await stage(STORING)
        stored = await _store(parked.row_data, parked.filing_text)
        unstored_cache.discard(payload.accession_number)
        _schedule_index(
            stored, parked.row_data["chunks_expected"], parked.filing_text, background_tasks
        )
        return stored

    filing_text, flags, segment_revenue = await _read_filing(payload, await _fetch_html(payload))

    # Consumed from the global daily budget only on cache misses that reach the
    # LLM (protects the shared Gemini free-tier quota).
    await require_quota()

    await stage(EXTRACTING)
    with llm_errors("LLM analysis failed for %s", payload.accession_number):
        analysis, model = await analyze_filing(
            filing_text,
            form_type=payload.form_type,
            company_name=payload.company_name,
            ticker=payload.ticker,
        )

    # Durable index target: without it a restart clears the in-process total and a partial
    # index reports itself complete (services/indexing.py).
    chunks_expected = len(embeddings.chunk_text(filing_text))
    profile = await _company_profile(payload.cik)
    # Concurrent duplicate inserts return the existing row.
    row_data = _row_data(payload, analysis, model, profile, flags, segment_revenue, chunks_expected)

    await stage(STORING)
    stored = await _store(row_data, filing_text)
    _schedule_index(stored, chunks_expected, filing_text, background_tasks)
    return stored


def _frame(event: str, data: dict) -> str:
    return f"event: {event}\ndata: {json.dumps(data)}\n\n"


def _error_frame(exc: HTTPException) -> dict:
    """A stream has no headers of its own, so `Retry-After` rides in the frame: the daily cap
    (3600) and Gemini's per-minute limit (60) are both 503s and need different copy."""
    data: dict = {"status": exc.status_code, "detail": exc.detail}
    retry_after = (exc.headers or {}).get("Retry-After")
    if retry_after is not None:
        data["retry_after"] = int(retry_after)
    return data


async def stream_analysis(payload: AnalysisRequest) -> AsyncGenerator[str, None]:
    """`stage` frames while the pipeline runs, then exactly one `result` or `error`.

    The pipeline runs in its own task rather than inline because `extracting` is a
    single long await: a generator cannot emit a keepalive during its own await.
    Stages arrive as `str`, the terminal frame as a tuple — that is the discriminator.

    The producer owns its index job rather than the response's `BackgroundTasks`: a client
    disconnect runs the response's background tasks early, before the producer has added
    the job, and the filing would then read "indexing" with nothing behind it."""
    queue: asyncio.Queue[str | tuple[str, dict]] = asyncio.Queue()

    async def produce() -> None:
        background_tasks = BackgroundTasks()
        try:
            stored = await run_analysis(payload, background_tasks, on_stage=queue.put)
            await queue.put(("result", stored.model_dump(mode="json")))
        except HTTPException as exc:
            await queue.put(("error", _error_frame(exc)))
        except Exception:
            logger.exception("Streaming analysis failed for %s", payload.accession_number)
            await queue.put(("error", {"status": 500, "detail": "Internal server error"}))
        await background_tasks()

    # Never cancelled on client disconnect: the daily quota unit is already spent by
    # then, so letting the store finish is what makes the user's retry a cache hit.
    producer = asyncio.create_task(produce())
    _producers.add(producer)
    producer.add_done_callback(_producers.discard)

    while True:
        try:
            item = await asyncio.wait_for(queue.get(), timeout=_KEEPALIVE_SECONDS)
        except TimeoutError:
            yield ": keepalive\n\n"
            continue
        if isinstance(item, str):
            yield _frame("stage", {"stage": item})
            continue
        event, data = item
        yield _frame(event, data)
        return
