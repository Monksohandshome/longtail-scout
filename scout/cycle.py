"""Longtail Scout — one agent cycle: snapshot -> score -> paper-trade.

run_cycle(snapshot_path, ledger_path, scored_path):
  1. load + score all candidates from the snapshot,
  2. for the top 5 with score >= 60, try PaperLedger.open_position
     (log BUY on success, SKIP with the rejection reason otherwise),
  3. update_prices() with the snapshot's latest prices (auto take-profit /
     stop-loss / max-hold exits; each exit logged as SELL),
  4. save scored.json + ledger.json + decisions.jsonl.

Run:  python3 cycle.py [snapshot] [ledger] [scored]
Defaults (relative to this file): state/snapshot.json, state/ledger.json,
state/scored.json.
"""

from __future__ import annotations

import os
import sys

from ledger import MIN_SCORE, PaperLedger
from scoring import load_candidates, run_scoring, score_all

TOP_N = 5


def run_cycle(snapshot_path, ledger_path, scored_path):
    """Run one full cycle. Returns a summary dict."""
    candidates = load_candidates(snapshot_path)
    scored = score_all(candidates)
    run_scoring(snapshot_path, scored_path)

    ledger = PaperLedger(ledger_path)
    opened, skipped = [], []

    for token in scored[:TOP_N]:
        score = token.get("score", 0.0)
        if score < MIN_SCORE:
            ledger.log_decision({
                "token_id": token.get("id"),
                "symbol": token.get("symbol"),
                "action": "SKIP",
                "score": score,
                "reasons": [f"score {score:.1f} below minimum {MIN_SCORE:.0f}"]
                           + list(token.get("reasons") or []),
            })
            skipped.append((token.get("symbol"), f"score {score:.1f} < 60"))
            continue
        position, message = ledger.open_position(
            token, score, token.get("reasons") or [])
        if position is not None:
            ledger.log_decision({
                "token_id": token.get("id"),
                "symbol": token.get("symbol"),
                "action": "BUY",
                "score": score,
                "reasons": list(token.get("reasons") or []),
            })
            opened.append(token.get("symbol"))
        else:
            ledger.log_decision({
                "token_id": token.get("id"),
                "symbol": token.get("symbol"),
                "action": "SKIP",
                "score": score,
                "reasons": [message] + list(token.get("reasons") or []),
            })
            skipped.append((token.get("symbol"), message))

    # Price update with the snapshot's latest prices (exits fire here).
    price_map = {}
    for token in candidates:
        price = token.get("price")
        if token.get("id") is not None and price is not None:
            price_map[token["id"]] = price
    closed = ledger.update_prices(price_map)
    for trade in closed:
        ledger.log_decision({
            "token_id": trade.get("token_id"),
            "symbol": trade.get("symbol"),
            "action": "SELL",
            "score": trade.get("score"),
            "reasons": [f"exit: {trade.get('exit_reason')} "
                        f"pnl {trade.get('pnl_pct'):+.1f}% "
                        f"(${trade.get('pnl_usd'):+.2f})"],
        })

    return {
        "candidates": len(candidates),
        "scored": [
            {"id": t.get("id"), "symbol": t.get("symbol"),
             "score": t.get("score"), "flags": t.get("flags")}
            for t in scored
        ],
        "opened": opened,
        "skipped": skipped,
        "closed": [
            {"symbol": t.get("symbol"), "exit_reason": t.get("exit_reason"),
             "pnl_pct": t.get("pnl_pct"), "pnl_usd": t.get("pnl_usd")}
            for t in closed
        ],
        "pnl": ledger.pnl_summary(),
    }


if __name__ == "__main__":
    here = os.path.dirname(os.path.abspath(__file__))
    snap = sys.argv[1] if len(sys.argv) > 1 else os.path.join(here, "state", "snapshot.json")
    ledg = sys.argv[2] if len(sys.argv) > 2 else os.path.join(here, "state", "ledger.json")
    scor = sys.argv[3] if len(sys.argv) > 3 else os.path.join(here, "state", "scored.json")
    import json as _json
    print(_json.dumps(run_cycle(snap, ledg, scor), indent=2))
