from fastapi import FastAPI
from fastapi.testclient import TestClient
import pytest
from api.quant_api import quant_router
from api.middleware import AuthMiddleware


def client(auth=False):
    app = FastAPI()
    app.include_router(quant_router)
    if auth:
        app.add_middleware(AuthMiddleware)
    return TestClient(app)


@pytest.mark.parametrize(
    "path",
    [
        "/api/v1/quant/strategies",
        "/api/v1/quant/backtests",
        "/api/v1/quant/backtests/410395ca-57cc-4f10-bd62-4aeb023f223b",
    ],
)
def test_all_quant_endpoints_require_login(path):
    assert client(True).get(path).status_code == 401


def test_missing_results_is_empty_without_request_time_ddl(monkeypatch):
    monkeypatch.setattr("api.quant_api.service.results", lambda limit: [])
    assert client().get("/api/v1/quant/backtests").json() == {"data": []}


def test_unknown_result_and_invalid_pagination(monkeypatch):
    monkeypatch.setattr("api.quant_api.service.result", lambda *a: None)
    c = client()
    assert c.get("/api/v1/quant/backtests/bad").status_code == 422
    assert (
        c.get(
            "/api/v1/quant/backtests/410395ca-57cc-4f10-bd62-4aeb023f223b"
        ).status_code
        == 404
    )
    assert c.get("/api/v1/quant/backtests?limit=1000").status_code == 422
    assert (
        c.get(
            "/api/v1/quant/backtests/410395ca-57cc-4f10-bd62-4aeb023f223b?offset=-1"
        ).status_code
        == 422
    )
    assert (
        c.get(
            "/api/v1/quant/backtests/410395ca-57cc-4f10-bd62-4aeb023f223b?limit=201"
        ).status_code
        == 422
    )


def test_official_catalog_exposes_only_the_released_strategy():
    rows = client().get("/api/v1/quant/strategies").json()["data"]
    assert [(row["id"], row["version"], row["timeframes"]) for row in rows] == [
        ("dual_volume_release", "v1.6", ["60F"])
    ]
    assert rows[0]["max_entry_risk_pct"] == 8
    assert (rows[0]["position_weight"], rows[0]["support_priority_pct"]) == (.20, 4)
    assert rows[0]["family_max_entry_risk_pct"] == {"trend_pullback": 5, "base_rebound": 8}


@pytest.mark.parametrize(("net", "benchmark", "met"), [
    (8.0, 3.0, True), (8.0, 3.01, False), (7.99, -12.0, False), (13.0, 8.0, True),
])
def test_absolute_return_target_requires_both_conditions(net, benchmark, met):
    from skills.quant.service import return_target

    assert return_target(net, benchmark) == {"minimum_net_pct": 8, "minimum_excess_pp": 5, "met": met}
    assert return_target(net, None) is None


def test_interim_portfolio_keeps_the_unmet_twelve_percent_target(monkeypatch):
    from skills.quant import service

    report = dict(strategy_id="dual_volume_release", execution_version="proportional-runner-1",
                  metrics=dict(total_return_pct=9.17, max_drawdown_pct=2.60),
                  diagnostics=dict(excess_pp=25.26, hourly_drawdown_pct=2.90))
    monkeypatch.setattr(service, "load_run", lambda *args: report)
    goal = service.result("run")["current_target"]
    assert goal == {**service.RUNNER_TARGET, "met": False}
    assert service.strategies()[0]["return_target"]["minimum_net_pct"] == 10
    report["metrics"]["total_return_pct"] = 12
    assert service.result("run")["current_target"]["met"]
    report["diagnostics"]["hourly_drawdown_pct"] = 3.51
    assert not service.result("run")["current_target"]["met"]


def test_detail_reads_only_requested_page(monkeypatch):
    seen = []

    def load(*args):
        seen.append(args)
        return {"trades": []}

    monkeypatch.setattr("api.quant_api.service.result", load)
    run = "410395ca-57cc-4f10-bd62-4aeb023f223b"
    assert (
        client().get(f"/api/v1/quant/backtests/{run}?offset=30&limit=30").status_code
        == 200
    )
    assert seen == [(run, 30, 30)]
