"""Profit, break-even, target, Go / No-Go, budget tiers, store check and the approval block."""

import pytest

from backend import economics, store_score
from backend.estimator import estimate_orders


def test_the_owners_example():
    m = economics.per_order(78, 40, 0, 12)
    assert m["fees_usd"] == 2.56 and m["margin_usd"] == 23.44 and m["target_cpa_usd"] == 15.23
    v = economics.verdict(m, 87, 4.15, 0.0128, 361, 78, 52, ["no customer reviews found: add real reviews"])
    assert v["level"] == "red" and "loss of about $63.56" in v["headline"]
    assert v["required_cvr"] == pytest.approx(0.0128 * 87 / 23.44, abs=1e-4)
    assert any("4.75%" in d for d in v["details"]) and any("reviews" in d for d in v["details"])


@pytest.mark.parametrize("cpa,level", [(10, "green"), (20, "yellow"), (30, "red")])
def test_colours(cpa, level):
    m = economics.per_order(78, 40, 0, 12)
    assert economics.verdict(m, cpa, 10, 0.02, 300, 78, 52, [])["level"] == level


def test_no_costs_no_verdict_and_a_price_below_costs_is_red():
    assert economics.verdict(economics.per_order(78, 0, 0, 0), 10, 5, 0.02, 100, 78, 0, [])["level"] == "none"
    m = economics.per_order(30, 40, 0, 12)
    assert economics.verdict(m, 5, 5, 0.02, 100, 30, 52, [])["level"] == "red" and m["target_cpa_usd"] == 0


def test_budget_tiers():
    t = economics.budget_tiers(87, 14, 280)
    assert [(x["name"], x["orders"]) for x in t] == [("Test", 10), ("Fair", 30), ("Good", 100)]
    assert t[0]["budget_usd"] == 870 and t[0]["budget_pkr"] == 243600


def test_store_problems_lower_only_the_guessed_part():
    bad = {"checked": True, "factor": 0.7, "fixes": ["no reviews"]}
    new = estimate_orders(100000, "US", "other", 60, 14)
    assert estimate_orders(100000, "US", "other", 60, 14, store=bad).cvr == pytest.approx(new.cvr * 0.7, abs=1e-4)
    own = {"tier": "established", "cvr": 0.02, "cpm_usd": 15, "ctr": 0.02, "confidence": "high", "source": "x"}
    assert estimate_orders(100000, "US", "other", 60, 14, overrides=own, store=bad).cvr == \
        estimate_orders(100000, "US", "other", 60, 14, overrides=own).cvr


class _Page:
    def __init__(self, status=200, text="", url="https://s.test/p"):
        self.status_code, self.text, self.url = status, text, url


def test_store_scan(monkeypatch):
    monkeypatch.setattr(store_score.storecheck, "ENABLED", True)
    pages = {"https://s.test/good": _Page(text="4.8 out of 5 from 40 reviews. Free returns. Free shipping. Add to cart"),
             "https://s.test/bare": _Page(text="<h1>Apron</h1>"), "https://s.test/gone": _Page(404),
             "https://s.test/blocked": _Page(403)}
    monkeypatch.setattr(store_score.requests, "get", lambda url, **kw: pages[url])
    store_score._cache.clear()
    assert store_score.scan("https://s.test/good") == {"checked": True, "factor": 1.0, "fixes": []}
    bare = store_score.scan("https://s.test/bare")
    assert bare["factor"] == pytest.approx(0.85 * 0.9 * 0.9 * 0.8, abs=0.001) and len(bare["fixes"]) == 4
    assert store_score.scan("https://s.test/gone")["factor"] == 0.5
    assert store_score.scan("https://s.test/blocked")["checked"] is False


def _body(**kw):
    return {"budget_pkr": 100000, "country": "US", "product": "Apron", "niche": "other", "category_note": "aprons",
            "price_usd": 78, "duration_days": 14, **kw}


def test_red_plan_cannot_be_approved_green_can(client, auth):
    red = client.post("/api/plans", json=_body(unit_cost_usd=70, shipping_usd=12), headers=auth).json()
    assert red["estimate"]["verdict"]["level"] == "red"
    r = client.post(f"/api/plans/{red['id']}/approve", headers=auth)
    assert r.status_code == 400 and "No-Go" in r.json()["detail"]

    green = client.post("/api/plans", json=_body(price_usd=2000, unit_cost_usd=100, production_cost_usd=5,
                                                 shipping_usd=20), headers=auth).json()
    e = green["estimate"]
    assert green["inputs"]["production_cost_usd"] == 5 and e["fees_usd"] == 58.3
    assert e["verdict"]["level"] == "green" and [t["name"] for t in e["budget_tiers"]] == ["Test", "Fair", "Good"]
    assert green["versions"][-1]["content"]["monitoring_targets"]["max_cpa_usd"] == e["break_even_cpa_usd"]
    assert client.post(f"/api/plans/{green['id']}/approve", headers=auth).status_code == 200

    plain = client.post("/api/plans", json=_body(), headers=auth).json()
    assert plain["estimate"]["verdict"]["level"] == "none"
    assert client.post(f"/api/plans/{plain['id']}/approve", headers=auth).status_code == 200


def test_owner_may_run_a_small_test_of_a_red_plan(client, auth):
    costs = {"unit_cost_usd": 40, "shipping_usd": 12}
    big = client.post("/api/plans", json=_body(budget_pkr=2_000_000, **costs), headers=auth).json()
    limit = big["test_limit_pkr"]
    assert big["estimate"]["verdict"]["level"] == "red" and 0 < limit < 2_000_000
    r = client.post(f"/api/plans/{big['id']}/approve?test=true", headers=auth)
    assert r.status_code == 400 and "up to PKR" in r.json()["detail"]

    small = client.post("/api/plans", json=_body(budget_pkr=50000, **costs), headers=auth).json()
    assert client.post(f"/api/plans/{small['id']}/approve", headers=auth).status_code == 400
    client.post("/api/users/register", json={"email": "teststaff@example.com", "password": "StaffPass9"}, headers=auth)
    tok = client.post("/api/auth/login", json={"email": "teststaff@example.com", "password": "StaffPass9"}).json()
    staff = {"Authorization": f"Bearer {tok['access_token']}"}
    assert client.post(f"/api/plans/{small['id']}/approve?test=true", headers=staff).status_code == 403
    ok = client.post(f"/api/plans/{small['id']}/approve?test=true", headers=auth)
    assert ok.status_code == 200 and ok.json()["status"] == "approved" and ok.json()["estimate"]["test_run"]
    checks = client.get(f"/api/plans/{small['id']}/readiness", headers=auth).json()["checks"]
    money = next(c for c in checks if c["key"] == "money")
    assert not money["hard"] and money["text"].startswith("Small test approved")

    # a price below the costs loses money even without ads: no test
    hopeless = client.post("/api/plans", json=_body(budget_pkr=5000, unit_cost_usd=90), headers=auth).json()
    assert hopeless["test_limit_pkr"] == 0
    assert client.post(f"/api/plans/{hopeless['id']}/approve?test=true", headers=auth).status_code == 400


def test_a_test_run_is_judged_against_its_expected_cost(client, auth, monkeypatch):
    from backend import monitor
    from backend.db import Launch, Plan, get_session
    p = client.post("/api/plans", json=_body(budget_pkr=50000, unit_cost_usd=40, shipping_usd=12), headers=auth).json()
    client.post(f"/api/plans/{p['id']}/approve?test=true", headers=auth)
    seen = {}

    class Stop(Exception):
        pass

    def grab(metrics, targets, *a, **k):
        seen.update(targets)
        raise Stop

    class Client:
        def campaign_status(self, c):
            return {"effective_status": "ACTIVE"}

        def campaign_objects(self, c):
            return [], []

        def campaign_insights_7d(self, c):
            return {}
    monkeypatch.setattr(monitor, "evaluate", grab)
    with get_session() as s:
        launch = Launch(plan_id=p["id"], campaign_id="T1", status="active", objects={"adsets": [], "ads": []})
        s.add(launch); s.commit()
        with pytest.raises(Stop):
            monitor.check_launch(s, Client(), launch, "USD")
        cpa = s.get(Plan, p["id"]).estimate["cpa_usd"]
        launch.status = "completed"; s.commit()
    assert seen["max_cpa_usd"] == round(cpa * 1.5, 2) and seen["min_roas"] == 0


def test_page_code_is_not_page_text_and_private_addresses_are_refused(monkeypatch):
    monkeypatch.setattr(store_score.storecheck, "ENABLED", True)
    script = "<script>function a(){return 1} var shipping=0; checkout()</script><!-- reviews --><h1>Apron</h1>"
    monkeypatch.setattr(store_score.requests, "get", lambda url, **kw: _Page(text=script, url=url))
    store_score._cache.clear()
    assert len(store_score.scan("https://s.test/p")["fixes"]) == 4      # nothing is really on the page
    for url in ("http://127.0.0.1:8000/", "http://localhost/x", "http://10.0.0.5/", "http://169.254.169.254/"):
        assert not store_score.public_address(url) and store_score.scan(url)["checked"] is False


def test_old_sync_is_not_the_last_90_days():
    from datetime import datetime, timedelta

    from backend.db import AccountStat, get_session
    from backend.history import account_overrides
    with get_session() as s:
        s.query(AccountStat).delete()
        s.add(AccountStat(country="US", since="a", until="b", spend_usd=9000, impressions=400000, clicks=8000,
                          purchases=200, revenue_usd=15000, cpm_usd=22, ctr=0.02, cvr=0.025, confidence="high",
                          recent_spend_usd=1000, recent_impressions=50000, recent_clicks=900, recent_purchases=40,
                          recent_revenue_usd=3000))
        s.commit()
    assert account_overrides("US", "other", 75)["tier"] == "established"
    with get_session() as s:
        s.get(AccountStat, "US").synced_at = datetime.utcnow() - timedelta(days=60)
        s.commit()
    assert account_overrides("US", "other", 75)["tier"] == "thin"
    with get_session() as s:
        s.query(AccountStat).delete(); s.commit()


def test_products_page_counts_payment_fees():
    from backend import products
    from backend.db import StoreProduct
    p = StoreProduct(in_stock=1, price_usd=50, cost_usd=40, shipping_usd=9, meta={}, image="x")
    score, verdict, reason = products.assess(p)      # $1 left before fees, negative after them
    assert verdict == "Loses money" and "payment fees" in reason
