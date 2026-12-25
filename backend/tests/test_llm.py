import asyncio

import pytest

from app.config import settings
from app.services import llm
from app.services.llm import (
    CompanyExcerpt,
    LLMError,
    LLMQuotaError,
    LLMTimeoutError,
    analyze_filing,
    answer_company_question,
    answer_question,
    summarize_earnings,
)


class FakeResponse:
    def __init__(self, text):
        self.text = text


class FakeGenAI:
    """Stands in for genai.Client; returns queued texts or raises queued errors."""

    def __init__(self, outcomes):
        self.outcomes = list(outcomes)
        self.calls = []
        self.aio = self
        self.models = self

    async def generate_content(self, *, model, contents, config):
        self.calls.append({"model": model, "contents": contents, "config": config})
        outcome = self.outcomes.pop(0)
        if isinstance(outcome, Exception):
            raise outcome
        return FakeResponse(outcome)


@pytest.fixture
def fake_client(monkeypatch):
    def _install(outcomes):
        fake = FakeGenAI(outcomes)
        monkeypatch.setattr(llm, "_get_client", lambda: fake)
        return fake

    return _install


async def test_valid_json_parses(fake_client, valid_analysis_json):
    fake_client([valid_analysis_json])
    result, _ = await analyze_filing("filing text", "10-Q", "Apple Inc.", "AAPL")
    assert result.revenue.current == 1000000000
    assert result.revenue.yoy_change_pct == 5.5
    assert result.net_income.yoy_change_pct is None  # nulls preserved
    assert result.risk_factors == ["Supply chain concentration risk."]


async def test_malformed_then_valid_retries_once(
    fake_client, malformed_analysis_json, valid_analysis_json
):
    fake = fake_client([malformed_analysis_json, valid_analysis_json])
    result, _ = await analyze_filing("filing text", "10-Q", "Apple Inc.", "AAPL")
    assert len(fake.calls) == 2
    assert result.summary == "Revenue grew 5.5% year over year."


async def test_malformed_twice_raises_llm_error(fake_client, malformed_analysis_json):
    fake = fake_client([malformed_analysis_json, malformed_analysis_json])
    with pytest.raises(LLMError):
        await analyze_filing("filing text", "10-Q", "Apple Inc.", "AAPL")
    assert len(fake.calls) == 2


async def test_input_truncated_to_cap(monkeypatch, fake_client, valid_analysis_json):
    monkeypatch.setattr(settings, "max_filing_chars", 100)
    fake = fake_client([valid_analysis_json])
    long_text = "x" * 200 + "END_MARKER"
    await analyze_filing(long_text, "10-K", "Apple Inc.", "AAPL")
    contents = fake.calls[0]["contents"]
    assert "END_MARKER" not in contents
    assert contents.endswith("x" * 100)


class FakeQuotaError(Exception):
    code = 429


async def test_quota_error_maps_to_llm_quota_error(monkeypatch, fake_client):
    monkeypatch.setattr(settings, "gemini_fallback_model", "")  # isolate the mapping
    quota_exc = FakeQuotaError("resource exhausted")
    fake_client([quota_exc])
    with pytest.raises(LLMQuotaError):
        await analyze_filing("filing text", "10-Q", "Apple Inc.", "AAPL")


class FakeOverloadError(Exception):
    code = 503


async def test_overload_maps_to_a_distinguishable_quota_error(monkeypatch, fake_client):
    """A 503 stays a LLMQuotaError — the router's 503 + Retry-After is unchanged —
    but batch callers (evals/) need to tell a busy model from a spent daily pool."""
    monkeypatch.setattr(settings, "gemini_fallback_model", "")
    fake_client([FakeOverloadError("high demand")])
    with pytest.raises(llm.LLMOverloadedError):
        await analyze_filing("filing text", "10-Q", "Apple Inc.", "AAPL")


async def test_a_spent_daily_pool_is_not_reported_as_an_overload(monkeypatch, fake_client):
    monkeypatch.setattr(settings, "gemini_fallback_model", "")
    fake_client([FakeQuotaError("resource exhausted")])
    with pytest.raises(LLMQuotaError) as excinfo:
        await analyze_filing("filing text", "10-Q", "Apple Inc.", "AAPL")
    assert not isinstance(excinfo.value, llm.LLMOverloadedError)


async def test_other_api_error_maps_to_llm_error(fake_client):
    fake_client([RuntimeError("network down")])
    with pytest.raises(LLMError):
        await analyze_filing("filing text", "10-Q", "Apple Inc.", "AAPL")


async def test_model_comes_from_settings(monkeypatch, fake_client, valid_analysis_json):
    monkeypatch.setattr(settings, "gemini_model", "gemini-2.5-flash-lite")
    fake = fake_client([valid_analysis_json])
    await analyze_filing("filing text", "10-Q", "Apple Inc.", "AAPL")
    assert fake.calls[0]["model"] == "gemini-2.5-flash-lite"


# --- quota fallback model (roadmap 2.5) ---

async def test_quota_on_primary_falls_back_and_succeeds(
    fake_client, valid_analysis_json
):
    fake = fake_client([FakeQuotaError("exhausted"), valid_analysis_json])
    result, _ = await analyze_filing("filing text", "10-Q", "Apple Inc.", "AAPL")
    assert result.revenue.current == 1000000000
    assert [c["model"] for c in fake.calls] == [
        settings.gemini_model,
        settings.gemini_fallback_model,
    ]


async def test_quota_on_both_models_raises_quota_error(fake_client):
    fake = fake_client([FakeQuotaError("a"), FakeQuotaError("b")])
    with pytest.raises(LLMQuotaError):
        await analyze_filing("filing text", "10-Q", "Apple Inc.", "AAPL")
    assert len(fake.calls) == 2


async def test_fallback_disabled_raises_immediately(monkeypatch, fake_client):
    monkeypatch.setattr(settings, "gemini_fallback_model", "")
    fake = fake_client([FakeQuotaError("exhausted")])
    with pytest.raises(LLMQuotaError):
        await analyze_filing("filing text", "10-Q", "Apple Inc.", "AAPL")
    assert len(fake.calls) == 1


async def test_malformed_output_does_not_switch_models(
    fake_client, malformed_analysis_json, valid_analysis_json
):
    fake = fake_client([malformed_analysis_json, valid_analysis_json])
    await analyze_filing("filing text", "10-Q", "Apple Inc.", "AAPL")
    assert [c["model"] for c in fake.calls] == [settings.gemini_model] * 2


# --- which model answered (roadmap 19.10) ---

async def test_an_analysis_names_the_fallback_that_wrote_it(fake_client, valid_analysis_json):
    fake_client([FakeQuotaError("exhausted"), valid_analysis_json])
    _, model = await analyze_filing("filing text", "10-Q", "Apple Inc.", "AAPL")
    assert model == settings.gemini_fallback_model != settings.gemini_model


async def test_a_resample_on_the_primary_names_the_primary(
    fake_client, malformed_analysis_json, valid_analysis_json
):
    fake_client([malformed_analysis_json, valid_analysis_json])
    _, model = await analyze_filing("filing text", "10-Q", "Apple Inc.", "AAPL")
    assert model == settings.gemini_model


async def test_the_answering_call_is_named_when_the_attempts_used_different_models(
    fake_client, malformed_analysis_json, valid_analysis_json
):
    """The primary's quota can run out between the first sample and the retry."""
    fake_client([malformed_analysis_json, FakeQuotaError("exhausted"), valid_analysis_json])
    _, model = await analyze_filing("filing text", "10-Q", "Apple Inc.", "AAPL")
    assert model == settings.gemini_fallback_model


async def test_an_analysis_prefers_the_version_gemini_reports(monkeypatch, valid_analysis_json):
    fake = FakeGenAI([])

    async def generate(*, model, contents, config):
        return VersionedResponse(valid_analysis_json, "gemini-3.6-flash-002")

    fake.generate_content = generate
    monkeypatch.setattr(llm, "_get_client", lambda: fake)
    _, model = await analyze_filing("filing text", "10-Q", "Apple Inc.", "AAPL")
    assert model == "gemini-3.6-flash-002"


async def test_an_earnings_summary_names_the_fallback_that_wrote_it(fake_client):
    """It named the primary whenever the response carried no model_version."""
    fake_client([FakeQuotaError("exhausted"), _EARNINGS_JSON])
    _, model = await summarize_earnings("release text")
    assert model == settings.gemini_fallback_model


# --- Q&A model routing (GEMINI_QA_MODEL): RPD is metered per model, so Q&A runs on its own, keeping questions
# off the analysis budget. Fallback goes *up* to the analysis model, since GEMINI_FALLBACK_MODEL is the same lite model Q&A already runs on.

EXCERPTS = ["Net cash provided by operating activities totaled $11,133."]


async def test_qa_uses_its_own_model_not_the_analysis_one(monkeypatch, fake_client):
    monkeypatch.setattr(settings, "gemini_model", "flash")
    monkeypatch.setattr(settings, "gemini_qa_model", "lite")
    fake = fake_client(["Operating cash flow was $11,133 million (excerpt 1)."])

    await answer_question("How much cash from operations?", EXCERPTS)

    assert [c["model"] for c in fake.calls] == ["lite"]


async def test_qa_quota_falls_back_to_the_analysis_model(monkeypatch, fake_client):
    monkeypatch.setattr(settings, "gemini_model", "flash")
    monkeypatch.setattr(settings, "gemini_qa_model", "lite")
    fake = fake_client([FakeQuotaError("exhausted"), "Answered (excerpt 1)."])

    answer = await answer_question("How much cash from operations?", EXCERPTS)

    assert answer == "Answered (excerpt 1)."
    assert [c["model"] for c in fake.calls] == ["lite", "flash"]


async def test_qa_without_its_own_model_behaves_like_analysis(monkeypatch, fake_client):
    """An empty GEMINI_QA_MODEL restores the pre-split single-pool behaviour."""
    monkeypatch.setattr(settings, "gemini_model", "flash")
    monkeypatch.setattr(settings, "gemini_qa_model", "")
    monkeypatch.setattr(settings, "gemini_fallback_model", "lite")
    fake = fake_client([FakeQuotaError("exhausted"), "Answered (excerpt 1)."])

    await answer_question("How much cash from operations?", EXCERPTS)

    assert [c["model"] for c in fake.calls] == ["flash", "lite"]


async def test_qa_pinned_to_the_analysis_model_still_falls_back(monkeypatch, fake_client):
    """Same model set both places must not collapse into "no fallback"."""
    monkeypatch.setattr(settings, "gemini_model", "flash")
    monkeypatch.setattr(settings, "gemini_qa_model", "flash")
    monkeypatch.setattr(settings, "gemini_fallback_model", "lite")
    fake = fake_client([FakeQuotaError("exhausted"), "Answered (excerpt 1)."])

    await answer_question("How much cash from operations?", EXCERPTS)

    assert [c["model"] for c in fake.calls] == ["flash", "lite"]


async def test_qa_quota_on_both_models_raises(monkeypatch, fake_client):
    monkeypatch.setattr(settings, "gemini_qa_model", "lite")
    fake = fake_client([FakeQuotaError("a"), FakeQuotaError("b")])

    with pytest.raises(LLMQuotaError):
        await answer_question("How much cash from operations?", EXCERPTS)
    assert len(fake.calls) == 2


async def test_analysis_model_is_unaffected_by_the_qa_setting(
    monkeypatch, fake_client, valid_analysis_json
):
    monkeypatch.setattr(settings, "gemini_model", "flash")
    monkeypatch.setattr(settings, "gemini_qa_model", "lite")
    fake = fake_client([valid_analysis_json])

    await analyze_filing("filing text", "10-Q", "Apple Inc.", "AAPL")

    assert fake.calls[0]["model"] == "flash"


async def test_qa_empty_answer_raises(monkeypatch, fake_client):
    monkeypatch.setattr(settings, "gemini_qa_model", "lite")
    fake_client(["   "])
    with pytest.raises(LLMError):
        await answer_question("How much cash from operations?", EXCERPTS)


class HangingGenAI(FakeGenAI):
    """Raises the queued errors, then hangs on the next call the way a stalled Gemini request does."""

    async def generate_content(self, *, model, contents, config):
        if self.outcomes:
            return await super().generate_content(model=model, contents=contents, config=config)
        self.calls.append({"model": model})
        await asyncio.sleep(60)


@pytest.mark.parametrize(
    "ask",
    [
        lambda: answer_question("How much cash from operations?", EXCERPTS),
        lambda: answer_company_question("How did Greater China change?", COMPANY_EXCERPTS),
    ],
    ids=["filing", "company"],
)
async def test_qa_answer_past_its_deadline_raises_timeout(monkeypatch, ask):
    monkeypatch.setattr(llm, "_QA_TIMEOUT_SECONDS", 0.01)
    monkeypatch.setattr(llm, "_get_client", lambda: HangingGenAI([]))
    with pytest.raises(LLMTimeoutError):
        await ask()


async def test_qa_deadline_covers_the_fallback(monkeypatch):
    """A quota hit on the primary does not restart the clock for the fallback."""
    monkeypatch.setattr(settings, "gemini_model", "flash")
    monkeypatch.setattr(settings, "gemini_qa_model", "lite")
    monkeypatch.setattr(llm, "_QA_TIMEOUT_SECONDS", 0.01)
    fake = HangingGenAI([FakeQuotaError("exhausted")])
    monkeypatch.setattr(llm, "_get_client", lambda: fake)
    with pytest.raises(LLMTimeoutError):
        await answer_question("How much cash from operations?", EXCERPTS)
    assert [c["model"] for c in fake.calls] == ["lite", "flash"]


COMPANY_EXCERPTS = [
    CompanyExcerpt("10-K", "2025-10-31", "Amounts in millions.", "Greater China net sales decreased."),
    CompanyExcerpt("10-K", "2024-11-01", None, "Greater China net sales decreased 8%."),
]


async def test_company_qa_labels_each_excerpt_with_its_filing_and_scale(monkeypatch, fake_client):
    """The model can only attribute a claim to a filing it was told about, and a scale line
    shared across filings would be wrong for whichever one declared another."""
    monkeypatch.setattr(settings, "gemini_qa_model", "lite")
    fake = fake_client(["The 10-K filed 2025-10-31 says sales fell (excerpt 1)."])

    await answer_company_question("How did Greater China change?", COMPANY_EXCERPTS)

    prompt = fake.calls[0]["contents"]
    assert "[1] (10-K filed 2025-10-31; Unit scale: Amounts in millions.) Greater China" in prompt
    assert "[2] (10-K filed 2024-11-01) Greater China net sales decreased 8%." in prompt
    assert "Unit scale:" not in prompt.split("[2]")[1]
    assert fake.calls[0]["model"] == "lite"
    assert "filing date" in fake.calls[0]["config"].system_instruction


def test_company_excerpt_label_omits_a_missing_date():
    excerpt = CompanyExcerpt("10-Q", None, None, "text")
    assert llm.company_excerpt_label(excerpt) == "(10-Q)"


async def test_company_qa_empty_answer_raises(monkeypatch, fake_client):
    monkeypatch.setattr(settings, "gemini_qa_model", "lite")
    fake_client(["  "])
    with pytest.raises(LLMError):
        await answer_company_question("How did Greater China change?", COMPANY_EXCERPTS)


_EARNINGS_JSON = (
    '{"summary": "Revenue grew. EPS grew.", "figures": [{"label": "Revenue", "value": "$1 billion",'
    ' "period": "Q4", "quote": "revenue of $1 billion", "is_guidance": false}]}'
)


class VersionedResponse(FakeResponse):
    def __init__(self, text, model_version):
        super().__init__(text)
        self.model_version = model_version


async def test_summarize_earnings_names_the_model_that_answered(monkeypatch):
    fake = FakeGenAI([])
    async def generate(*, model, contents, config):
        fake.calls.append({"model": model, "config": config})
        return VersionedResponse(_EARNINGS_JSON, "gemini-3.5-flash-lite")

    fake.generate_content = generate
    monkeypatch.setattr(llm, "_get_client", lambda: fake)
    extraction, model = await summarize_earnings("release text")
    assert model == "gemini-3.5-flash-lite"
    assert extraction.figures[0].quote == "revenue of $1 billion"
    assert fake.calls[0]["config"].response_schema.__name__ == "EarningsExtraction"


async def test_summarize_earnings_retries_malformed_output_once(fake_client):
    fake = fake_client(["{not json", _EARNINGS_JSON])
    extraction, model = await summarize_earnings("release text")
    assert len(fake.calls) == 2
    assert extraction.summary == "Revenue grew. EPS grew."
    # The fake carries no model_version, so the configured model is reported.
    assert model == settings.gemini_model
