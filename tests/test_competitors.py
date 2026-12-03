"""Competitor websites: listing, reading (fake web), and plans that compare themselves with them."""

import pytest

from backend import competitors, llm, main, planner, storecheck
from backend.db import get_session
from backend.estimator import estimate_orders, estimate_to_dict

HOME = """<html><head><script>Shopify.currency = {"active":"USD","rate":"1.0"};</script></head>
<body><div class="announcement">BLACK FRIDAY: 30% OFF EVERYTHING. Free US shipping over $150</div>
<h1>Handmade leather aprons</h1></body></html>"""
PRODUCTS = {"products": [
    {"title": "Leather Apron Classic", "variants": [{"price": "120.00", "compare_at_price": "160.00"}]},
    {"title": "Leather Apron Pro", "variants": [{"price": "180.00", "compare_at_price": None}]},
    {"title": "Wallet", "variants": [{"price": "40.00", "compare_at_price": None}]},
]}


class FakeResponse:
    def __init__(self, url, status=200, text="", data=None):
        self.url, self.status_code, self.text, self._data = url, status, text, data

    def json(self):
        if self._data is None:
            raise ValueError
        return self._data


def fake_get(url, **k):
    if "blocked.example" in url:
        return FakeResponse(url, 403)
    if url.endswith("/products.json?limit=250"):
        return FakeResponse(url, data=PRODUCTS)
    if "wp-json" in url:
        return FakeResponse(url, 404)
    return FakeResponse(url, text=HOME)


@pytest.fixture
def web(monkeypatch):
    monkeypatch.setattr(storecheck, "ENABLED", True)
    monkeypatch.setattr(competitors, "public_address", lambda url: True)
    monkeypatch.setattr(competitors.requests, "get", fake_get)
    seen = {"calls": 0}

    def fake_llm(system, prompt, schema, feature, **k):
        seen["calls"] += 1
        if "stores" in schema["properties"]:
            return {"stores": [{"name": "Rival", "website": "rival.example"}, {"name": "Etsy", "website": "etsy.com"}]}
        assert "30% OFF" in prompt and "<div" not in prompt  # the AI reads text, not code
        return {"store_name": "Rival Aprons", "sells": "leather aprons", "offers": ["30% off everything"],
                "free_shipping": "free US shipping over $150", "festival_sale": "Black Friday", "bundles": "",
                "delivery_returns": "", "selling_points": ["handmade"], "main_message": "Handmade aprons on sale"}
    monkeypatch.setattr(llm, "structured", fake_llm)
    return seen


def test_site_list_is_cleaned():
    with get_session() as s:
        out = competitors.set_sites(s, 0, ["Rival.example/", "https://rival.example", "not a site", " other.example "])
        assert out == ["https://rival.example", "https://other.example"]
        with pytest.raises(competitors.SiteError):
            competitors.set_sites(s, 0, [f"s{i}.example" for i in range(9)])
        competitors.set_sites(s, 0, [])


def test_a_site_is_read_once_a_day_and_blocked_sites_are_left_alone(web):
    with get_session() as s:
        competitors.set_sites(s, 0, ["rival.example", "blocked.example"])
    good, bad = competitors.refresh(0, ["apron"])
    assert good["currency"] == "USD" and good["festival_sale"] == "Black Friday"
    p = good["prices"]
    assert p["like_ours"] and p["products"] == 2 and p["median"] == 150
    assert p["on_sale_pct"] == 50 and p["avg_discount_pct"] == 25
    assert bad["error"] == "the site blocks automatic reading"
    calls = web["calls"]
    competitors.refresh(0, ["apron"])
    assert web["calls"] == calls  # fresh for a day: not read again
    with get_session() as s:
        competitors.set_sites(s, 0, [])


def test_plan_gets_the_comparison(web):
    with get_session() as s:
        competitors.set_sites(s, 0, ["rival.example"])
    text, shown = competitors.for_plan(0, "Leather Apron", 200, "")
    assert "competitor 1" in text and "Rival" not in text  # names never reach the ad writer
    assert "33% above" in text and "30% off everything" in text and "(none in the brief)" in text
    assert shown["stores"][0]["name"] == "Rival Aprons" and shown["price_median"] == 150
    prompt = planner._user_prompt({"budget_pkr": 100000, "country": "US", "product": "Apron", "niche": "other",
                                   "price_usd": 60, "duration_days": 14, "_competitors": text},
                                  estimate_to_dict(estimate_orders(100000, "US")), [])
    assert "COMPETITORS" in prompt and "33% above" in prompt and '"_competitors"' not in prompt
    assert '"Competitors:"' in planner.REVIEW_PROMPT
    with get_session() as s:
        competitors.set_sites(s, 0, [])


def test_suggestions_skip_marketplaces(web):
    assert competitors.suggest("leather aprons", "US") == [{"name": "Rival", "url": "https://rival.example"}]


def test_pages_and_plan(client, auth, web, monkeypatch):
    r = client.post("/api/competitors/sites?brand_id=0", json={"sites": ["rival.example"]}, headers=auth)
    assert r.status_code == 200 and r.json()["sites"] == ["https://rival.example"]
    read = client.post("/api/competitors/read?brand_id=0&q=leather apron", headers=auth).json()["read"]
    assert read[0]["offers"] == ["30% off everything"]
    assert client.get("/api/competitors?brand_id=0", headers=auth).json()["read"][0]["name"] == "Rival Aprons"
    assert client.get("/api/competitors?brand_id=999", headers=auth).status_code == 404

    seen = {}

    def fake_generate(inputs, estimate, rules, winners=None):
        seen["comp"] = inputs["_competitors"]
        return planner._template_plan(inputs, estimate, rules)
    monkeypatch.setattr(main, "generate_plan", fake_generate)
    body = {"budget_pkr": 100000, "country": "US", "product": "Leather Apron", "niche": "kitchen_cutlery",
            "price_usd": 150, "duration_days": 14}
    plan = client.post("/api/plans", json=body, headers=auth).json()
    content = plan["versions"][-1]["content"]
    assert "competitor 1" in seen["comp"] and content["competitors"]["stores"][0]["url"] == "https://rival.example"
    edited = client.post(f"/api/plans/{plan['id']}/edit", json={"content": content, "note": "x"}, headers=auth).json()
    assert edited["versions"][-1]["content"]["competitors"]["sites"] == 1
    client.delete(f"/api/plans/{plan['id']}", headers=auth)
    client.post("/api/competitors/sites?brand_id=0", json={"sites": []}, headers=auth)


def test_team_member_cannot_change_the_list(client, auth):
    client.post("/api/users/register", json={"email": "comp@example.com", "password": "CompPass123"}, headers=auth)
    t = client.post("/api/auth/login", json={"email": "comp@example.com", "password": "CompPass123"}).json()
    h = {"Authorization": f"Bearer {t['access_token']}"}
    assert client.post("/api/competitors/sites?brand_id=0", json={"sites": ["x.example"]}, headers=h).status_code == 403
