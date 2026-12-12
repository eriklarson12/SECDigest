"""Background filing indexing for Q&A (roadmap 5.1): chunks and embeds after `POST /analysis` returns, via a FastAPI BackgroundTask.
One process-wide `_pacer` + `_lock` serialize jobs against Gemini's shared rate window — coordinates within a process only, so `Dockerfile` pins `--workers 1`."""

from __future__ import annotations

import asyncio
import logging
import time
from dataclasses import dataclass, replace
from typing import Literal

from app.services import database, embeddings

logger = logging.getLogger(__name__)

# The four states the Ask card renders. "complete" means every chunk landed; a run that
# stored some but not all is "partial" and says so, because an index missing two-thirds of
# a filing still answers questions — confidently, from the third it has.
INDEXING = "indexing"
COMPLETE = "complete"
PARTIAL = "partial"
UNAVAILABLE = "unavailable"


@dataclass(frozen=True)
class IndexStatus:
    state: Literal["indexing", "complete", "partial", "unavailable"]
    chunks_indexed: int
    chunks_total: int


# An "indexing" record with no live job is stale once it is this old. It covers the gap
# between mark_scheduled and a background task starting after the JSON response is sent.
_SCHEDULE_GRACE = 60.0

_pacer = embeddings.TokenPacer()
_lock = asyncio.Lock()
_status: dict[str, IndexStatus] = {}
# Kept beside _status rather than on IndexStatus, which is frozen and returned to the router.
_scheduled_at: dict[str, float] = {}
# Jobs entered, including those queued behind _lock: a queued job is live.
_running: set[str] = set()
_clock = time.monotonic


def reset() -> None:
    """Clear process state — test seam, since these singletons outlive a test."""
    global _pacer, _lock
    _status.clear()
    _scheduled_at.clear()
    _running.clear()
    _pacer = embeddings.TokenPacer()
    _lock = asyncio.Lock()


def mark_scheduled(accession_number: str, chunks_total: int) -> None:
    """Record a filing as queued *before* the response returns.
    BackgroundTasks only start once the response is sent; without this the first poll would wrongly report "unavailable"."""
    _status[accession_number] = IndexStatus(INDEXING, 0, chunks_total)
    _scheduled_at[accession_number] = _clock()


async def run_index(accession_number: str, filing_text: str) -> None:
    """Index one filing to completion. Never raises — nobody is listening.
    Serialized on `_lock` and paced by `_pacer`; `resume=True` tops up a filing left partial by an earlier attempt."""
    _running.add(accession_number)
    try:
        await _run_index(accession_number, filing_text)
    finally:
        _running.discard(accession_number)


async def _run_index(accession_number: str, filing_text: str) -> None:
    async with _lock:
        try:
            await embeddings.index_filing(
                accession_number, filing_text, pacer=_pacer, resume=True
            )
        except Exception:
            logger.warning(
                "Background indexing failed for %s", accession_number, exc_info=True
            )

        # The DB, not the return value, decides the outcome: a run that failed
        # halfway still leaves answerable chunks behind.
        try:
            indexed = await database.chunk_count(accession_number)
        except Exception:
            logger.warning(
                "Could not read chunk count for %s", accession_number, exc_info=True
            )
            # Left in place, the "indexing" record would outlive the job; without it the
            # next poll reads the stored count against chunks_expected.
            _status.pop(accession_number, None)
            return

    record = _status.get(accession_number)
    total = record.chunks_total if record else indexed
    # Any stored chunk makes the filing answerable, so the card stops waiting either way.
    # A short index is a backfill job, not a reason to poll forever — but it is reported
    # as partial rather than complete, so the gap is visible instead of implied.
    state = COMPLETE if indexed >= total else (PARTIAL if indexed else UNAVAILABLE)
    _status[accession_number] = IndexStatus(state, indexed, total)

    # A centroid is only written for a filing whose index is whole (roadmap 9.1): one built
    # from a third of a filing's language would sit in the peer corpus misrepresenting it.
    # Advisory, so a failure is swallowed exactly as the profile lookup in run_analysis is —
    # the centroid is derived from the database, so the next /reindex or a backfill run
    # repairs it, and losing one must not turn a finished index into an error.
    if state == COMPLETE and indexed:
        try:
            await database.upsert_filing_vector(accession_number)
        except Exception:
            logger.warning(
                "Centroid write failed for %s", accession_number, exc_info=True
            )

    if not indexed:
        logger.warning("Indexed 0 chunks for %s — Q&A unavailable", accession_number)
    elif indexed < total:
        logger.warning(
            "Partial index for %s: %d/%d chunks — run scripts/backfill_chunks.py",
            accession_number,
            indexed,
            total,
        )
    else:
        logger.info("Indexed %d chunks for %s", indexed, accession_number)


async def status_for(
    accession_number: str, chunks_expected: int | None = None
) -> IndexStatus:
    """Coverage for one filing; the stored chunk count is the source of truth.
    `chunks_expected` is the analyses row's durable total — pass it so coverage survives the
    restart that clears `_status`, which otherwise reports a partial index as 24 of 24."""
    indexed = await database.chunk_count(accession_number)
    record = _status.get(accession_number)

    if record is not None and record.state == INDEXING:
        if not _is_stale(accession_number):
            return replace(record, chunks_indexed=indexed)
        # No job behind it, so it would read "indexing" until a restart and hide the Ask
        # card's repair button. The stored count is the truth.
        _status.pop(accession_number, None)
        _scheduled_at.pop(accession_number, None)
        record = None

    # Nothing scheduled in this process: a pre-feature analysis, or one whose record a restart
    # cleared. Fall back to the stored total; without one, what's indexed is all we can claim.
    total = record.chunks_total if record is not None else (chunks_expected or indexed)
    if not indexed:
        return IndexStatus(UNAVAILABLE, 0, total)
    return IndexStatus(COMPLETE if indexed >= total else PARTIAL, indexed, total)


def _is_stale(accession_number: str) -> bool:
    if accession_number in _running:
        return False
    scheduled = _scheduled_at.get(accession_number)
    return scheduled is not None and _clock() - scheduled > _SCHEDULE_GRACE
