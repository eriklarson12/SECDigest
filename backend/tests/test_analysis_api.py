import asyncio
import json
from pathlib import Path

import httpx
import pytest
import respx
from fastapi import BackgroundTasks, HTTPException
from fastapi.testclient import TestClient
from postgrest.exceptions import APIError
from postgrest.types import CountMethod

from app import quota
from app.config import settings
from app.main import app
from app.models.schemas import AnalysisRequest, Filing
from app.routers import analysis as analysis_router
from app.routers import analysis_pipeline
from app.routers import filings as filings_router
from app.services import database, edgar, embeddings, indexing, segments
from app.services.llm import LLMError, LLMQuotaError, LLMTimeoutError


client = TestClient(app, raise_server_exceptions=False)

VALID_PAYLOAD = {
    "accession_number": "0000320193-25-000057",
    "cik": "320193",
    "ticker": "AAPL",
    "company_name": "Apple Inc.",
    "form_type": "10-Q",
    "filing_date": "2025-05-02",
    "primary_document": "aapl-q2.htm",
}


# --- POST /api/analysis ---

def test_cache_hit_skips_llm(monkeypatch, stored_analysis_row, mock_pipeline):
    async def cache_hit(accession):
        return stored_analysis_row

    monkeypatch.setattr(database, "get_by_accession", cache_hit)
    resp = client.post("/api/analysis", json=VALID_PAYLOAD)
    assert resp.status_code == 200
    assert resp.json()["ticker"] == "AAPL"
    assert mock_pipeline["llm"] == 0


def test_happy_path_stores_and_returns(mock_pipeline):
    resp = client.post("/api/analysis", json=VALID_PAYLOAD)
    assert resp.status_code == 200
    assert resp.json()["revenue_current"] == 1000000000.0
    assert mock_pipeline["llm"] == 1


def test_empty_filing_text_is_422(monkeypatch, mock_pipeline):
    async def fetch_empty(cik, accession_number, primary_document):
        return "   \n  "

    monkeypatch.setattr(edgar, "fetch_filing_html", fetch_empty)
    resp = client.post("/api/analysis", json=VALID_PAYLOAD)
    assert resp.status_code == 422


def test_edgar_failure_is_502(monkeypatch, mock_pipeline):
    async def fetch_fail(cik, accession_number, primary_document):
        raise httpx.ConnectError("boom")

    monkeypatch.setattr(edgar, "fetch_filing_html", fetch_fail)
    resp = client.post("/api/analysis", json=VALID_PAYLOAD)
    assert resp.status_code == 502
    assert "EDGAR" in resp.json()["detail"]


def test_llm_failure_is_502(monkeypatch, mock_pipeline):
    async def llm_fail(filing_text, form_type, company_name, ticker):
        raise LLMError("malformed after retry")

    monkeypatch.setattr(analysis_pipeline, "analyze_filing", llm_fail)
    resp = client.post("/api/analysis", json=VALID_PAYLOAD)
    assert resp.status_code == 502


def test_llm_quota_is_503_with_retry_after(monkeypatch, mock_pipeline):
    async def llm_quota(filing_text, form_type, company_name, ticker):
        raise LLMQuotaError("quota")

    monkeypatch.setattr(analysis_pipeline, "analyze_filing", llm_quota)
    resp = client.post("/api/analysis", json=VALID_PAYLOAD)
    assert resp.status_code == 503
    assert resp.headers["Retry-After"] == "60"


# --- POST /api/analysis, streamed (roadmap 5.3) ---

SSE = {"Accept": "text/event-stream"}


def parse_sse(body: str) -> list[tuple[str, dict]]:
    """(event, data) per frame. Keepalive comments carry no event and are dropped,
    which is exactly what the browser parser in lib/api.ts does with them."""
    frames = []
    for raw in body.split("\n\n"):
        event, data = None, None
        for line in raw.splitlines():
            if line.startswith("event: "):
                event = line[len("event: "):]
            elif line.startswith("data: "):
                data = json.loads(line[len("data: "):])
        if event is not None:
            frames.append((event, data))
    return frames


def stages_of(frames) -> list[str]:
    return [d["stage"] for e, d in frames if e == "stage"]


def test_stream_emits_every_stage_in_order_then_the_result(mock_pipeline):
    resp = client.post("/api/analysis", json=VALID_PAYLOAD, headers=SSE)
    assert resp.status_code == 200
    assert resp.headers["content-type"].startswith("text/event-stream")
    frames = parse_sse(resp.text)
    assert stages_of(frames) == ["cache_check", "fetching_filing", "extracting", "storing"]
    assert frames[-1][0] == "result"
    assert frames[-1][1]["ticker"] == "AAPL"
    assert mock_pipeline["llm"] == 1


def test_stream_cache_hit_stops_after_cache_check(monkeypatch, stored_analysis_row, mock_pipeline):
    async def cache_hit(accession):
        return stored_analysis_row

    monkeypatch.setattr(database, "get_by_accession", cache_hit)
    frames = parse_sse(client.post("/api/analysis", json=VALID_PAYLOAD, headers=SSE).text)
    assert stages_of(frames) == ["cache_check"]
    assert frames[-1][0] == "result"
    assert mock_pipeline["llm"] == 0


def test_stream_carries_the_rate_limit_headers():
    """slowapi writes X-RateLimit-* into the returned Response when the endpoint
    returns one itself, so the streaming branch must not lose them."""
    resp = client.post("/api/analysis", json=VALID_PAYLOAD, headers=SSE)
    assert "X-RateLimit-Limit" in resp.headers


def test_stream_reports_llm_quota_as_an_error_frame(monkeypatch, mock_pipeline):
    """The status is already 200 by the time the LLM is called, so the failure has
    to travel in the frame — with the same status and detail the JSON path raises."""
    async def llm_quota(filing_text, form_type, company_name, ticker):
        raise LLMQuotaError("quota")

    monkeypatch.setattr(analysis_pipeline, "analyze_filing", llm_quota)
    resp = client.post("/api/analysis", json=VALID_PAYLOAD, headers=SSE)
    assert resp.status_code == 200
    event, data = parse_sse(resp.text)[-1]
    assert event == "error"
    assert data["status"] == 503
    assert data["detail"] == "Analysis service is at capacity — try again in a minute"
    # A stream has no headers, so the wait the JSON path sends as Retry-After rides in the frame
    assert data["retry_after"] == 60


def test_stream_reports_a_spent_daily_cap_with_its_hour_long_wait(monkeypatch, mock_pipeline):
    """Both 503s share a status; only the wait tells "tomorrow" from "a minute" (roadmap 19.6)."""
    monkeypatch.setattr(settings, "daily_analysis_cap", 0)
    resp = client.post("/api/analysis", json=VALID_PAYLOAD, headers=SSE)
    event, data = parse_sse(resp.text)[-1]
    assert event == "error"
    assert data["status"] == 503
    assert data["retry_after"] == 3600
    assert mock_pipeline["llm"] == 0


def test_stream_reports_edgar_failure_as_an_error_frame(monkeypatch, mock_pipeline):
    async def fetch_fail(cik, accession_number, primary_document):
        raise httpx.ConnectError("boom")

    monkeypatch.setattr(edgar, "fetch_filing_html", fetch_fail)
    frames = parse_sse(client.post("/api/analysis", json=VALID_PAYLOAD, headers=SSE).text)
    assert stages_of(frames) == ["cache_check", "fetching_filing"]
    assert frames[-1][0] == "error"
    assert frames[-1][1]["status"] == 502
    assert "retry_after" not in frames[-1][1]


def test_stream_keeps_the_connection_alive_through_a_slow_extraction(
    monkeypatch, mock_pipeline
):
    """Untested until a live run finished extraction in 19.7s against a 20s window.
    Heroku closes a connection idle past 30s, so a filing that takes longer than the
    keepalive interval must still see comment frames arrive while the LLM works."""
    monkeypatch.setattr(analysis_pipeline, "_KEEPALIVE_SECONDS", 0.05)

    # mock_pipeline has already installed the happy-path extractor; wrap it so the
    # stall is the only thing this test adds.
    extract = analysis_pipeline.analyze_filing

    async def slow_llm(filing_text, form_type, company_name, ticker):
        await asyncio.sleep(0.3)
        return await extract(filing_text, form_type, company_name, ticker)

    monkeypatch.setattr(analysis_pipeline, "analyze_filing", slow_llm)
    body = client.post("/api/analysis", json=VALID_PAYLOAD, headers=SSE).text

    assert ": keepalive" in body
    # The comments must not disturb the frames around them.
    frames = parse_sse(body)
    assert stages_of(frames) == ["cache_check", "fetching_filing", "extracting", "storing"]
    assert frames[-1][0] == "result"


@pytest.fixture
def index_runs(monkeypatch):
    """Accession numbers indexing.run_index was called with, in order."""
    runs: list[str] = []

    async def count(accession_number, filing_text):
        runs.append(accession_number)

    monkeypatch.setattr(indexing, "run_index", count)
    return runs


async def _drain_producers() -> None:
    await asyncio.gather(*list(analysis_pipeline._producers))


async def test_stream_still_schedules_indexing(mock_pipeline, index_runs):
    """The producer owns the index job, so it runs after the result frame."""
    frames = [f async for f in analysis_pipeline.stream_analysis(AnalysisRequest(**VALID_PAYLOAD))]
    assert frames[-1].startswith("event: result")
    await _drain_producers()
    assert index_runs == ["000032019325000057"]


async def test_a_dropped_stream_still_indexes(mock_pipeline, index_runs):
    """A disconnect runs the response's background tasks early, before the producer had added
    the index job to them: the row was stored, read "indexing", and was never indexed."""
    stream = analysis_pipeline.stream_analysis(AnalysisRequest(**VALID_PAYLOAD))
    assert (await anext(stream)).startswith("event: stage")
    await stream.aclose()

    await _drain_producers()
    assert index_runs == ["000032019325000057"]


def test_a_plain_accept_header_is_untouched_json(mock_pipeline):
    """The non-streaming contract is what curl and Swagger see; it must not move."""
    resp = client.post("/api/analysis", json=VALID_PAYLOAD, headers={"Accept": "application/json"})
    assert resp.headers["content-type"].startswith("application/json")
    assert resp.json()["ticker"] == "AAPL"


# --- Q&A indexing on analysis creation (roadmap 5.1) ---

def test_analysis_schedules_indexing_without_embedding_inline(monkeypatch, mock_pipeline):
    """The handler must not embed — that's what made two analyses collide.
    Any embedding call reached from the request path fails this test; the work belongs to indexing.run_index."""
    seen = {}

    async def capture_run(accession_number, filing_text):
        seen["accession"] = accession_number
        seen["text"] = filing_text

    async def forbidden(*args, **kwargs):
        raise AssertionError("POST /analysis embedded synchronously")

    monkeypatch.setattr(analysis_pipeline.indexing, "run_index", capture_run)
    monkeypatch.setattr(embeddings, "index_filing", forbidden)
    monkeypatch.setattr(embeddings, "embed_texts", forbidden)

    resp = client.post("/api/analysis", json=VALID_PAYLOAD)

    assert resp.status_code == 200
    # The already section-prioritized text is handed off — no second EDGAR fetch
    assert seen["accession"] == "000032019325000057"
    assert seen["text"] == "Total revenue was $1,000 million."


@pytest.fixture
def fake_clock(monkeypatch):
    """indexing's schedule clock, moved by hand."""
    now = [1_000.0]
    monkeypatch.setattr(indexing, "_clock", lambda: now[0])
    return now


async def test_analysis_reports_indexing_while_the_job_is_live(
    monkeypatch, mock_pipeline, fake_clock
):
    """mark_scheduled happens in the pipeline, so the first poll can't miss it, and a live job
    reads "indexing" however long it has been running."""
    release = asyncio.Event()
    index = embeddings.index_filing

    async def held(accession_number, filing_text, *, pacer=None, resume=False):
        await release.wait()
        return await index(accession_number, filing_text, pacer=pacer, resume=resume)

    monkeypatch.setattr(embeddings, "index_filing", held)
    background_tasks = BackgroundTasks()
    stored = await analysis_pipeline.run_analysis(
        AnalysisRequest(**VALID_PAYLOAD), background_tasks
    )
    accession = stored.accession_number
    assert (await indexing.status_for(accession)).state == "indexing"

    job = asyncio.create_task(background_tasks())
    await asyncio.sleep(0)
    fake_clock[0] += indexing._SCHEDULE_GRACE * 10
    assert (await indexing.status_for(accession)).state == "indexing"

    release.set()
    await job
    assert (await indexing.status_for(accession)).state == "complete"


def test_a_scheduled_record_with_no_job_reads_the_stored_count(
    monkeypatch, stored_analysis_row, fake_clock
):
    """The inverse: a record whose job never started stops claiming "indexing" after the grace
    period and reports what is stored against the row's durable total."""
    row = stored_analysis_row.model_copy(update={"chunks_expected": 102})

    async def get_row(analysis_id):
        return row

    async def counted(accession_number):
        return 24

    monkeypatch.setattr(database, "get_by_id", get_row)
    monkeypatch.setattr(database, "chunk_count", counted)
    indexing.mark_scheduled(row.accession_number, 102)
    assert client.get("/api/analysis/1/index-status").json()["state"] == "indexing"

    fake_clock[0] += indexing._SCHEDULE_GRACE + 1
    body = client.get("/api/analysis/1/index-status").json()
    assert body == {"state": "partial", "chunks_indexed": 24, "chunks_total": 102}


def test_indexing_failure_never_fails_the_analysis(monkeypatch, mock_pipeline):
    async def index_boom(accession_number, filing_text, *, pacer=None, resume=False):
        raise LLMQuotaError("quota")

    monkeypatch.setattr(embeddings, "index_filing", index_boom)
    resp = client.post("/api/analysis", json=VALID_PAYLOAD)
    assert resp.status_code == 200
    assert resp.json()["revenue_current"] == 1000000000.0


# --- the request's descriptive fields are checked against EDGAR (roadmap 19.3) ---

@pytest.fixture
def stored_row(monkeypatch, stored_analysis_row):
    """The row data handed to the insert."""
    written: dict = {}

    async def capture(data):
        written.update(data)
        return stored_analysis_row

    monkeypatch.setattr(database, "create_analysis", capture)
    return written


def test_another_companys_ticker_and_name_are_replaced(mock_pipeline, stored_row):
    payload = {**VALID_PAYLOAD, "ticker": "GOOGL", "company_name": "Alphabet Inc."}
    assert client.post("/api/analysis", json=payload).status_code == 200
    assert stored_row["ticker"] == "AAPL"
    assert stored_row["company_name"] == "Apple Inc."


def test_edgars_form_type_wins(mock_pipeline, stored_row):
    payload = {**VALID_PAYLOAD, "form_type": "10-K", "filing_date": "2024-01-01"}
    assert client.post("/api/analysis", json=payload).status_code == 200
    assert stored_row["form_type"] == "10-Q"
    assert stored_row["filing_date"] == "2025-05-02"


@pytest.mark.parametrize("bad", ["2025-13-45", "2025-5-2", "yesterday"])
def test_a_malformed_filing_date_costs_nothing(mock_pipeline, bad):
    resp = client.post("/api/analysis", json={**VALID_PAYLOAD, "filing_date": bad})
    assert resp.status_code == 422
    assert "Invalid filing date" in resp.text
    assert mock_pipeline["quota"] == 0
    assert mock_pipeline["llm"] == 0


def test_an_accession_the_company_never_filed_is_404(mock_pipeline):
    payload = {**VALID_PAYLOAD, "accession_number": "0000320193-25-000099"}
    resp = client.post("/api/analysis", json=payload)
    assert resp.status_code == 404
    assert resp.json()["detail"] == "Filing not found for this company"
    assert mock_pipeline["quota"] == 0
    assert mock_pipeline["llm"] == 0


def test_a_failed_filings_read_is_502_before_the_quota(monkeypatch, mock_pipeline):
    async def down(cik, form_types=None, limit=10):
        raise httpx.ConnectError("boom")

    monkeypatch.setattr(filings_router, "get_filings", down)
    resp = client.post("/api/analysis", json=VALID_PAYLOAD)
    assert resp.status_code == 502
    assert resp.json()["detail"] == "Failed to fetch filings from EDGAR"
    assert mock_pipeline["quota"] == 0


def test_a_padded_cik_is_stored_unpadded(mock_pipeline, stored_row):
    """Every CIK-keyed reader assumes unpadded; a padded row was invisible to ask-across-filings."""
    assert client.post("/api/analysis", json={**VALID_PAYLOAD, "cik": "0000320193"}).status_code == 200
    assert stored_row["cik"] == "320193"


def test_an_unlisted_filer_keeps_the_requests_ticker_and_name(mock_pipeline, stored_row, edgar_feed):
    edgar_feed["999999"] = [
        Filing(
            accession_number="0000999999-25-000001",
            form_type="10-K",
            filing_date="2025-03-01",
            primary_document="annual.htm",
        )
    ]
    payload = {
        **VALID_PAYLOAD,
        "cik": "999999",
        "accession_number": "0000999999-25-000001",
        "ticker": "PRIV",
        "company_name": "Private Holdings",
        "form_type": "10-K",
        "filing_date": "2025-03-01",
        "primary_document": "annual.htm",
    }
    assert client.post("/api/analysis", json=payload).status_code == 200
    assert stored_row["ticker"] == "PRIV"
    assert stored_row["company_name"] == "Private Holdings"


def test_either_ticker_of_a_two_class_company_is_kept(mock_pipeline, stored_row, edgar_feed):
    """GOOG and GOOGL share CIK 1652044; the ticker map lists GOOGL first."""
    edgar_feed["1652044"] = [
        Filing(
            accession_number="0001652044-25-000014",
            form_type="10-K",
            filing_date="2025-02-04",
            primary_document="goog-20241231.htm",
        )
    ]
    payload = {
        **VALID_PAYLOAD,
        "cik": "1652044",
        "accession_number": "0001652044-25-000014",
        "ticker": "GOOG",
        "company_name": "Alphabet",
        "form_type": "10-K",
        "filing_date": "2025-02-04",
        "primary_document": "goog-20241231.htm",
    }
    assert client.post("/api/analysis", json=payload).status_code == 200
    assert stored_row["ticker"] == "GOOG"
    assert stored_row["company_name"] == "Alphabet Inc."


@respx.mock
def test_a_cache_hit_makes_no_edgar_request(monkeypatch, mock_pipeline, stored_analysis_row):
    async def cache_hit(accession):
        return stored_analysis_row

    monkeypatch.setattr(database, "get_by_accession", cache_hit)
    monkeypatch.setattr(filings_router, "get_filings", edgar.get_filings)
    submissions = respx.get(url__startswith="https://data.sec.gov/submissions/").mock(
        return_value=httpx.Response(200, json={})
    )

    assert client.post("/api/analysis", json=VALID_PAYLOAD).status_code == 200
    assert submissions.call_count == 0


# --- one run per filing in flight (roadmap 19.2) ---

@pytest.fixture
def held_extraction(monkeypatch, mock_pipeline):
    """Holds analyze_filing until `release` is set; `entered` is set once the leader is in it."""
    entered, release = asyncio.Event(), asyncio.Event()
    extract = analysis_pipeline.analyze_filing

    async def held(filing_text, form_type, company_name, ticker):
        entered.set()
        await release.wait()
        return await extract(filing_text, form_type, company_name, ticker)

    monkeypatch.setattr(analysis_pipeline, "analyze_filing", held)
    return entered, release


async def _settle() -> None:
    for _ in range(10):
        await asyncio.sleep(0)


async def test_concurrent_analyses_of_one_filing_pay_once(mock_pipeline, held_extraction):
    entered, release = held_extraction
    payload = AnalysisRequest(**VALID_PAYLOAD)
    first = asyncio.create_task(analysis_pipeline.run_analysis(payload, BackgroundTasks()))
    second = asyncio.create_task(analysis_pipeline.run_analysis(payload, BackgroundTasks()))
    await entered.wait()
    await _settle()
    release.set()

    a, b = await asyncio.gather(first, second)
    assert mock_pipeline["llm"] == 1
    assert mock_pipeline["quota"] == 1
    assert a.id == b.id


async def test_a_retry_after_a_dropped_stream_joins_the_running_analysis(
    mock_pipeline, held_extraction, index_runs
):
    """useAnalyze re-POSTs unstreamed the moment a stream drops, while the first producer is
    still extracting. That retry must join it, not pay for the filing a second time."""
    entered, release = held_extraction
    payload = AnalysisRequest(**VALID_PAYLOAD)
    stream = analysis_pipeline.stream_analysis(payload)
    await anext(stream)
    await stream.aclose()
    await entered.wait()

    retry_tasks = BackgroundTasks()
    retry = asyncio.create_task(analysis_pipeline.run_analysis(payload, retry_tasks))
    await _settle()
    release.set()
    await retry
    await retry_tasks()
    await _drain_producers()

    assert mock_pipeline["llm"] == 1
    assert index_runs == ["000032019325000057"]


def test_a_failed_store_is_parked_for_the_retry(monkeypatch, mock_pipeline, stored_analysis_row):
    """The analysis is paid for by the time it is stored: a transient insert failure costs a
    retry, not a second unit and a second extraction. The 500 is the global handler's."""
    monkeypatch.setattr(analysis_pipeline, "_STORE_RETRY_DELAYS", (0.0, 0.0))
    attempts = []

    async def store_down(data):
        attempts.append(data)
        raise APIError({"message": "timeout", "code": "57014", "hint": "", "details": ""})

    monkeypatch.setattr(database, "create_analysis", store_down)
    resp = client.post("/api/analysis", json=VALID_PAYLOAD)
    assert resp.status_code == 500
    assert resp.json() == {"detail": "Internal server error"}
    assert len(attempts) == 3

    async def store_ok(data):
        return stored_analysis_row

    monkeypatch.setattr(database, "create_analysis", store_ok)
    resp = client.post("/api/analysis", json=VALID_PAYLOAD)
    assert resp.status_code == 200
    assert resp.json()["id"] == stored_analysis_row.id
    assert mock_pipeline["llm"] == 1
    assert mock_pipeline["quota"] == 1


async def test_a_leaders_failure_reaches_its_joiner(monkeypatch, mock_pipeline, held_extraction):
    """Same filing, same answer."""
    entered, release = held_extraction

    async def llm_fail(filing_text, form_type, company_name, ticker):
        entered.set()
        await release.wait()
        raise LLMError("malformed after retry")

    monkeypatch.setattr(analysis_pipeline, "analyze_filing", llm_fail)
    payload = AnalysisRequest(**VALID_PAYLOAD)
    first = asyncio.create_task(analysis_pipeline.run_analysis(payload, BackgroundTasks()))
    second = asyncio.create_task(analysis_pipeline.run_analysis(payload, BackgroundTasks()))
    await entered.wait()
    await _settle()
    release.set()

    results = await asyncio.gather(first, second, return_exceptions=True)
    assert [type(r) for r in results] == [HTTPException, HTTPException]
    assert [r.status_code for r in results if isinstance(r, HTTPException)] == [502, 502]
    assert mock_pipeline["quota"] == 1


# --- GET /api/analysis/{id}/index-status ---

def test_index_status_reports_coverage(monkeypatch, stored_analysis_row):
    async def get_row(analysis_id):
        return stored_analysis_row

    async def counted(accession_number):
        return 24

    monkeypatch.setattr(database, "get_by_id", get_row)
    monkeypatch.setattr(database, "chunk_count", counted)
    indexing.mark_scheduled(stored_analysis_row.accession_number, 102)

    body = client.get("/api/analysis/1/index-status").json()
    assert body == {"state": "indexing", "chunks_indexed": 24, "chunks_total": 102}


def test_index_status_is_unavailable_when_no_chunks_landed(monkeypatch, stored_analysis_row):
    """A filing from before Q&A shipped, or one whose index stored nothing."""

    async def get_row(analysis_id):
        return stored_analysis_row

    async def empty(accession_number):
        return 0

    monkeypatch.setattr(database, "get_by_id", get_row)
    monkeypatch.setattr(database, "chunk_count", empty)

    body = client.get("/api/analysis/1/index-status").json()
    assert body["state"] == "unavailable"


def test_index_status_404s_for_an_unknown_analysis(monkeypatch):
    async def missing(analysis_id):
        return None

    monkeypatch.setattr(database, "get_by_id", missing)
    assert client.get("/api/analysis/999/index-status").status_code == 404


def test_cache_hit_skips_indexing(monkeypatch, stored_analysis_row, mock_pipeline):
    async def cache_hit(accession):
        return stored_analysis_row

    monkeypatch.setattr(database, "get_by_accession", cache_hit)
    client.post("/api/analysis", json=VALID_PAYLOAD)
    assert mock_pipeline["index"] == 0


# --- POST /api/analysis/{id}/ask ---

MATCHES = [
    {"chunk_index": 4, "content": "Revenue grew on iPhone demand. " + "x" * 400},
    {"chunk_index": 9, "content": "Services revenue reached an all-time high."},
]


@pytest.fixture
def mock_ask(monkeypatch, stored_analysis_row):
    """Mock the ask path: load analysis → embed question → match → answer."""
    calls = {}

    async def get_row(analysis_id):
        return stored_analysis_row

    # Mirrors the RPC: increment first, then compare — so a cap of 0 refuses.
    async def quota_ok(day, cap):
        calls["quota"] = calls.get("quota", 0) + 1
        return calls["quota"] <= cap

    async def embed_ok(texts, task_type):
        calls["task_type"] = task_type
        calls["texts"] = texts
        return [[0.1] * 768 for _ in texts]

    async def match_ok(accession_number, embedding, k):
        calls["accession"] = accession_number
        calls["k"] = k
        return MATCHES

    async def chunks_stored(accession_number):
        return len(MATCHES)

    async def scale_chunks_ok(accession_number, near_chunk_index, limit=3):
        calls["scale_anchor"] = near_chunk_index
        return ["(amounts in millions, except per share data)"]

    async def answer_ok(question, excerpts, unit_scale=None):
        calls["excerpts"] = excerpts
        calls["unit_scale"] = unit_scale
        return "Revenue grew on iPhone demand (excerpt 1)."

    monkeypatch.setattr(database, "get_by_id", get_row)
    monkeypatch.setattr(database, "increment_daily_usage", quota_ok)
    monkeypatch.setattr(embeddings, "embed_texts", embed_ok)
    monkeypatch.setattr(database, "chunk_count", chunks_stored)
    monkeypatch.setattr(database, "match_chunks", match_ok)
    monkeypatch.setattr(database, "find_scale_chunks", scale_chunks_ok)
    monkeypatch.setattr(analysis_router, "answer_question", answer_ok)
    return calls


def test_ask_returns_answer_with_cited_sources(mock_ask):
    resp = client.post("/api/analysis/1/ask", json={"question": "What drove revenue?"})
    assert resp.status_code == 200

    body = resp.json()
    assert body["answer"] == "Revenue grew on iPhone demand (excerpt 1)."
    assert [s["chunk_index"] for s in body["sources"]] == [4, 9]
    # Excerpts are trimmed for the UI, but the LLM sees the full chunk
    assert body["sources"][0]["excerpt"] == "…" + MATCHES[0]["content"][:300]
    assert mock_ask["excerpts"][0] == MATCHES[0]["content"]
    assert mock_ask["task_type"] == "RETRIEVAL_QUERY"
    assert mock_ask["accession"] == "000032019325000057"
    assert mock_ask["k"] == 6


def test_ask_sources_start_on_a_word(monkeypatch, mock_ask):
    """Chunks are character windows, so a source used to open mid-word (roadmap 16.9)."""
    matches = [
        {"chunk_index": 7, "content": "reased during 2026, driven by iPhone."},
        {"chunk_index": 8, "content": "ed. Services revenue reached a record."},
        {"chunk_index": 0, "content": "UNITED STATES SECURITIES AND EXCHANGE COMMISSION"},
    ]

    async def match(accession_number, embedding, k):
        return matches

    monkeypatch.setattr(database, "match_chunks", match)
    resp = client.post("/api/analysis/1/ask", json={"question": "What drove revenue?"})
    assert resp.status_code == 200
    assert [s["excerpt"] for s in resp.json()["sources"]] == [
        "…during 2026, driven by iPhone.",
        "Services revenue reached a record.",
        "UNITED STATES SECURITIES AND EXCHANGE COMMISSION",
    ]
    assert mock_ask["excerpts"] == [m["content"] for m in matches]


def test_ask_reports_the_filings_unit_scale(mock_ask):
    """Filings declare scale in a header retrieval rarely returns, so it reaches the model and UI out of band —
    otherwise "$11,133" reads a million times too small."""
    resp = client.post("/api/analysis/1/ask", json={"question": "What drove revenue?"})
    assert resp.status_code == 200
    assert resp.json()["unit_scale"] == "Amounts in millions, except per share data."
    # Same string the caption shows, so answer and caption can't disagree
    assert mock_ask["unit_scale"] == "Amounts in millions, except per share data."
    # Anchored on the closest match, so the governing header wins over the
    # filing's first one (MD&A vs. income statement differ in their exceptions)
    assert mock_ask["scale_anchor"] == MATCHES[0]["chunk_index"]


def test_ask_omits_unit_scale_when_the_filing_declares_none(monkeypatch, mock_ask):
    """No declaration means no caption and no scale line in the prompt — the
    model is told not to guess one rather than handed a default."""

    async def no_scale(accession_number, near_chunk_index, limit=3):
        return []

    monkeypatch.setattr(database, "find_scale_chunks", no_scale)

    resp = client.post("/api/analysis/1/ask", json={"question": "What drove revenue?"})
    assert resp.status_code == 200
    assert resp.json()["unit_scale"] is None
    assert mock_ask["unit_scale"] is None


def test_ask_still_answers_when_the_scale_lookup_fails(monkeypatch, mock_ask):
    """The caption is a nicety; losing it must not cost an answer the user has
    already spent a unit of the daily cap on."""

    async def boom(accession_number, near_chunk_index, limit=3):
        raise RuntimeError("supabase down")

    monkeypatch.setattr(database, "find_scale_chunks", boom)

    resp = client.post("/api/analysis/1/ask", json={"question": "What drove revenue?"})
    assert resp.status_code == 200
    assert resp.json()["unit_scale"] is None
    assert resp.json()["answer"]


@pytest.mark.parametrize("question", ["", "  ", "ab", "x" * 301])
def test_ask_rejects_bad_questions(question, mock_ask):
    resp = client.post("/api/analysis/1/ask", json={"question": question})
    assert resp.status_code == 422


def test_ask_unknown_analysis_is_404(monkeypatch, mock_ask):
    async def none_by_id(analysis_id):
        return None

    monkeypatch.setattr(database, "get_by_id", none_by_id)
    resp = client.post("/api/analysis/999/ask", json={"question": "What drove revenue?"})
    assert resp.status_code == 404
    assert resp.json()["detail"] == "Analysis not found"


def _refuse_spending(monkeypatch) -> list[str]:
    """Raise on any spend, and record it: a raise alone would read as the same 500."""
    spent: list[str] = []

    def refusing(name):
        async def spend(*args, **kwargs):
            spent.append(name)
            raise AssertionError(f"{name} called before learning the filing has no chunks")

        return spend

    monkeypatch.setattr(quota, "try_consume", refusing("try_consume"))
    monkeypatch.setattr(embeddings, "embed_texts", refusing("embed_texts"))
    return spent


def test_ask_without_chunks_is_404_before_spending(monkeypatch, mock_ask):
    """Filings analyzed before 5.1 shipped have no chunks, and every question on one used to cost a unit (roadmap 19.5)."""

    async def no_chunks(accession_number):
        return 0

    monkeypatch.setattr(database, "chunk_count", no_chunks)
    spent = _refuse_spending(monkeypatch)
    resp = client.post("/api/analysis/1/ask", json={"question": "What drove revenue?"})
    assert resp.status_code == 404
    assert resp.json()["detail"] == "Q&A isn't available for this filing"
    assert spent == []


def test_ask_with_one_chunk_answers(monkeypatch, mock_ask):
    async def one_chunk(accession_number):
        return 1

    monkeypatch.setattr(database, "chunk_count", one_chunk)
    resp = client.post("/api/analysis/1/ask", json={"question": "What drove revenue?"})
    assert resp.status_code == 200
    assert resp.json()["answer"] == "Revenue grew on iPhone demand (excerpt 1)."
    assert mock_ask["quota"] == 1


def test_ask_chunk_count_failure_is_500_before_spending(monkeypatch, mock_ask):
    async def count_fails(accession_number):
        raise RuntimeError("supabase down")

    monkeypatch.setattr(database, "chunk_count", count_fails)
    spent = _refuse_spending(monkeypatch)
    resp = client.post("/api/analysis/1/ask", json={"question": "What drove revenue?"})
    assert resp.status_code == 500
    assert resp.json() == {"detail": "Internal server error"}
    assert spent == []


def test_ask_without_matches_is_404(monkeypatch, mock_ask):
    """Chunks stored but none retrieved still answers the same 404."""

    async def no_matches(accession_number, embedding, k):
        return []

    monkeypatch.setattr(database, "match_chunks", no_matches)
    resp = client.post("/api/analysis/1/ask", json={"question": "What drove revenue?"})
    assert resp.status_code == 404
    assert "Q&A isn't available" in resp.json()["detail"]


def test_ask_llm_quota_is_503_with_retry_after(monkeypatch, mock_ask):
    async def answer_quota(question, excerpts, unit_scale=None):
        raise LLMQuotaError("quota")

    monkeypatch.setattr(analysis_router, "answer_question", answer_quota)
    resp = client.post("/api/analysis/1/ask", json={"question": "What drove revenue?"})
    assert resp.status_code == 503
    assert resp.headers["Retry-After"] == "60"


def test_ask_llm_failure_is_502(monkeypatch, mock_ask):
    async def answer_fail(question, excerpts, unit_scale=None):
        raise LLMError("empty answer")

    monkeypatch.setattr(analysis_router, "answer_question", answer_fail)
    resp = client.post("/api/analysis/1/ask", json={"question": "What drove revenue?"})
    assert resp.status_code == 502


def test_ask_answer_past_its_deadline_is_504(monkeypatch, mock_ask):
    """Heroku's own 30s cutoff carries no CORS headers; the backend's 504 does, so the user sees why."""
    async def answer_slow(question, excerpts, unit_scale=None):
        raise LLMTimeoutError("timed out")

    monkeypatch.setattr(analysis_router, "answer_question", answer_slow)
    resp = client.post("/api/analysis/1/ask", json={"question": "What drove revenue?"})
    assert resp.status_code == 504
    assert "too long" in resp.json()["detail"]


@pytest.mark.parametrize(
    "error,status", [(LLMQuotaError("quota"), 503), (LLMError("embed failed"), 502)]
)
def test_ask_question_embedding_errors_map_like_generation(
    monkeypatch, mock_ask, error, status
):
    async def embed_fail(texts, task_type):
        raise error

    monkeypatch.setattr(embeddings, "embed_texts", embed_fail)
    resp = client.post("/api/analysis/1/ask", json={"question": "What drove revenue?"})
    assert resp.status_code == status


def test_ask_consumes_the_daily_cap(monkeypatch, mock_ask):
    monkeypatch.setattr(settings, "daily_analysis_cap", 0)
    resp = client.post("/api/analysis/1/ask", json={"question": "What drove revenue?"})
    assert resp.status_code == 503
    assert resp.headers["Retry-After"] == "3600"


# --- input validation (security boundary — fields reach EDGAR URLs) ---

@pytest.mark.parametrize(
    "field,value",
    [
        ("accession_number", "not-an-accession"),
        ("cik", "../etc"),
        ("cik", "320193x"),
        ("primary_document", "../../etc/passwd"),
        ("primary_document", "doc?.htm"),
        ("ticker", "AAPL$"),
        ("form_type", "8-K"),
    ],
)
def test_invalid_fields_rejected(field, value):
    payload = {**VALID_PAYLOAD, field: value}
    resp = client.post("/api/analysis", json=payload)
    assert resp.status_code == 422, field


def test_accession_normalized_dashless(mock_pipeline, monkeypatch):
    seen = {}

    async def capture_cache(accession):
        seen["accession"] = accession
        return None

    monkeypatch.setattr(database, "get_by_accession", capture_cache)
    client.post("/api/analysis", json=VALID_PAYLOAD)
    assert seen["accession"] == "000032019325000057"


# --- database race handling (unit) ---

def test_unique_violation_returns_existing_row(monkeypatch, stored_analysis_row):
    class FakeTable:
        def insert(self, data):
            return self

        def execute(self):
            raise APIError(
                {"message": "duplicate key", "code": "23505", "hint": "", "details": ""}
            )

    class FakeClient:
        def table(self, name):
            return FakeTable()

    monkeypatch.setattr(database, "_get_client", lambda: FakeClient())
    monkeypatch.setattr(
        database, "_get_by_accession_sync", lambda accession: stored_analysis_row
    )
    result = database._create_analysis_sync({"accession_number": "000032019325000057"})
    assert result.id == stored_analysis_row.id


def test_insert_chunks_tolerates_a_concurrent_index(monkeypatch):
    """Two requests indexing the same filing produce equivalent rows."""

    class FakeTable:
        def insert(self, data):
            return self

        def execute(self):
            raise APIError(
                {"message": "duplicate key", "code": "23505", "hint": "", "details": ""}
            )

    class FakeClient:
        def table(self, name):
            return FakeTable()

    monkeypatch.setattr(database, "_get_client", lambda: FakeClient())
    # Does not raise
    database._insert_chunks_sync("000032019325000057", [(0, "text", [0.1, 0.2])])


def _fake_scale_table(monkeypatch, pages):
    """A filing_chunks table that records each query and replays `pages` in order."""
    seen = []

    class FakeTable:
        def __init__(self):
            self.q = {}

        def select(self, *a, **k):
            return self

        def eq(self, col, val):
            self.q[col] = val
            return self

        def or_(self, filt):
            self.q["or"] = filt
            return self

        def lte(self, col, val):
            self.q["lte"] = (col, val)
            return self

        def order(self, col, desc=False):
            self.q["order"] = (col, desc)
            return self

        def limit(self, n):
            self.q["limit"] = n
            return self

        def execute(self):
            seen.append(self.q)
            return type("R", (), {"data": pages.pop(0)})()

    monkeypatch.setattr(
        database, "_get_client", lambda: type("C", (), {"table": lambda s, n: FakeTable()})()
    )
    return seen


def test_find_scale_chunks_searches_backwards_from_the_anchor(monkeypatch):
    """PostgREST's or_ filter spells its wildcard `*`; with `%` it matches nothing
    and the caption silently disappears — so the filter string is asserted."""
    seen = _fake_scale_table(monkeypatch, [[{"content": "(amounts in millions)"}]])

    rows = database._find_scale_chunks_sync("000090983226000051", 30, 3)

    assert rows == ["(amounts in millions)"]
    assert len(seen) == 1, "a hit above the anchor needs only one round trip"
    assert "content.ilike.*in millions*" in seen[0]["or"]
    assert "%" not in seen[0]["or"]
    assert seen[0]["lte"] == ("chunk_index", 30)
    assert seen[0]["order"] == ("chunk_index", True)  # nearest-preceding first
    assert seen[0]["limit"] == 3


def test_find_scale_chunks_falls_back_to_the_first_declaration(monkeypatch):
    """A chunk above every declaration (cover page, TOC) still gets a scale."""
    seen = _fake_scale_table(monkeypatch, [[], [{"content": "(amounts in millions)"}]])

    rows = database._find_scale_chunks_sync("000090983226000051", 2, 3)

    assert rows == ["(amounts in millions)"]
    assert "lte" not in seen[1], "the fallback searches the whole filing"
    assert seen[1]["order"] == ("chunk_index", False)


def test_match_chunks_passes_rpc_params(monkeypatch):
    seen = {}

    class FakeQuery:
        def execute(self):
            return type("R", (), {"data": [{"chunk_index": 1, "content": "c"}]})()

    class FakeClient:
        def rpc(self, name, params):
            seen["name"] = name
            seen["params"] = params
            return FakeQuery()

    monkeypatch.setattr(database, "_get_client", lambda: FakeClient())
    rows = database._match_chunks_sync("000032019325000057", [0.1, 0.2], 6)

    assert seen["name"] == "match_chunks"
    assert seen["params"] == {
        "p_accession": "000032019325000057",
        "p_embedding": [0.1, 0.2],
        "p_k": 6,
    }
    assert rows[0]["chunk_index"] == 1


# --- GET endpoints ---

@pytest.fixture
def recorded_list(monkeypatch):
    """Captures the filters the route hands to the database layer."""
    seen = {}

    async def fake_list(limit, offset, ticker, sic, owner_org, q, cik=None):
        seen.update(ticker=ticker, cik=cik, sic=sic, owner_org=owner_org, q=q)
        return [], 0

    monkeypatch.setattr(database, "list_analyses", fake_list)
    return seen


def test_list_uppercases_ticker_filter(recorded_list):
    resp = client.get("/api/analysis", params={"ticker": "aapl"})
    assert resp.status_code == 200
    assert recorded_list["ticker"] == "AAPL"


def test_list_filters_by_cik_across_tickers(monkeypatch):
    """GOOG and GOOGL share CIK 1652044: a company's history is everything filed under it."""
    rows = [
        _stub_row().model_copy(update={"id": 1, "ticker": "GOOG", "cik": "1652044"}),
        _stub_row().model_copy(update={"id": 2, "ticker": "GOOGL", "cik": "1652044"}),
        _stub_row().model_copy(update={"id": 3, "ticker": "AAPL", "cik": "320193"}),
    ]

    def fake_sync(limit, offset, ticker, sic, owner_org, q, cik=None):
        matched = [r for r in rows if (cik is None or r.cik == cik) and (ticker is None or r.ticker == ticker)]
        return matched, len(matched)

    monkeypatch.setattr(database, "_list_analyses_sync", fake_sync)
    body = client.get("/api/analysis", params={"cik": "1652044"}).json()
    assert sorted(a["ticker"] for a in body["analyses"]) == ["GOOG", "GOOGL"]

    both = client.get("/api/analysis", params={"cik": "1652044", "ticker": "GOOG"}).json()
    assert [a["ticker"] for a in both["analyses"]] == ["GOOG"]


@pytest.mark.parametrize("bad", ["abc", "12a", "-1"])
def test_list_rejects_a_bad_cik(bad):
    resp = client.get("/api/analysis", params={"cik": bad})
    assert resp.status_code == 422
    assert resp.json()["detail"] == "Invalid CIK format"


def test_list_rejects_bad_ticker():
    resp = client.get("/api/analysis", params={"ticker": "a$b"})
    assert resp.status_code == 422


def test_list_passes_sic_filter(recorded_list):
    resp = client.get("/api/analysis", params={"sic": "3571"})
    assert resp.status_code == 200
    assert recorded_list["sic"] == "3571"


def test_list_pads_short_sic(recorded_list):
    """EDGAR codes are zero-padded, so a hand-typed ?sic=700 must find stored '0700'."""
    client.get("/api/analysis", params={"sic": "700"})
    assert recorded_list["sic"] == "0700"


def test_list_combines_ticker_and_sic(recorded_list):
    resp = client.get("/api/analysis", params={"ticker": "aapl", "sic": "3571"})
    assert resp.status_code == 200
    assert recorded_list == {
        "ticker": "AAPL",
        "cik": None,
        "sic": "3571",
        "owner_org": None,
        "q": None,
    }


def test_list_passes_owner_org_filter(recorded_list):
    """Review offices are free text with spaces, and reach the database layer verbatim."""
    resp = client.get("/api/analysis", params={"owner_org": "06 Technology"})
    assert resp.status_code == 200
    assert recorded_list["owner_org"] == "06 Technology"


def test_list_passes_unclassified_sentinel(recorded_list):
    client.get("/api/analysis", params={"owner_org": "unclassified"})
    assert recorded_list["owner_org"] == database.UNCLASSIFIED_OWNER_ORG


def test_list_combines_owner_org_with_sic(recorded_list):
    resp = client.get(
        "/api/analysis", params={"sic": "3571", "owner_org": "06 Technology"}
    )
    assert resp.status_code == 200
    assert recorded_list == {
        "ticker": None,
        "cik": None,
        "sic": "3571",
        "owner_org": "06 Technology",
        "q": None,
    }


def test_list_rejects_overlong_owner_org():
    resp = client.get("/api/analysis", params={"owner_org": "x" * 65})
    assert resp.status_code == 422


def test_list_folds_q_case_and_spacing(recorded_list):
    """ilike ignores case, so "Apple" and " apple " are one filter and one cache entry."""
    resp = client.get("/api/analysis", params={"q": "  Apple   Inc "})
    assert resp.status_code == 200
    assert recorded_list["q"] == "apple inc"


@pytest.mark.parametrize("ok", ["aap", "AT&T", "brk.b", "coca-cola", "american express"])
def test_list_accepts_ticker_and_name_characters(recorded_list, ok):
    assert client.get("/api/analysis", params={"q": ok}).status_code == 200


@pytest.mark.parametrize("bad", ["a,b", "a(b)", 'a"b', "50%", "a_b", "   ", "x" * 41])
def test_list_rejects_bad_q(bad):
    """`,()` and `"` would break out of the PostgREST or-filter; `%_` are ilike wildcards."""
    assert client.get("/api/analysis", params={"q": bad}).status_code == 422


def test_q_matches_ticker_prefix_or_company_name(monkeypatch):
    """One or-filter, so a row matching either side is listed once and counted once."""
    applied = []

    class FakeQuery:
        count = 0
        data = []

        def or_(self, filters):
            applied.append(filters)
            return self

        def order(self, *a, **k):
            return self

        def range(self, *a, **k):
            return self

        def execute(self):
            return self

    class FakeClient:
        def table(self, name):
            return self

        def select(self, columns, **kwargs):
            return FakeQuery()

    monkeypatch.setattr(database, "_get_client", lambda: FakeClient())
    database._list_analyses_sync(20, 0, None, None, None, "at&t inc.")

    assert applied == ['ticker.ilike."at&t inc.*",company_name.ilike."*at&t inc.*"']


@pytest.mark.parametrize("bad", ["abc", "35a1", "35711", "-357"])
def test_list_rejects_bad_sic(bad):
    assert client.get("/api/analysis", params={"sic": bad}).status_code == 422


def test_list_applies_every_filter_once(monkeypatch):
    """One query carries the page and its total, so the two cannot disagree about which
    filters were applied. The count must still be exact: the history page reports it as the
    match total."""
    applied = []
    seen_kwargs = {}

    class FakeQuery:
        count = 3
        data = []

        def eq(self, column, value):
            applied.append((column, value))
            return self

        def order(self, *a, **k):
            return self

        def range(self, *a, **k):
            return self

        def execute(self):
            return self

    class FakeClient:
        def table(self, name):
            return self

        def select(self, columns, **kwargs):
            seen_kwargs.update(kwargs)
            return FakeQuery()

    monkeypatch.setattr(database, "_get_client", lambda: FakeClient())
    _, total = database._list_analyses_sync(
        20, 0, "AAPL", "3571", "06 Technology", cik="320193"
    )

    assert applied == [
        ("ticker", "AAPL"),
        ("cik", "320193"),
        ("sic", "3571"),
        ("owner_org", "06 Technology"),
    ]
    assert seen_kwargs.get("count") == CountMethod.exact
    assert total == 3


# --- list caching (roadmap 10.2) ---

@pytest.fixture
def counted_list(monkeypatch):
    """Count reads that actually reach the database layer."""
    calls = []

    def fake_sync(limit, offset, ticker, sic, owner_org, q, cik=None):
        calls.append((limit, offset, ticker, sic, owner_org, q, cik))
        return [], 0

    monkeypatch.setattr(database, "_list_analyses_sync", fake_sync)
    return calls


def test_repeat_list_is_served_from_cache(counted_list):
    for _ in range(3):
        assert client.get("/api/analysis", params={"limit": 20}).status_code == 200
    assert len(counted_list) == 1


def test_each_filter_combination_is_its_own_key(counted_list):
    """A filter missing from the key would serve one filter's rows under another's."""
    client.get("/api/analysis", params={"ticker": "AAPL"})
    client.get("/api/analysis", params={"ticker": "MSFT"})
    client.get("/api/analysis", params={"sic": "3571"})
    client.get("/api/analysis", params={"owner_org": "06 Technology"})
    client.get("/api/analysis", params={"limit": 20, "offset": 20})
    client.get("/api/analysis", params={"q": "apple"})
    client.get("/api/analysis", params={"q": "Apple"})
    client.get("/api/analysis", params={"cik": "320193"})
    assert len(counted_list) == 7


def test_a_padded_cik_shares_the_unpadded_entry(counted_list):
    client.get("/api/analysis", params={"cik": "1652044", "limit": 12})
    client.get("/api/analysis", params={"cik": "0001652044", "limit": 12})
    assert counted_list == [(12, 0, None, None, None, None, "1652044")]


def test_insert_clears_the_cache(counted_list, monkeypatch):
    """A new row can land on any page of any filter, so a stale list outlives the analysis
    that created it."""
    client.get("/api/analysis")
    assert len(counted_list) == 1

    class FakeResult:
        data = [
            {
                "id": 1,
                "accession_number": "0000320193-25-000057",
                "cik": "320193",
                "ticker": "AAPL",
                "company_name": "Apple Inc.",
                "form_type": "10-Q",
                "created_at": "2026-01-01T00:00:00Z",
            }
        ]

    class FakeClient:
        def table(self, name):
            return self

        def insert(self, data):
            return self

        def execute(self):
            return FakeResult()

    monkeypatch.setattr(database, "_get_client", lambda: FakeClient())
    database._create_analysis_sync({"accession_number": "0000320193-25-000057"})

    client.get("/api/analysis")
    assert len(counted_list) == 2


def test_classification_update_clears_the_cache(counted_list, monkeypatch):
    """sic and owner_org are filter keys, not just rendered fields — a stale page can carry
    the wrong badge and answer the wrong filter."""
    client.get("/api/analysis")

    class FakeClient:
        def table(self, name):
            return self

        def update(self, data):
            return self

        def eq(self, column, value):
            return self

        def execute(self):
            return type("R", (), {"data": [{"id": 1}]})()

    monkeypatch.setattr(database, "_get_client", lambda: FakeClient())
    database._set_company_profile_sync(
        "320193",
        database.CompanyProfile(cik="320193", sic="3571", sic_description="Computers", owner_org="06 Technology"),
    )

    client.get("/api/analysis")
    assert len(counted_list) == 2


def test_cached_list_survives_a_caller_mutating_it(monkeypatch):
    """The cache hands out a copy: a caller that clears its list must not empty the entry."""
    monkeypatch.setattr(
        database,
        "_list_analyses_sync",
        lambda limit, offset, ticker, sic, owner_org, q, cik=None: ([_stub_row()], 1),
    )
    first, total = asyncio.run(database.list_analyses(limit=20))
    first.clear()
    second, total_again = asyncio.run(database.list_analyses(limit=20))
    assert len(second) == 1
    assert (total, total_again) == (1, 1)


def _stub_row():
    return database.AnalysisResponse(
        id=1,
        accession_number="0000320193-25-000057",
        cik="320193",
        ticker="AAPL",
        company_name="Apple Inc.",
        form_type="10-Q",
        risk_factors=[],
        created_at="2026-01-01T00:00:00Z",
    )


# --- GET /api/analysis/sectors (roadmap 8.5) ---

@pytest.fixture
def fake_sector_counts(monkeypatch):
    async def counts():
        return [
            database.SectorCount(owner_org="06 Technology", count=9),
            database.SectorCount(owner_org=None, count=3),
        ]

    monkeypatch.setattr(database, "sector_counts", counts)


def test_sector_counts_returns_raw_values_and_counts(fake_sector_counts):
    resp = client.get("/api/analysis/sectors")
    assert resp.status_code == 200
    assert resp.json() == {
        "sectors": [
            {"owner_org": "06 Technology", "count": 9},
            {"owner_org": None, "count": 3},
        ]
    }


def test_sectors_path_is_not_claimed_by_the_id_route(fake_sector_counts, monkeypatch):
    """FastAPI matches in declaration order. Below `/{analysis_id}` this path would be
    parsed as an int and answered 422, and nothing else in the suite would notice."""
    async def unreachable(analysis_id):
        raise AssertionError("the id route claimed /sectors")

    monkeypatch.setattr(database, "get_by_id", unreachable)
    assert client.get("/api/analysis/sectors").status_code == 200


class FakeOwnerOrgClient:
    """Serves `select("owner_org")` in pages, recording the ranges it was asked for."""

    def __init__(self, pages):
        self.pages = pages
        self.ranges = []

    def table(self, name):
        return self

    def select(self, columns, **kwargs):
        assert columns == "owner_org", "the scan must read one narrow column"
        return self

    def range(self, start, end):
        self.ranges.append((start, end))
        self.data = self.pages.pop(0) if self.pages else []
        return self

    def execute(self):
        return self


def test_sector_counts_folds_blanks_into_the_unclassified_bucket(monkeypatch):
    """EDGAR sends absent fields as empty strings, so '' must not become its own sector."""
    rows = [
        {"owner_org": "06 Technology"},
        {"owner_org": ""},
        {"owner_org": None},
        {"owner_org": "06 Technology"},
        {},
    ]
    monkeypatch.setattr(database, "_get_client", lambda: FakeOwnerOrgClient([rows]))

    counts = {s.owner_org: s.count for s in database._sector_counts_sync()}
    assert counts == {"06 Technology": 2, None: 3}


def test_sector_counts_pages_past_the_postgrest_ceiling(monkeypatch):
    """PostgREST caps a response at 1000 rows and truncates silently — a single select
    would report the corpus as exactly 1000 analyses forever."""
    fake = FakeOwnerOrgClient(
        [
            [{"owner_org": "06 Technology"}] * database._SECTOR_PAGE,
            [{"owner_org": "02 Finance"}] * 7,
        ]
    )
    monkeypatch.setattr(database, "_get_client", lambda: fake)

    counts = {s.owner_org: s.count for s in database._sector_counts_sync()}
    assert counts == {"06 Technology": database._SECTOR_PAGE, "02 Finance": 7}
    assert len(fake.ranges) == 2
    assert fake.ranges[1][0] == database._SECTOR_PAGE


def test_unclassified_filter_queries_a_null_not_a_value(monkeypatch):
    """`.eq("owner_org", "unclassified")` would match nothing at all — the bucket is a NULL."""
    calls = {"eq": [], "is": []}

    class FakeQuery:
        count = 0
        data = []

        def eq(self, column, value):
            calls["eq"].append((column, value))
            return self

        def is_(self, column, value):
            calls["is"].append((column, value))
            return self

        def order(self, *a, **k):
            return self

        def range(self, *a, **k):
            return self

        def execute(self):
            return self

    class FakeClient:
        def table(self, name):
            return self

        def select(self, columns, **kwargs):
            return FakeQuery()

    monkeypatch.setattr(database, "_get_client", lambda: FakeClient())
    database._list_analyses_sync(20, 0, None, None, database.UNCLASSIFIED_OWNER_ORG)

    assert calls["eq"] == []
    assert calls["is"] == [("owner_org", "null")]


def test_get_missing_analysis_is_404(monkeypatch):
    async def none_by_id(analysis_id):
        return None

    monkeypatch.setattr(database, "get_by_id", none_by_id)
    resp = client.get("/api/analysis/999")
    assert resp.status_code == 404


def test_analyze_rate_limit_trips_at_seven():
    # No mocks needed: the 7th request must be rejected before any work happens,
    # and the first 6 fail fast at the (unmocked, unconfigured) cache step.
    statuses = [client.post("/api/analysis", json=VALID_PAYLOAD).status_code for _ in range(7)]
    assert statuses[-1] == 429


# --- POST /api/analysis/{id}/reindex ---
# The repair path. POST /api/analysis cannot do this: accession_number is UNIQUE, so a
# re-analysis returns the cached row and the indexer never runs.

@pytest.fixture
def reindexable(monkeypatch, stored_analysis_row):
    """A stored analysis whose filing is still fetchable from EDGAR."""
    state = {"scheduled": [], "expected_written": [], "indexed": 0}

    async def get_row(analysis_id):
        return stored_analysis_row

    async def counted(accession_number):
        return state["indexed"]

    async def resolve(cik, accession_number):
        return "aapl-q2.htm"

    async def fetch_ok(cik, accession_number, primary_document):
        return "x" * (embeddings.CHUNK_STRIDE * 3)

    async def set_expected(accession_number, total):
        state["expected_written"].append(total)

    async def run_index(accession_number, filing_text):
        state["scheduled"].append(accession_number)

    async def budget_ok():
        return 10_000

    monkeypatch.setattr(database, "get_by_id", get_row)
    monkeypatch.setattr(database, "chunk_count", counted)
    monkeypatch.setattr(database, "set_chunks_expected", set_expected)
    monkeypatch.setattr(edgar, "resolve_primary_document", resolve)
    monkeypatch.setattr(edgar, "fetch_filing_text", fetch_ok)
    monkeypatch.setattr(analysis_router.indexing, "run_index", run_index)
    monkeypatch.setattr(analysis_router.quota, "embeddings_remaining", budget_ok)
    return state


def test_reindex_schedules_indexing_for_an_empty_filing(reindexable):
    resp = client.post("/api/analysis/1/reindex")
    assert resp.status_code == 200
    assert resp.json()["state"] == "indexing"
    assert reindexable["scheduled"] == ["000032019325000057"]


def test_reindex_records_the_recomputed_total(reindexable):
    """Repairs a row stored before chunks_expected existed — its NULL total is what
    made a short index look complete in the first place."""
    client.post("/api/analysis/1/reindex")
    assert reindexable["expected_written"] == [3]


def test_reindex_is_a_no_op_once_the_index_is_complete(monkeypatch, reindexable, stored_analysis_row):
    async def complete_row(analysis_id):
        return stored_analysis_row.model_copy(update={"chunks_expected": 3})

    monkeypatch.setattr(database, "get_by_id", complete_row)
    reindexable["indexed"] = 3

    resp = client.post("/api/analysis/1/reindex")
    assert resp.json() == {"state": "complete", "chunks_indexed": 3, "chunks_total": 3}
    assert reindexable["scheduled"] == [], "a complete index must not spend quota"


def test_reindex_refuses_when_the_day_budget_cannot_finish_it(monkeypatch, reindexable):
    """Refusing up front is the whole point: a run that dies mid-filing is what left
    the index short. Better to defer the filing than to strand it again."""

    async def nearly_spent():
        return 1

    monkeypatch.setattr(analysis_router.quota, "embeddings_remaining", nearly_spent)

    resp = client.post("/api/analysis/1/reindex")
    assert resp.status_code == 503
    assert resp.headers["Retry-After"] == "3600"
    assert reindexable["scheduled"] == []


def test_reindex_404s_for_an_unknown_analysis(monkeypatch):
    async def missing(analysis_id):
        return None

    monkeypatch.setattr(database, "get_by_id", missing)
    assert client.post("/api/analysis/999/reindex").status_code == 404


def test_reindex_404s_when_the_filing_left_edgars_recent_block(monkeypatch, reindexable):
    async def gone(cik, accession_number):
        return None

    monkeypatch.setattr(edgar, "resolve_primary_document", gone)
    resp = client.post("/api/analysis/1/reindex")
    assert resp.status_code == 404
    assert resp.json()["detail"] == "Filing is no longer listed in EDGAR"


# --- Industry classification on the stored row (roadmap 8.1) ---

def test_analysis_stores_the_company_profile(monkeypatch, stored_analysis_row, mock_pipeline):
    written = {}

    async def capture(data):
        written.update(data)
        return stored_analysis_row

    monkeypatch.setattr(database, "create_analysis", capture)
    assert client.post("/api/analysis", json=VALID_PAYLOAD).status_code == 200
    assert written["sic"] == "3571"
    assert written["sic_description"] == "Electronic Computers"
    assert written["owner_org"] == "06 Technology"


def test_profile_failure_does_not_cost_the_analysis(
    monkeypatch, stored_analysis_row, mock_pipeline
):
    """The daily cap is spent before this lookup — a missing badge must never turn a
    finished analysis into an error."""
    written = {}

    async def boom(cik):
        raise httpx.ConnectError("EDGAR down")

    async def capture(data):
        written.update(data)
        return stored_analysis_row

    monkeypatch.setattr(edgar, "get_company_profile", boom)
    monkeypatch.setattr(database, "create_analysis", capture)

    resp = client.post("/api/analysis", json=VALID_PAYLOAD)
    assert resp.status_code == 200
    assert written["sic"] is None
    assert written["sic_description"] is None
    assert written["owner_org"] is None
    assert mock_pipeline["llm"] == 1  # the LLM result was still stored


def test_slow_profile_lookup_is_abandoned(monkeypatch, stored_analysis_row, mock_pipeline):
    """A throttled EDGAR does not raise, it succeeds ~95s later. Only the timeout catches that."""
    monkeypatch.setattr(analysis_pipeline, "_PROFILE_TIMEOUT_SECONDS", 0.01)
    written = {}

    async def slow(cik):
        await asyncio.sleep(5)
        raise AssertionError("should have been abandoned")

    async def capture(data):
        written.update(data)
        return stored_analysis_row

    monkeypatch.setattr(edgar, "get_company_profile", slow)
    monkeypatch.setattr(database, "create_analysis", capture)

    resp = client.post("/api/analysis", json=VALID_PAYLOAD)
    assert resp.status_code == 200
    assert written["sic"] is None


# --- Revenue breakdown on the stored row (roadmap 12.8) ---

SEGMENTS_HTML = (Path(__file__).parent / "fixtures" / "segments" / "aapl_10k.htm").read_text()


def test_segments_are_read_from_the_fetched_document(
    monkeypatch, stored_analysis_row, mock_pipeline, edgar_feed
):
    # The fixture is a 10-K's markup, and EDGAR's form type is the one the parser gets.
    edgar_feed["320193"][0] = edgar_feed["320193"][0].model_copy(update={"form_type": "10-K"})
    written = {}
    fetches = []

    async def fetch(cik, accession_number, primary_document):
        fetches.append(accession_number)
        return SEGMENTS_HTML

    async def capture(data):
        written.update(data)
        return stored_analysis_row

    monkeypatch.setattr(edgar, "fetch_filing_html", fetch)
    monkeypatch.setattr(database, "create_analysis", capture)

    payload = {**VALID_PAYLOAD, "form_type": "10-K"}
    assert client.post("/api/analysis", json=payload).status_code == 200
    assert len(fetches) == 1
    assert written["segments"]["segments"]["total"] == 416_161_000_000
    assert written["segments"]["period_end"] == "2025-09-27"


def test_a_failed_segment_parse_still_stores_the_analysis(
    monkeypatch, stored_analysis_row, mock_pipeline
):
    written = {}

    def explode(html, form_type, label=""):
        raise ValueError("malformed inline XBRL")

    async def capture(data):
        written.update(data)
        return stored_analysis_row

    monkeypatch.setattr(segments, "parse_segments", explode)
    monkeypatch.setattr(database, "create_analysis", capture)

    assert client.post("/api/analysis", json=VALID_PAYLOAD).status_code == 200
    assert written["segments"] is None


# --- Red flags on the stored row (roadmap 12.4) ---

def test_flags_are_read_from_text_past_the_llm_cap(monkeypatch, stored_analysis_row, mock_pipeline):
    """A going-concern paragraph past the cap is still found; the LLM still gets capped text."""
    written = {}
    seen = {}
    doubt = (
        "These conditions raise substantial doubt about the Company's ability to continue as a "
        "going concern."
    )
    stub_llm = analysis_pipeline.analyze_filing

    async def long_filing(cik, accession_number, primary_document):
        return "Revenue grew. " * 200 + doubt

    async def capture(data):
        written.update(data)
        return stored_analysis_row

    async def llm(filing_text, form_type, company_name, ticker):
        seen["text"] = filing_text
        return await stub_llm(filing_text, form_type, company_name, ticker)

    monkeypatch.setattr(settings, "max_filing_chars", 500)
    monkeypatch.setattr(edgar, "fetch_filing_html", long_filing)
    monkeypatch.setattr(analysis_pipeline, "analyze_filing", llm)
    monkeypatch.setattr(database, "create_analysis", capture)

    assert client.post("/api/analysis", json=VALID_PAYLOAD).status_code == 200
    assert len(seen["text"]) <= 500
    assert doubt not in seen["text"]
    flags = written["flags"]
    assert [f["kind"] for f in flags] == ["going_concern"]
    assert flags[0]["accession_number"] == "000032019325000057"
    assert flags[0]["filed_date"] == VALID_PAYLOAD["filing_date"]
    assert flags[0]["excerpt"] == doubt


def test_a_clean_filing_stores_an_empty_flag_list(monkeypatch, stored_analysis_row, mock_pipeline):
    written = {}

    async def capture(data):
        written.update(data)
        return stored_analysis_row

    monkeypatch.setattr(database, "create_analysis", capture)
    assert client.post("/api/analysis", json=VALID_PAYLOAD).status_code == 200
    assert written["flags"] == []


def test_stored_flags_round_trip_and_a_row_without_the_column_reads_empty(stored_analysis_row):
    row = stored_analysis_row.model_dump()
    row.pop("flags")
    assert database._row_to_response(row).flags == []

    row["flags"] = [
        {
            "kind": "material_weakness",
            "filed_date": "2026-03-12",
            "accession_number": "000119312526104436",
            "form_type": "10-K",
            "excerpt": "Our disclosure controls and procedures were not effective.",
        }
    ]
    assert database._row_to_response(row).flags[0].kind == "material_weakness"


# --- The model on the stored row (roadmap 19.10) ---

def test_the_stored_row_names_the_model_that_wrote_it(
    monkeypatch, stored_analysis_row, mock_pipeline
):
    written = {}
    extract = analysis_pipeline.analyze_filing

    async def fallback_answered(filing_text, form_type, company_name, ticker):
        analysis, _ = await extract(filing_text, form_type, company_name, ticker)
        return analysis, "gemini-3.5-flash-lite"

    async def capture(data):
        written.update(data)
        return stored_analysis_row

    monkeypatch.setattr(analysis_pipeline, "analyze_filing", fallback_answered)
    monkeypatch.setattr(database, "create_analysis", capture)
    assert client.post("/api/analysis", json=VALID_PAYLOAD).status_code == 200
    assert written["model"] == "gemini-3.5-flash-lite"


def test_a_stored_model_round_trips_and_a_row_without_the_column_reads_none(stored_analysis_row):
    row = stored_analysis_row.model_dump()
    row.pop("model")
    assert database._row_to_response(row).model is None

    row["model"] = "gemini-3.5-flash-lite"
    assert database._row_to_response(row).model == "gemini-3.5-flash-lite"
