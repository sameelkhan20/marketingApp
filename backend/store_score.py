"""A quick read of the product page: what makes visitors hesitate. It lowers the guessed conversion rate when
the estimate rests on benchmarks (the store's own sales already include how good the store is).

It only sees the page's source, so every finding is a guess, not a measurement; the checkout itself cannot
be tried."""

from __future__ import annotations

import ipaddress
import re
import socket
import time
from urllib.parse import urlsplit

import requests

from . import storecheck

CACHE_SECONDS = 600
_cache: dict[str, tuple[float, dict]] = {}

# key, pattern the page should contain, conversion factor when missing, what to say
_SIGNS = [
    ("reviews", r"aggregaterating|\b\d+\s+reviews?\b|customer reviews|rated\s+\d|out of 5", 0.85,
     "no customer reviews found: add real reviews"),
    ("returns", r"\breturns?\b|\brefunds?\b", 0.90, "no return or refund promise found: show it near the price"),
    ("shipping", r"\bshipping\b|\bdelivery\b|\bdelivered\b", 0.90, "no shipping or delivery time found: show it"),
    ("buy", r"add to (?:cart|basket|bag)|buy (?:it )?now|checkout", 0.80,
     "no Add to cart or Buy button found: check the buying steps on a phone"),
]


def public_address(url: str) -> bool:
    """False for addresses inside the server's own network: the app never fetches those for a user."""
    host = urlsplit(url or "").hostname or ""
    if not host or host == "localhost":
        return False
    try:
        found = {a[4][0] for a in socket.getaddrinfo(host, None)}
    except OSError:
        return True  # does not resolve: the request itself will fail
    return all(ipaddress.ip_address(a.split("%")[0]).is_global for a in found)


def _visible(html: str) -> str:
    """The page without its code ("return" in a script is not a return policy), keeping Google's product data."""
    html = re.sub(r"<script(?![^>]*ld\+json)[^>]*>.*?</script>|<style[^>]*>.*?</style>|<!--.*?-->", " ", html,
                  flags=re.S)
    return html


def scan(url: str) -> dict:
    """{"checked": bool, "factor": 0.4..1.0, "fixes": [...]}."""
    blank = {"checked": False, "factor": 1.0, "fixes": []}
    if not storecheck.ENABLED or not url or not public_address(url):
        return blank
    hit = _cache.get(url)
    if hit and time.monotonic() - hit[0] < CACHE_SECONDS:
        return hit[1]
    t0 = time.monotonic()
    try:
        r = requests.get(url, timeout=12, headers={"User-Agent": "Mozilla/5.0 (compatible; AdsPlanner store check)"})
    except requests.RequestException:
        return blank
    secs = time.monotonic() - t0
    if r.url and not public_address(r.url):
        return blank
    if r.status_code in (404, 410):
        out = {"checked": True, "factor": 0.5, "fixes": ["the product page does not exist: fix the link"]}
    elif r.status_code >= 400:
        return blank  # often bot protection: say nothing rather than guess
    else:
        page = _visible(r.text[:600_000].lower())
        factor, fixes = 1.0, []
        for _, pattern, miss, say in _SIGNS:
            if not re.search(pattern, page):
                factor *= miss
                fixes.append(say)
        if secs > storecheck.SLOW_SECONDS:
            factor *= 0.85
            fixes.append(f"the page took {secs:.1f}s to load: make it faster")
        if not r.url.lower().startswith("https://"):
            factor *= 0.90
            fixes.append("the page is not HTTPS")
        out = {"checked": True, "factor": round(max(factor, 0.4), 3), "fixes": fixes}
    _cache[url] = (time.monotonic(), out)
    return out
