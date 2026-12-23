from fastapi import APIRouter, Query, Request, Response

from app.cache import filings_cache
from app.models.schemas import Filing
from app.ratelimit import limiter
from app.routers.params import CikPath, edgar_errors
from app.services.edgar import get_filings

router = APIRouter(prefix="/api/filings", tags=["filings"])


@router.get("/{cik}", response_model=list[Filing])
@limiter.limit("30/minute")
async def list_filings(
    request: Request,
    response: Response,
    cik: CikPath,
    form_type: str = Query("10-K,10-Q", description="Comma-separated form types"),
    # Capped at 100 because the company page reads two sections out of one response
    # (roadmap 9.2): reaching 10 periodic filings means walking past the 8-Ks between
    # them, measured at depth 28 for BRK.A, 32 for AAPL and 57 for SMCI.
    limit: int = Query(10, ge=1, le=100),
):
    """List recent SEC filings for a company by CIK."""
    form_types = [ft.strip() for ft in form_type.split(",")]
    with edgar_errors(not_found="Company not found"):
        return await cached_filings(cik, form_types, limit)


async def cached_filings(cik: str, form_types: list[str], limit: int) -> list[Filing]:
    """`get_filings` behind `filings_cache`. Raises httpx errors for the caller to map."""
    cache_key = f"{cik}:{','.join(form_types)}:{limit}"
    cached = filings_cache.get(cache_key)
    if cached is not None:
        return cached

    filings = await get_filings(cik, form_types=form_types, limit=limit)
    if filings:
        filings_cache.set(cache_key, filings)
    return filings
