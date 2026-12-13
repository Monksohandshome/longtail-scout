"""Longtail Scout — multi-factor scoring, Formula v1 (Mbud review, 11 Dec 2026).

Replaces the old equal-weight (5 x 0-20) scorer. Formula v1, all percentages
in percentage points (10 means +10%). Define C(x) = min(1, max(0, x)).
A missing component contributes 0 — NEVER renormalize.

    M = 25 * [0.7*C(r24/30) + 0.3*C(r7/60)]          momentum (max 25)
    T = 20 * C((V/cap) / 0.30)                        turnover (max 20)
    L = 30 * C(log10(R/50_000) / log10(1_000_000/50_000))   liquidity (max 30)
    P = 15 * [0.5*(trending_hits/4) + 0.5*(positive_intervals/4)]  persistence (max 15)
    D = 10 * [1 - C((abs(r24) - 10)/90)]              24h move-risk proxy (max 10)
    S = M + T + L + P + D
    score = round(C(S/100) * 100, 2)

D is a 24h move-risk proxy, NOT realized volatility. Missing r24 gives D = 0.
L is 0 when R <= $50,000 or R is missing.

Field semantics (candidate contract v2):
  - Verified pool base token: R = reserve_in_usd (liquidity_usd),
    r24 = pool h24 change. With an exact CG-ID/mint mapping, cap/V/FDV come
    from the market (market_cap/total_volume/FDV) and r7 from the market
    7d change; otherwise pool market_cap_usd/volume_usd.h24/fdv_usd are
    used and the 7d contribution is 0. volume_scope ("aggregate"|"pool")
    is persisted so the two scopes are never mixed up.
  - NEVER borrow base-token cap/returns for the quote token.
  - Pool-only tokens without a CG mapping get 0 CG-trending credit
    (trending_hits counts as 0); positive_intervals (local pool-price
    history) still counts.
  - trending_hits: membership in the last 4 scheduled /search/trending
    snapshots (exact matched IDs). positive_intervals: strict increases
    in the 4 most recent consecutive 15-minute pool price intervals.

Risk flags (all of them BLOCK entry in v1 — scoring emits the flags and
the correct eligibility; the ledger enforces the block):
  thin_liquidity       R < $50,000
  liquidity_unknown    R missing/invalid
  extreme_volatility   abs(r24) >= 100, or abs(price_change_1h) >= 20,
                       or valid market high/low: 100*(high/low - 1) >= 100
  fdv_mcap_mismatch    FDV/cap > 5 (same scope)
  fdv_unknown          FDV missing/invalid (blocks new entry in v1)
  fdv_mcap_inconsistent FDV/cap < 0.9 (inconsistent valuation data)
  turnover_outlier     V/cap > 3
  no_volume            volume_24h missing or <= 0
  cap_unknown          mcap missing/invalid
  cap_out_of_range     mcap <= 0
  price_unknown        no usable price (neither CG nor pool price)
  quote_stale          market last_updated missing (verified token with a
                       price), or fetched_at - last_updated > 20 min
  mint_unresolved      mint missing, or identity_verified is False

eligible is False when ANY flag is present (every flag above is a blocker)
or required data is missing. Reasons are >= 2 short English sentences
naming components and numbers, so every score is explainable.

Stdlib only. No network, no keys, no real money.
"""

from __future__ import annotations

import json
import math
import os
from datetime import datetime, timezone

FORMULA_VERSION = "v1"
SNAPSHOT_VERSION = 2

# --- thresholds (single source of truth, easy to tune) ----------------------
THIN_LIQUIDITY_USD = 50_000
LIQUIDITY_FULL_USD = 1_000_000
EXTREME_VOL_PCT = 100.0
VOL_1H_PCT = 20.0
FDV_MCAP_MAX = 5.0
FDV_MCAP_MIN = 0.9
TURNOVER_MAX = 3.0
QUOTE_STALE_MINUTES = 20.0

BLOCKING_FLAGS = frozenset({
    "thin_liquidity", "liquidity_unknown", "extreme_volatility",
    "fdv_mcap_mismatch", "fdv_unknown", "fdv_mcap_inconsistent",
    "turnover_outlier", "no_volume", "cap_unknown", "cap_out_of_range",
    "price_unknown", "quote_stale", "mint_unresolved",
})


def C(x):
    """Clamp to [0, 1]."""
    return min(1.0, max(0.0, x))


def _num(value):
    """Return value as float, or None if missing / not numeric.

    Rejects booleans, NaN and infinity.
    """
    if value is None or isinstance(value, bool):
        return None
    try:
        out = float(value)
    except (TypeError, ValueError):
        return None
    if math.isnan(out) or math.isinf(out):
        return None
    return out


def _int_count(value):
    """Clamp a 0-4 history count to an int in [0, 4]; None/invalid -> 0."""
    num = _num(value)
    if num is None:
        return 0
    return max(0, min(4, int(num)))


def _parse_time(value):
    """Parse an ISO timestamp (with Z or offset) into an aware datetime."""
    if isinstance(value, datetime):
        return value
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed


# --- Formula v1 components ---------------------------------------------------

def _momentum(r24, r7):
    """M, 0-25. A missing window contributes 0 (never renormalize)."""
    inner = 0.0
    if r24 is not None:
        inner += 0.7 * C(r24 / 30.0)
    if r7 is not None:
        inner += 0.3 * C(r7 / 60.0)
    return 25.0 * inner


def _turnover(volume, mcap):
    """T, 0-20. V/cap = 0.30 saturates."""
    if volume is None or mcap is None or mcap <= 0 or volume <= 0:
        return 0.0
    return 20.0 * C((volume / mcap) / 0.30)


def _liquidity(reserve_usd):
    """L, 0-30. $50k -> 0, $1M -> 30 (log scale). 0 when R <= $50k/missing."""
    if reserve_usd is None or reserve_usd <= THIN_LIQUIDITY_USD:
        return 0.0
    span = math.log10(LIQUIDITY_FULL_USD / THIN_LIQUIDITY_USD)
    return 30.0 * C(math.log10(reserve_usd / THIN_LIQUIDITY_USD) / span)


def _persistence(trending_hits, positive_intervals, cg_credit):
    """P, 0-15. Pool-only tokens without a CG mapping get 0 trending credit."""
    hits = trending_hits if cg_credit else 0
    return 15.0 * (0.5 * (hits / 4.0) + 0.5 * (positive_intervals / 4.0))


def _drawdown_risk(r24):
    """D, 0-10. 24h move-risk proxy; missing r24 gives 0, not 10."""
    if r24 is None:
        return 0.0
    return 10.0 * (1.0 - C((abs(r24) - 10.0) / 90.0))


# --- input normalization -----------------------------------------------------

def _normalize(token):
    """Map a candidate (v2 contract, or legacy v1 snapshot) to v2 fields.

    Legacy v1 fields: id -> cg_id, price -> cg_price_usd, source "markets"
    implies aggregate volume scope. Legacy candidates carry no mint and no
    identity verification, so they score but are never eligible.
    """
    token = dict(token or {})
    cg_id = token.get("cg_id") or token.get("id")
    mint = token.get("mint")
    verified = bool(token.get("identity_verified"))
    cg_price = _num(token.get("cg_price_usd"))
    if cg_price is None:
        cg_price = _num(token.get("price"))
    pool_price = _num(token.get("pool_price_usd"))
    scope = token.get("volume_scope")
    if scope not in ("aggregate", "pool"):
        scope = "aggregate" if (verified or token.get("source") == "markets") else "pool"
    return {
        "network": token.get("network") or "solana",
        "mint": mint if isinstance(mint, str) and mint else None,
        "cg_id": cg_id if isinstance(cg_id, str) and cg_id else None,
        "symbol": token.get("symbol") or "?",
        "name": token.get("name"),
        "cg_price_usd": cg_price,
        "pool_price_usd": pool_price,
        "pool_address": token.get("pool_address"),
        "pool_side": token.get("pool_side"),
        "dex": token.get("dex"),
        "mcap": _num(token.get("mcap")),
        "fdv": _num(token.get("fdv")),
        "volume_24h": _num(token.get("volume_24h")),
        "volume_scope": scope,
        "price_change_24h": _num(token.get("price_change_24h")),
        "price_change_7d": _num(token.get("price_change_7d")),
        "price_change_1h": _num(token.get("price_change_1h")),
        "high_24h": _num(token.get("high_24h")),
        "low_24h": _num(token.get("low_24h")),
        "liquidity_usd": _num(token.get("liquidity_usd")),
        "trending": bool(token.get("trending")),
        "trending_hits": _int_count(token.get("trending_hits")),
        "positive_intervals": _int_count(token.get("positive_intervals")),
        "last_updated": token.get("last_updated"),
        "fetched_at": token.get("fetched_at"),
        "source": token.get("source"),
        "identity_verified": verified,
    }


# --- risk flags ---------------------------------------------------------------

def _flags(t):
    """Risk flags for a normalized token. Every flag blocks entry in v1."""
    flags = []
    reserve = t["liquidity_usd"]
    r24 = t["price_change_24h"]
    r1h = t["price_change_1h"]
    fdv = t["fdv"]
    mcap = t["mcap"]
    vol = t["volume_24h"]
    high = t["high_24h"]
    low = t["low_24h"]

    # Liquidity.
    if reserve is None or reserve < 0:
        flags.append("liquidity_unknown")
    elif reserve < THIN_LIQUIDITY_USD:
        flags.append("thin_liquidity")

    # Extreme volatility: 24h move, 1h move, or 24h high/low range.
    extreme = False
    if r24 is not None and abs(r24) >= EXTREME_VOL_PCT:
        extreme = True
    if r1h is not None and abs(r1h) >= VOL_1H_PCT:
        extreme = True
    if (high is not None and low is not None and low > 0 and high >= low
            and 100.0 * (high / low - 1.0) >= EXTREME_VOL_PCT):
        extreme = True
    if extreme:
        flags.append("extreme_volatility")

    # FDV vs mcap (same scope).
    if fdv is None or fdv <= 0:
        flags.append("fdv_unknown")
    elif mcap is not None and mcap > 0:
        ratio = fdv / mcap
        if ratio > FDV_MCAP_MAX:
            flags.append("fdv_mcap_mismatch")
        elif ratio < FDV_MCAP_MIN:
            flags.append("fdv_mcap_inconsistent")

    # Turnover outlier.
    if (vol is not None and vol > 0 and mcap is not None and mcap > 0
            and vol / mcap > TURNOVER_MAX):
        flags.append("turnover_outlier")

    # Volume / cap / price presence.
    if vol is None or vol <= 0:
        flags.append("no_volume")
    if mcap is None:
        flags.append("cap_unknown")
    elif mcap <= 0:
        flags.append("cap_out_of_range")
    if t["cg_price_usd"] is None and t["pool_price_usd"] is None:
        flags.append("price_unknown")

    # Quote staleness (deterministic from the snapshot: upstream timestamp
    # vs fetch timestamp; no wall-clock dependence).
    if t["identity_verified"] and (
            t["cg_price_usd"] is not None or t["pool_price_usd"] is not None):
        last_updated = _parse_time(t["last_updated"])
        fetched_at = _parse_time(t["fetched_at"])
        if last_updated is None:
            flags.append("quote_stale")
        elif fetched_at is not None:
            skew_min = (fetched_at - last_updated).total_seconds() / 60.0
            if skew_min > QUOTE_STALE_MINUTES or skew_min < 0:
                flags.append("quote_stale")

    # Mint mapping unresolved (pool-only / unverified identity).
    if t["mint"] is None or not t["identity_verified"]:
        flags.append("mint_unresolved")

    return flags


# --- reasons ------------------------------------------------------------------

def _fmt_pct(value):
    if value is None:
        return "n/a"
    return f"{value:+.1f}%"


def _fmt_usd(value):
    if value is None:
        return "n/a"
    return f"${value:,.0f}"


def _reasons(t, factors, flags, ratio):
    """At least 2 short English explanation sentences per token."""
    reasons = []
    r24, r7 = t["price_change_24h"], t["price_change_7d"]
    if r24 is None and r7 is None:
        reasons.append(
            f"Price changes missing (24h n/a, 7d n/a): momentum scored 0 "
            f"(momentum {factors['momentum']:.2f}/25)."
        )
    else:
        missing = " (missing window scores 0)" if (r24 is None or r7 is None) else ""
        reasons.append(
            f"24h {_fmt_pct(r24)} with 7d {_fmt_pct(r7)}: momentum "
            f"{factors['momentum']:.2f}/25{missing}."
        )
    if ratio is not None:
        reasons.append(
            f"Volume {_fmt_usd(t['volume_24h'])} on mcap {_fmt_usd(t['mcap'])} "
            f"(ratio {ratio:.2f}, {t['volume_scope']} scope): turnover "
            f"{factors['turnover']:.2f}/20."
        )
    else:
        reasons.append(
            "Volume/mcap unavailable: no usable volume or mcap "
            f"(turnover {factors['turnover']:.2f}/20)."
        )
    reserve = t["liquidity_usd"]
    if reserve is not None:
        depth = ("deep" if reserve >= 1_000_000 else "adequate"
                 if reserve >= 50_000 else "thin")
        reasons.append(
            f"Pool reserve {_fmt_usd(reserve)}: {depth} "
            f"(liquidity {factors['liquidity']:.2f}/30)."
        )
    else:
        reasons.append(
            f"Pool reserve unknown: liquidity scored 0 "
            f"(liquidity {factors['liquidity']:.2f}/30)."
        )
    hits = t["trending_hits"] if t["identity_verified"] else 0
    reasons.append(
        f"Trending in {hits}/4 recent snapshots with "
        f"{t['positive_intervals']}/4 rising 15-minute intervals: persistence "
        f"{factors['persistence']:.2f}/15."
    )
    if r24 is None:
        reasons.append(
            f"24h change missing: drawdown-risk factor scored 0 "
            f"(drawdown_risk {factors['drawdown_risk']:.2f}/10)."
        )
    else:
        reasons.append(
            f"24h move {_fmt_pct(r24)}: drawdown-risk factor "
            f"{factors['drawdown_risk']:.2f}/10."
        )
    if flags:
        reasons.append("Blocked from entry: " + ", ".join(flags) + ".")
    else:
        reasons.append("No risk flags: eligible for entry.")
    return reasons


# --- public API ---------------------------------------------------------------

def score_token(token):
    """Score one candidate token (v2 contract; legacy v1 tolerated).

    Returns {"network", "mint", "cg_id", "symbol", "score",
             "factors": {"momentum" (0-25), "turnover" (0-20),
                         "liquidity" (0-30), "persistence" (0-15),
                         "drawdown_risk" (0-10)},
             "flags": [str], "eligible": bool, "reasons": [str],
             "volume_scope": "aggregate"|"pool",
             "id": cg_id, "price": pool or CG price (compat aliases for
             the ledger/cycle slices)}.
    Never raises on None / missing fields.
    """
    t = _normalize(token)
    r24, r7 = t["price_change_24h"], t["price_change_7d"]
    vol, mcap = t["volume_24h"], t["mcap"]

    factors = {
        "momentum": round(_momentum(r24, r7), 2),
        "turnover": round(_turnover(vol, mcap), 2),
        "liquidity": round(_liquidity(t["liquidity_usd"]), 2),
        "persistence": round(_persistence(
            t["trending_hits"], t["positive_intervals"],
            t["identity_verified"]), 2),
        "drawdown_risk": round(_drawdown_risk(r24), 2),
    }
    # Score from UNROUNDED components, then clamp + round (Mbud example:
    # 12.5 + 10 + 30 + 15 + 9.4444... = 76.9444... -> 76.94).
    raw_total = (_momentum(r24, r7) + _turnover(vol, mcap)
                 + _liquidity(t["liquidity_usd"])
                 + _persistence(t["trending_hits"], t["positive_intervals"],
                                t["identity_verified"])
                 + _drawdown_risk(r24))
    score = round(C(raw_total / 100.0) * 100.0, 2)

    flags = _flags(t)
    eligible = not any(f in BLOCKING_FLAGS for f in flags)
    ratio = (vol / mcap) if (vol is not None and mcap not in (None, 0)
                             and mcap > 0 and vol > 0) else None
    reasons = _reasons(t, factors, flags, ratio)

    entry_price = t["pool_price_usd"] if t["pool_price_usd"] is not None \
        else t["cg_price_usd"]
    return {
        "network": t["network"],
        "mint": t["mint"],
        "cg_id": t["cg_id"],
        "symbol": t["symbol"],
        "score": score,
        "factors": factors,
        "flags": flags,
        "eligible": eligible,
        "reasons": reasons,
        "volume_scope": t["volume_scope"],
        # Compat aliases so ledger.py / cycle.py keep working unchanged.
        "id": t["cg_id"],
        "price": entry_price,
    }


def load_candidates(snapshot_path):
    """Load candidates from a snapshot file.

    Accepts: a versioned v2 envelope {"version": 2, "candidates": [...]},
    a bare JSON list of tokens, or a dict with a "candidates"/"tokens"/
    "data" list. Returns a list (possibly empty). Does NOT normalize —
    score_token() does that, so raw candidates keep their original fields
    for other readers (e.g. cycle.py price maps).
    """
    with open(snapshot_path, "r", encoding="utf-8") as fh:
        raw = json.load(fh)
    if isinstance(raw, list):
        return raw
    if isinstance(raw, dict):
        for key in ("candidates", "tokens", "data"):
            if isinstance(raw.get(key), list):
                return raw[key]
        # A single-token dict: treat it as one candidate.
        if "symbol" in raw or "mint" in raw or "cg_id" in raw or "id" in raw:
            return [raw]
    return []


def score_all(candidates):
    """Score every candidate; return spec dicts sorted by score descending,
    then mint lexicographically. Input dicts are not mutated."""
    scored = [score_token(token) for token in (candidates or [])]
    scored.sort(key=lambda t: (-t.get("score", 0.0), t.get("mint") or ""))
    return scored


def run_scoring(snapshot_path, out_path):
    """Score all candidates in snapshot_path and write them to out_path as
    a versioned envelope {"version": 2, "formula": "v1", "scored_at",
    "count", "candidates": [...]} (score descending). Returns the scored
    list. Atomic write via temp file + os.replace."""
    candidates = load_candidates(snapshot_path)
    scored = score_all(candidates)
    envelope = {
        "version": SNAPSHOT_VERSION,
        "formula": FORMULA_VERSION,
        "scored_at": datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"),
        "count": len(scored),
        "candidates": scored,
    }
    os.makedirs(os.path.dirname(os.path.abspath(out_path)), exist_ok=True)
    tmp = out_path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(envelope, fh, indent=2, ensure_ascii=False)
    os.replace(tmp, out_path)
    return scored


if __name__ == "__main__":
    import sys

    snap = sys.argv[1] if len(sys.argv) > 1 else "state/snapshot.json"
    out = sys.argv[2] if len(sys.argv) > 2 else "state/scored.json"
    for entry in run_scoring(snap, out):
        print(f"{entry.get('score', 0):6.2f}  {entry.get('symbol')}  "
              f"{entry.get('cg_id')}  mint={entry.get('mint')}  "
              f"eligible={entry.get('eligible')}  "
              f"flags={','.join(entry.get('flags') or []) or '-'}")
