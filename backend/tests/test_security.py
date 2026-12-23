import datetime

import httpx
import pytest
from fastapi import HTTPException
from fastapi.routing import APIRoute
from fastapi.testclient import TestClient

from app import quota
from app.config import settings
from app.main import _ROUTERS, app
from app.models.schemas import CompanyProfile
from app.routers.params import edgar_errors, valid_accession, valid_cik
from app.services import database, edgar


client = TestClient(app, raise_server_exceptions=False)

PAYLOAD = {
    "accession_number": "0000320193-25-000057",
    "cik": "320193",
    "ticker": "AAPL",
    "company_name": "Apple Inc.",
    "form_type": "10-Q",
    "filing_date": "2025-05-02",
    "primary_document": "aapl-q2.htm",
}


# --- security headers ---

def test_security_headers_on_api_responses():
    resp = client.get("/api/health")
    assert resp.headers["X-Content-Type-Options"] == "nosniff"
    assert resp.headers["X-Frame-Options"] == "DENY"
    assert resp.headers["Referrer-Policy"] == "no-referrer"
    assert "max-age" in resp.headers["Strict-Transport-Security"]
    assert resp.headers["Content-Security-Policy"] == (
        "default-src 'none'; frame-ancestors 'none'"
    )


def test_docs_page_exempt_from_api_csp():
    resp = client.get("/docs")
    assert resp.status_code == 200
    assert "Content-Security-Policy" not in resp.headers
    # ...but still gets the base security headers
    assert resp.headers["X-Content-Type-Options"] == "nosniff"


# --- path parameters (roadmap 19.9) ---

_ROUTES = {
    (method, route.path): route
    for route in [*app.routes, *(route for router in _ROUTERS for route in router.routes)]
    if isinstance(route, APIRoute)
    for method in route.methods or ()
}
_CIK_ROUTES = [key for key in _ROUTES if "{cik}" in key[1]]


def _dependencies(key):
    return [dependency.call for dependency in _ROUTES[key].dependant.dependencies]


def test_every_cik_route_is_collected():
    """An empty parametrize list would pass by running nothing."""
    assert ("GET", "/api/filings/{cik}") in _CIK_ROUTES
    assert ("GET", "/api/financials/{cik}") in _CIK_ROUTES
    assert ("POST", "/api/companies/{cik}/earnings/{accession}") in _CIK_ROUTES
    assert len(_CIK_ROUTES) >= 11


@pytest.mark.parametrize("key", _CIK_ROUTES, ids=" ".join)
def test_every_cik_route_rejects_a_malformed_cik(monkeypatch, key):
    monkeypatch.setattr(settings, "loss_base_rate_enabled", True)
    method, path = key
    assert valid_cik in _dependencies(key)
    url = path.format(cik="abc", accession="000032019325000057")
    resp = client.request(method, url, json={"question": "What changed?"})
    assert resp.status_code == 422
    assert resp.json() == {"detail": "Invalid CIK format"}


@pytest.mark.parametrize("key", [k for k in _ROUTES if "{accession}" in k[1]], ids=" ".join)
def test_every_accession_route_rejects_a_malformed_accession(key):
    method, path = key
    assert valid_accession in _dependencies(key)
    resp = client.request(method, path.format(cik="320193", accession="not-one"))
    assert resp.status_code == 422
    assert resp.json() == {"detail": "Invalid accession number format"}


def test_valid_params_come_back_in_their_stored_form():
    assert valid_cik("0000320193") == valid_cik("320193") == "320193"
    assert valid_accession("0000320193-25-000057") == "000032019325000057"


def _status_error(status):
    request = httpx.Request("GET", "https://data.sec.gov/x")
    return httpx.HTTPStatusError(
        "failed", request=request, response=httpx.Response(status, request=request)
    )


@pytest.mark.parametrize(
    "error, not_found, expected",
    [
        (_status_error(404), "Company not found", (404, "Company not found")),
        (_status_error(404), None, (502, "Failed to fetch filings from EDGAR")),
        (_status_error(500), "Company not found", (502, "Failed to fetch filings from EDGAR")),
        (httpx.ConnectError("down"), "Company not found", (502, "Failed to fetch filings from EDGAR")),
    ],
)
def test_edgar_errors_maps_each_failure(error, not_found, expected):
    with pytest.raises(HTTPException) as caught:
        with edgar_errors(not_found=not_found):
            raise error
    assert (caught.value.status_code, caught.value.detail) == expected


# --- request body size limit ---

def test_oversized_body_is_413():
    body = b"x" * (settings.max_request_bytes + 1)
    resp = client.post(
        "/api/analysis", content=body, headers={"Content-Type": "application/json"}
    )
    assert resp.status_code == 413


def test_normal_body_passes_size_limit(mock_pipeline):
    resp = client.post("/api/analysis", json=PAYLOAD)
    assert resp.status_code == 200


# --- global daily analysis cap ---

def test_daily_cap_exhaustion_is_503(monkeypatch, mock_pipeline):
    monkeypatch.setattr(settings, "daily_analysis_cap", 1)
    first = client.post("/api/analysis", json=PAYLOAD)
    assert first.status_code == 200

    second_filing = {**PAYLOAD, "accession_number": "0000320193-25-000058"}
    second = client.post("/api/analysis", json=second_filing)
    assert second.status_code == 503
    assert second.headers["Retry-After"] == "3600"
    assert mock_pipeline["llm"] == 1  # capped request never reached the LLM


def test_cache_hits_do_not_consume_cap(monkeypatch, mock_pipeline, stored_analysis_row):
    monkeypatch.setattr(settings, "daily_analysis_cap", 0)

    async def cache_hit(accession):
        return stored_analysis_row

    monkeypatch.setattr(database, "get_by_accession", cache_hit)
    resp = client.post("/api/analysis", json=PAYLOAD)
    assert resp.status_code == 200


# --- rate-limit headers (roadmap 4.9) ---

def test_limited_response_advertises_the_limit(mock_pipeline):
    resp = client.post("/api/analysis", json=PAYLOAD)
    assert resp.status_code == 200
    assert resp.headers["X-RateLimit-Limit"] == "6"
    assert resp.headers["X-RateLimit-Remaining"] == "5"
    # slowapi emits Reset as a float unix timestamp, not an int of seconds
    assert float(resp.headers["X-RateLimit-Reset"]) > 0


def test_exhausted_limit_is_429_with_retry_after(mock_pipeline):
    for _ in range(6):
        assert client.post("/api/analysis", json=PAYLOAD).status_code == 200

    blocked = client.post("/api/analysis", json=PAYLOAD)
    assert blocked.status_code == 429
    # main.py wraps slowapi's handler to satisfy starlette's typing; the shim
    # must not drop the headers that handler injects.
    assert 0 < int(blocked.headers["Retry-After"]) <= 61
    assert blocked.headers["X-RateLimit-Remaining"] == "0"


def test_rate_limit_headers_are_exposed_cross_origin():
    resp = client.get("/api/health", headers={"Origin": settings.frontend_url})
    exposed = {
        h.strip() for h in resp.headers["access-control-expose-headers"].split(",")
    }
    assert {"Retry-After", "X-RateLimit-Remaining", "X-Request-ID"} <= exposed


# --- rate-limit keying (roadmap 10.1) ---

@pytest.fixture
def unclassified_profile(monkeypatch):
    """A filer EDGAR never classified. `sic` is None, so /peers returns without the peer
    scan and these tests exercise the limiter rather than the network."""

    async def profile(cik):
        return CompanyProfile(cik=cik)

    monkeypatch.setattr(edgar, "get_company_profile", profile)


def test_path_parameters_share_one_bucket(unclassified_profile):
    """A limit is a budget per route, not per URL. slowapi's key_style defaults to "url",
    which gave every CIK its own 10/minute allowance until ratelimit.py overrode it."""
    for i in range(10):
        cik = "320193" if i % 2 else "789019"
        assert client.get(f"/api/companies/{cik}/peers").status_code == 200

    blocked = client.get("/api/companies/1750/peers")
    assert blocked.status_code == 429
    assert blocked.headers["X-RateLimit-Remaining"] == "0"


def test_separate_routes_keep_separate_buckets(unclassified_profile):
    for _ in range(10):
        assert client.get("/api/companies/320193/peers").status_code == 200
    assert client.get("/api/companies/320193/peers").status_code == 429

    # /profile carries its own 30/minute budget and must not inherit /peers' exhaustion.
    assert client.get("/api/companies/320193/profile").status_code == 200



# --- request ID (roadmap 3.2) ---

def test_response_carries_generated_request_id():
    resp = client.get("/api/health")
    rid = resp.headers["X-Request-ID"]
    assert len(rid) == 12 and rid.isalnum()


def test_valid_supplied_request_id_is_echoed():
    resp = client.get("/api/health", headers={"X-Request-ID": "my-trace-id-123"})
    assert resp.headers["X-Request-ID"] == "my-trace-id-123"


def test_invalid_request_id_is_replaced_not_echoed():
    hostile = "x" * 500
    resp = client.get("/api/health", headers={"X-Request-ID": hostile})
    assert resp.headers["X-Request-ID"] != hostile
    assert len(resp.headers["X-Request-ID"]) == 12


# --- daily cap, Postgres-backed (roadmap 3.3) ---

def test_in_memory_fallback_resets_on_new_day(monkeypatch):
    """The fallback keeps its own day boundary; Postgres keys on `day` and needs no equivalent."""
    monkeypatch.setattr(settings, "daily_analysis_cap", 1)
    yesterday = datetime.datetime.now(datetime.timezone.utc).date() - datetime.timedelta(days=1)
    monkeypatch.setattr(quota, "_day", yesterday)
    monkeypatch.setattr(quota, "_count", 999)
    today = datetime.datetime.now(datetime.timezone.utc).date()
    assert quota._consume_in_memory(today) is True


async def test_exhausted_rpc_is_refused(monkeypatch):
    async def spent(day, cap):
        return False

    monkeypatch.setattr(database, "increment_daily_usage", spent)
    assert await quota.try_consume() is False


async def test_rpc_failure_falls_back_to_the_in_memory_cap(monkeypatch, caplog):
    """Fail open: a quota-table outage must not cost an analysis."""
    monkeypatch.setattr(settings, "daily_analysis_cap", 1)

    async def boom(day, cap):
        raise RuntimeError("supabase is down")

    monkeypatch.setattr(database, "increment_daily_usage", boom)

    with caplog.at_level("WARNING"):
        assert await quota.try_consume() is True
    assert quota._count == 1, "the fallback counter must actually move"
    assert "falling back" in caplog.text

    # And the fallback still enforces the cap rather than waving everything through
    assert await quota.try_consume() is False


async def test_probe_uses_a_sentinel_day(monkeypatch):
    """The startup probe proves the RPC is reachable without spending today's budget."""
    seen = {}

    async def record(day, cap):
        seen["day"] = day
        return False

    monkeypatch.setattr(database, "increment_daily_usage", record)
    await quota.probe()
    assert seen["day"] != datetime.datetime.now(datetime.timezone.utc).date()
