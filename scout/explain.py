"""Longtail Scout — deterministic decision briefs (fixed templates, no LLM).

`explain(decision, candidate, score) -> str` turns one scoring/ledger
decision into a 2-4 sentence English brief for the dashboard ("Agent
brief") and the decisions log.

Grounding rules (hard):
  - Every number in the brief comes from the inputs (candidate, score,
    decision) or is computed from them (volume/mcap ratio, FDV/mcap
    ratio, 24h high/low range). A missing field is written as
    "not available" — never invented, never guessed.
  - Every brief cites its observation reference: pool address + DEX
    when present ("not available" when absent). No cycle_id — the
    orchestrator adds that when persisting.
  - No profit claims, no predictions.
  - The 24h move-risk component (factor D) is called "24h move-risk
    proxy", never "volatility". The reserve_in_usd figure is called
    "total pool reserve valuation", never "liquidity".
  - Every brief ends with the exact label:
    "Explanations are generated from captured CoinGecko / GeckoTerminal
    facts by fixed templates — no LLM is involved."

Pure functions, stdlib only. No network, no keys, no model calls.
"""

from __future__ import annotations

import math
import re

LABEL = ("Explanations are generated from captured CoinGecko / "
         "GeckoTerminal facts by fixed templates — no LLM is involved.")

BANNED_PHRASES = (
    "AI reasoning",
    "LLM-powered",
    "the model decided",
    "settles on Solana",
    "volatility",
    "liquidity",
)

NOT_AVAILABLE = "not available"


def _num(value):
    """Return value as float, or None if missing / not numeric."""
    if value is None or isinstance(value, bool):
        return None
    try:
        out = float(value)
    except (TypeError, ValueError):
        return None
    if math.isnan(out) or math.isinf(out):
        return None
    return out


def _fmt_pct(value):
    num = _num(value)
    return f"{num:+.1f}%" if num is not None else NOT_AVAILABLE


def _fmt_usd(value):
    num = _num(value)
    if num is None:
        return NOT_AVAILABLE
    # Keep cents when the value has a fractional part ($1.25 must not
    # round to "$1"); whole dollars print without decimals.
    if num == int(num):
        return f"${num:,.0f}"
    return f"${num:,.2f}"


def _fmt_num(value, nd=2):
    num = _num(value)
    return f"{num:.{nd}f}" if num is not None else NOT_AVAILABLE


def _flag_clause(flag, candidate):
    """Plain-English clause for one risk flag, using input numbers only."""
    r24 = _num(candidate.get("price_change_24h"))
    r1h = _num(candidate.get("price_change_1h"))
    high = _num(candidate.get("high_24h"))
    low = _num(candidate.get("low_24h"))
    fdv = _num(candidate.get("fdv"))
    mcap = _num(candidate.get("mcap"))
    vol = _num(candidate.get("volume_24h"))
    reserve = _num(candidate.get("liquidity_usd"))
    mint = candidate.get("mint")

    if flag == "thin_liquidity":
        return (f"total pool reserve valuation of {_fmt_usd(reserve)} "
                "is below the entry minimum")
    if flag == "liquidity_unknown":
        return "total pool reserve valuation is not available"
    if flag == "extreme_volatility":
        if r24 is not None and abs(r24) >= 100:
            return f"24h move of {_fmt_pct(r24)} exceeds the entry limit"
        if r1h is not None and abs(r1h) >= 20:
            return f"1h move of {_fmt_pct(r1h)} exceeds the entry limit"
        if high is not None and low is not None and low > 0 and high >= low:
            rng = 100.0 * (high / low - 1.0)
            return (f"24h high/low range of {rng:.1f}% "
                    "exceeds the entry limit")
        return "the 24h move exceeds the entry limit"
    if flag == "fdv_mcap_mismatch":
        ratio = fdv / mcap if (fdv is not None and mcap not in (None, 0)
                               and mcap > 0) else None
        return (f"fully diluted valuation is {_fmt_num(ratio)}x market cap, "
                "above the entry limit")
    if flag == "fdv_unknown":
        return "fully diluted valuation is not available"
    if flag == "fdv_mcap_inconsistent":
        ratio = fdv / mcap if (fdv is not None and mcap not in (None, 0)
                               and mcap > 0) else None
        return (f"fully diluted valuation is {_fmt_num(ratio)}x market cap, "
                "below the entry minimum")
    if flag == "turnover_outlier":
        ratio = vol / mcap if (vol is not None and mcap not in (None, 0)
                               and mcap > 0) else None
        return (f"24h volume is {_fmt_num(ratio)}x market cap, "
                "above the entry limit")
    if flag == "no_volume":
        return (f"24h volume is {_fmt_usd(vol)}"
                if vol is not None else "24h volume is not available")
    if flag == "cap_unknown":
        return "market cap is not available"
    if flag == "cap_out_of_range":
        return f"market cap of {_fmt_usd(mcap)} is not usable"
    if flag == "price_unknown":
        return "no usable price is available"
    if flag == "quote_stale":
        last_updated = candidate.get("last_updated")
        fetched_at = candidate.get("fetched_at")
        if last_updated and fetched_at:
            return (f"the price quote from {last_updated} was fetched "
                    f"at {fetched_at}, outside the freshness window")
        return ("no upstream price timestamp is available, so quote "
                "freshness cannot be verified")
    if flag == "mint_unresolved":
        if mint:
            return f"mint {mint} is not verified against a CoinGecko id"
        return "no Solana mint is recorded"
    return "an entry-blocking flag is present"


def _action_sentence(action, decision, candidate, score):
    """Sentence 1: what was decided, for which token, at which score."""
    symbol = (decision.get("symbol") or candidate.get("symbol")
              or NOT_AVAILABLE)
    mint = decision.get("mint") or candidate.get("mint")
    mint_part = f" (mint {mint})" if mint else " (mint not available)"
    score_val = _num(score.get("score"))
    factors = dict(score.get("factors") or {})
    factor_part = (
        f"momentum {_fmt_num(factors.get('momentum'))}, turnover "
        f"{_fmt_num(factors.get('turnover'))}, total pool reserve "
        f"valuation factor {_fmt_num(factors.get('liquidity'))}, "
        f"persistence {_fmt_num(factors.get('persistence'))}, "
        f"24h move-risk proxy {_fmt_num(factors.get('drawdown_risk'))}"
    )
    if action == "BUY":
        return (f"Bought {symbol}{mint_part} at a score of "
                f"{_fmt_num(score_val)} ({factor_part}).")
    if action == "SELL":
        exit_reason = decision.get("exit_reason") or decision.get("reason")
        exit_price = _num(decision.get("exit_price"))
        pnl_usd = _num(decision.get("pnl_usd"))
        pnl_pct = _num(decision.get("pnl_pct"))
        parts = [f"Closed {symbol}{mint_part}"]
        if exit_reason:
            parts.append(f"after {exit_reason}")
        if exit_price is not None:
            parts.append(f"at an exit price of {_fmt_usd(exit_price)}")
        if pnl_usd is not None or pnl_pct is not None:
            parts.append(f"with a recorded result of {_fmt_usd(pnl_usd)} "
                         f"({_fmt_pct(pnl_pct)})")
        return " ".join(parts) + "."
    if action == "HOLD":
        reason = decision.get("reason")
        base = (f"Held {symbol}{mint_part} at a score of "
                f"{_fmt_num(score_val)}; no exit condition was recorded")
        return base + (f" ({reason})" if reason else "") + "."
    # SKIP (and any other action): state the block reason.
    flags = list(score.get("flags") or [])
    reason = decision.get("reason")
    if flags:
        block = "blocked by: " + "; ".join(
            _flag_clause(f, candidate) for f in flags)
    elif reason:
        block = str(reason)
    else:
        block = "the score did not meet the entry requirement"
    return (f"Skipped {symbol}{mint_part} at a score of "
            f"{_fmt_num(score_val)}: {block}.")


def _numbers_sentence(candidate, score):
    """Sentence 2: market numbers, all from the candidate / score inputs."""
    r24 = candidate.get("price_change_24h")
    r7 = candidate.get("price_change_7d")
    vol = _num(candidate.get("volume_24h"))
    mcap = _num(candidate.get("mcap"))
    reserve = candidate.get("liquidity_usd")
    scope = (candidate.get("volume_scope") or score.get("volume_scope")
             or NOT_AVAILABLE)
    ratio = (vol / mcap) if (vol is not None and mcap not in (None, 0)
                             and mcap > 0) else None
    return (
        f"The price moved {_fmt_pct(r24)} over 24h and {_fmt_pct(r7)} over "
        f"7d; 24h volume was {_fmt_usd(vol)} against a market cap of "
        f"{_fmt_usd(mcap)} (ratio {_fmt_num(ratio)}, {scope} scope) and a "
        f"total pool reserve valuation of {_fmt_usd(reserve)}."
    )


def _persistence_flags_sentence(candidate, score):
    """Sentence 3: trending history + entry-blocking flags, in one sentence."""
    hits = _num(candidate.get("trending_hits"))
    intervals = _num(candidate.get("positive_intervals"))
    if hits is not None and intervals is not None:
        persist = (f"Trending history shows {int(hits)} recent trending "
                   f"appearances with {int(intervals)} rising price "
                   "intervals")
    elif hits is not None:
        persist = (f"Trending history shows {int(hits)} recent trending "
                   "appearances")
    elif intervals is not None:
        persist = (f"Trending history shows {int(intervals)} rising price "
                   "intervals")
    else:
        persist = "Trending history is not available"
    flags = list(score.get("flags") or [])
    if flags:
        flag_part = "entry is blocked by: " + "; ".join(
            _flag_clause(f, candidate) for f in flags)
    else:
        flag_part = "no entry-blocking flags were present"
    return f"{persist}, and {flag_part}."


def _reference_sentence(candidate):
    """Sentence 4: observation reference (pool address + DEX)."""
    pool = candidate.get("pool_address") or "pool address not available"
    dex = candidate.get("dex") or "DEX not available"
    return f"Observation reference: pool {pool}, {dex}."


def explain(decision, candidate, score):
    """Build a 2-4 sentence English brief for one decision.

    decision: {"action": "BUY"|"SKIP"|"SELL"|"HOLD", "mint", "symbol", ...}
    candidate: v2 candidate dict (same shape as the scoring input).
    score: Formula v1 output {"score", "factors", "flags", "eligible",
    "reasons"}. Never raises on None / missing fields; missing values
    are written as "not available".
    """
    decision = dict(decision or {})
    candidate = dict(candidate or {})
    score = dict(score or {})
    action = str(decision.get("action") or "SKIP").upper()

    sentences = [
        _action_sentence(action, decision, candidate, score),
        _numbers_sentence(candidate, score),
        _persistence_flags_sentence(candidate, score),
        _reference_sentence(candidate),
    ]
    return " ".join(sentences) + " " + LABEL


# --- self-tests ---------------------------------------------------------------
# Run:  python3 explain.py   (py_compile first: python3 -m py_compile explain.py)

def _numbers_in(text):
    """All standalone numbers in text (24h/7d/1h unit labels stripped).

    Only whitespace-delimited tokens that are purely numeric (after
    stripping $, %, +, commas and a trailing ratio 'x') count — digit
    runs inside identifiers such as mint / pool addresses are not
    numbers and are ignored.
    """
    cleaned = re.sub(r"\b(24h|7d|1h)\b", " ", text)
    out = []
    for tok in cleaned.split():
        core = tok.strip(".,;:()").rstrip("x").lstrip("$+").rstrip("%")
        if re.fullmatch(r"-?\d[\d,]*\.?\d*", core):
            out.append(float(core.replace(",", "")))
    return out


def _allowed_numbers(candidate, decision, score):
    """Every number the brief may legitimately contain."""
    allowed = set()

    def collect(obj):
        if isinstance(obj, dict):
            for v in obj.values():
                collect(v)
        elif isinstance(obj, (list, tuple)):
            for v in obj:
                collect(v)
        elif isinstance(obj, bool):
            pass
        elif isinstance(obj, (int, float)):
            allowed.add(float(obj))

    collect(candidate)
    collect(decision)
    collect(score)
    # Values computed from the inputs (ratios / ranges).
    vol = _num(candidate.get("volume_24h"))
    mcap = _num(candidate.get("mcap"))
    fdv = _num(candidate.get("fdv"))
    high = _num(candidate.get("high_24h"))
    low = _num(candidate.get("low_24h"))
    if vol is not None and mcap not in (None, 0) and mcap > 0:
        allowed.add(vol / mcap)
    if fdv is not None and mcap not in (None, 0) and mcap > 0:
        allowed.add(fdv / mcap)
    if high is not None and low is not None and low > 0:
        allowed.add(100.0 * (high / low - 1.0))
    return allowed


def _check_numbers_grounded(brief, candidate, decision, score, name):
    allowed = _allowed_numbers(candidate, decision, score)
    body = brief.split(LABEL)[0]
    for n in _numbers_in(body):
        ok = any(abs(n - a) < 0.011 for a in allowed)
        assert ok, f"{name}: number {n} in brief is not in the inputs"
    print(f"[PASS] {name}: all numbers grounded in inputs")


def _check_brief(brief, name):
    assert LABEL in brief, f"{name}: mandatory label missing"
    low = brief.lower()
    for phrase in BANNED_PHRASES:
        assert phrase.lower() not in low, f"{name}: banned phrase {phrase!r}"
    body = brief.split(LABEL)[0].strip()
    sentences = [s for s in re.split(r"(?<=[.!?])\s+", body) if s]
    assert 2 <= len(sentences) <= 4, (
        f"{name}: expected 2-4 sentences, got {len(sentences)}: {sentences}")
    print(f"[PASS] {name}: label present, no banned phrases, "
          f"{len(sentences)} sentences")


def _run_tests():
    from scoring import score_token  # test-only import; module stays standalone

    base_candidate = {
        "network": "solana",
        "mint": "BaseMint1111111111111111111111111111111111111",
        "cg_id": "base-coin",
        "symbol": "BASE",
        "name": "Base Coin",
        "cg_price_usd": 1.0,
        "pool_price_usd": 1.0,
        "pool_address": "Pool111111111111111111111111111111111111111",
        "pool_side": "base",
        "dex": "raydium",
        "mcap": 1_000_000.0,
        "fdv": 1_000_000.0,
        "volume_24h": 150_000.0,
        "volume_scope": "aggregate",
        "price_change_24h": 15.0,
        "price_change_7d": 30.0,
        "price_change_1h": 1.0,
        "high_24h": 1.10,
        "low_24h": 0.95,
        "liquidity_usd": 1_000_000.0,
        "trending": True,
        "trending_hits": 4,
        "positive_intervals": 4,
        "last_updated": "2026-12-11T01:00:00Z",
        "fetched_at": "2026-12-11T01:10:00Z",
        "source": "markets",
        "identity_verified": True,
    }

    # (1) BUY example: every number must come from the inputs.
    buy_score = score_token(dict(base_candidate))
    buy = explain({"action": "BUY", "mint": base_candidate["mint"],
                   "symbol": "BASE"}, base_candidate, buy_score)
    print("BUY brief:", buy, "\n")
    assert "76.94" in buy, "BUY brief must carry the score 76.94"
    _check_brief(buy, "BUY brief")
    _check_numbers_grounded(buy, base_candidate,
                            {"action": "BUY"}, buy_score, "BUY brief")

    # SKIP example (MOONPUMP-like): flags grounded, numbers grounded.
    moon_candidate = dict(base_candidate,
                          mint="MoonPump11111111111111111111111111111111111",
                          cg_id="moon-pump", symbol="MOONPUMP",
                          price_change_24h=320.0, price_change_7d=400.0,
                          mcap=5_000_000.0, fdv=5_000_000.0,
                          volume_24h=4_500_000.0,
                          liquidity_usd=2_000_000.0)
    moon_score = score_token(moon_candidate)
    assert moon_score["eligible"] is False
    skip = explain({"action": "SKIP", "symbol": "MOONPUMP"}, moon_candidate,
                   moon_score)
    print("SKIP brief:", skip, "\n")
    assert "320.0%" in skip, "SKIP brief must cite the +320.0% 24h move"
    _check_brief(skip, "SKIP brief")
    _check_numbers_grounded(skip, moon_candidate,
                            {"action": "SKIP"}, moon_score, "SKIP brief")

    # (2) Missing fields: reserve + pool address + DEX + 7d + FDV absent.
    thin_candidate = dict(base_candidate,
                          symbol="GHOST", mint=None, cg_id=None,
                          mcap=None, fdv=None, volume_24h=None,
                          price_change_7d=None, liquidity_usd=None,
                          pool_address=None, dex=None, trending_hits=None,
                          positive_intervals=None, identity_verified=False,
                          last_updated=None, fetched_at=None)
    thin_score = score_token(thin_candidate)
    ghost = explain({"action": "SKIP", "symbol": "GHOST"}, thin_candidate,
                    thin_score)
    print("GHOST brief:", ghost, "\n")
    assert NOT_AVAILABLE in ghost, "missing fields must read 'not available'"
    _check_brief(ghost, "GHOST brief (missing fields)")
    _check_numbers_grounded(ghost, thin_candidate,
                            {"action": "SKIP"}, thin_score,
                            "GHOST brief (missing fields)")

    # (3) Label on every brief, for every action.
    sell = explain({"action": "SELL", "symbol": "BASE",
                    "exit_reason": "take_profit", "exit_price": 1.25,
                    "pnl_usd": 25.0, "pnl_pct": 25.0},
                   base_candidate, buy_score)
    hold = explain({"action": "HOLD", "symbol": "BASE"}, base_candidate,
                   buy_score)
    print("SELL brief:", sell, "\n")
    print("HOLD brief:", hold, "\n")
    for name, brief in (("SELL", sell), ("HOLD", hold)):
        _check_brief(brief, f"{name} brief")
        _check_numbers_grounded(
            brief, base_candidate,
            {"action": name, "exit_reason": "take_profit",
             "exit_price": 1.25, "pnl_usd": 25.0, "pnl_pct": 25.0}
            if name == "SELL" else {"action": name},
            buy_score, f"{name} brief")

    # explain() never crashes on empty inputs.
    empty = explain({}, {}, {})
    _check_brief(empty, "empty-input brief")
    assert NOT_AVAILABLE in empty

    print("\nALL explain() TESTS PASSED")


if __name__ == "__main__":
    _run_tests()
