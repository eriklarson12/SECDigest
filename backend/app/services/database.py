from __future__ import annotations

import asyncio
import datetime
import time
from collections import Counter
from typing import cast

import httpx
from postgrest.constants import DEFAULT_POSTGREST_CLIENT_TIMEOUT
from postgrest.exceptions import APIError
from postgrest.types import CountMethod, ReturnMethod
from supabase import create_client, Client, ClientOptions

from app.cache import earnings_cache, list_cache, loss_base_rate_cache
from app.config import settings
from app.models.schemas import (
    AnalysisResponse,
    CompanyProfile,
    EarningsSummary,
    LossBaseRate,
    RedFlag,
    SectorCount,
    SegmentRevenue,
)
from app.services.company_names import clean_company_name


_client: Client | None = None

_UNIQUE_VIOLATION = "23505"

# Rows carrying no review office are a NULL, which no query param can express. This value
# is the wire name for that bucket; EDGAR never sends it as a real ownerOrg.
UNCLASSIFIED_OWNER_ORG = "unclassified"

_SECTOR_PAGE = 1000


# postgrest builds its session with http2=True, which multiplexes every request onto one
# TCP connection. Supabase drops that connection under a burst and httpcore then fails every
# request sharing it: 78 of 240 lost at 80 concurrent, against 0 over HTTP/1.1
# (loadtest/README.md). Passing our own client is the only way to turn HTTP/2 off, and doing
# so skips postgrest's own construction — base_url, follow_redirects and its 120s timeout are
# restated here because httpx's 5s default would start cutting off the paged reads.
# `http2` and `limits` sit on the transport: httpx ignores both on a client given one.
def _build_http_client() -> httpx.Client:
    return httpx.Client(
        base_url=f"{settings.supabase_url}/rest/v1",
        transport=_ClockSkewRetry(
            http2=False,
            limits=httpx.Limits(max_connections=64, max_keepalive_connections=32),
        ),
        follow_redirects=True,
        timeout=DEFAULT_POSTGREST_CLIENT_TIMEOUT,
    )


# PostgREST rejected a request's JWT as issued in the future (PGRST303, a live 500 on
# 2026-11-01). The token is minted on Supabase's side from the secret key, so this is their
# clock skew and it clears in moments. It is refused before any SQL runs, so resending is
# safe for writes too.
_CLOCK_SKEW_CODE = "PGRST303"
_CLOCK_SKEW_RETRY_SECONDS = 0.5


def _is_clock_skew(response: httpx.Response) -> bool:
    if response.status_code != 401:
        return False
    response.read()
    try:
        return response.json().get("code") == _CLOCK_SKEW_CODE
    except ValueError:
        return False


class _ClockSkewRetry(httpx.HTTPTransport):
    """Resends a request once when PostgREST rejects its token for clock skew."""

    def handle_request(self, request: httpx.Request) -> httpx.Response:
        response = super().handle_request(request)
        if not _is_clock_skew(response):
            return response
        response.close()
        time.sleep(_CLOCK_SKEW_RETRY_SECONDS)
        return super().handle_request(request)


def _get_client() -> Client:
    global _client
    if _client is None:
        _client = create_client(
            settings.supabase_url,
            settings.supabase_key,
            options=ClientOptions(httpx_client=_build_http_client()),
        )
    return _client


def _row_to_response(row: dict) -> AnalysisResponse:
    return AnalysisResponse(
        id=row["id"],
        accession_number=row["accession_number"],
        cik=row["cik"],
        ticker=row["ticker"],
        company_name=clean_company_name(row["company_name"]),
        form_type=row["form_type"],
        filing_date=row.get("filing_date"),
        revenue_current=row.get("revenue_current"),
        revenue_yoy_change_pct=row.get("revenue_yoy_change_pct"),
        net_income_current=row.get("net_income_current"),
        net_income_yoy_change_pct=row.get("net_income_yoy_change_pct"),
        risk_factors=row.get("risk_factors", []),
        management_guidance=row.get("management_guidance"),
        summary=row.get("summary"),
        chunks_expected=row.get("chunks_expected"),
        sic=row.get("sic"),
        sic_description=row.get("sic_description"),
        owner_org=row.get("owner_org"),
        flags=row.get("flags") or [],
        segments=row.get("segments"),
        model=row.get("model"),
        created_at=row["created_at"],
    )


# The supabase client is synchronous — every call goes through asyncio.to_thread
# so it never blocks the event loop (backend/CLAUDE.md).

def _get_by_accession_sync(accession_number: str) -> AnalysisResponse | None:
    result = (
        _get_client()
        .table("analyses")
        .select("*")
        .eq("accession_number", accession_number)
        .limit(1)
        .execute()
    )
    if result.data:
        return _row_to_response(cast(dict, result.data[0]))
    return None


async def get_by_accession(accession_number: str) -> AnalysisResponse | None:
    return await asyncio.to_thread(_get_by_accession_sync, accession_number)


def _create_analysis_sync(data: dict) -> AnalysisResponse:
    try:
        result = _get_client().table("analyses").insert(data).execute()
    except APIError as e:
        # Concurrent request analyzed the same filing first — return its row
        if getattr(e, "code", None) == _UNIQUE_VIOLATION:
            existing = _get_by_accession_sync(data["accession_number"])
            if existing:
                return existing
        raise
    # A new row can land on any page of any filter, so the whole list cache goes.
    list_cache.clear()
    return _row_to_response(cast(dict, result.data[0]))


async def create_analysis(data: dict) -> AnalysisResponse:
    """Insert a new analysis row and return it (or the existing row on a
    concurrent duplicate insert)."""
    return await asyncio.to_thread(_create_analysis_sync, data)


def _get_by_id_sync(analysis_id: int) -> AnalysisResponse | None:
    result = (
        _get_client()
        .table("analyses")
        .select("*")
        .eq("id", analysis_id)
        .limit(1)
        .execute()
    )
    if result.data:
        return _row_to_response(cast(dict, result.data[0]))
    return None


async def get_by_id(analysis_id: int) -> AnalysisResponse | None:
    return await asyncio.to_thread(_get_by_id_sync, analysis_id)


def _apply_owner_org(query, owner_org: str):
    """The unclassified bucket is a NULL, not a value, so it cannot come through `.eq()`."""
    if owner_org == UNCLASSIFIED_OWNER_ORG:
        return query.is_("owner_org", "null")
    return query.eq("owner_org", owner_org)


def _list_analyses_sync(
    limit: int,
    offset: int,
    ticker: str | None,
    sic: str | None,
    owner_org: str | None,
    q: str | None = None,
    cik: str | None = None,
) -> tuple[list[AnalysisResponse], int]:
    # One request, not two. PostgREST reports the match total in Content-Range, and it
    # counts the whole filtered set rather than the returned window — so the page and its
    # total come back together and cannot disagree about which filters were applied.
    query = _get_client().table("analyses").select("*", count=CountMethod.exact)
    if ticker:
        query = query.eq("ticker", ticker)
    if cik:
        query = query.eq("cik", cik)
    if sic:
        query = query.eq("sic", sic)
    if owner_org:
        query = _apply_owner_org(query, owner_org)
    if q:
        # PostgREST's wildcard is `*`, not `%`. The quotes let `.` and spaces through; the
        # router has already refused `,()` and `"`.
        query = query.or_(f'ticker.ilike."{q}*",company_name.ilike."*{q}*"')
    result = (
        query.order("created_at", desc=True)
        .range(offset, offset + limit - 1)
        .execute()
    )

    analyses = [_row_to_response(cast(dict, row)) for row in result.data]
    return analyses, result.count or 0


async def list_analyses(
    limit: int = 20,
    offset: int = 0,
    ticker: str | None = None,
    sic: str | None = None,
    owner_org: str | None = None,
    q: str | None = None,
    cik: str | None = None,
) -> tuple[list[AnalysisResponse], int]:
    """List analyses ordered by creation date, optionally filtered by ticker, unpadded CIK,
    SEC industry code, SEC review office, and `q` (ticker prefix or company-name substring).
    Filters AND.

    Served from `list_cache` when possible (roadmap 10.2). Every filter is part of the key:
    one missing would serve one filter's rows under another's."""
    key = f"{limit}:{offset}:{ticker}:{cik}:{sic}:{owner_org}:{q}"
    cached = list_cache.get(key)
    if cached is None:
        generation = list_cache.generation()
        cached = await asyncio.to_thread(
            _list_analyses_sync, limit, offset, ticker, sic, owner_org, q, cik
        )
        list_cache.set(key, cached, generation=generation)
    analyses, total = cached
    # A copy, so a caller that mutates the list cannot corrupt the cached entry.
    return list(analyses), total


def _sector_counts_sync() -> list[SectorCount]:
    client = _get_client()
    counts: Counter[str | None] = Counter()
    offset = 0

    # Paged, not one `.select()`: PostgREST caps a response at 1000 rows and truncates
    # silently, and a count that quietly stops counting is worse than a slow one.
    while True:
        result = (
            client.table("analyses")
            .select("owner_org")
            .range(offset, offset + _SECTOR_PAGE - 1)
            .execute()
        )
        rows = result.data or []
        # EDGAR sends absent fields as empty strings, so `''` must fold into the null
        # bucket rather than becoming a sector of its own (docs/edgar.md).
        counts.update(cast(dict, row).get("owner_org") or None for row in rows)
        offset += len(rows)
        if len(rows) < _SECTOR_PAGE:
            break

    return [SectorCount(owner_org=k, count=v) for k, v in counts.items()]


async def sector_counts() -> list[SectorCount]:
    """How many stored analyses sit under each SEC review office, unordered (roadmap 8.5)."""
    return await asyncio.to_thread(_sector_counts_sync)


# --- Filing chunks (Q&A retrieval, roadmap 5.1): embeddings cross the wire as JSON arrays;
# "[0.1,0.2,…]" is pgvector's own text input format, so the VECTOR(768) cast needs no client-side encoding.

def _insert_chunks_sync(
    accession_number: str, chunks: list[tuple[int, str, list[float]]]
) -> None:
    rows = [
        {
            "accession_number": accession_number,
            "chunk_index": index,
            "content": content,
            "embedding": embedding,
        }
        for index, content, embedding in chunks
    ]
    try:
        _get_client().table("filing_chunks").insert(rows).execute()
    except APIError as e:
        # A concurrent request indexed the same filing first — its rows are
        # equivalent, so treat the unique violation as success.
        if getattr(e, "code", None) == _UNIQUE_VIOLATION:
            return
        raise


async def insert_chunks(
    accession_number: str, chunks: list[tuple[int, str, list[float]]]
) -> None:
    """Bulk-insert (chunk_index, content, embedding) rows for one filing."""
    if not chunks:
        return
    await asyncio.to_thread(_insert_chunks_sync, accession_number, chunks)


def _set_chunks_expected_sync(accession_number: str, total: int) -> None:
    (
        _get_client()
        .table("analyses")
        .update({"chunks_expected": total})
        .eq("accession_number", accession_number)
        .execute()
    )
    list_cache.clear()


async def set_chunks_expected(accession_number: str, total: int) -> None:
    """Record the filing's chunk total, recomputed from its text.
    Repairs rows stored before the column existed, whose NULL total makes any index look complete."""
    await asyncio.to_thread(_set_chunks_expected_sync, accession_number, total)


def _set_company_profile_sync(cik: str, profile: CompanyProfile) -> int:
    result = (
        _get_client()
        .table("analyses")
        .update(
            {
                "sic": profile.sic,
                "sic_description": profile.sic_description,
                "owner_org": profile.owner_org,
            }
        )
        .eq("cik", cik)
        .execute()
    )
    list_cache.clear()
    return len(result.data or [])


async def set_company_profile(cik: str, profile: CompanyProfile) -> int:
    """Stamp a company's SEC classification onto every stored analysis of it, returning the row count.
    By CIK, not accession: the classification is a property of the filer, so all its filings move together."""
    return await asyncio.to_thread(_set_company_profile_sync, cik, profile)


def _set_flags_sync(analysis_id: int, flags: list[RedFlag]) -> None:
    (
        _get_client()
        .table("analyses")
        .update({"flags": [flag.model_dump() for flag in flags]})
        .eq("id", analysis_id)
        .execute()
    )
    list_cache.clear()


async def set_flags(analysis_id: int, flags: list[RedFlag]) -> None:
    """Rewrite one analysis's red flags (scripts/backfill_flags.py, roadmap 12.4)."""
    await asyncio.to_thread(_set_flags_sync, analysis_id, flags)


def _set_segments_sync(analysis_id: int, segments: SegmentRevenue) -> None:
    (
        _get_client()
        .table("analyses")
        .update({"segments": segments.model_dump()})
        .eq("id", analysis_id)
        .execute()
    )
    list_cache.clear()


async def set_segments(analysis_id: int, segments: SegmentRevenue) -> None:
    """Write one analysis's revenue breakdown (scripts/backfill_segments.py, roadmap 12.8)."""
    await asyncio.to_thread(_set_segments_sync, analysis_id, segments)


def _chunk_count_sync(accession_number: str) -> int:
    result = (
        _get_client()
        .table("filing_chunks")
        .select("id", count=CountMethod.exact)
        .eq("accession_number", accession_number)
        .limit(1)
        .execute()
    )
    return result.count or 0


async def chunk_count(accession_number: str) -> int:
    """Doubles as the resume point for a partial index and as the durable
    source of truth behind GET /analysis/{id}/index-status."""
    return await asyncio.to_thread(_chunk_count_sync, accession_number)


# PostgREST's `or_` filter spells its wildcard `*`, unlike the `.ilike()` method,
# which takes `%`. With `%` here the filter parses fine and matches nothing.
_SCALE_FILTER = (
    "content.ilike.*in millions*,"
    "content.ilike.*in thousands*,"
    "content.ilike.*in billions*"
)


def _find_scale_chunks_sync(
    accession_number: str, near_chunk_index: int, limit: int
) -> list[str]:
    client = _get_client()

    def query(descending: bool, before: int | None):
        q = (
            client.table("filing_chunks")
            .select("content")
            .eq("accession_number", accession_number)
            .or_(_SCALE_FILTER)
        )
        if before is not None:
            q = q.lte("chunk_index", before)
        return q.order("chunk_index", desc=descending).limit(limit).execute()

    result = query(descending=True, before=near_chunk_index)
    if not result.data:
        # The chunk sits above every declaration — fall back to the filing's first.
        result = query(descending=False, before=None)
    return [cast(dict, row)["content"] for row in result.data]


async def find_scale_chunks(
    accession_number: str, near_chunk_index: int, limit: int = 3
) -> list[str]:
    """Chunks that declare a unit scale, nearest at-or-above the given index first.
    Prefilter only — `services/units.py` decides which is a real declaration."""
    return await asyncio.to_thread(
        _find_scale_chunks_sync, accession_number, near_chunk_index, limit
    )


def _match_chunks_sync(
    accession_number: str, embedding: list[float], k: int
) -> list[dict]:
    result = (
        _get_client()
        .rpc(
            "match_chunks",
            {
                "p_accession": accession_number,
                "p_embedding": embedding,
                "p_k": k,
            },
        )
        .execute()
    )
    return cast(list[dict], result.data or [])


async def match_chunks(
    accession_number: str, embedding: list[float], k: int = 6
) -> list[dict]:
    """Nearest chunks for one filing by cosine distance (pgvector `<=>`)."""
    return await asyncio.to_thread(_match_chunks_sync, accession_number, embedding, k)


# --- Ask across a company's filings (roadmap 13.2). `cik` MUST be unpadded, as stored.

def _company_indexed_filings_sync(cik: str, limit: int) -> list[dict]:
    result = (
        _get_client()
        .rpc("company_indexed_filings", {"p_cik": cik, "p_limit": limit})
        .execute()
    )
    return cast(list[dict], result.data or [])


async def company_indexed_filings(cik: str, limit: int) -> list[dict]:
    """The company's latest `limit` analyses that have at least one chunk, newest first."""
    return await asyncio.to_thread(_company_indexed_filings_sync, cik, limit)


def _match_company_chunks_sync(
    cik: str, embedding: list[float], per_filing: int, filings: int
) -> list[dict]:
    result = (
        _get_client()
        .rpc(
            "match_company_chunks",
            {
                "p_cik": cik,
                "p_embedding": embedding,
                "p_per_filing": per_filing,
                "p_filings": filings,
            },
        )
        .execute()
    )
    return cast(list[dict], result.data or [])


async def match_company_chunks(
    cik: str, embedding: list[float], per_filing: int, filings: int
) -> list[dict]:
    """The best `per_filing` chunks from each of the company's latest `filings` indexed filings.
    Callers pick the final K with `retrieval.select_balanced`."""
    return await asyncio.to_thread(
        _match_company_chunks_sync, cik, embedding, per_filing, filings
    )


# --- Language peers (roadmap 9.1): per-filing centroids over the chunk embeddings above.
# Nothing here ever reads an `embedding` back. PostgREST renders VECTOR as a JSON string and a
# filing's chunks are ~1.4 MB of them, so the averaging happens in Postgres; the wrappers below
# only pass an accession number and read scalars.

def _upsert_filing_vector_sync(accession_number: str) -> int:
    result = (
        _get_client()
        .rpc("upsert_filing_vector", {"p_accession": accession_number})
        .execute()
    )
    return cast(int, result.data or 0)


async def upsert_filing_vector(accession_number: str) -> int:
    """Recompute one filing's centroid from its stored chunks. Returns the chunk count
    averaged, 0 when the filing has none. Idempotent, so the index hook, /reindex and
    scripts/backfill_vectors.py all reach it by the same path."""
    return await asyncio.to_thread(_upsert_filing_vector_sync, accession_number)


def _match_companies_sync(accession_number: str, k: int) -> list[dict]:
    result = (
        _get_client()
        .rpc("match_companies", {"p_accession": accession_number, "p_k": k})
        .execute()
    )
    return cast(list[dict], result.data or [])


async def match_companies(accession_number: str, k: int = 5) -> list[dict]:
    """Filings whose centroid sits nearest this one's, one per company, the subject's own
    cik excluded. Both rules live in the RPC — see schema.sql for why they differ."""
    return await asyncio.to_thread(_match_companies_sync, accession_number, k)


def _filing_drift_sync(new_accession: str, old_accession: str) -> list[dict]:
    result = (
        _get_client()
        .rpc("filing_drift", {"p_new": new_accession, "p_old": old_accession})
        .execute()
    )
    return cast(list[dict], result.data or [])


async def filing_drift(new_accession: str, old_accession: str) -> list[dict]:
    """Each chunk of the newer filing with its best cosine match in the older one. Computed in
    Postgres: embeddings never cross the wire (see upsert_filing_vector)."""
    return await asyncio.to_thread(_filing_drift_sync, new_accession, old_accession)


def _chunk_contents_sync(accession_number: str, indexes: list[int]) -> dict[int, str]:
    result = (
        _get_client()
        .table("filing_chunks")
        .select("chunk_index, content")
        .eq("accession_number", accession_number)
        .in_("chunk_index", indexes)
        .execute()
    )
    rows = cast(list[dict], result.data or [])
    return {row["chunk_index"]: row["content"] for row in rows}


async def chunk_contents(accession_number: str, indexes: list[int]) -> dict[int, str]:
    """Text of the named chunks only. Drift reads the few that fell under the threshold, never
    a whole filing."""
    if not indexes:
        return {}
    return await asyncio.to_thread(_chunk_contents_sync, accession_number, indexes)


_CHUNK_PAGE = 500


def _all_chunk_contents_sync(accession_number: str) -> list[str]:
    out: list[str] = []
    start = 0
    while True:
        result = (
            _get_client()
            .table("filing_chunks")
            .select("content")
            .eq("accession_number", accession_number)
            .order("chunk_index")
            .range(start, start + _CHUNK_PAGE - 1)
            .execute()
        )
        rows = cast(list[dict], result.data or [])
        out.extend(row["content"] for row in rows)
        if len(rows) < _CHUNK_PAGE:
            return out
        start += _CHUNK_PAGE


async def all_chunk_contents(accession_number: str) -> list[str]:
    """A filing's chunk texts in order, no embeddings. Drift reads the prior filing whole, once
    per cached pair, to tell moved text from new text."""
    return await asyncio.to_thread(_all_chunk_contents_sync, accession_number)


def _filing_vector_chunks_sync(accession_number: str) -> int | None:
    result = (
        _get_client()
        .table("filing_vectors")
        .select("chunks")
        .eq("accession_number", accession_number)
        .limit(1)
        .execute()
    )
    rows = result.data or []
    return cast(int, cast(dict, rows[0])["chunks"]) if rows else None


async def filing_vector_chunks(accession_number: str) -> int | None:
    """Chunks behind a stored centroid, or None when the filing has none. Separates
    "this filing cannot be placed" from "nothing sits near it", which an empty peer
    list cannot express on its own."""
    return await asyncio.to_thread(_filing_vector_chunks_sync, accession_number)


def _filing_vector_counts_sync() -> dict[str, int]:
    client = _get_client()
    counts: dict[str, int] = {}
    offset = 0

    # Paged for the same reason sector_counts is: PostgREST truncates at 1000 rows silently.
    while True:
        result = (
            client.table("filing_vectors")
            .select("accession_number,chunks")
            .range(offset, offset + _SECTOR_PAGE - 1)
            .execute()
        )
        rows = result.data or []
        for row in rows:
            entry = cast(dict, row)
            counts[entry["accession_number"]] = entry["chunks"]
        offset += len(rows)
        if len(rows) < _SECTOR_PAGE:
            break

    return counts


async def filing_vector_counts() -> dict[str, int]:
    """Every stored centroid's chunk count, keyed by accession number. One read for the
    whole corpus, so the backfill doesn't ask per filing."""
    return await asyncio.to_thread(_filing_vector_counts_sync)


# --- Daily LLM budget (roadmap 3.3): the RPC increments and checks in one
# statement, so two concurrent requests can't both pass a cap read separately.

def _increment_daily_usage_sync(day: datetime.date, cap: int) -> bool:
    result = (
        _get_client()
        .rpc("increment_daily_usage", {"p_day": day.isoformat(), "p_cap": cap})
        .execute()
    )
    return cast(bool, result.data)


async def increment_daily_usage(day: datetime.date, cap: int) -> bool:
    """Consume one unit of the day's budget; False once the cap is spent."""
    return await asyncio.to_thread(_increment_daily_usage_sync, day, cap)


# --- Daily embedding-request budget: the ceiling that actually binds. Gemini counts one
# request per text, so an analysis worth 1 unit above is worth 50-330 here.

def _increment_embedding_usage_sync(day: datetime.date, cap: int, amount: int) -> bool:
    result = (
        _get_client()
        .rpc(
            "increment_embedding_usage",
            {"p_day": day.isoformat(), "p_cap": cap, "p_amount": amount},
        )
        .execute()
    )
    return cast(bool, result.data)


async def increment_embedding_usage(day: datetime.date, cap: int, amount: int) -> bool:
    """Reserve `amount` embedding requests from the day's budget; False once the cap is spent."""
    return await asyncio.to_thread(_increment_embedding_usage_sync, day, cap, amount)


def _embedding_usage_sync(day: datetime.date) -> int:
    result = (
        _get_client()
        .table("embedding_usage")
        .select("count")
        .eq("day", day.isoformat())
        .limit(1)
        .execute()
    )
    if result.data:
        return cast(dict, result.data[0])["count"]
    return 0


async def embedding_usage(day: datetime.date) -> int:
    """Requests already spent today. Read-only, so a pre-flight check costs no budget."""
    return await asyncio.to_thread(_embedding_usage_sync, day)


# --- Earnings-release summaries (roadmap 15.3) ---

_EARNINGS_TABLE = "earnings_summaries"


def _get_earnings_summary_sync(accession_number: str) -> EarningsSummary | None:
    result = (
        _get_client()
        .table(_EARNINGS_TABLE)
        .select("*")
        .eq("accession_number", accession_number)
        .limit(1)
        .execute()
    )
    if result.data:
        return EarningsSummary.model_validate(result.data[0])
    return None


async def get_earnings_summary(accession_number: str) -> EarningsSummary | None:
    return await asyncio.to_thread(_get_earnings_summary_sync, accession_number)


def _list_earnings_summaries_sync(cik: str) -> list[EarningsSummary]:
    result = (
        _get_client()
        .table(_EARNINGS_TABLE)
        .select("*")
        .eq("cik", cik)
        .order("created_at", desc=True)
        .execute()
    )
    return [EarningsSummary.model_validate(row) for row in result.data]


async def list_earnings_summaries(cik: str) -> list[EarningsSummary]:
    """Every stored summary for one company (unpadded CIK), served from `earnings_cache`."""
    cached = earnings_cache.get(cik)
    if cached is not None:
        return cached
    generation = earnings_cache.generation()
    summaries = await asyncio.to_thread(_list_earnings_summaries_sync, cik)
    earnings_cache.set(cik, summaries, generation=generation)
    return summaries


def _create_earnings_summary_sync(data: dict) -> EarningsSummary:
    try:
        result = _get_client().table(_EARNINGS_TABLE).insert(data).execute()
    except APIError as e:
        # A concurrent request summarized the same release first: return its row.
        if getattr(e, "code", None) == _UNIQUE_VIOLATION:
            existing = _get_earnings_summary_sync(data["accession_number"])
            if existing:
                return existing
        raise
    earnings_cache.discard(data["cik"])
    return EarningsSummary.model_validate(result.data[0])


async def create_earnings_summary(data: dict) -> EarningsSummary:
    return await asyncio.to_thread(_create_earnings_summary_sync, data)


# --- Net-loss base rates (roadmap 17.3) ---

_LOSS_TABLE = "loss_base_rates"
_LOSS_UPSERT_BATCH = 500


def _get_loss_base_rate_sync(cik: str) -> LossBaseRate | None:
    result = _get_client().table(_LOSS_TABLE).select("*").eq("cik", cik).limit(1).execute()
    if result.data:
        return LossBaseRate.model_validate(result.data[0])
    return None


async def get_loss_base_rate(cik: str) -> LossBaseRate | None:
    """One company's stored rate (unpadded CIK), served from `loss_base_rate_cache`."""
    cached = loss_base_rate_cache.get(cik)
    if cached is not None:
        return cached
    rate = await asyncio.to_thread(_get_loss_base_rate_sync, cik)
    if rate is not None:
        loss_base_rate_cache.set(cik, rate)
    return rate


def replace_loss_base_rates(rates: list[LossBaseRate]) -> int:
    """Upsert one scoring run, then delete every row scored from an earlier calendar year.

    Sync, because only the offline `ml.score` calls it. A filer missing from the new year loses
    its row rather than keeping a score built from older figures. Returns the rows deleted."""
    years = {rate.calendar_year for rate in rates}
    if len(years) != 1:
        raise ValueError(f"one scoring run covers one calendar year, got {sorted(years)}")
    table = _get_client().table(_LOSS_TABLE)
    for start in range(0, len(rates), _LOSS_UPSERT_BATCH):
        batch = [rate.model_dump() for rate in rates[start : start + _LOSS_UPSERT_BATCH]]
        table.upsert(batch, on_conflict="cik", returning=ReturnMethod.minimal).execute()
    deleted = (
        table.delete(count=CountMethod.exact, returning=ReturnMethod.minimal)
        .lt("calendar_year", years.pop())
        .execute()
    )
    return deleted.count or 0
