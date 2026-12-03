"""Competitor websites: what similar stores sell, for how much, and which offers they show today.

The owner lists a store's competitors once (Competitors page; the AI can suggest names). Before a plan the
app reads each site's public pages the way a shopper would:
- prices from the public product feed when the site has one (Shopify /products.json, WooCommerce Store API),
  including how many products are on sale and by how much;
- the home page text (announcement bar, banners): discounts, free-shipping threshold, festival sale, bundles,
  delivery and returns promises. The AI reads that text; nothing is invented when a site shows nothing.
A site that blocks automatic reading is left alone (no tricks). Results are kept for a day, so a site is read
at most once a day. Plans compare our price and offer with them; their wording is never copied.
"""

from __future__ import annotations

import json
import re
import statistics
import time
from concurrent.futures import ThreadPoolExecutor
from urllib.parse import urlsplit

import requests
from sqlalchemy.orm import Session

from . import storecheck
from .db import Setting, get_session
from .store_score import public_address

MAX_SITES = 8
FRESH_SECONDS = 24 * 3600
UA = {"User-Agent": "Mozilla/5.0 (compatible; AdsPlanner competitor check)"}
PAGE_CHARS = 7000

SCHEMA = {
    "type": "object",
    "properties": {
        "store_name": {"type": "string"},
        "sells": {"type": "string"},
        "offers": {"type": "array", "items": {"type": "string"}},
        "free_shipping": {"type": "string"},
        "festival_sale": {"type": "string"},
        "bundles": {"type": "string"},
        "delivery_returns": {"type": "string"},
        "selling_points": {"type": "array", "items": {"type": "string"}},
        "main_message": {"type": "string"},
    },
    "required": ["store_name", "sells", "offers", "free_shipping", "festival_sale", "bundles", "delivery_returns",
                 "selling_points", "main_message"],
}
SYSTEM = """You read the text of an online store's home page for a competing seller. Report only what the text
shows; leave a field empty ("" or []) when the page does not show it. Never guess.
- store_name: the store's name. sells: what kind of products, in a few words.
- offers: each discount or deal shown now (e.g. "30% off sitewide", "code WELCOME10 for 10% off").
- free_shipping: the free-shipping promise and its threshold (e.g. "free US shipping over $150").
- festival_sale: the holiday or season sale running now (Black Friday, Christmas...), else "".
- bundles: bundle or "buy 2" deals. delivery_returns: delivery time and returns promise as written.
- selling_points: up to 5 short reasons they give to buy (handmade, lifetime warranty, reviews count...).
- main_message: the headline idea of the page in one short sentence, in your own words."""


class SiteError(Exception):
    pass


# ---------------- the list of sites ----------------

def normalize(site: str) -> str:
    s = (site or "").strip().strip("/")
    if not s:
        return ""
    if not re.match(r"^https?://", s, re.I):
        s = "https://" + s
    parts = urlsplit(s)
    host = (parts.hostname or "").lower()
    if not host or "." not in host or " " in host:
        return ""
    return f"https://{host}"


def _key(kind: str, brand_id: int) -> str:
    return f"comp_{kind}:{brand_id}"


def _get_json(session: Session, key: str, default):
    row = session.get(Setting, key)
    try:
        return json.loads(row.value) if row and row.value else default
    except ValueError:
        return default


def _put_json(session: Session, key: str, value) -> None:
    row = session.get(Setting, key)
    text = json.dumps(value)
    if row:
        row.value = text
    else:
        session.add(Setting(key=key, value=text))
    session.commit()


def sites(session: Session, brand_id: int) -> list[str]:
    return _get_json(session, _key("sites", brand_id), [])


def set_sites(session: Session, brand_id: int, values: list[str]) -> list[str]:
    out: list[str] = []
    for v in values:
        n = normalize(v)
        if n and n not in out:
            out.append(n)
    if len(out) > MAX_SITES:
        raise SiteError(f"At most {MAX_SITES} competitor sites per store")
    _put_json(session, _key("sites", brand_id), out)
    read = _get_json(session, _key("read", brand_id), {})
    _put_json(session, _key("read", brand_id), {k: v for k, v in read.items() if k in out})
    return out


# ---------------- reading one site ----------------

def _fetch(url: str, as_json: bool = False):
    if not public_address(url):
        raise SiteError("not a public website")
    try:
        r = requests.get(url, timeout=12, headers=UA, allow_redirects=True)
    except requests.RequestException:
        raise SiteError("the site did not answer") from None
    if r.url and not public_address(r.url):
        raise SiteError("not a public website")
    if r.status_code in (401, 403, 429, 503):
        raise SiteError("the site blocks automatic reading")
    if r.status_code >= 400:
        raise SiteError(f"the site answered {r.status_code}")
    if as_json:
        try:
            return r.json()
        except ValueError:
            return None
    return r.text[:800_000]


def page_text(html: str) -> str:
    html = re.sub(r"<script[^>]*>.*?</script>|<style[^>]*>.*?</style>|<!--.*?-->|<svg.*?</svg>", " ", html,
                  flags=re.S | re.I)
    text = re.sub(r"<[^>]+>", " ", html)
    text = re.sub(r"&nbsp;|&#160;", " ", text)
    text = re.sub(r"&amp;", "&", text)
    return re.sub(r"\s+", " ", text).strip()


def _currency(html: str) -> str:
    m = re.search(r'Shopify\.currency\s*=\s*\{"active":"([A-Z]{3})"', html) or \
        re.search(r'"priceCurrency"\s*:\s*"([A-Z]{3})"', html) or re.search(r'og:price:currency"\s+content="([A-Z]{3})"', html)
    return m.group(1) if m else ""


def _prices_shopify(base: str) -> list[tuple[str, float, float]]:
    data = _fetch(f"{base}/products.json?limit=250", as_json=True)
    out = []
    for p in (data or {}).get("products", []) if isinstance(data, dict) else []:
        vs = p.get("variants") or []
        if not vs:
            continue
        price = min(float(v.get("price") or 0) for v in vs)
        was = max(float(v.get("compare_at_price") or 0) for v in vs)
        if price > 0:
            out.append((str(p.get("title", ""))[:120], price, was))
    return out


def _prices_woo(base: str) -> list[tuple[str, float, float]]:
    data = _fetch(f"{base}/wp-json/wc/store/v1/products?per_page=100", as_json=True)
    out = []
    for p in data if isinstance(data, list) else []:
        pr = p.get("prices") or {}
        unit = 10 ** int(pr.get("currency_minor_unit") or 2)
        price, regular = int(pr.get("price") or 0) / unit, int(pr.get("regular_price") or 0) / unit
        if price > 0:
            out.append((str(p.get("name", ""))[:120], price, regular if regular > price else 0))
    return out


def _prices_in_page(text: str) -> list[tuple[str, float, float]]:
    """When the product feed is closed: the prices printed on the home page ("$145.00", "£89")."""
    out = []
    for m in re.finditer(r"[$£€]\s?(\d{1,4}(?:,\d{3})?(?:\.\d{2})?)", text):
        v = float(m.group(1).replace(",", ""))
        if 5 <= v <= 5000:
            out.append(("", v, 0.0))
    return out[:60]


def price_stats(items: list[tuple[str, float, float]], words: list[str]) -> dict:
    """Prices of the products like ours when there are some, else of the whole shop."""
    like = [i for i in items if words and any(w in i[0].lower() for w in words)]
    use = like if len(like) >= 2 else items
    if not use:
        return {}
    prices = sorted(i[1] for i in use)
    sale = [i for i in use if i[2] > i[1]]
    return {"products": len(use), "like_ours": len(like) >= 2, "min": round(prices[0], 2),
            "median": round(statistics.median(prices), 2), "max": round(prices[-1], 2),
            "on_sale_pct": round(100 * len(sale) / len(use)),
            "avg_discount_pct": round(statistics.mean(100 * (1 - i[1] / i[2]) for i in sale)) if sale else 0,
            "examples": [{"title": i[0], "price": i[1], "was": i[2] or None} for i in use[:3]]}


def read_site(url: str, words: list[str] | None = None) -> dict:
    """One site, read now. Raises SiteError when it cannot be read."""
    from . import llm
    html = _fetch(url + "/")
    words = [w.lower() for w in (words or []) if len(w) > 2]
    items: list = []
    for reader in (_prices_shopify, _prices_woo):
        try:
            items = reader(url)
        except SiteError:
            items = []
        if items:
            break
    text = page_text(html)
    from_page = not items
    if from_page:
        items = _prices_in_page(text)
        if len(items) < 3:  # one or two numbers are more likely a shipping threshold than prices
            items = []
    found = llm.structured(SYSTEM, f"STORE {url}\nPAGE TEXT\n{text[:PAGE_CHARS]}", SCHEMA, "Competitor sites",
                           effort="low", max_tokens=2000)
    clip = lambda v, n=200: str(v or "").strip()[:n]  # noqa: E731
    return {"url": url, "read_at": int(time.time()), "error": "",
            "name": clip(found.get("store_name"), 80) or urlsplit(url).hostname, "sells": clip(found.get("sells")),
            "currency": _currency(html), "prices": {**price_stats(items, words), "from_page": from_page} if items else {},
            "offers": [clip(o) for o in found.get("offers") or []][:5],
            "free_shipping": clip(found.get("free_shipping")), "festival_sale": clip(found.get("festival_sale"), 80),
            "bundles": clip(found.get("bundles")), "delivery_returns": clip(found.get("delivery_returns"), 300),
            "selling_points": [clip(o, 120) for o in found.get("selling_points") or []][:5],
            "main_message": clip(found.get("main_message"))}


def refresh(brand_id: int, words: list[str] | None = None, force: bool = False) -> list[dict]:
    """Every listed site, read again when older than a day (or force). Never raises for one bad site."""
    with get_session() as s:
        listed = sites(s, brand_id)
        known = _get_json(s, _key("read", brand_id), {})
    stale = [u for u in listed if force or time.time() - (known.get(u) or {}).get("read_at", 0) > FRESH_SECONDS]
    if stale and storecheck.ENABLED:
        def one(u: str) -> dict:
            try:
                return read_site(u, words)
            except SiteError as ex:
                return {**(known.get(u) or {}), "url": u, "read_at": int(time.time()), "error": str(ex)}
            except Exception as ex:  # the AI step failed: keep what was known, say why
                return {**(known.get(u) or {}), "url": u, "read_at": int(time.time()),
                        "error": f"could not be read now ({str(ex)[:80]})"}
        with ThreadPoolExecutor(max_workers=4) as pool:
            for result in pool.map(one, stale):
                known[result["url"]] = result
        with get_session() as s:
            _put_json(s, _key("read", brand_id), {u: known[u] for u in listed if u in known})
    return [known[u] for u in listed if u in known]


# ---------------- for the plan ----------------

def search_words(product: str) -> list[str]:
    return [w.lower() for w in re.findall(r"[A-Za-z][A-Za-z'-]+", product or "") if len(w) > 3][:4]


def compare(rows: list[dict], our_price: float, our_offer: str) -> dict:
    """Facts the plan and the page show: where our price and offer stand."""
    ok = [r for r in rows if not r.get("error") or r.get("name")]
    medians = [r["prices"]["median"] for r in ok if (r.get("prices") or {}).get("median")]
    out = {"sites": len(ok), "with_offer": sum(1 for r in ok if r.get("offers")),
           "free_shipping": sum(1 for r in ok if r.get("free_shipping")),
           "festival": sorted({r["festival_sale"] for r in ok if r.get("festival_sale")}),
           "price_median": round(statistics.median(medians), 2) if medians else 0, "our_price": our_price,
           "our_offer": our_offer}
    if out["price_median"] and our_price:
        diff = round(100 * (our_price / out["price_median"] - 1))
        out["price_position"] = (f"{abs(diff)}% {'above' if diff > 0 else 'below'} the competitors' typical price"
                                 if abs(diff) >= 5 else "about the same as the competitors' typical price")
    return out


def plan_text(rows: list[dict], cmp: dict) -> str:
    if not rows:
        return "- (no competitor sites listed for this store: Competitors page)"
    lines = [f"- {cmp['sites']} competitor sites read today; {cmp['with_offer']} show a discount or deal now; "
             f"{cmp['free_shipping']} promise free shipping"
             + (f"; festival sales running: {', '.join(cmp['festival'])}" if cmp["festival"] else "")]
    if cmp.get("price_position"):
        lines.append(f"- our price ${cmp['our_price']} is {cmp['price_position']} (median ${cmp['price_median']})")
    lines.append(f"- our offer: {cmp['our_offer'] or '(none in the brief)'}")
    for i, r in enumerate(rows, 1):
        if r.get("error") and not r.get("name"):
            continue
        p = r.get("prices") or {}
        bits = [f"competitor {i}: sells {r.get('sells') or '?'}",
                (f"prices {r.get('currency') or ''} {p['min']}-{p['max']}, median {p['median']}"
                 + (f", {p['on_sale_pct']}% on sale (avg {p['avg_discount_pct']}% off)" if p.get("on_sale_pct") else "")
                 + (" (prices printed on their home page)" if p.get("from_page") else "" if p.get("like_ours")
                    else " (whole shop)")) if p.get("median") else "",
                f"offers: {'; '.join(r['offers'])}" if r.get("offers") else "no offer shown",
                f"free shipping: {r['free_shipping']}" if r.get("free_shipping") else "",
                f"festival: {r['festival_sale']}" if r.get("festival_sale") else "",
                f"bundles: {r['bundles']}" if r.get("bundles") else "",
                f"delivery/returns: {r['delivery_returns']}" if r.get("delivery_returns") else "",
                f"selling points: {', '.join(r['selling_points'])}" if r.get("selling_points") else "",
                f"message: {r['main_message']}" if r.get("main_message") else ""]
        lines.append("- " + "; ".join(b for b in bits if b))
    return "\n".join(lines)


def for_plan(brand_id: int, product: str, price_usd: float, offer: str) -> tuple[str, dict]:
    """(text for the planner, what the plan page shows). Never fails the plan."""
    try:
        rows = refresh(brand_id, search_words(product))
    except Exception as ex:  # a database or network surprise must not stop the plan
        return f"- (competitor sites could not be read: {str(ex)[:120]})", {}
    cmp = compare(rows, price_usd, offer)
    shown = {**cmp, "stores": [{"name": r.get("name") or r["url"], "url": r["url"], "error": r.get("error", ""),
                                "median": (r.get("prices") or {}).get("median"), "currency": r.get("currency", ""),
                                "offers": r.get("offers", []), "free_shipping": r.get("free_shipping", ""),
                                "festival_sale": r.get("festival_sale", "")} for r in rows]} if rows else {}
    return plan_text(rows, cmp), shown


# ---------------- suggestions ----------------

SUGGEST_SCHEMA = {"type": "object", "properties": {"stores": {"type": "array", "items": {
    "type": "object", "properties": {"name": {"type": "string"}, "website": {"type": "string"}},
    "required": ["name", "website"]}}}, "required": ["stores"]}


def suggest(product_words: str, country: str) -> list[dict]:
    """Store names from the AI's general knowledge, kept only when the site answers. The owner checks them."""
    from . import llm
    found = llm.structured("You know online stores. Name real, well-known online stores (their own websites, not "
                           "marketplaces like Amazon, Etsy or eBay) that sell these products to buyers in this "
                           "country. Only stores you are sure exist.",
                           f"Products: {product_words[:200]}\nCountry: {country}\nGive up to 8.", SUGGEST_SCHEMA,
                           "Competitor sites", effort="low", max_tokens=1500)
    out = []
    for st in (found.get("stores") or [])[:10]:
        url = normalize(st.get("website", ""))
        if not url or any(m in url for m in ("amazon.", "etsy.", "ebay.", "walmart.", "aliexpress.")):
            continue
        if storecheck.ENABLED:
            try:
                _fetch(url + "/")
            except SiteError:
                continue
        out.append({"name": str(st.get("name", ""))[:80], "url": url})
    return out[:MAX_SITES]

