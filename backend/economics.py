"""The money side of a plan: what one order really earns, how much ads may cost per order, the Go / No-Go
verdict and the budgets worth running. Pure arithmetic, no network.

profit per order = sale price - product cost - production cost - shipping - payment fees
break-even       = profit per order (ads costing more than this lose money)
target           = 65% of break-even (ads at this still leave profit)
"""

from __future__ import annotations

import math
import os

FEE_PCT = float(os.getenv("PAYMENT_FEE_PCT", "2.9")) / 100     # card / Shopify Payments style fee
FEE_FIXED = float(os.getenv("PAYMENT_FEE_FIXED_USD", "0.30"))
TARGET_SHARE = 0.65


def per_order(price: float, unit: float, production: float, shipping: float) -> dict:
    """Margin figures, or zeros when no cost was given (nothing can be judged then)."""
    if not (unit or production or shipping) or price <= 0:
        return {"fees_usd": 0.0, "margin_usd": 0.0, "break_even_cpa_usd": 0.0, "target_cpa_usd": 0.0, "costed": False}
    fees = price * FEE_PCT + FEE_FIXED
    margin = price - unit - production - shipping - fees
    be = max(margin, 0.0)
    return {"fees_usd": round(fees, 2), "margin_usd": round(margin, 2), "break_even_cpa_usd": round(be, 2),
            "target_cpa_usd": round(be * TARGET_SHARE, 2), "costed": True}


def budget_tiers(cpa_usd: float, days: int, pkr_per_usd: float) -> list[dict]:
    """Test (10 orders), Fair (30) and Good (50 a week: what Meta learns best from)."""
    if cpa_usd <= 0:
        return []
    weeks = max(1, math.ceil(days / 7))
    out = []
    for name, orders, goal in (("Test", 10, "only to learn"), ("Fair", 30, "enough to judge"),
                               ("Good", 50 * weeks, f"50 orders a week for {weeks} week(s): Meta learns best")):
        usd = orders * cpa_usd
        out.append({"name": name, "orders": orders, "goal": goal, "budget_usd": round(usd, 2),
                    "budget_pkr": round(usd * pkr_per_usd)})
    return out


def test_limit_pkr(estimate: dict) -> int:
    """The largest budget a No-Go plan may still run as a test: the "Test" tier (10 orders at the expected cost).
    0 when no test makes sense (an order loses money even without ads, or nothing can be expected)."""
    if float(estimate.get("margin_usd") or 0) <= 0:
        return 0
    return next((int(t["budget_pkr"]) for t in estimate.get("budget_tiers") or [] if t["name"] == "Test"), 0)


def test_stop_cpa(estimate: dict) -> float:
    """During a small test of a No-Go plan, alerts start at 1.5 times the expected cost per order."""
    return round(float(estimate.get("cpa_usd") or 0) * 1.5, 2)


def verdict(money: dict, cpa_usd: float, orders: float, cvr: float, budget_usd: float, price: float,
            costs_usd: float, store_fixes: list[str]) -> dict:
    """{"level": green | yellow | red | none, "headline", "details": [...], "required_cvr", "loss_usd"}."""
    if not money["costed"]:
        return {"level": "none", "headline": "Enter your product costs to get a Go / No-Go answer.", "details": []}
    be, target, margin = money["break_even_cpa_usd"], money["target_cpa_usd"], money["margin_usd"]
    if be > 0 and cpa_usd > 0 and cpa_usd <= target:
        return {"level": "green", "headline": f"Go: an order is expected to cost ${cpa_usd:.2f} in ads, within your "
                                              f"target of ${target:.2f}.", "details": []}
    if be > 0 and cpa_usd > 0 and cpa_usd <= be:
        return {"level": "yellow", "headline": f"Careful: ${cpa_usd:.2f} per order is above the ${target:.2f} target "
                                               f"but below break-even ${be:.2f}. It can run, with thin profit.",
                "details": []}
    if margin <= 0:
        return {"level": "red", "headline": f"No-Go: the price ${price:.2f} does not cover your costs and fees, so every "
                                            "order loses money even without ads.",
                "details": ["Raise the price or cut the product, production or shipping cost."]}
    if cpa_usd <= 0:
        return {"level": "red", "headline": "No-Go: no orders can be expected with these numbers.", "details": []}
    need_be, need_target = cvr * cpa_usd / be, cvr * cpa_usd / target
    loss = max(budget_usd - orders * margin, 0.0)
    need_price = (cpa_usd + costs_usd + FEE_FIXED) / (1 - FEE_PCT)
    fixes = ["Cheaper traffic first: a small retargeting campaign to people who already visited the store.",
             "A stronger offer (bundle, free shipping, gift) so more visitors buy."]
    fixes += [f"Fix the store: {f}" for f in store_fixes]
    fixes.append(f"Raise the price or cut costs: break-even needs a price of about ${need_price:.2f} if sales stayed "
                 "the same (a higher price usually sells less).")
    return {"level": "red",
            "headline": f"No-Go: an order is expected to cost ${cpa_usd:.2f} in ads but earns only ${margin:.2f}, "
                        f"a loss of about ${cpa_usd - margin:.2f} on each order.",
            "details": [f"Expected total loss for this budget: about ${loss:.0f}.",
                        f"Conversion would need to rise from {cvr:.2%} to {need_be:.2%} to break even "
                        f"({need_target:.2%} to reach the target)."] + fixes,
            "required_cvr": round(need_be, 4), "loss_usd": round(loss, 2)}
