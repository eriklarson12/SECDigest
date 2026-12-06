"""scripts/check_deploy.py runs against production after each deploy and is never pointed at it
in tests. These pin what it calls drift and how long it waits."""

import copy
import json

import pytest

from scripts.check_deploy import describe_drift, main, wait_for_match


def _schema() -> dict:
    return {
        "openapi": "3.1.0",
        "info": {"title": "SECDigest API", "version": "1.0.0"},
        "paths": {
            "/api/analysis": {
                "get": {"operationId": "list"},
                "post": {"operationId": "create"},
            },
            "/api/companies/{cik}/earnings": {
                "parameters": [{"name": "cik", "in": "path"}],
                "get": {"operationId": "earnings"},
            },
        },
        "components": {
            "schemas": {
                "AnalysisResponse": {"properties": {"id": {"type": "integer"}}},
                "EarningsSummary": {"properties": {"revenue": {"type": "string"}}},
            }
        },
    }


class FakeClock:
    def __init__(self) -> None:
        self.now = 0.0
        self.sleeps: list[float] = []

    def __call__(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        self.now += seconds


def test_equal_documents_have_no_drift_regardless_of_key_order() -> None:
    expected = _schema()
    reordered = json.loads(json.dumps(expected, sort_keys=True))
    assert describe_drift(expected, reordered) == []


def test_a_route_missing_from_production_is_named() -> None:
    production = _schema()
    del production["paths"]["/api/companies/{cik}/earnings"]
    del production["components"]["schemas"]["EarningsSummary"]

    assert describe_drift(_schema(), production) == [
        "operation missing from production: GET /api/companies/{cik}/earnings",
        "schema missing from production: EarningsSummary",
    ]


def test_routes_only_in_production_and_changed_definitions_are_named() -> None:
    production = _schema()
    production["paths"]["/api/legacy"] = {"get": {"operationId": "legacy"}}
    production["paths"]["/api/analysis"]["post"]["operationId"] = "renamed"
    production["components"]["schemas"]["AnalysisResponse"]["properties"]["id"]["type"] = "string"

    assert describe_drift(_schema(), production) == [
        "operation only in production: GET /api/legacy",
        "operation differs: POST /api/analysis",
        "schema differs: AnalysisResponse",
    ]


def test_path_level_parameters_are_not_mistaken_for_operations() -> None:
    production = _schema()
    production["paths"]["/api/companies/{cik}/earnings"]["parameters"] = []

    assert describe_drift(_schema(), production) == [
        "documents differ outside operations and schemas: paths"
    ]


def test_a_difference_elsewhere_names_the_top_level_key() -> None:
    production = _schema()
    production["info"]["version"] = "0.9.0"

    assert describe_drift(_schema(), production) == [
        "documents differ outside operations and schemas: info"
    ]


def test_polling_stops_at_the_first_match() -> None:
    clock = FakeClock()
    stale = _schema()
    del stale["paths"]["/api/analysis"]["post"]
    responses = iter([stale, stale, _schema()])

    drift = wait_for_match(_schema(), lambda: next(responses), 300, 30, clock.sleep, clock)

    assert drift == []
    assert clock.sleeps == [30, 30]


def test_fetch_errors_keep_polling_rather_than_failing() -> None:
    clock = FakeClock()
    calls = 0

    def fetch() -> dict:
        nonlocal calls
        calls += 1
        if calls == 1:
            raise ConnectionError("dyno restarting")
        return _schema()

    assert wait_for_match(_schema(), fetch, 300, 30, clock.sleep, clock) == []
    assert calls == 2


def test_timeout_reports_the_last_drift_and_never_oversleeps() -> None:
    clock = FakeClock()
    stale = _schema()
    del stale["paths"]["/api/analysis"]["post"]

    drift = wait_for_match(_schema(), lambda: stale, 70, 30, clock.sleep, clock)

    assert drift == ["operation missing from production: POST /api/analysis"]
    assert clock.sleeps == [30, 30, 10]


def test_no_wait_checks_exactly_once() -> None:
    clock = FakeClock()
    calls = 0

    def fetch() -> dict:
        nonlocal calls
        calls += 1
        raise ConnectionError("refused")

    drift = wait_for_match(_schema(), fetch, 0, 30, clock.sleep, clock)

    assert drift == ["could not read production schema: ConnectionError('refused')"]
    assert calls == 1
    assert clock.sleeps == []


def test_main_exit_codes(tmp_path, monkeypatch: pytest.MonkeyPatch, capsys) -> None:
    expected = tmp_path / "openapi.json"
    expected.write_text(json.dumps(_schema()))
    production = copy.deepcopy(_schema())
    monkeypatch.setattr("scripts.check_deploy.fetch_schema", lambda url: production)

    assert main([str(expected), "--url", "https://prod.test/openapi.json"]) == 0

    del production["paths"]["/api/analysis"]
    assert main([str(expected), "--url", "https://prod.test/openapi.json"]) == 1
    assert "operation missing from production: GET /api/analysis" in capsys.readouterr().err
