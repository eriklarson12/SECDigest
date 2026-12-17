"""Tiny in-memory TTL cache for EDGAR-derived responses.
Single dyno makes in-memory correct (same reasoning as app/quota.py) — no external deps or threads."""

from __future__ import annotations

import asyncio
import time
from collections.abc import Callable, Coroutine
from typing import Any, TypeVar

T = TypeVar("T")


class TTLCache:
    def __init__(self, ttl_seconds: int, max_entries: int) -> None:
        self._ttl = ttl_seconds
        self._max = max_entries
        # dict preserves insertion order — oldest-inserted is evicted first
        self._data: dict[str, tuple[float, Any]] = {}
        self._generation = 0

    def get(self, key: str) -> Any | None:
        item = self._data.get(key)
        if item is None:
            return None
        inserted_at, value = item
        if time.monotonic() - inserted_at > self._ttl:
            del self._data[key]
            return None
        return value

    def generation(self) -> int:
        return self._generation

    def set(self, key: str, value: Any, *, generation: int | None = None) -> None:
        """With `generation` (read before the value was fetched), a `clear` or `discard` since
        then drops the value instead: it was read before the write that invalidated it."""
        if generation is not None and generation != self._generation:
            return
        if key in self._data:
            del self._data[key]
        elif len(self._data) >= self._max:
            del self._data[next(iter(self._data))]
        self._data[key] = (time.monotonic(), value)

    def discard(self, key: str) -> None:
        self._data.pop(key, None)
        self._generation += 1

    def clear(self) -> None:
        """Drops every entry. Writers call it to invalidate `list_cache`, and conftest resets
        every cache with it."""
        self._data.clear()
        self._generation += 1


async def single_flight(
    inflight: dict[str, asyncio.Task[T]],
    key: str,
    factory: Callable[[], Coroutine[Any, Any, T]],
) -> T:
    """Run `factory` once per key across concurrent callers; every caller gets its result or
    its exception. Shielded because awaiting a task propagates the awaiter's cancellation into
    it, and one disconnect must not cancel the work the others are waiting on. In-process
    only, which holds because `Dockerfile` pins `--workers 1`."""
    task = inflight.get(key)
    if task is None:
        task = asyncio.create_task(factory())
        inflight[key] = task
        task.add_done_callback(lambda _: inflight.pop(key, None))
    return await asyncio.shield(task)


filings_cache = TTLCache(ttl_seconds=900, max_entries=500)
# The analysis list (roadmap 10.2). Unlike every other entry here this caches our own
# database, not EDGAR: Supabase serializes concurrent reads, so a burst against /history
# or /benchmark degraded linearly no matter what the client did. Every writer that can
# change a listed row clears it (`database._create_analysis_sync`,
# `_set_chunks_expected_sync`, `_set_company_profile_sync`, `_set_flags_sync`,
# `_set_segments_sync`), so the TTL is a backstop for writes from *another* process — the
# backfill scripts — and not what keeps it fresh. A read in flight across one of those
# writes is not stored (roadmap 19.8: `TTLCache.set`'s `generation`).
list_cache = TTLCache(ttl_seconds=60, max_entries=200)
financials_cache = TTLCache(ttl_seconds=3600, max_entries=500)
# EDGAR's submissions document (roadmap 19.7), keyed on the padded CIK, holding `edgar._Recent`:
# six columns of `filings.recent` as tuples plus the parsed profile. Never the body (4.65 MB for
# JPM) or the parsed dict (18.4 MB). JPM's entry measured 4.53 MB under tracemalloc on 2026-12-17,
# for 26,572 rows covering one year, so 14 entries stay under 64 MB. A filer with ~1,000 rows is
# a small fraction of that. Every caller of get_filings and get_company_profile reads through it,
# so a cold company page costs one download instead of four.
submissions_cache = TTLCache(ttl_seconds=900, max_entries=14)
# Holds the parsed CompanyProfile, never the submissions body it came from: those run to
# 4.4 MB decompressed for a prolific filer like JPM, and 500 of them would not fit the dyno.
# A day is safe — a filer's SIC changes on the order of never.
profile_cache = TTLCache(ttl_seconds=86_400, max_entries=500)
# Keyed on the padded SIC, holding the intersected and ranked peer list — never the ~90 KB of
# XML per page it came from. A day is safe for the same reason profile_cache is, and the long
# TTL is what keeps a six-page feed scan inside SEC fair access.
peers_cache = TTLCache(ttl_seconds=86_400, max_entries=200)
# Fallback documents for EDGAR's companyconcept fault: some filers answer 200 with no facts at all
# while companyfacts holds them (see _has_no_facts). One entry is ~5 MB parsed, so this stays tiny —
# it only has to outlive the concept fetches of a single request, and financials_cache covers the
# repeat visit for an hour after that.
company_facts_cache = TTLCache(ttl_seconds=600, max_entries=2)
# Population frames from the XBRL frames API (roadmap 9.4). A closed period's frame never changes,
# so a day is conservative. Holds the sorted values + a cik map, never the parsed body: the
# NetIncomeLoss CY2025 frame is 3,286 KB of Python objects that way and 752 KB this way (measured).
# One period fills 10 entries: 7 concept frames, the 2 merged multi-concept metrics, and the
# resolved period itself. ~6 MB at ~0.7 MB a frame, and 24 leaves room to cross a period rollover
# without evicting a live frame on a 512 MB dyno.
frames_cache = TTLCache(ttl_seconds=86_400, max_entries=24)
# Language drift (roadmap 12.1), keyed "new:old" on accession numbers. Both filings are
# immutable and only a complete index is ever cached, so a day is a backstop for nothing.
drift_cache = TTLCache(ttl_seconds=86_400, max_entries=500)
# Insider activity (roadmap 12.5), keyed on the padded CIK, holding the parsed response. Six hours
# because a cold fill costs up to 21 EDGAR requests and Form 4s land at most a few a day.
insiders_cache = TTLCache(ttl_seconds=21_600, max_entries=500)
# Pay versus performance (roadmap 15.1), keyed on the padded CIK. A proxy is filed once a year,
# so a day is generous; an empty result is cached too, since "no tagged table" is just as stable.
pay_cache = TTLCache(ttl_seconds=86_400, max_entries=500)
# Stored earnings-release summaries (roadmap 15.3), keyed on the unpadded CIK. Our own database,
# read on every company page load. `database.create_earnings_summary` discards the company's
# entry, so the TTL only matters for a write from another process.
earnings_cache = TTLCache(ttl_seconds=600, max_entries=500)
# Net-loss base rates (roadmap 17.3), keyed on the unpadded CIK. `ml.score` rewrites the table
# once a year from another process, so nothing invalidates this and a day of lag is harmless.
loss_base_rate_cache = TTLCache(ttl_seconds=86_400, max_entries=500)
# Ask-across-filings scope (roadmap 13.2), keyed on the unpadded CIK. Our own database, like
# list_cache: a company page load would otherwise run the RPC on every visit. A minute, because
# a newly analysed filing should reach the panel about as fast as it reaches /history.
ask_scope_cache = TTLCache(ttl_seconds=60, max_entries=500)
# Analyses that were paid for and failed to store (roadmap 19.2), keyed on the dashless
# accession. A retry stores the parked row instead of spending another unit and another
# extraction. 20 entries at the 600k-character filing cap is about 12 MB.
unstored_cache = TTLCache(ttl_seconds=900, max_entries=20)
