"""HTTP API: typed endpoints, consistent errors, what-if recomputation without SerpApi calls,
and the LLM adapter path (mocked)."""
from __future__ import annotations

import json
from concurrent.futures import Future, ThreadPoolExecutor

import httpx
from sqlalchemy import func, select

from app import models
from app.db import Database
from app.main import create_app
from app.services import analysis_service
from fastapi.testclient import TestClient
from tests.conftest import make_settings, run_demo


def test_health_config_and_questions(client):
    assert client.get("/api/health").json()["status"] == "ok"
    cfg = client.get("/api/config").json()
    assert cfg["default_data_mode"] == "demo" and cfg["serpapi_configured"] is False and cfg["fixtures_synthetic"] is True
    assert "serpapi_api_key" not in json.dumps(cfg).lower()
    q = client.get("/api/onboarding/questions").json()
    food = next(c for c in q["categories"] if c["value"] == "food_beverages")
    assert [s["label"] for s in food["subcategories"]] == ["Packaged snacks", "Coffee and tea", "Beverage mixes",
                                                           "Premium pantry products"]


def test_profile_crud_and_validation_errors(client, demo_profile_json):
    r = client.post("/api/profiles", json={"profile": demo_profile_json})
    assert r.status_code == 201
    prof = r.json()["profile"]
    assert prof["status"] == "draft" and prof["exact_capital_inr"] is None
    pid = prof["id"]
    demo_profile_json["exact_capital_inr"] = 1_500_000
    r = client.put(f"/api/profiles/{pid}", json={"profile": demo_profile_json, "status": "confirmed"})
    assert r.json()["profile"]["exact_capital_inr"] == 1_500_000
    assert client.get(f"/api/profiles/{pid}").json()["profile"]["status"] == "confirmed"

    bad = dict(demo_profile_json, business_type="physical")  # physical without a city / with online channel
    r = client.post("/api/profiles", json={"profile": bad})
    assert r.status_code == 422 and r.json()["error"]["code"] == "validation_error"
    assert "City is required" in r.json()["error"]["message"]
    r = client.get("/api/profiles/doesnotexist")
    assert r.status_code == 404 and r.json()["error"]["code"] == "profile_not_found"


def test_live_mode_requires_key(client, demo_profile_json):
    pid = client.post("/api/profiles", json={"profile": demo_profile_json}).json()["profile"]["id"]
    r = client.post("/api/analyses", json={"profile_id": pid, "mode": "live"})
    assert r.status_code == 400 and r.json()["error"]["code"] == "mode_unavailable"
    r = client.post("/api/analyses", json={"profile_id": "0" * 32})
    assert r.status_code == 404


def test_callers_cannot_raise_the_request_budget(client):
    budgets = [client.get(f"/api/analyses/{run_demo(client, request_budget=n)}").json()["request_budget"] for n in (30, 5)]
    assert budgets == [12, 5]


def test_new_analyses_are_limited_per_visitor(client, demo_profile_json, monkeypatch):
    monkeypatch.setattr(analysis_service, "MAX_PER_CLIENT", 2)
    pid = client.post("/api/profiles", json={"profile": demo_profile_json}).json()["profile"]["id"]

    def start(forwarded_for: str):
        return client.post("/api/analyses", json={"profile_id": pid}, headers={"X-Forwarded-For": forwarded_for})

    # Same visitor through different proxies still counts as one visitor.
    assert [start(f"203.0.113.1, 10.0.0.{n}").status_code for n in range(3)] == [202, 202, 429]
    assert start("203.0.113.1").json()["error"]["code"] == "rate_limited"
    assert start("203.0.113.2").status_code == 202
    monkeypatch.setattr(analysis_service, "WINDOW_SECONDS", -1)  # every earlier start is now outside the window
    assert start("203.0.113.1").status_code == 202


def test_new_analyses_are_refused_while_the_queue_is_full(client, monkeypatch):
    monkeypatch.setattr(analysis_service, "MAX_PENDING", 1)
    pending: Future = Future()
    client.app.state.service.futures["busy"] = pending
    r = client.post("/api/analyses", json={"profile_id": "0" * 32})
    assert r.status_code == 429 and "busy" in r.json()["error"]["message"]
    pending.set_result(None)
    run_demo(client)


def test_simultaneous_requests_cannot_overfill_the_queue(tmp_path, demo_profile_json, monkeypatch):
    monkeypatch.setattr(analysis_service, "MAX_PENDING", 5)
    with TestClient(create_app(make_settings(tmp_path, inline_analysis=False))) as c:
        monkeypatch.setattr(c.app.state.service.executor, "submit", lambda *_: Future())  # never finishes
        pid = c.post("/api/profiles", json={"profile": demo_profile_json}).json()["profile"]["id"]

        def start(n: int) -> int:
            return c.post("/api/analyses", json={"profile_id": pid}, headers={"X-Forwarded-For": f"203.0.113.{n}"}).status_code

        with ThreadPoolExecutor(20) as pool:
            assert sorted(pool.map(start, range(40))) == [202] * 5 + [429] * 35
        c.app.state.db.dispose()


def test_interrupted_runs_are_failed_at_startup(client, settings):
    aid = run_demo(client)
    db = client.app.state.db
    with db.write() as s:
        s.get(models.AnalysisRun, aid).status = "running"
    create_app(settings, db=db)
    run = client.get(f"/api/analyses/{aid}").json()
    assert run["status"] == "failed" and "restarted" in run["error"]


def test_only_the_newest_analyses_are_kept_when_capped(tmp_path):
    with TestClient(create_app(make_settings(tmp_path, max_stored_analyses=2))) as c:
        first, *newer = [run_demo(c) for _ in range(4)]
        assert c.get(f"/api/analyses/{first}").status_code == 404
        assert [c.get(f"/api/analyses/{aid}/report").status_code for aid in newer] == [200, 200, 200]
        with c.app.state.db.session() as s:
            for table in models.Base.metadata.sorted_tables:
                if "analysis_id" in table.c:
                    assert first not in s.scalars(select(table.c.analysis_id)).all(), table.name
        c.app.state.db.dispose()


def test_longest_free_text_is_stored(client, demo_profile_json):
    profile = dict(demo_profile_json, category="other", subcategory=None, compare_categories=[],
                   custom_category="c" * 120, product_focus="p" * 160)
    aid = run_demo(client, profile)
    assert client.get(f"/api/analyses/{aid}").json()["status"] in {"completed", "partial"}
    assert client.get(f"/api/analyses/{aid}/competitors").json()["competitors"]


def test_events_pagination_and_dashboard_endpoints(client):
    aid = run_demo(client)
    first = client.get(f"/api/analyses/{aid}/events?after=0").json()
    later = client.get(f"/api/analyses/{aid}/events?after={first['events'][9]['seq']}").json()
    assert later["events"][0]["seq"] == first["events"][10]["seq"]
    comp = client.get(f"/api/analyses/{aid}/competitors").json()
    assert comp["countries"] == ["IN"] and len(comp["price_groups"]) == 3 and comp["product_details"]
    trends = client.get(f"/api/analyses/{aid}/trends").json()
    t = trends["by_country"]["IN"]
    assert t["status"] == "ok" and len(t["points"]) == 53 and "not sales demand" in t["demand_caveat"]
    assert t["related_queries"]["top"]
    ev = client.get(f"/api/analyses/{aid}/evidence").json()
    assert len(ev["searches"]) == 12 and all("api_key" not in s["params"] for s in ev["searches"])
    assert client.get("/api/analyses").json()[0]["id"] == aid
    assert client.get("/api/analyses/nope/report").status_code == 404


def test_public_host_does_not_list_analyses(tmp_path):
    with TestClient(create_app(make_settings(tmp_path, list_analyses=False))) as c:
        aid = run_demo(c)
        assert c.get("/api/analyses").json() == [] and c.get("/api/config").json()["list_analyses"] is False
        assert c.get(f"/api/analyses/{aid}").json()["status"] == "completed"
        c.app.state.db.dispose()


def test_what_if_recomputes_without_serpapi_calls(client, db):
    aid = run_demo(client)
    data = client.get(f"/api/analyses/{aid}/strategies").json()
    s = data["strategies"][1]
    base = data["simulations"][s["key"]]["base"]
    with db.session() as sess:
        before = sess.scalar(select(func.count()).select_from(models.SearchRequest))
    inputs = dict(s["sim_inputs"], selling_price=s["sim_inputs"]["selling_price"] + 100)
    r = client.post(f"/api/analyses/{aid}/simulate", json={"strategy_key": s["key"], "inputs": inputs})
    assert r.status_code == 200, r.text
    sim = r.json()["simulation"]
    orders = sim["base"]["orders"]["total"]
    units = inputs["units_per_order"]
    fee_ret = (inputs["platform_fee_pct"] + inputs["return_rate_pct"]) / 100
    expected_delta = orders * 100 * units * (1 - fee_ret)
    # orders are reported rounded to 0.1, so allow 0.05 orders × ₹100 of rounding slack
    assert abs((sim["base"]["operating_result"] - base["operating_result"]) - expected_delta) <= 0.05 * 100 * units
    with db.session() as sess:
        assert sess.scalar(select(func.count()).select_from(models.SearchRequest)) == before
    assert r.json()["serpapi_requests_made"] == 0

    # Entering capital enables the optimiser and never exceeds it
    r = client.post(f"/api/analyses/{aid}/simulate", json={"strategy_key": s["key"], "inputs": dict(inputs, available_capital=50_000)})
    opt = r.json()["simulation"]["optimization"]
    assert opt["status"] == "optimal" and opt["total_cost"] <= 50_000
    # Currency changes are refused rather than silently converted
    r = client.post(f"/api/analyses/{aid}/simulate", json={"strategy_key": s["key"], "inputs": dict(inputs, currency="USD")})
    assert r.status_code == 422 and r.json()["error"]["code"] == "currency_mismatch"
    r = client.post(f"/api/analyses/{aid}/simulate", json={"strategy_key": s["key"], "inputs": dict(inputs, cac=-5)})
    assert r.status_code == 422


def _llm_handler(content: str):
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.headers["authorization"] == "Bearer groq-test-key"
        return httpx.Response(200, json={"choices": [{"message": {"content": content}}]})
    return handler


def _llm_client(tmp_path, content):
    settings = make_settings(tmp_path, llm_provider="groq", groq_api_key="groq-test-key")
    db = Database(settings.resolved_database_url)
    return TestClient(create_app(settings, db=db, llm_transport=httpx.MockTransport(_llm_handler(content)))), db


def test_llm_strategy_drafts_are_validated_and_used(tmp_path):
    drafts = {"strategies": [
        {"archetype": a, "name": f"LLM {a}", "focus": f, "summary": "s", "positioning": "p", "price_logic": "pl",
         "channel_choice": "c", "operating_tradeoffs": ["FSSAI labelling"], "advantages": ["a"], "disadvantages": ["d"],
         "claims": [{"text": "Unbacked market size claim", "kind": "market_fact", "evidence_refs": []}],
         "price_position": pp, "proposed_cac": cac, "proposed_units_per_order": None}
        for a, f, pp, cac in [("competitive_pricing", "packaged_snacks", "at_median", None),
                              ("premium_differentiation", "premium_pantry", "above_median", 40),
                              ("bundles_repeat", "coffee_tea", "at_median", None)]]}
    client, db = _llm_client(tmp_path, json.dumps(drafts))
    with client:
        aid = run_demo(client)
        data = client.get(f"/api/analyses/{aid}/strategies").json()
        assert all(s["generated_by"] == "llm" for s in data["strategies"])
        first = data["critic_rounds"][0]["evaluations"]
        failed = {c["id"] for e in first for c in e["checks"] if c["status"] == "fail"}
        assert {"evidence_support", "cac_plausibility"} <= failed, "critic challenges the LLM output"
        premium = next(s for s in data["strategies"] if s["archetype"] == "premium_differentiation")
        assert premium["sim_inputs"]["cac"] > 40
        assert client.get(f"/api/analyses/{aid}").json()["llm_mode"].startswith("llm:groq")
    db.dispose()


def test_invalid_llm_output_falls_back_to_deterministic_with_warning(tmp_path):
    client, db = _llm_client(tmp_path, "not json at all")
    with client:
        aid = run_demo(client)
        data = client.get(f"/api/analyses/{aid}/strategies").json()
        assert all(s["generated_by"] == "deterministic" for s in data["strategies"])
        ev = client.get(f"/api/analyses/{aid}/events").json()["events"]
        assert any(e["event_type"] == "warning" and "falling back" in e["message"] for e in ev)
        assert "groq-test-key" not in json.dumps(ev)
    db.dispose()
