"""Build the scoring/ledger test fixture (8 tokens, contract format).

NOTE: state/snapshot.json does not exist yet (data layer runs in parallel),
so this fixture stands in for it. The data layer should overwrite
state/snapshot.json with the real snapshot; the fixture is kept here for
regression testing.
"""
import json
import os

HERE = os.path.dirname(os.path.abspath(__file__))
STATE = os.path.join(HERE, "state")

TOKENS = [
    # Strong, healthy uptrend: expect top score, BUY.
    {"id": "steady-cat", "symbol": "SOLCAT", "name": "Steady Cat",
     "price": 0.50, "mcap": 2_000_000, "fdv": 2_100_000,
     "volume_24h": 700_000, "price_change_24h": 18.0, "price_change_7d": 42.0,
     "liquidity_usd": 800_000, "trending": True, "trending_rank": 3,
     "pool_address": "SoLCaTpool11111111111111111111111111111111",
     "dex": "raydium", "source": "fixture"},
    # Pump suspect (+320% 24h): high raw numbers but momentum penalised;
    # flags pump_suspect + extreme_volatility, still scores >= 60 -> BUY.
    {"id": "moon-pump", "symbol": "MOONPUMP", "name": "Moon Pump",
     "price": 0.02, "mcap": 5_000_000, "fdv": 5_000_000,
     "volume_24h": 4_500_000, "price_change_24h": 320.0, "price_change_7d": 400.0,
     "liquidity_usd": 2_000_000, "trending": True, "trending_rank": 1,
     "pool_address": "MoOnPuMPpool1111111111111111111111111111111",
     "dex": "orca", "source": "fixture"},
    # Thin liquidity ($20k): score >= 60 but must be REJECTED (thin_liquidity).
    {"id": "thin-coin", "symbol": "THIN", "name": "Thin Coin",
     "price": 1.20, "mcap": 500_000, "fdv": 600_000,
     "volume_24h": 100_000, "price_change_24h": 25.0, "price_change_7d": 30.0,
     "liquidity_usd": 20_000, "trending": False, "trending_rank": None,
     "pool_address": "THiNpool11111111111111111111111111111111111",
     "dex": "raydium", "source": "fixture"},
    # Dead token: no volume, falling. Expect low score -> SKIP.
    {"id": "dead-token", "symbol": "DEAD", "name": "Dead Token",
     "price": 0.005, "mcap": 800_000, "fdv": 900_000,
     "volume_24h": 0, "price_change_24h": -5.0, "price_change_7d": -12.0,
     "liquidity_usd": 100_000, "trending": False, "trending_rank": None,
     "pool_address": "DEaDpool11111111111111111111111111111111111",
     "dex": "raydium", "source": "fixture"},
    # FDV 8x mcap: flag fdv_mcap_mismatch, otherwise solid -> BUY.
    {"id": "mismatch-coin", "symbol": "MISMATCH", "name": "Mismatch Coin",
     "price": 0.80, "mcap": 1_000_000, "fdv": 8_000_000,
     "volume_24h": 150_000, "price_change_24h": 12.0, "price_change_7d": 15.0,
     "liquidity_usd": 300_000, "trending": False, "trending_rank": None,
     "pool_address": "MiSMaTCHpool111111111111111111111111111111",
     "dex": "meteora", "source": "fixture"},
    # All-None ghost: must NOT crash the scorer. Expect low score -> SKIP.
    {"id": "ghost-coin", "symbol": "GHOST", "name": "Ghost Coin",
     "price": None, "mcap": None, "fdv": None,
     "volume_24h": None, "price_change_24h": None, "price_change_7d": None,
     "liquidity_usd": None, "trending": False, "trending_rank": None,
     "pool_address": None, "dex": None, "source": "fixture"},
    # Sharp reversal (-60% 24h vs +80% 7d): expect just under 60 -> SKIP.
    {"id": "dumper-coin", "symbol": "DUMPER", "name": "Dumper Coin",
     "price": 0.10, "mcap": 3_000_000, "fdv": 3_000_000,
     "volume_24h": 1_500_000, "price_change_24h": -60.0, "price_change_7d": 80.0,
     "liquidity_usd": 1_500_000, "trending": False, "trending_rank": None,
     "pool_address": "DuMPerpool11111111111111111111111111111111",
     "dex": "orca", "source": "fixture"},
    # Moderate, trending: expect BUY.
    {"id": "mid-coin", "symbol": "MID", "name": "Mid Coin",
     "price": 0.30, "mcap": 4_000_000, "fdv": 4_200_000,
     "volume_24h": 480_000, "price_change_24h": 8.0, "price_change_7d": 10.0,
     "liquidity_usd": 150_000, "trending": True, "trending_rank": 7,
     "pool_address": "MiDpool111111111111111111111111111111111111",
     "dex": "raydium", "source": "fixture"},
]

if __name__ == "__main__":
    os.makedirs(STATE, exist_ok=True)
    # Run-1 snapshot (fixture as-is).
    with open(os.path.join(STATE, "snapshot.json"), "w") as fh:
        json.dump(TOKENS, fh, indent=2)
    # Run-2 snapshot: SOLCAT +30% (0.50 -> 0.65, must hit take-profit +25%),
    # MOONPUMP -15% (0.02 -> 0.017, must hit stop-loss -10%).
    run2 = [dict(t) for t in TOKENS]
    for t in run2:
        if t["id"] == "steady-cat":
            t["price"] = 0.65
        elif t["id"] == "moon-pump":
            t["price"] = 0.017
    with open(os.path.join(STATE, "snapshot-run2.json"), "w") as fh:
        json.dump(run2, fh, indent=2)
    print(f"wrote {len(TOKENS)} tokens to state/snapshot.json + snapshot-run2.json")
