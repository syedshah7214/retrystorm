import json
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from retrystorm import cli
from retrystorm.api import app
from retrystorm.sim import (
    POLICIES,
    Edge,
    Fault,
    Scenario,
    SimError,
    Tier,
    compare,
    default_tiers,
    from_config,
    p_slow,
    run_custom,
    run_policy,
    simulate,
)

EXAMPLE = Path(__file__).resolve().parents[2] / "examples" / "policy.json"
client = TestClient(app)


def test_p_slow_monotonic():
    assert p_slow(0.1, 1.0) < 0.001
    assert p_slow(3.0, 1.0) > 0.95
    assert p_slow(0, 1.0) == 0
    assert p_slow(0.5, 1.0) < p_slow(0.8, 1.0)


def test_no_fault_is_healthy():
    r = run_policy("naive", Fault(duration_s=0))
    assert r["success_pct"] == 100.0
    assert r["amplification"] == [1.0, 1.0, 1.0]
    assert r["wasted_pct"] == 0.0 and not r["metastable"]


def test_naive_and_backoff_are_metastable():
    res = compare()
    by = {r["policy"]: r for r in res["runs"]}
    assert by["naive"]["metastable"] and by["backoff"]["metastable"]
    assert by["naive"]["success_after_pct"] < 5
    assert max(by["naive"]["amplification"]) > 20  # retries multiply across layers
    kinds = {f["kind"] for f in by["naive"]["findings"]}
    assert {"METASTABLE_FAILURE", "WASTED_WORK", "RETRY_AMPLIFICATION"} <= kinds


def test_budget_and_single_layer_recover():
    res = compare()
    by = {r["policy"]: r for r in res["runs"]}
    for name in ("budget", "edge-only"):
        assert not by[name]["metastable"]
        assert by[name]["recovery_s"] < 15
        assert by[name]["success_after_pct"] > 95
    assert max(by["budget"]["amplification"][1:]) < 5  # inner tiers stay bounded by the budget
    assert res["best"] in ("budget", "edge-only")


def test_short_mild_fault_does_not_tip_naive_over():
    r = run_policy("naive", Fault(capacity_factor=0.9, duration_s=10))
    assert not r["metastable"]


def test_load_shedding_rescues_naive_retries():
    tiers = [Tier(t.name, t.capacity_rps, t.base_ms, 0.25) for t in default_tiers()]
    r = simulate(Scenario(tiers, [Edge(**e.__dict__) for e in POLICIES["naive"]["edges"]]))
    assert not r["metastable"]


def test_breaker_opens_during_fault():
    r = run_policy("budget")
    assert any(r["series"]["open"][2])


def test_jitter_and_budget_paths():
    edges = [Edge(2000, 1, 200, True), Edge(1000, 2, 100, True, 0.0), Edge(500, 0)]
    r = simulate(Scenario(default_tiers(), edges, 200, 120, Fault(start_s=30, duration_s=10)))
    assert r["amplification"][1] <= 2.1  # zero budget: no retries from edge-api to checkout


@pytest.mark.parametrize(
    "bad",
    [
        Scenario([], []),
        Scenario(default_tiers(), [Edge()]),
        Scenario(default_tiers(), [Edge()] * 3, client_rps=0),
        Scenario(default_tiers(), [Edge()] * 3, duration_s=5),
        Scenario([Tier("x", 0)], [Edge()]),
        Scenario([Tier("x", 10)], [Edge(retries=50)]),
        Scenario([Tier("x", 10)], [Edge(budget_ratio=-1)]),
        Scenario([Tier("x", 10)], [Edge()], fault=Fault(tier=4)),
        Scenario([Tier("x", 10)], [Edge()], fault=Fault(capacity_factor=2)),
    ],
)
def test_validation(bad):
    with pytest.raises(SimError):
        simulate(bad)


def test_unknown_policy_and_bad_config():
    with pytest.raises(SimError):
        run_policy("nope")
    with pytest.raises(SimError):
        from_config({"edges": [{"bogus": 1}]})
    with pytest.raises(SimError):
        from_config({})


def test_custom_from_example():
    r = run_custom(from_config(json.loads(EXAMPLE.read_text())))
    assert r["policy"] == "custom" and not r["metastable"]


def test_api():
    assert client.get("/health").json()["status"] == "ok"
    assert set(client.get("/api/policies").json()) == set(POLICIES)
    r = client.post("/api/compare", json={"fault": {"capacity_factor": 0.35}, "client_rps": 300})
    assert r.status_code == 200 and len(r.json()["runs"]) == 4
    assert r.headers["x-frame-options"] == "DENY"
    cfg = json.loads(EXAMPLE.read_text())
    s = client.post("/api/simulate", json=cfg)
    assert s.status_code == 200 and s.json()["label"] == "Your policy"
    bad = client.post("/api/simulate", json={"edges": [{}], "tiers": cfg["tiers"]})
    assert bad.status_code == 422
    assert client.post("/api/simulate", json={"edges": [{"retries": 99}]}).status_code == 422
    big = client.post(
        "/api/compare", content=b"{}", headers={"content-length": "999999", "content-type": "application/json"}
    )
    assert big.status_code == 413
    page = client.get("/")
    assert "RetryStorm" in page.text and "Content-Security-Policy" in page.headers


def test_cli(tmp_path, capsys):
    assert cli.main(["compare"]) == 0
    out = capsys.readouterr().out
    assert "metastable" in out and "Retry budget" in out
    assert cli.main(["compare", "--format", "json"]) == 0
    assert len(json.loads(capsys.readouterr().out)["runs"]) == 4
    assert cli.main(["check", str(EXAMPLE)]) == 0
    capsys.readouterr()
    bad_policy = json.loads(EXAMPLE.read_text())
    bad_policy["tiers"] = None
    bad_policy["edges"] = [e.__dict__ for e in POLICIES["naive"]["edges"]]
    f = tmp_path / "naive.json"
    f.write_text(json.dumps(bad_policy))
    assert cli.main(["check", str(f), "--format", "json"]) == 1
    assert json.loads(capsys.readouterr().out)["metastable"] is True
    broken = tmp_path / "broken.json"
    broken.write_text("{not json")
    assert cli.main(["check", str(broken)]) == 2
