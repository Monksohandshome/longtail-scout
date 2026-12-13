"""Formula v1 regression tests for scoring.py (Longtail Scout).

Run:  python3 test_scoring_v1.py
Stdlib only. Covers the Mbud worked example (S=76.94), the MOONPUMP /
MISMATCH repros, boundary values and edge cases. No network, no keys.
"""
import json
import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)

from scoring import load_candidates, run_scoring, score_all, score_token

# Fresh upstream quote: last_updated 10 min before fetch (<= 20 min).
BASE = {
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


def tok(**over):
    t = dict(BASE)
    t.update(over)
    return t


def check(name, cond, detail=""):
    status = "PASS" if cond else "FAIL"
    print(f"[{status}] {name}" + (f" — {detail}" if detail else ""))
    assert cond, f"{name}: {detail}"


# 1. Mbud worked example: S must be exactly 76.94.
r = score_token(tok())
check("Mbud example score == 76.94", r["score"] == 76.94, f"got {r['score']}")
check("Mbud example factors", r["factors"] == {
    "momentum": 12.5, "turnover": 10.0, "liquidity": 30.0,
    "persistence": 15.0, "drawdown_risk": 9.44}, f"got {r['factors']}")
check("Mbud example eligible", r["eligible"] is True, f"flags={r['flags']}")
check("Mbud example volume_scope", r["volume_scope"] == "aggregate")
check("Mbud example reasons >= 2", len(r["reasons"]) >= 2)

# 2. MOONPUMP repro: +320%/24h must be blocked by extreme_volatility.
moon = score_token(tok(
    mint="MoonPump11111111111111111111111111111111111", cg_id="moon-pump",
    symbol="MOONPUMP", price_change_24h=320.0, price_change_7d=400.0,
    mcap=5_000_000.0, fdv=5_000_000.0, volume_24h=4_500_000.0,
    liquidity_usd=2_000_000.0))
check("MOONPUMP extreme_volatility", "extreme_volatility" in moon["flags"],
      f"flags={moon['flags']}")
check("MOONPUMP eligible False", moon["eligible"] is False,
      f"score={moon['score']}")

# 3. MISMATCH repro: FDV/cap = 8 must be blocked by fdv_mcap_mismatch.
mm = score_token(tok(
    mint="Mismatch1111111111111111111111111111111111", cg_id="mismatch-coin",
    symbol="MISMATCH", price_change_24h=12.0, price_change_7d=15.0,
    volume_24h=150_000.0, fdv=8_000_000.0, liquidity_usd=300_000.0))
check("MISMATCH fdv_mcap_mismatch", "fdv_mcap_mismatch" in mm["flags"],
      f"flags={mm['flags']}")
check("MISMATCH eligible False", mm["eligible"] is False,
      f"score={mm['score']}")

# 4. All-None: low score, no crash.
ghost = score_token({k: None for k in BASE})
ghost2 = score_token({})
ghost3 = score_token(None)
for i, g in enumerate((ghost, ghost2, ghost3)):
    check(f"all-None #{i} score == 0.0", g["score"] == 0.0, f"got {g['score']}")
    check(f"all-None #{i} not eligible", g["eligible"] is False)
    check(f"all-None #{i} reasons >= 2", len(g["reasons"]) >= 2)
check("all-None flags", set(ghost["flags"]) >= {
    "no_volume", "cap_unknown", "liquidity_unknown", "fdv_unknown",
    "price_unknown", "mint_unresolved"}, f"flags={ghost['flags']}")

# 5. Boundary: R = $50,000 exactly -> L = 0, NOT thin_liquidity.
edge_r = score_token(tok(liquidity_usd=50_000.0))
check("R=50k L == 0", edge_r["factors"]["liquidity"] == 0.0)
check("R=50k not thin", "thin_liquidity" not in edge_r["flags"])
check("R=50k eligible", edge_r["eligible"] is True, f"flags={edge_r['flags']}")
edge_r2 = score_token(tok(liquidity_usd=49_999.0))
check("R=49,999 thin_liquidity", "thin_liquidity" in edge_r2["flags"])
check("R=49,999 not eligible", edge_r2["eligible"] is False)

# 6. Boundary: V/cap = 3.0 exactly -> NOT turnover_outlier.
edge_t = score_token(tok(volume_24h=3_000_000.0))
check("V/cap=3.0 T == 20", edge_t["factors"]["turnover"] == 20.0)
check("V/cap=3.0 not outlier", "turnover_outlier" not in edge_t["flags"])
check("V/cap=3.0 eligible", edge_t["eligible"] is True, f"flags={edge_t['flags']}")
edge_t2 = score_token(tok(volume_24h=3_000_001.0))
check("V/cap>3.0 turnover_outlier", "turnover_outlier" in edge_t2["flags"])

# 7. Boundary: FDV/cap = 5.0 exactly -> NOT fdv_mcap_mismatch.
edge_f = score_token(tok(fdv=5_000_000.0))
check("FDV/cap=5.0 not mismatch", "fdv_mcap_mismatch" not in edge_f["flags"])
check("FDV/cap=5.0 eligible", edge_f["eligible"] is True, f"flags={edge_f['flags']}")
edge_f2 = score_token(tok(fdv=5_000_001.0))
check("FDV/cap>5.0 mismatch", "fdv_mcap_mismatch" in edge_f2["flags"])
edge_f3 = score_token(tok(fdv=900_000.0))
check("FDV/cap=0.9 not inconsistent", "fdv_mcap_inconsistent" not in edge_f3["flags"])
edge_f4 = score_token(tok(fdv=899_999.0))
check("FDV/cap<0.9 inconsistent", "fdv_mcap_inconsistent" in edge_f4["flags"])

# 8. Other flag paths.
check("r24=100 extreme", "extreme_volatility" in
      score_token(tok(price_change_24h=100.0))["flags"])
check("r24=99.9 not extreme", "extreme_volatility" not in
      score_token(tok(price_change_24h=99.9))["flags"])
check("1h=+20 extreme", "extreme_volatility" in
      score_token(tok(price_change_1h=20.0))["flags"])
check("high/low range 100% extreme", "extreme_volatility" in
      score_token(tok(high_24h=2.0, low_24h=1.0))["flags"])
check("no volume blocks", "no_volume" in
      score_token(tok(volume_24h=0))["flags"])
check("fdv missing blocks", "fdv_unknown" in
      score_token(tok(fdv=None))["flags"])
check("cap missing blocks", "cap_unknown" in
      score_token(tok(mcap=None))["flags"])
check("cap 0 out of range", "cap_out_of_range" in
      score_token(tok(mcap=0))["flags"])
check("stale quote blocks", "quote_stale" in
      score_token(tok(fetched_at="2026-12-11T01:31:00Z"))["flags"])
check("unverified mint blocks", "mint_unresolved" in
      score_token(tok(identity_verified=False))["flags"])
check("mint None blocks", "mint_unresolved" in
      score_token(tok(mint=None))["flags"])

# 9. Pool-only token: 0 CG-trending credit, pool scope kept.
pool_only = score_token(tok(
    mint="PoolOnly1111111111111111111111111111111111", cg_id=None,
    symbol="POOLY", identity_verified=False, volume_scope="pool",
    mcap=2_000_000.0, fdv=2_000_000.0, volume_24h=400_000.0,
    price_change_7d=None, trending_hits=4, positive_intervals=4))
check("pool-only P ignores trending_hits",
      pool_only["factors"]["persistence"] == 7.5,
      f"got {pool_only['factors']['persistence']}")
check("pool-only scope kept", pool_only["volume_scope"] == "pool")

# 10. score_all: sorted by score desc, then mint lexicographic; no mutation.
cands = [tok(symbol="LOW", mint="ZZZmint11111111111111111111111111111111",
             price_change_24h=-5.0, price_change_7d=-10.0),
         tok(symbol="HIGH", mint="AAAmint11111111111111111111111111111111"),
         tok(symbol="HIGH2", mint="AAAmint22222222222222222222222222222222")]
snapshot = json.loads(json.dumps(cands))  # deep copy
out = score_all(cands)
check("score_all sorted desc", [o["symbol"] for o in out] ==
      ["HIGH", "HIGH2", "LOW"], f"got {[o['symbol'] for o in out]}")
check("score_all tie -> mint lexicographic",
      out[0]["mint"] < out[1]["mint"] and out[0]["score"] == out[1]["score"])
check("score_all no mutation", cands == snapshot)

# 11. run_scoring: versioned envelope, accepts the new snapshot format.
snap_path = os.path.join(HERE, "state", "snapshot-v2-test.json")
out_path = os.path.join(HERE, "state", "scored-v1-test.json")
with open(snap_path, "w", encoding="utf-8") as fh:
    json.dump({"version": 2, "ts": 1796926545.5, "count": len(cands),
               "candidates": cands}, fh)
check("load_candidates v2 envelope", len(load_candidates(snap_path)) == 3)
scored = run_scoring(snap_path, out_path)
with open(out_path, encoding="utf-8") as fh:
    env = json.load(fh)
check("scored envelope version 2", env.get("version") == 2)
check("scored envelope formula v1", env.get("formula") == "v1")
check("scored envelope count", env.get("count") == 3)
check("scored envelope sorted", env["candidates"][0]["symbol"] == "HIGH")
check("run_scoring returns list", len(scored) == 3)
os.remove(snap_path)
os.remove(out_path)

# 12. Live snapshot (data layer now ships the real v2 envelope) scores
# without crashing. Counts change as the data layer refreshes, so assert
# invariants, not exact numbers.
live = load_candidates(os.path.join(HERE, "state", "snapshot.json"))
check("live snapshot loads", len(live) > 100, f"got {len(live)}")
live_scored = score_all(live)
check("live scores in 0-100",
      all(0.0 <= s["score"] <= 100.0 for s in live_scored))
check("live reasons >= 2",
      all(len(s["reasons"]) >= 2 for s in live_scored))
check("live eligible <=> no flags",
      all((s["eligible"] is True) == (len(s["flags"]) == 0)
          for s in live_scored))
check("live sorted desc, ties by mint",
      all(live_scored[i]["score"] >= live_scored[i + 1]["score"]
          for i in range(len(live_scored) - 1)))
n_verified = sum(1 for c in live if c.get("identity_verified"))
n_unresolved = sum(1 for s in live_scored
                   if "mint_unresolved" in s["flags"])
check("live mint_unresolved == unverified count",
      n_unresolved == len(live) - n_verified,
      f"unresolved={n_unresolved} verified={n_verified} n={len(live)}")
print(f"[INFO] live snapshot: n={len(live)} verified={n_verified} "
      f"eligible={sum(1 for s in live_scored if s['eligible'])} "
      f"max_score={live_scored[0]['score']} "
      f"top={live_scored[0]['symbol']}")

print("\nALL FORMULA v1 TESTS PASSED")
