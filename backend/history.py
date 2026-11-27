"""Account history override for the estimator.

After a Meta sync, account_stats holds real CPM / CTR / CVR per country.
If the target country has data, it replaces the benchmark. With few purchases
only CPM and CTR are trusted; CVR stays on the benchmark (blended).
"""

from datetime import datetime, timedelta

from .benchmarks import get_country, get_niche, price_multiplier
from .db import get_session, stat_for, stat_rows


# Categories whose calibration keeps the plain country key (see outcomes.cal_key): the main store sold
# jackets before categories existed, and their learned corrections carry on under that key.
HISTORY_NICHES = {"leather_jackets", "celebrity_jackets"}


ESTABLISHED_PURCHASES = 30   # purchases in the last 90 days that make an account's own numbers trustworthy
MIN_IMPRESSIONS = 5_000      # less data than this in a country says nothing yet
RECENT_VALID_DAYS = 45       # a sync older than this no longer describes the last 90 days


def account_overrides(country: str, niche: str, price_usd: float = 120.0, brand_id: int = 0) -> dict | None:
    """What this store's own ad account says for a country (its plans launch on that account), in three tiers:
    established (30+ purchases in the last 90 days): only its own recent numbers;
    thin (some data, fewer purchases): half its own (two years) and half benchmark;
    new (nothing to go on): None, the benchmark is used."""
    with get_session() as s:
        st = stat_for(s, int(brand_id or 0), country)
        if not st or st.impressions < MIN_IMPRESSIONS:
            return None
        fresh = st.synced_at and datetime.utcnow() - st.synced_at <= timedelta(days=RECENT_VALID_DAYS)
        recent_total = sum(r.recent_purchases or 0 for r in stat_rows(s, int(brand_id or 0))) if fresh else 0

        bench = get_country(country)
        n = get_niche(niche)
        typ = n.get("typical_price", 150)
        b_cpm = bench["cpm_usd"] * n.get("cpm", 1.0)
        b_ctr = bench["ctr"] * n.get("ctr", 1.0)
        b_cvr = bench["cvr"] * n["cvr"] * price_multiplier(price_usd, typ)

        def own_cvr(cvr: float, purchases: int, revenue: float) -> float:
            """The account's CVR comes from its own average order: scale it for a pricier or cheaper product."""
            if purchases > 0 and revenue and revenue > 0:
                return cvr * price_multiplier(price_usd, typ) / max(price_multiplier(revenue / purchases, typ), 1e-6)
            return cvr

        if recent_total >= ESTABLISHED_PURCHASES and (st.recent_impressions or 0) >= MIN_IMPRESSIONS \
                and (st.recent_clicks or 0) > 0 and (st.recent_spend_usd or 0) > 0:
            p = st.recent_purchases or 0
            mine = own_cvr(p / st.recent_clicks, p, st.recent_revenue_usd)
            cvr = mine if p >= 10 else (mine + b_cvr) / 2 if p else b_cvr / 2
            return {"tier": "established",
                    "cpm_usd": st.recent_spend_usd / st.recent_impressions * 1000,
                    "ctr": st.recent_clicks / st.recent_impressions, "cvr": round(cvr, 4),
                    "confidence": "high" if p >= 30 else "medium",
                    "source": f"account_history ({p} purchases in the last 90 days)"}

        if st.purchases > 0:
            mine = own_cvr(st.cvr, st.purchases, st.revenue_usd)
            cvr = (mine + b_cvr) / 2 if mine > 0 else b_cvr
        else:  # many clicks and not one sale is real evidence; a handful of clicks is not
            cvr = b_cvr / 2 if st.clicks >= 500 else b_cvr
        return {"tier": "thin",
                # a zero (no clicks recorded, broken sync) would make every estimate zero: use the benchmark
                "cpm_usd": (st.cpm_usd + b_cpm) / 2 if st.cpm_usd > 0 else b_cpm,
                "ctr": (st.ctr + b_ctr) / 2 if st.ctr > 0 else b_ctr,
                "cvr": round(cvr, 4),
                "confidence": "medium" if st.purchases >= 20 else "low",
                "source": f"account_history and benchmark ({st.purchases} purchases, {st.since} to {st.until})"}
