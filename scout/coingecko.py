"""Longtail Scout — CoinGecko public API client (data layer), v2.

Rework P0 (11 Dec 2026) per Mbud architecture review
(``mbud-architecture-review.md`` BAGIAN 1-2):

* Canonical tradable identity is ``(network="solana", mint)``. A CoinGecko
  slug is only an alias, attached after address verification. Pools are
  joined to a mint by EXACT base/quote relationship id
  (``solana_<mint>``) — never by symbol or pool name. Solana address case
  is preserved. Dedup happens on ``(network, mint)`` before return.
* Prices are split: ``cg_price_usd`` (CoinGecko aggregate, markets) vs
  ``pool_price_usd`` (GeckoTerminal pool, correct side: base price when the
  token is the pool base, quote price when it is the quote). No silent
  switch between aggregate and pool prices.
* Solana leakage closed: ``/search/trending`` is global, so it only
  annotates an already-known universe. A candidate without a verified
  mint is ``identity_verified=False``, ``mint=None``, watch-only.
* Mint sources (both verified live 11 Dec 2026, see TESTLOG-data.md):
  (a) pool relationships ``solana_<mint>`` — primary;
  (b) ``GET /coins/{id}`` ``platforms.solana`` — verified present and
  base58 for zama (``4Zp52a...qeTKh``) and pump-fun
  (``pumpCmXq...H9Dfn``); the native ``solana`` slug returns
  ``platforms == {'': ''}`` (no mint), so SOL itself stays watch-only.
  Detail calls are budget-capped (<=10/cycle) and used only for trending
  candidates, so most markets-only candidates remain watch-only.
* Versioned snapshot envelope (v1) + per-source freshness/status.
* Local history (``state/history.jsonl``) for Formula v1 persistence:
  ``trending_hits`` (membership in last 4 scheduled snapshots) and
  ``positive_intervals`` (strict rises over the last 4 15-min pool-price
  intervals; gaps >20 min count zero, never compressed).
* Targeted pool lookup ``get_pool(pool_address)`` for refreshing open
  positions (verified live 11 Dec 2026 against real pools).

No API key, no credentials, no wallet, no onchain writes.
Only public read endpoints (CoinGecko + GeckoTerminal public API).

Python 3.12, stdlib + requests only.
"""

import hashlib
import json
import math
import os
import random
import time
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from urllib.parse import urlparse

import requests

COINGECKO_BASE = "https://api.coingecko.com/api/v3"
GECKOTERMINAL_BASE = "https://api.geckoterminal.com/api/v2"

SNAPSHOT_VERSION = 1

# Cache TTLs (seconds)
TTL_MARKETS = 5 * 60
TTL_TRENDING = 5 * 60
TTL_POOLS = 5 * 60
TTL_DETAIL = 15 * 60
TTL_POOL_SINGLE = 5 * 60

# Long-tail market-cap window (USD)
MCAP_MIN = 100_000
MCAP_MAX = 100_000_000

# Rate budget: <=10 requests/minute per host (Mbud review §1).
RATE_LIMIT_PER_MINUTE = 10
RATE_WINDOW_SECONDS = 60

# Retry policy: capped exponential backoff + jitter for 429/5xx/network.
# 400/401/403/404 are NEVER retried. Retry-After is honoured as seconds
# OR HTTP-date, capped so a run can never sleep unbounded.
MAX_RETRIES = 3
BACKOFF_BASE_SECONDS = 1.0
BACKOFF_CAP_SECONDS = 30.0
RETRY_AFTER_CAP_SECONDS = 120.0
REQUEST_TIMEOUT = 30

# Cycle deadline (seconds) — a sense cycle must finish inside 5 minutes.
CYCLE_DEADLINE_SECONDS = 5 * 60

# History gaps: a pool-price interval longer than this is a zero slot.
HISTORY_GAP_SECONDS = 20 * 60
HISTORY_TRENDING_WINDOW = 4   # last 4 scheduled snapshots
HISTORY_POOL_WINDOW = 5       # 5 observations -> 4 intervals

# Detail-call budget per sense cycle (mint verification only).
DETAIL_BUDGET = 10

# Wrapped SOL mint — the quote side of most Solana pools; never a
# long-tail candidate of its own.
WSOL_MINT = "So11111111111111111111111111111111111111112"

HEADERS = {
    "Accept": "application/json",
    "User-Agent": "LongtailScout/0.2 (hackathon; public CoinGecko API, no key)",
}

_BASE58_ALPHABET = set("123456789ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnopqrstuvwxyz")


def _now_ts() -> float:
    return time.time()


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def _utc_slot_id(when: datetime | None = None) -> str:
    """UTC 15-minute slot id, e.g. ``202612110145Z``."""
    when = when or datetime.now(timezone.utc)
    slot_minute = (when.minute // 15) * 15
    return when.strftime("%Y%m%d%H") + "%02dZ" % slot_minute


def _default_history_path() -> str:
    return os.path.join(
        os.path.dirname(os.path.abspath(__file__)), "state", "history.jsonl")


# ------------------------------------------------------------- validation ----
def _is_valid_mint(value) -> bool:
    """Solana address: base58, 32-44 chars, case preserved."""
    if not isinstance(value, str):
        return False
    if not 32 <= len(value) <= 44:
        return False
    return all(ch in _BASE58_ALPHABET for ch in value)


def _clean_number(value, kind: str):
    """Ingestion validator. Rejects booleans, NaN, inf.

    kind="price"   -> finite and > 0 (prices, high/low)
    kind="nonneg"  -> finite and >= 0 (mcap, fdv, volume, reserve/liquidity)
    kind="any"     -> any finite number (percentage changes)
    Returns float, or None when the value is missing/invalid (rejected,
    never coerced into a neighbouring field).
    """
    if value is None or isinstance(value, bool):
        return None
    try:
        out = float(value)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(out):
        return None
    if kind == "price" and out <= 0:
        return None
    if kind == "nonneg" and out < 0:
        return None
    return out


def _num(value, kind: str = "any"):
    """Back-compat alias for _clean_number."""
    return _clean_number(value, kind)


def _parse_money(value):
    """Parse display strings like "$18,862,757" -> float; None if unusable."""
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return _clean_number(value, "nonneg")
    if isinstance(value, str):
        cleaned = value.replace("$", "").replace(",", "").strip()
        return _clean_number(cleaned, "nonneg")
    return None


def _mint_from_token_id(token_id):
    """``solana_<mint>`` -> mint (case preserved), or None if invalid."""
    if not isinstance(token_id, str):
        return None
    if not token_id.startswith("solana_"):
        return None
    mint = token_id[len("solana_"):]
    return mint if _is_valid_mint(mint) else None


def _in_longtail(mcap) -> bool:
    """True if mcap is unknown (keep, source decides) or inside the window."""
    if mcap is None:
        return True
    return MCAP_MIN <= mcap <= MCAP_MAX


# ------------------------------------------------------------ rate limit -----
class _RateLimiter:
    """Per-host queue: at most RATE_LIMIT_PER_MINUTE requests / minute."""

    def __init__(self, limit=RATE_LIMIT_PER_MINUTE,
                 window=RATE_WINDOW_SECONDS):
        self.limit = limit
        self.window = window
        self._calls: dict[str, list[float]] = {}

    def acquire(self, host: str, deadline: float | None = None) -> None:
        now = time.monotonic()
        stamps = [t for t in self._calls.get(host, [])
                  if now - t < self.window]
        if len(stamps) >= self.limit:
            wait = self.window - (now - stamps[0])
            if wait > 0:
                if deadline is not None and time.monotonic() + wait > deadline:
                    raise TimeoutError(
                        "rate-limit wait would exceed cycle deadline")
                time.sleep(wait)
                now = time.monotonic()
                stamps = [t for t in stamps if now - t < self.window]
        stamps.append(time.monotonic())
        self._calls[host] = stamps


_RATE_LIMITER = _RateLimiter()


def _retry_after_seconds(resp) -> float | None:
    """Retry-After as seconds or HTTP-date; capped; None if unusable."""
    raw = resp.headers.get("Retry-After")
    if raw is None:
        return None
    raw = raw.strip()
    try:
        seconds = float(raw)
        if seconds < 0:
            return None
        return min(seconds, RETRY_AFTER_CAP_SECONDS)
    except ValueError:
        pass
    try:
        when = parsedate_to_datetime(raw)
        if when is None:
            return None
        if when.tzinfo is None:
            when = when.replace(tzinfo=timezone.utc)
        seconds = (when - datetime.now(timezone.utc)).total_seconds()
        if seconds < 0:
            return 0.0
        return min(seconds, RETRY_AFTER_CAP_SECONDS)
    except (ValueError, TypeError, OverflowError):
        return None


def _backoff_delay(attempt: int) -> float:
    """Capped exponential backoff + jitter: 1s, 2s, 4s (+0..1s jitter)."""
    base = min(BACKOFF_BASE_SECONDS * (2 ** attempt), BACKOFF_CAP_SECONDS)
    return base + random.uniform(0, 1.0)


# ---------------------------------------------------------------- cache ------
def _cache_path(cache_dir: str, name: str) -> str:
    os.makedirs(cache_dir, exist_ok=True)
    return os.path.join(cache_dir, name + ".json")


def _cache_key(url: str, params: dict | None) -> str:
    """Cache key MUST include endpoint parameters (Mbud review §1)."""
    blob = url + "|" + json.dumps(params or {}, sort_keys=True, default=str)
    return hashlib.sha1(blob.encode("utf-8")).hexdigest()[:12]


def _cache_read(path: str, ttl: int):
    """Return cached payload if fresh, else None."""
    try:
        with open(path, "r", encoding="utf-8") as f:
            blob = json.load(f)
        if _now_ts() - float(blob.get("ts", 0)) <= ttl:
            return blob.get("data")
    except (OSError, ValueError, KeyError, TypeError):
        return None
    return None


def _atomic_write_json(path: str, payload) -> None:
    """Write via a unique temp file + atomic replace (no fixed .tmp)."""
    directory = os.path.dirname(os.path.abspath(path))
    os.makedirs(directory, exist_ok=True)
    tmp = os.path.join(
        directory, ".%s.%d.tmp" % (os.path.basename(path),
                                    int(time.time() * 1e6) ^ os.getpid()))
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(payload, f, indent=2)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, path)


def _cache_write(path: str, data) -> None:
    try:
        _atomic_write_json(path, {"ts": _now_ts(), "data": data})
    except OSError:
        pass  # cache is best-effort; never break a run


# ------------------------------------------------------------- http layer ----
def _get(url: str, params: dict | None = None,
         deadline: float | None = None):
    """GET with per-host rate limit, Retry-After (seconds or HTTP-date),
    capped exponential backoff + jitter for 429/5xx/network errors.

    400/401/403/404 are raised immediately, never retried.
    Returns ``(parsed_json, attempts, status_code)``.
    Raises requests.HTTPError / requests.RequestException / TimeoutError.
    """
    host = urlparse(url).netloc
    last_exc = None
    for attempt in range(MAX_RETRIES + 1):
        _RATE_LIMITER.acquire(host, deadline=deadline)
        try:
            resp = requests.get(
                url, params=params, headers=HEADERS, timeout=REQUEST_TIMEOUT
            )
        except requests.RequestException as exc:  # network error: retry
            last_exc = exc
            if attempt < MAX_RETRIES:
                delay = _backoff_delay(attempt)
                if deadline is not None and time.monotonic() + delay > deadline:
                    raise TimeoutError("cycle deadline during network retry")
                time.sleep(delay)
                continue
            raise
        status = resp.status_code
        if status == 429 or status >= 500:
            last_exc = requests.HTTPError(
                "%d from %s" % (status, url), response=resp)
            if attempt < MAX_RETRIES:
                wait = _retry_after_seconds(resp)
                if wait is None:
                    wait = _backoff_delay(attempt)
                if deadline is not None and time.monotonic() + wait > deadline:
                    raise TimeoutError("cycle deadline during 429/5xx retry")
                time.sleep(wait)
                continue
            resp.raise_for_status()
        # 400/401/403/404 and any other error: no blind retry.
        resp.raise_for_status()
        return resp.json(), attempt + 1, status
    raise last_exc  # pragma: no cover - defensive


def _cached_get(cache_dir, cache_name, ttl, url, params=None,
                deadline=None):
    """GET with disk cache.

    Returns ``(payload, from_cache, attempts, status)``; ``attempts`` is 0
    on a cache hit. Cache key includes endpoint parameters.
    """
    key = "%s_%s" % (cache_name, _cache_key(url, params))
    if cache_dir:
        path = _cache_path(cache_dir, key)
        cached = _cache_read(path, ttl)
        if cached is not None:
            return cached, True, 0, 200
        data, attempts, status = _get(url, params=params, deadline=deadline)
        _cache_write(path, data)
        return data, False, attempts, status
    data, attempts, status = _get(url, params=params, deadline=deadline)
    return data, False, attempts, status


# ------------------------------------------------------- canonical format ----
CANDIDATE_FIELDS = (
    "network", "mint", "cg_id", "symbol", "name",
    "cg_price_usd", "pool_price_usd", "pool_address", "pool_side", "dex",
    "mcap", "fdv", "volume_24h", "volume_scope",
    "price_change_24h", "price_change_7d", "price_change_1h",
    "high_24h", "low_24h", "liquidity_usd",
    "trending", "trending_hits", "positive_intervals",
    "last_updated", "fetched_at", "source", "identity_verified",
)


def _blank_candidate(source: str) -> dict:
    """Every v2 candidate carries exactly CANDIDATE_FIELDS."""
    cand = {key: None for key in CANDIDATE_FIELDS}
    cand.update({
        "network": "solana",
        "symbol": "",
        "name": "",
        "trending": False,
        "trending_hits": 0,
        "positive_intervals": 0,
        "fetched_at": _now_iso(),
        "source": source,
        "identity_verified": False,
    })
    return cand


# ------------------------------------------------------------ endpoints ------
def fetch_markets(limit=100, page=1, cache_dir=None, deadline=None):
    """GET /coins/markets, Solana ecosystem, mcap desc. Returns raw list."""
    url = COINGECKO_BASE + "/coins/markets"
    params = {
        "vs_currency": "usd",
        "category": "solana-ecosystem",
        "order": "market_cap_desc",
        "per_page": limit,
        "page": page,
        "price_change_percentage": "24h,7d",
    }
    data, _, _, _ = _cached_get(
        cache_dir, "markets", TTL_MARKETS, url, params, deadline=deadline)
    return data if isinstance(data, list) else []


def fetch_trending(cache_dir=None, deadline=None):
    """GET /search/trending. Returns raw dict."""
    url = COINGECKO_BASE + "/search/trending"
    data, _, _, _ = _cached_get(
        cache_dir, "trending", TTL_TRENDING, url, deadline=deadline)
    return data if isinstance(data, dict) else {}


def fetch_trending_pools(cache_dir=None, deadline=None):
    """GET GeckoTerminal /networks/solana/trending_pools. Returns raw dict."""
    url = GECKOTERMINAL_BASE + "/networks/solana/trending_pools"
    data, _, _, _ = _cached_get(
        cache_dir, "pools", TTL_POOLS, url, deadline=deadline)
    return data if isinstance(data, dict) else {}


def fetch_coin_detail(coin_id, cache_dir=None, deadline=None):
    """GET /coins/{id} (lean: no localization/tickers/community/dev data)."""
    url = COINGECKO_BASE + "/coins/" + str(coin_id)
    params = {
        "localization": "false",
        "tickers": "false",
        "market_data": "true",
        "community_data": "false",
        "developer_data": "false",
        "sparkline": "false",
    }
    cache_name = "detail_" + str(coin_id).replace("/", "_")
    data, _, _, _ = _cached_get(
        cache_dir, cache_name, TTL_DETAIL, url, params, deadline=deadline)
    return data if isinstance(data, dict) else {}


def mint_from_detail(detail: dict):
    """Verified mint from a /coins/{id} response, or None.

    ``platforms.solana`` is a real Solana address when present and
    non-empty (verified live 11 Dec 2026: zama, pump-fun). Empty/missing
    (e.g. native ``solana`` -> ``{'': ''}``) means NOT verifiable here.
    """
    if not isinstance(detail, dict):
        return None
    platforms = detail.get("platforms") or {}
    if not isinstance(platforms, dict):
        return None
    mint = platforms.get("solana")
    return mint if _is_valid_mint(mint) else None


def get_pool(pool_address, cache_dir=None, deadline=None):
    """GET /networks/solana/pools/{pool_address} (GeckoTerminal).

    Verified live 11 Dec 2026: ``{"data": {"id": "solana_<addr>", "type":
    "pool", "attributes": {...}, "relationships": {base_token, quote_token,
    dex}}}``. ``pool_price_usd`` is the BASE-token price; both sides are
    returned so the caller can pick the correct side for its mint.
    Returns a dict with ``status`` "ok" (or "error" + ``error`` message,
    never an exception — a failed refresh must not kill a cycle).
    """
    result = {
        "pool_address": pool_address,
        "network": "solana",
        "status": "error",
        "pool_price_usd": None,
        "base_token_price_usd": None,
        "quote_token_price_usd": None,
        "base_mint": None,
        "quote_mint": None,
        "pool_side": None,
        "reserve_in_usd": None,
        "fdv_usd": None,
        "market_cap_usd": None,
        "dex": None,
        "price_change_24h": None,
        "price_change_1h": None,
        "volume_24h": None,
        "fetched_at": _now_iso(),
        "error": None,
    }
    if not isinstance(pool_address, str) or not pool_address:
        result["error"] = "invalid pool_address"
        return result
    url = "%s/networks/solana/pools/%s" % (GECKOTERMINAL_BASE, pool_address)
    try:
        data, _, _, _ = _cached_get(
            cache_dir, "pool_" + pool_address, TTL_POOL_SINGLE, url,
            deadline=deadline)
    except Exception as exc:  # noqa: BLE001 - refresh must not raise
        result["error"] = "%s: %s" % (type(exc).__name__, exc)
        return result
    if not isinstance(data, dict) or not isinstance(data.get("data"), dict):
        result["error"] = "unexpected pool payload"
        return result
    entry = data["data"]
    attrs = entry.get("attributes") or {}
    rels = entry.get("relationships") or {}
    base_id = ((rels.get("base_token") or {}).get("data") or {}).get("id")
    quote_id = ((rels.get("quote_token") or {}).get("data") or {}).get("id")
    dex = ((rels.get("dex") or {}).get("data") or {}).get("id")
    pct = attrs.get("price_change_percentage") or {}
    vol = attrs.get("volume_usd") or {}
    result.update({
        "status": "ok",
        "pool_address": attrs.get("address") or pool_address,
        "base_token_price_usd": _clean_number(
            attrs.get("base_token_price_usd"), "price"),
        "quote_token_price_usd": _clean_number(
            attrs.get("quote_token_price_usd"), "price"),
        "base_mint": _mint_from_token_id(base_id),
        "quote_mint": _mint_from_token_id(quote_id),
        "reserve_in_usd": _clean_number(attrs.get("reserve_in_usd"), "nonneg"),
        "fdv_usd": _clean_number(attrs.get("fdv_usd"), "nonneg"),
        "market_cap_usd": _clean_number(attrs.get("market_cap_usd"), "nonneg"),
        "dex": dex if isinstance(dex, str) and dex else None,
        "price_change_24h": _clean_number(pct.get("h24"), "any"),
        "price_change_1h": _clean_number(pct.get("h1"), "any"),
        "volume_24h": _clean_number(vol.get("h24"), "nonneg"),
    })
    # pool_price_usd defaults to the base-token price (the tradable side
    # in v1); use get_pool_for_mint() for the correct side of a given mint.
    result["pool_price_usd"] = result["base_token_price_usd"]
    result["pool_side"] = "base"
    return result


def get_pool_for_mint(pool_address, mint, cache_dir=None, deadline=None):
    """Pool price for one mint: correct side, or status "error".

    Returns get_pool()'s dict with ``pool_price_usd`` / ``pool_side``
    set to the side where ``mint`` sits ("base" or "quote"), plus
    ``mint``. If the mint is in neither side, status "error".
    """
    result = get_pool(pool_address, cache_dir=cache_dir, deadline=deadline)
    result["mint"] = mint
    if result["status"] != "ok":
        return result
    if mint == result["base_mint"]:
        result["pool_side"] = "base"
        result["pool_price_usd"] = result["base_token_price_usd"]
    elif mint == result["quote_mint"]:
        result["pool_side"] = "quote"
        result["pool_price_usd"] = result["quote_token_price_usd"]
    else:
        result["status"] = "error"
        result["error"] = "mint not in pool base/quote"
        result["pool_price_usd"] = None
        result["pool_side"] = None
    return result


# ------------------------------------------------------------ normalizers ----
def _from_markets(raw):
    """Markets rows: CG aggregate data only, mint unknown -> watch-only."""
    out = []
    for item in raw or []:
        if not isinstance(item, dict):
            continue
        mcap = _clean_number(item.get("market_cap"), "nonneg")
        if not _in_longtail(mcap):
            continue
        c = _blank_candidate("markets")
        c["cg_id"] = item.get("id") if isinstance(item.get("id"), str) else None
        c["symbol"] = str(item.get("symbol") or "").upper()
        c["name"] = str(item.get("name") or "")
        c["cg_price_usd"] = _clean_number(item.get("current_price"), "price")
        c["mcap"] = mcap
        c["fdv"] = _clean_number(item.get("fully_diluted_valuation"), "nonneg")
        c["volume_24h"] = _clean_number(item.get("total_volume"), "nonneg")
        c["volume_scope"] = "aggregate"
        c["price_change_24h"] = _clean_number(
            item.get("price_change_percentage_24h_in_currency"), "any")
        c["price_change_7d"] = _clean_number(
            item.get("price_change_percentage_7d_in_currency"), "any")
        c["high_24h"] = _clean_number(item.get("high_24h"), "price")
        c["low_24h"] = _clean_number(item.get("low_24h"), "price")
        c["last_updated"] = item.get("last_updated") \
            if isinstance(item.get("last_updated"), str) else None
        # mint stays None, identity_verified stays False: the ecosystem
        # category is an association, not proof of a Solana deployment.
        out.append(c)
    return out


def _from_trending(raw):
    """Trending rows: annotation-only candidates (global list!).

    Watch-only unless a later detail call verifies a Solana mint.
    Display strings (market_cap/total_volume) are parsed but are NOT
    execution data; cg_price_usd comes from the payload price.
    """
    out = []
    coins = raw.get("coins") if isinstance(raw, dict) else None
    for rank, entry in enumerate(coins or [], start=1):
        item = entry.get("item") if isinstance(entry, dict) else None
        if not isinstance(item, dict):
            continue
        # item["id"] is the slug; item["coin_id"] is numeric and NOT a
        # /coins/{id} id.
        coin_id = item.get("id") or item.get("slug")
        if not isinstance(coin_id, str) or not coin_id:
            continue
        c = _blank_candidate("trending")
        c["cg_id"] = coin_id
        c["symbol"] = str(item.get("symbol") or "").upper()
        c["name"] = str(item.get("name") or "")
        c["trending"] = True
        data = item.get("data") or {}
        c["cg_price_usd"] = _clean_number(data.get("price"), "price")
        pct = data.get("price_change_percentage_24h") or {}
        c["price_change_24h"] = _clean_number(pct.get("usd"), "any")
        c["mcap"] = _parse_money(data.get("market_cap"))
        c["volume_24h"] = _parse_money(data.get("total_volume"))
        if c["volume_24h"] is not None:
            c["volume_scope"] = "aggregate"
        out.append(c)
    return out


def _pool_info(entry):
    """One trending_pools entry -> (base_mint, quote_mint, info dict)."""
    if not isinstance(entry, dict):
        return None, None, None
    attrs = entry.get("attributes") or {}
    rels = entry.get("relationships") or {}
    base_id = ((rels.get("base_token") or {}).get("data") or {}).get("id")
    quote_id = ((rels.get("quote_token") or {}).get("data") or {}).get("id")
    dex = ((rels.get("dex") or {}).get("data") or {}).get("id")
    base_mint = _mint_from_token_id(base_id)
    quote_mint = _mint_from_token_id(quote_id)
    pct = attrs.get("price_change_percentage") or {}
    vol = attrs.get("volume_usd") or {}
    info = {
        "pool_address": attrs.get("address")
        if isinstance(attrs.get("address"), str) else None,
        "dex": dex if isinstance(dex, str) and dex else None,
        "base_token_price_usd": _clean_number(
            attrs.get("base_token_price_usd"), "price"),
        "quote_token_price_usd": _clean_number(
            attrs.get("quote_token_price_usd"), "price"),
        "base_mint": base_mint,
        "quote_mint": quote_mint,
        "reserve_in_usd": _clean_number(attrs.get("reserve_in_usd"), "nonneg"),
        "fdv_usd": _clean_number(attrs.get("fdv_usd"), "nonneg"),
        "mcap_usd": _clean_number(attrs.get("market_cap_usd"), "nonneg"),
        "price_change_24h": _clean_number(pct.get("h24"), "any"),
        "price_change_1h": _clean_number(pct.get("h1"), "any"),
        "volume_24h": _clean_number(vol.get("h24"), "nonneg"),
    }
    return base_mint, quote_mint, info


def _from_pools(raw):
    """Pool rows: ONE candidate per pool for its BASE token (Formula v1
    restricts new positions to verified base-token rows; never borrow
    base-token cap/returns for the quote token)."""
    out = []
    for entry in (raw.get("data") if isinstance(raw, dict) else None) or []:
        base_mint, _, info = _pool_info(entry)
        if info is None or base_mint is None:
            continue
        if base_mint == WSOL_MINT:
            continue  # SOL itself is not a long-tail candidate
        mcap = info["mcap_usd"]
        if not _in_longtail(mcap):
            continue
        attrs = entry.get("attributes") or {}
        pool_name = attrs.get("name") or ""
        symbol = pool_name.split(" / ")[0].strip() if " / " in pool_name \
            else pool_name.strip()
        c = _blank_candidate("pools")
        c["mint"] = base_mint
        c["identity_verified"] = True
        c["symbol"] = symbol.upper()
        c["name"] = pool_name
        c["pool_price_usd"] = info["base_token_price_usd"]
        c["pool_address"] = info["pool_address"]
        c["pool_side"] = "base"
        c["dex"] = info["dex"]
        c["mcap"] = mcap
        c["fdv"] = info["fdv_usd"]
        c["volume_24h"] = info["volume_24h"]
        c["volume_scope"] = "pool"
        c["price_change_24h"] = info["price_change_24h"]
        c["price_change_1h"] = info["price_change_1h"]
        c["liquidity_usd"] = info["reserve_in_usd"]
        out.append(c)
    return out


def _pool_index(raw):
    """mint -> best pool info, for exact-mint joins.

    Both base and quote sides are indexed so a verified candidate can be
    attached to its pool on the correct side. When several pools share a
    mint, the highest-reserve pool wins (deepest pool = pinned pool).
    """
    index = {}
    for entry in (raw.get("data") if isinstance(raw, dict) else None) or []:
        base_mint, quote_mint, info = _pool_info(entry)
        if info is None or info["pool_address"] is None:
            continue
        for mint, side in ((base_mint, "base"), (quote_mint, "quote")):
            if mint is None:
                continue
            current = index.get(mint)
            reserve = info["reserve_in_usd"] or 0
            if current is None or reserve > (current[1]["reserve_in_usd"] or 0):
                index[mint] = (side, info)
    return index


def _attach_pool(cand, pool_index):
    """Attach the pinned pool to a mint-verified candidate (exact mint).

    Sets pool_price_usd from the CORRECT side, pool_side, pool_address,
    dex, liquidity_usd. Never overwrites cg_price_usd. Pool mcap/fdv/
    volume are used only when the candidate has no aggregate values.
    """
    if not cand.get("mint"):
        return
    hit = pool_index.get(cand["mint"])
    if hit is None:
        return
    side, info = hit
    if side == "base":
        price = info["base_token_price_usd"]
    else:
        price = info["quote_token_price_usd"]
    cand["pool_price_usd"] = price
    cand["pool_side"] = side
    cand["pool_address"] = info["pool_address"]
    cand["dex"] = info["dex"]
    cand["liquidity_usd"] = info["reserve_in_usd"]
    if cand["mcap"] is None:
        cand["mcap"] = info["mcap_usd"]
    if cand["fdv"] is None:
        cand["fdv"] = info["fdv_usd"]
    if cand["volume_24h"] is None:
        cand["volume_24h"] = info["volume_24h"]
        cand["volume_scope"] = "pool"
    if cand["price_change_24h"] is None:
        cand["price_change_24h"] = info["price_change_24h"]
    if cand["price_change_1h"] is None:
        cand["price_change_1h"] = info["price_change_1h"]


def _merge_into(target, other):
    """Merge a duplicate candidate into target (same canonical identity).

    Verified identity wins; missing fields are filled from the other row;
    trending is OR-ed. With an exact CG-ID/mint mapping, aggregate
    (markets) mcap/fdv/volume/7d/high/low win over pool-scope values.
    ``source`` stays with the first row, except that a row carrying the
    verified identity takes over from an unverified row.
    """
    was_verified = bool(target.get("identity_verified"))
    if other.get("identity_verified") and not was_verified:
        target["identity_verified"] = True
        target["mint"] = other.get("mint")
        target["source"] = other.get("source")
    if target.get("cg_id") is None:
        target["cg_id"] = other.get("cg_id")
    if target.get("mint") is None:
        target["mint"] = other.get("mint")
        target["identity_verified"] = bool(other.get("identity_verified"))
    target["trending"] = bool(target.get("trending") or other.get("trending"))
    # Aggregate fields: fill when missing; an aggregate row overwrites a
    # pool row's same-scope values (market data is the aggregate source).
    for key in ("cg_price_usd", "mcap", "fdv", "volume_24h",
                "price_change_7d", "high_24h", "low_24h", "last_updated"):
        if target.get(key) is None:
            target[key] = other.get(key)
        elif other.get("source") != "pools" \
                and target.get("source") == "pools" \
                and other.get(key) is not None:
            target[key] = other.get(key)
    for key in ("pool_price_usd", "pool_address", "pool_side", "dex",
                "liquidity_usd", "price_change_24h", "price_change_1h",
                "symbol", "name"):
        if target.get(key) is None:
            target[key] = other.get(key)
    if target.get("volume_24h") is not None and target.get("volume_scope") is None:
        target["volume_scope"] = other.get("volume_scope")


def _dedup_key(cand):
    """Canonical dedup key: verified -> (solana, mint); else CG slug;
    else pool address. Symbol/name NEVER participate."""
    if cand.get("mint"):
        return ("solana", cand["mint"])
    if cand.get("cg_id"):
        return ("cg", cand["cg_id"])
    return ("pool", cand.get("pool_address"))


# ---------------------------------------------------------------- history ----
def record_cycle(cycle_id, trending_ids, pool_marks, history_path=None):
    """Append one history line per cycle (idempotent per cycle_id).

    Line: {"cycle_id", "ts", "trending_ids": [...cg slugs...],
           "pool_marks": {mint: pool_price_usd}}.
    """
    path = history_path or _default_history_path()
    os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
    clean_marks = {}
    for mint, price in (pool_marks or {}).items():
        if not _is_valid_mint(mint):
            continue
        clean = _clean_number(price, "price")
        if clean is not None:
            clean_marks[mint] = clean
    clean_trending = [t for t in (trending_ids or [])
                      if isinstance(t, str) and t]
    line = {
        "cycle_id": cycle_id,
        "ts": _now_ts(),
        "trending_ids": clean_trending,
        "pool_marks": clean_marks,
    }
    # Idempotent: same cycle_id twice (e.g. cached re-run) appends once.
    try:
        if os.path.exists(path):
            with open(path, "r", encoding="utf-8") as f:
                for raw in f:
                    try:
                        if json.loads(raw).get("cycle_id") == cycle_id:
                            return False
                    except ValueError:
                        continue
    except OSError:
        pass
    with open(path, "a", encoding="utf-8") as f:
        f.write(json.dumps(line) + "\n")
        f.flush()
        os.fsync(f.fileno())
    return True


def _read_history(history_path=None):
    path = history_path or _default_history_path()
    lines = []
    try:
        with open(path, "r", encoding="utf-8") as f:
            for raw in f:
                raw = raw.strip()
                if not raw:
                    continue
                try:
                    lines.append(json.loads(raw))
                except ValueError:
                    continue
    except OSError:
        return []
    return [ln for ln in lines if isinstance(ln, dict)]


def features(mint, cg_id, now_ts=None, history_path=None):
    """Formula v1 persistence inputs from local history.

    Returns ``(trending_hits 0-4, positive_intervals 0-4)``.
    * trending_hits: membership of the exact cg_id in the last 4
      scheduled snapshots (pool-only tokens get 0 CG-trending credit).
    * positive_intervals: strict rises in the 4 most recent consecutive
      15-min pool-price intervals for this mint (needs 5 observations).
      A gap >20 min between two observations scores that slot 0; gaps
      are never compressed. First-run history is mostly zeros.
    ``now_ts`` (epoch seconds) only drops observations from the future.
    """
    lines = _read_history(history_path)
    if now_ts is not None:
        lines = [ln for ln in lines
                 if _clean_number(ln.get("ts"), "any") is not None
                 and float(ln["ts"]) <= float(now_ts)]
    trending_hits = 0
    if cg_id:
        for ln in lines[-HISTORY_TRENDING_WINDOW:]:
            if cg_id in (ln.get("trending_ids") or []):
                trending_hits += 1
    positive_intervals = 0
    if mint:
        recent = lines[-HISTORY_POOL_WINDOW:]
        obs = []
        for ln in recent:
            marks = ln.get("pool_marks") or {}
            price = _clean_number(marks.get(mint), "price")
            ts = _clean_number(ln.get("ts"), "any")
            if price is not None and ts is not None:
                obs.append((ts, price))
        # Intervals between consecutive observations (chronological).
        for (ts0, p0), (ts1, p1) in zip(obs, obs[1:]):
            if ts1 <= ts0:
                continue
            if ts1 - ts0 > HISTORY_GAP_SECONDS:
                continue  # gap slot = 0, never compressed
            if p1 > p0:
                positive_intervals += 1
    return trending_hits, positive_intervals


# ---------------------------------------------------------------- sense ------
def sense(cache_dir, out_path, history_path=None, detail_budget=DETAIL_BUDGET,
           deadline_seconds=CYCLE_DEADLINE_SECONDS):
    """One sense cycle -> versioned snapshot envelope (v1).

    Fetches markets + trending + pools (3 baseline calls, per-host
    <=10 req/min), verifies trending mints via /coins/{id} (<=10 calls),
    dedups on canonical identity, records history, computes Formula v1
    persistence features, and writes the envelope atomically to
    ``out_path``. Returns the candidate list (v2 dicts).
    """
    started = time.monotonic()
    deadline = started + deadline_seconds
    fetched_at = _now_iso()
    snapshot_id = _utc_slot_id()

    sources = {}
    markets_raw, trending_raw, pools_raw = [], {}, {}
    endpoints = (
        ("markets", "markets", TTL_MARKETS,
         COINGECKO_BASE + "/coins/markets",
         {"vs_currency": "usd", "category": "solana-ecosystem",
          "order": "market_cap_desc", "per_page": 250, "page": 1,
          "price_change_percentage": "24h,7d"}),
        ("trending", "trending", TTL_TRENDING,
         COINGECKO_BASE + "/search/trending", None),
        ("pools", "pools", TTL_POOLS,
         GECKOTERMINAL_BASE + "/networks/solana/trending_pools", None),
    )
    for name, cache_name, ttl, url, params in endpoints:
        src_fetched_at = _now_iso()
        try:
            data, from_cache, attempts, status = _cached_get(
                cache_dir, cache_name, ttl, url, params, deadline=deadline)
            if name == "markets":
                markets_raw = data if isinstance(data, list) else []
                count = len(markets_raw)
            elif name == "trending":
                trending_raw = data if isinstance(data, dict) else {}
                count = len(trending_raw.get("coins") or [])
            else:
                pools_raw = data if isinstance(data, dict) else {}
                count = len(pools_raw.get("data") or [])
            sources[name] = {
                "fetched_at": src_fetched_at,
                "status": "ok",
                "count": count,
                "attempts": attempts,
                "from_cache": from_cache,
                "http_status": status,
            }
        except Exception as exc:  # noqa: BLE001 - partial failure is data
            sources[name] = {
                "fetched_at": src_fetched_at,
                "status": "error",
                "count": 0,
                "attempts": MAX_RETRIES + 1,
                "from_cache": False,
                "http_status": None,
                "error": "%s: %s" % (type(exc).__name__, exc),
            }

    markets = _from_markets(markets_raw)
    trending = _from_trending(trending_raw)
    pools = _from_pools(pools_raw)
    pool_index = _pool_index(pools_raw)

    # Trending annotates the known universe: mark markets rows trending.
    trending_ids = {c["cg_id"] for c in trending if c.get("cg_id")}
    for cand in markets:
        if cand.get("cg_id") in trending_ids:
            cand["trending"] = True

    # Mint verification via /coins/{id} platforms.solana, capped by
    # detail_budget. Priority: (1) trending candidates in the long-tail
    # window (payload mcap unknown/in-window only, so no budget is spent
    # on BTC/PENGU-scale rows the final filter drops anyway); (2) top
    # markets rows by mcap whose symbol also appears among pool symbols.
    # The symbol is ONLY a hint for spending the detail budget — the join
    # itself is always by the verified mint address, never by symbol.
    # A verified markets row dedups with its pool row in the merge below.
    pool_symbols = {c["symbol"] for c in pools if c.get("symbol")}
    need_detail = [c for c in trending
                   if not c.get("mint") and c.get("cg_id")
                   and _in_longtail(c.get("mcap"))]
    markets_by_mcap = sorted(
        (c for c in markets if not c.get("mint") and c.get("cg_id")),
        key=lambda c: (c["mcap"] is None, -(c["mcap"] or 0)))
    hinted = [c for c in markets_by_mcap if c["symbol"] in pool_symbols]
    rest = [c for c in markets_by_mcap if c["symbol"] not in pool_symbols]
    verify_queue = (need_detail + hinted + rest)[:detail_budget]
    detail_calls = 0
    for cand in verify_queue:
        if time.monotonic() > deadline - 30:
            break  # keep time to finish the cycle inside the deadline
        try:
            detail = fetch_coin_detail(
                cand["cg_id"], cache_dir=cache_dir, deadline=deadline)
            detail_calls += 1
        except Exception:
            continue  # detail is best-effort; never kill the cycle
        mint = mint_from_detail(detail)
        if mint:
            cand["mint"] = mint
            cand["identity_verified"] = True
            _attach_pool(cand, pool_index)
    sources["detail"] = {
        "fetched_at": _now_iso(),
        "status": "ok",
        "count": detail_calls,
        "attempts": detail_calls,
        "from_cache": False,
        "http_status": None,
        "budget": detail_budget,
    }

    # Attach pools to pool-derived (already verified) candidates is a
    # no-op for their own pool; _attach_pool also pins the deepest pool
    # when several pools share the mint.
    for cand in pools:
        _attach_pool(cand, pool_index)

    # Dedup on canonical identity BEFORE return/scoring. A CG slug and
    # a solana_<mint> row for the same mint collapse into ONE candidate;
    # same-symbol/different-mint rows never merge (symbol is not a key).
    by_key: dict[tuple, dict] = {}
    for cand in markets + trending + pools:
        key = _dedup_key(cand)
        if key in by_key:
            _merge_into(by_key[key], cand)
        else:
            by_key[key] = cand
    candidates = list(by_key.values())
    # Second pass: an unverified markets row and a verified row that share
    # the same cg_id are the same token (the mint was verified for the
    # trending row via /coins/{id}); merge them so one mint never yields
    # two candidates — one via slug, one via address.
    verified_by_cg = {}
    for cand in candidates:
        if cand.get("mint") and cand.get("cg_id"):
            verified_by_cg[cand["cg_id"]] = cand
    merged: list[dict] = []
    for cand in candidates:
        if not cand.get("mint") and cand.get("cg_id") in verified_by_cg:
            target = verified_by_cg[cand["cg_id"]]
            if target is not cand:
                _merge_into(target, cand)
                continue
        merged.append(cand)
    candidates = merged

    # Final filter: drop anything whose (now known) mcap is out of window.
    candidates = [c for c in candidates if _in_longtail(c["mcap"])]

    # History: one line per cycle (idempotent per snapshot_id), then
    # Formula v1 persistence features from that history.
    pool_marks = {}
    for cand in candidates:
        if cand.get("mint") and cand.get("pool_price_usd") is not None:
            pool_marks[cand["mint"]] = cand["pool_price_usd"]
    try:
        record_cycle(snapshot_id, sorted(trending_ids), pool_marks,
                     history_path=history_path)
    except OSError:
        pass  # history is best-effort; the snapshot still stands
    now_ts = _now_ts()
    for cand in candidates:
        hits, positive = features(
            cand.get("mint"), cand.get("cg_id"), now_ts=now_ts,
            history_path=history_path)
        cand["trending_hits"] = hits
        cand["positive_intervals"] = positive
        cand["fetched_at"] = fetched_at

    # Deterministic order: mcap desc, None last.
    candidates.sort(key=lambda c: (c["mcap"] is None, -(c["mcap"] or 0)))

    envelope = {
        "version": SNAPSHOT_VERSION,
        "snapshot_id": snapshot_id,
        "fetched_at": fetched_at,
        "sources": sources,
        "count": len(candidates),
        "candidates": candidates,
    }
    _atomic_write_json(out_path, envelope)
    return candidates


if __name__ == "__main__":
    import sys

    cache = sys.argv[1] if len(sys.argv) > 1 else "state/cache"
    out = sys.argv[2] if len(sys.argv) > 2 else "state/snapshot.json"
    cands = sense(cache, out)
    verified = [c for c in cands if c["identity_verified"]]
    watch = [c for c in cands if not c["identity_verified"]]
    print("candidates: %d (verified %d, watch-only %d)"
          % (len(cands), len(verified), len(watch)))
    for c in cands[:10]:
        print("  %-44s %-8s mint=%s cg=%s pool=%s src=%s" % (
            (c["mint"] or c["cg_id"] or "?")[:44], c["symbol"],
            bool(c["mint"]), c["cg_id"], c["pool_address"] or "-",
            c["source"]))
