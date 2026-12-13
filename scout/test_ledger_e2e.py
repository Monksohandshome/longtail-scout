"""Longtail Scout — ledger v2 + orchestrator tests (stdlib unittest only).

Run:  python3 -m unittest test_ledger_e2e -v        (from scout/)
Covers the mandatory checks from the rebuild scope:
  - hard gate rejects the Mbud reproduction (score 78 + liquidity null)
  - TP / SL / 48h exits with fees, cash/equity reconciliation
  - EXIT_PENDING on missing quote, total-loss on valid zero price
  - lock: second invocation while locked refuses
  - corrupt DB stops trading, never resets to $10,000
  - duplicate cycle_id never trades twice
  - run.py end-to-end against a fixture envelope (fixture mode only,
    via SCOUT_FIXTURE_SNAPSHOT / SCOUT_CYCLE_ID env vars)

No network, no live API, no real money. Fixture envelopes live in /tmp.
"""

from __future__ import annotations

import fcntl
import json
import os
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)

from ledger import (  # noqa: E402
    CONFIG, CorruptLedgerError, DuplicateCycleError, PaperLedger,
)
from scoring import score_token  # noqa: E402  (old scorer: repro check only)

MINT_A = "So11111111111111111111111111111111111111111"
MINT_B = "So22222222222222222222222222222222222222222"
MINT_C = "So33333333333333333333333333333333333333333"


def _now():
    return datetime.now(timezone.utc)


def _iso(dt):
    return dt.isoformat().replace("+00:00", "Z")


def _cand(mint, symbol, price, *, liq=1_000_000.0, mcap=1_000_000.0,
          fdv=1_000_000.0, vol=150_000.0, r24=15.0, r7=30.0, now=None,
          trending=True, pool_side="base", verified=True):
    now = now or _now()
    return {
        "network": "solana", "mint": mint, "cg_id": f"cg-{symbol.lower()}",
        "symbol": symbol, "name": f"{symbol} Token",
        "cg_price_usd": price, "pool_price_usd": price,
        "pool_address": f"pool-{symbol}", "pool_side": pool_side,
        "dex": "raydium", "mcap": mcap, "fdv": fdv, "volume_24h": vol,
        "volume_scope": "pool", "price_change_24h": r24,
        "price_change_7d": r7, "price_change_1h": 1.0,
        "high_24h": price * 1.05, "low_24h": price * 0.95,
        "liquidity_usd": liq, "trending": trending, "trending_hits": 4,
        "positive_intervals": 4, "last_updated": _iso(now),
        "fetched_at": _iso(now), "source": "pools",
        "identity_verified": verified,
    }


def _envelope(candidates, now=None):
    now = now or _now()
    return {
        "version": 1,
        "snapshot_id": now.strftime("%Y%m%dT%H%MZ"),
        "fetched_at": _iso(now),
        "sources": {
            "markets": {"fetched_at": _iso(now), "status": "ok", "count": 1},
            "trending": {"fetched_at": _iso(now), "status": "ok", "count": 0},
            "pools": {"fetched_at": _iso(now), "status": "ok", "count": 1},
        },
        "count": len(candidates),
        "candidates": candidates,
    }


class LedgerTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="lt-ledger-")
        self.db = os.path.join(self.tmp, "ledger.db")
        self.ledger = PaperLedger.init(self.db, mode="fixture")
        self.now = _now()
        self.cycle = "202612110130"

    def tearDown(self):
        try:
            self.ledger.close()
        except Exception:
            pass
        shutil.rmtree(self.tmp, ignore_errors=True)

    # -- Mbud reproduction: score 78 + liquidity null must be rejected ----
    def test_mbud_repro_gate(self):
        # Mbud's read-only repro inputs (review sec. 1): price 1, cap/FDV
        # $1M, volume $400K, changes +50%/+50%, trending, liquidity null.
        # Under the OLD scorer that scored 78; under Formula v1 the same
        # inputs score lower (liquidity component is 0) — either way the
        # hard gate must reject on unknown liquidity alone.
        repro = {
            "network": "solana", "mint": MINT_A, "cg_id": "repro",
            "symbol": "REPRO", "pool_price_usd": 1.0, "cg_price_usd": 1.0,
            "pool_address": "pool-REPRO", "pool_side": "base",
            "mcap": 1_000_000.0, "fdv": 1_000_000.0,
            "volume_24h": 400_000.0, "price_change_24h": 50.0,
            "price_change_7d": 50.0, "liquidity_usd": None,
            "trending": True, "trending_hits": 4, "positive_intervals": 4,
            "last_updated": _iso(self.now), "fetched_at": _iso(self.now),
            "identity_verified": True,
        }
        scored = score_token(repro)
        self.assertIn("liquidity_unknown", scored["flags"])
        self.assertFalse(scored["eligible"])
        # The gate must reject even at Mbud's original score of 78.
        scored78 = {"score": 78.0, "factors": scored["factors"],
                    "flags": ["liquidity_unknown"], "eligible": False,
                    "reasons": scored["reasons"]}
        cand = _cand(MINT_A, "REPRO", 1.0, liq=None, vol=400_000.0,
                     r24=50.0, r7=50.0, now=self.now)
        with self.ledger.transaction():
            self.ledger.begin_cycle(self.cycle, _iso(self.now))
            pos, msg = self.ledger.open_position(
                cand, scored78, self.cycle, _iso(self.now))
        self.assertIsNone(pos, msg)
        self.assertIn("liquidity_unknown", msg)
        self.assertEqual(self.ledger._cash(), 10000.0)
        self.assertEqual(self.ledger._open_positions(), [])
        ev = self.ledger.conn.execute(
            "SELECT action, eligibility FROM events").fetchall()
        self.assertEqual([(r[0], r[1]) for r in ev],
                         [("SKIP", "liquidity_unknown")])
        # Same rejection from the raw-field checks alone (no "eligible"
        # key in the score result, e.g. a legacy/synthetic scorer).
        pos, msg = self.ledger.open_position(
            cand, {"score": 78.0, "factors": {}, "flags": [],
                   "reasons": []}, self.cycle, _iso(self.now))
        self.assertIsNone(pos, msg)
        self.assertIn("liquidity_unknown", msg)

    def test_gate_thin_liquidity(self):
        cand = _cand(MINT_A, "THIN", 1.0, liq=49_999.0, now=self.now)
        scored = {"score": 85.0, "factors": {}, "flags": [], "reasons": []}
        pos, msg = self.ledger.open_position(cand, scored, self.cycle,
                                             _iso(self.now))
        self.assertIsNone(pos)
        self.assertIn("thin_liquidity", msg)

    def test_gate_identity(self):
        cand = _cand(MINT_A, "QUOTE", 1.0, pool_side="quote", now=self.now)
        scored = {"score": 85.0, "factors": {}, "flags": [], "reasons": []}
        pos, msg = self.ledger.open_position(cand, scored, self.cycle,
                                             _iso(self.now))
        self.assertIsNone(pos)
        self.assertIn("identity_unverified", msg)
        cand2 = _cand(MINT_A, "NOVER", 1.0, verified=False, now=self.now)
        pos, msg = self.ledger.open_position(cand2, scored, self.cycle,
                                             _iso(self.now))
        self.assertIsNone(pos)
        self.assertIn("identity_unverified", msg)

    def test_gate_stale_quote(self):
        old = self.now - timedelta(seconds=600)
        cand = _cand(MINT_A, "STALE", 1.0, now=old)
        scored = {"score": 85.0, "factors": {}, "flags": [], "reasons": []}
        pos, msg = self.ledger.open_position(cand, scored, self.cycle,
                                             _iso(self.now))
        self.assertIsNone(pos)
        self.assertIn("stale_quote", msg)

    # -- entry math ---------------------------------------------------------
    def test_entry_math(self):
        cand = _cand(MINT_A, "ALPHA", 2.0, now=self.now)
        scored = {"score": 80.0, "factors": {"momentum": 1},
                  "flags": [], "reasons": ["test"]}
        pos, msg = self.ledger.open_position(cand, scored, self.cycle,
                                             _iso(self.now))
        self.assertIsNotNone(pos, msg)
        self.assertAlmostEqual(pos["entry_fill_price"], 2.0 * 1.005)
        self.assertAlmostEqual(pos["entry_fee"], 0.30)
        self.assertAlmostEqual(pos["quantity"], 99.70 / 2.01)
        self.assertAlmostEqual(pos["cash_debit"], 100.0)
        self.assertEqual(self.ledger._cash(), 9900.0)
        self.assertAlmostEqual(pos["tp_price"], 2.0 * 1.25)
        self.assertAlmostEqual(pos["sl_price"], 2.0 * 0.90)

    def _open(self, mint, symbol, price, cycle=None, now=None):
        cycle = cycle or self.cycle
        now = now or self.now
        cand = _cand(mint, symbol, price, now=now)
        scored = {"score": 80.0, "factors": {}, "flags": [], "reasons": []}
        pos, msg = self.ledger.open_position(cand, scored, cycle, _iso(now))
        self.assertIsNotNone(pos, msg)
        return pos

    # -- exits --------------------------------------------------------------
    def test_take_profit_with_fees(self):
        pos = self._open(MINT_A, "ALPHA", 1.0)
        qty = pos["quantity"]
        out = self.ledger.evaluate_exits(
            {MINT_A: {"price": 1.30, "valid": True, "source": "test"}},
            self.cycle, _iso(self.now))
        self.assertEqual(len(out["closed"]), 1)
        trade = out["closed"][0]
        self.assertEqual(trade["trigger"], "take_profit")
        expect_fill = 1.30 * 0.995
        expect_proceeds = qty * expect_fill * 0.997
        self.assertAlmostEqual(trade["fill_price"], expect_fill)
        self.assertAlmostEqual(trade["proceeds"], expect_proceeds)
        self.assertAlmostEqual(trade["net_pnl"], expect_proceeds - 100.0)
        self.assertAlmostEqual(self.ledger._cash(), 9900.0 + expect_proceeds)
        self.assertAlmostEqual(self.ledger._realized(),
                               expect_proceeds - 100.0)

    def test_stop_loss(self):
        self._open(MINT_A, "ALPHA", 1.0)
        out = self.ledger.evaluate_exits(
            {MINT_A: {"price": 0.89, "valid": True, "source": "test"}},
            self.cycle, _iso(self.now))
        self.assertEqual(out["closed"][0]["trigger"], "stop_loss")
        self.assertLess(out["closed"][0]["net_pnl"], 0)

    def test_max_hold_48h_boundary(self):
        entry_time = self.now - timedelta(hours=49)
        pos = self._open(MINT_A, "ALPHA", 1.0, now=entry_time)
        # Flat price: no TP/SL, age 49h -> max_hold.
        out = self.ledger.evaluate_exits(
            {MINT_A: {"price": 1.0, "valid": True, "source": "test"}},
            self.cycle, _iso(self.now))
        self.assertEqual(len(out["closed"]), 1)
        self.assertEqual(out["closed"][0]["trigger"], "max_hold")
        # 47h must NOT close.
        entry_time2 = self.now - timedelta(hours=47)
        self._open(MINT_B, "BETA", 1.0, cycle="202612110145",
                   now=entry_time2)
        out = self.ledger.evaluate_exits(
            {MINT_B: {"price": 1.0, "valid": True, "source": "test"}},
            "202612110145", _iso(self.now))
        self.assertEqual(out["closed"], [])
        self.assertEqual(len(out["held"]), 1)

    def test_exit_pending_then_close(self):
        entry_time = self.now - timedelta(hours=49)
        self._open(MINT_A, "ALPHA", 1.0, now=entry_time)
        out = self.ledger.evaluate_exits(
            {MINT_A: {"price": None, "valid": False, "source": "test"}},
            self.cycle, _iso(self.now))
        self.assertEqual(out["closed"], [])
        self.assertEqual(len(out["pending"]), 1)
        self.assertEqual(self.ledger._open_positions()[0]["exit_pending"], 1)
        self.assertEqual(self.ledger._cash(), 9900.0)  # no fabricated fill
        ev = self.ledger.conn.execute(
            "SELECT action FROM events ORDER BY event_seq DESC LIMIT 1"
        ).fetchone()[0]
        self.assertEqual(ev, "EXIT_PENDING")
        # Next valid observation closes it (max_hold).
        out = self.ledger.evaluate_exits(
            {MINT_A: {"price": 1.0, "valid": True, "source": "test"}},
            self.cycle, _iso(self.now + timedelta(minutes=15)))
        self.assertEqual(len(out["closed"]), 1)
        self.assertEqual(out["closed"][0]["trigger"], "max_hold")

    def test_total_loss_zero_price(self):
        self._open(MINT_A, "ALPHA", 1.0)
        out = self.ledger.evaluate_exits(
            {MINT_A: {"price": 0.0, "valid": True, "source": "test"}},
            self.cycle, _iso(self.now))
        self.assertEqual(len(out["closed"]), 1)
        self.assertEqual(out["closed"][0]["trigger"], "total_loss")
        self.assertEqual(out["closed"][0]["proceeds"], 0.0)
        self.assertEqual(out["closed"][0]["net_pnl"], -100.0)
        self.assertEqual(self.ledger._cash(), 9900.0)

    # -- limits -------------------------------------------------------------
    def test_one_position_per_mint_and_max_two_per_cycle(self):
        self._open(MINT_A, "ALPHA", 1.0)
        cand = _cand(MINT_A, "ALPHA", 1.0, now=self.now)
        scored = {"score": 80.0, "factors": {}, "flags": [], "reasons": []}
        pos, msg = self.ledger.open_position(cand, scored, self.cycle,
                                             _iso(self.now))
        self.assertIsNone(pos)
        self.assertIn("already_open", msg)
        self._open(MINT_B, "BETA", 1.0)
        pos, msg = self.ledger.open_position(
            _cand(MINT_C, "GAMMA", 1.0, now=self.now), scored, self.cycle,
            _iso(self.now))
        self.assertIsNone(pos)
        self.assertIn("max_new_per_cycle", msg)

    def test_cooldown_24h(self):
        self._open(MINT_A, "ALPHA", 1.0)
        self.ledger.evaluate_exits(
            {MINT_A: {"price": 1.30, "valid": True, "source": "test"}},
            self.cycle, _iso(self.now))
        scored = {"score": 80.0, "factors": {}, "flags": [], "reasons": []}
        pos, msg = self.ledger.open_position(
            _cand(MINT_A, "ALPHA", 1.0, now=self.now + timedelta(hours=1)),
            scored, "202612110230", _iso(self.now + timedelta(hours=1)))
        self.assertIsNone(pos)
        self.assertIn("cooldown", msg)
        pos, msg = self.ledger.open_position(
            _cand(MINT_A, "ALPHA", 1.0,
                  now=self.now + timedelta(hours=25)),
            scored, "202612120130",
            _iso(self.now + timedelta(hours=25)))
        self.assertIsNotNone(pos, msg)

    # -- reconciliation / chain / corruption --------------------------------
    def test_reconciliation(self):
        self._open(MINT_A, "ALPHA", 1.0)
        self._open(MINT_B, "BETA", 2.0)
        # A +30% -> TP close; B flat mark at 2.10.
        self.ledger.evaluate_exits(
            {MINT_A: {"price": 1.30, "valid": True, "source": "test"},
             MINT_B: {"price": 2.10, "valid": True, "source": "test"}},
            self.cycle, _iso(self.now))
        summary = self.ledger.pnl_summary()
        replay = self.ledger.replay_check()
        self.assertAlmostEqual(replay["replayed_cash"], replay["stored_cash"])
        self.assertAlmostEqual(replay["replayed_realized"],
                               replay["stored_realized"])
        b = self.ledger._open_positions()[0]
        equity = summary["cash"] + b["quantity"] * b["last_mark_price"]
        self.assertAlmostEqual(summary["equity"], equity)
        ok, bad = self.ledger.verify_chain()
        self.assertTrue(ok, f"hash chain broken at seq {bad}")
        # realized == sum of closed net P&L
        rows = self.ledger.conn.execute(
            "SELECT SUM(net_pnl) FROM exits").fetchone()[0]
        self.assertAlmostEqual(rows, summary["realized_pnl"])

    def test_duplicate_cycle(self):
        with self.ledger.transaction():
            self.ledger.begin_cycle(self.cycle, _iso(self.now))
        with self.assertRaises(DuplicateCycleError):
            with self.ledger.transaction():
                self.ledger.begin_cycle(self.cycle, _iso(self.now))

    def test_corrupt_db_never_resets(self):
        self._open(MINT_A, "ALPHA", 1.0)
        self.ledger.close()
        with open(self.db, "wb") as fh:
            fh.write(b"this is not a sqlite database at all" * 100)
        with self.assertRaises(CorruptLedgerError):
            PaperLedger.open(self.db)
        # File untouched by the failed open (still garbage, not $10k fresh).
        with open(self.db, "rb") as fh:
            self.assertTrue(fh.read(10).startswith(b"this is no"))
        # Truncated-to-zero file is corrupt too.
        with open(self.db, "wb") as fh:
            fh.write(b"")
        with self.assertRaises(CorruptLedgerError):
            PaperLedger.open(self.db)

    def test_brief_on_buy_and_skip(self):
        from explain import explain  # noqa: PLC0415
        cand = _cand(MINT_A, "ALPHA", 1.0, now=self.now)
        scored = score_token(cand)
        self.assertAlmostEqual(scored["score"], 76.94)
        pos, msg = self.ledger.open_position(
            cand, scored, self.cycle, _iso(self.now), explain_fn=explain)
        self.assertIsNotNone(pos, msg)
        row = self.ledger.conn.execute(
            "SELECT action, brief FROM events WHERE action='BUY'"
        ).fetchone()
        brief = row["brief"]
        self.assertIn("Bought ALPHA", brief)
        self.assertIn("76.94", brief)  # score matches the snapshot input
        self.assertIn("pool-ALPHA", brief)  # observation reference
        self.assertIn("$1,000,000", brief)  # reserve from the candidate
        self.assertIn("no LLM is involved", brief)
        # SKIP brief for the gate-rejected repro (liquidity unknown).
        repro = _cand(MINT_B, "REPRO", 1.0, liq=None, vol=400_000.0,
                      r24=50.0, r7=50.0, now=self.now)
        repro_scored = score_token(repro)
        pos, msg = self.ledger.open_position(
            repro, repro_scored, self.cycle, _iso(self.now),
            explain_fn=explain)
        self.assertIsNone(pos, msg)
        row = self.ledger.conn.execute(
            "SELECT brief FROM events WHERE action='SKIP'"
            " ORDER BY event_seq DESC LIMIT 1").fetchone()
        self.assertIn("Skipped REPRO", row["brief"])
        self.assertIn("not available", row["brief"])  # reserve unknown
        # Hash chain still verifies with briefs included.
        ok, bad = self.ledger.verify_chain()
        self.assertTrue(ok, f"hash chain broken at seq {bad}")

    def test_brief_failure_never_blocks_trade(self):
        def boom(decision, candidate, score):
            raise RuntimeError("explain exploded")

        cand = _cand(MINT_A, "ALPHA", 1.0, now=self.now)
        scored = {"score": 80.0, "factors": {}, "flags": [], "reasons": []}
        pos, msg = self.ledger.open_position(
            cand, scored, self.cycle, _iso(self.now), explain_fn=boom)
        self.assertIsNotNone(pos, msg)
        row = self.ledger.conn.execute(
            "SELECT brief FROM events WHERE action='BUY'").fetchone()
        self.assertIsNone(row["brief"])

    def test_export_dashboard_json(self):
        from explain import explain  # noqa: PLC0415
        cand = _cand(MINT_A, "ALPHA", 1.0, now=self.now)
        scored = score_token(cand)
        pos, msg = self.ledger.open_position(
            cand, scored, self.cycle, _iso(self.now), explain_fn=explain)
        self.assertIsNotNone(pos, msg)
        # Mark at 1.10 (no exit), then TP-close at 1.30 in a later cycle.
        self.ledger.evaluate_exits(
            {MINT_A: {"price": 1.10, "valid": True, "source": "test"}},
            self.cycle, _iso(self.now))
        export = self.ledger.export_dashboard_json(self.cycle)
        self.assertEqual(export["version"], 1)
        self.assertEqual(export["cycle_id"], self.cycle)
        self.assertAlmostEqual(export["cash"], 9900.0)
        self.assertEqual(set(export.keys()),
                         {"version", "cycle_id", "cash", "positions",
                          "trades", "realized_pnl", "unrealized_pnl",
                          "win_rate", "event_head"})
        self.assertEqual(len(export["positions"]), 1)
        p = export["positions"][0]
        self.assertEqual(set(p.keys()),
                         {"position_id", "mint", "cg_id", "symbol",
                          "pool_address", "pool_side", "dex", "entry_price",
                          "entry_fill_price", "quantity", "size_usd",
                          "score", "opened_at", "last_mark_price",
                          "last_mark_at", "unrealized_pnl", "tp_price",
                          "sl_price", "max_hold_at"})
        self.assertEqual(p["mint"], MINT_A)
        self.assertEqual(p["pool_side"], "base")
        self.assertEqual(p["size_usd"], 100.0)
        self.assertAlmostEqual(p["entry_price"], 1.0)
        self.assertAlmostEqual(p["last_mark_price"], 1.10)
        self.assertAlmostEqual(p["unrealized_pnl"],
                               p["quantity"] * 1.10 - 100.0)
        self.assertAlmostEqual(export["unrealized_pnl"],
                               p["unrealized_pnl"])
        self.assertEqual(export["trades"], [])
        self.assertIsNone(export["win_rate"])
        # Close, then check the trade row + win rate.
        self.ledger.evaluate_exits(
            {MINT_A: {"price": 1.30, "valid": True, "source": "test"}},
            self.cycle, _iso(self.now + timedelta(minutes=15)))
        export = self.ledger.export_dashboard_json(self.cycle)
        self.assertEqual(len(export["positions"]), 0)
        self.assertEqual(len(export["trades"]), 1)
        t = export["trades"][0]
        self.assertEqual(set(t.keys()),
                         {"position_id", "mint", "symbol", "exit_reason",
                          "entry_price", "exit_price", "quantity",
                          "proceeds", "net_pnl", "closed_at"})
        self.assertEqual(t["exit_reason"], "take_profit")
        self.assertAlmostEqual(t["entry_price"], 1.0)
        self.assertAlmostEqual(t["exit_price"], 1.30 * 0.995)
        self.assertAlmostEqual(t["net_pnl"], t["proceeds"] - 100.0)
        self.assertEqual(export["win_rate"], 1.0)
        self.assertAlmostEqual(export["realized_pnl"], t["net_pnl"])
        self.assertEqual(export["event_head"],
                         self.ledger._event_head())

    def test_init_refuses_overwrite(self):
        from ledger import LedgerError
        with self.assertRaises(LedgerError):
            PaperLedger.init(self.db, mode="live")


class RunPyTest(unittest.TestCase):
    """End-to-end orchestrator tests in a copied scout/ tree."""

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="lt-run-")
        self.scout = os.path.join(self.tmp, "scout")
        shutil.copytree(HERE, self.scout, ignore=shutil.ignore_patterns(
            "__pycache__", "state"))
        os.makedirs(os.path.join(self.scout, "state"), exist_ok=True)
        self.now = _now()

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _write_envelope(self, name, candidates):
        path = os.path.join(self.tmp, name)
        with open(path, "w", encoding="utf-8") as fh:
            json.dump(_envelope(candidates, self.now), fh)
        return path

    def _run(self, env_path, cycle_id, extra_env=None):
        env = dict(os.environ)
        env["SCOUT_FIXTURE_SNAPSHOT"] = env_path
        env["SCOUT_CYCLE_ID"] = cycle_id
        if extra_env:
            env.update(extra_env)
        return subprocess.run(
            [sys.executable, "run.py"], cwd=self.scout, env=env,
            capture_output=True, text=True, timeout=120)

    def _db(self):
        conn = sqlite3.connect(os.path.join(self.scout, "state", "ledger.db"))
        conn.row_factory = sqlite3.Row
        return conn

    def test_e2e_fixture_opens_and_rejects_repro(self):
        good = _cand(MINT_A, "ALPHA", 1.0, now=self.now)
        repro = _cand(MINT_B, "REPRO", 1.0, liq=None, vol=400_000.0,
                      r24=50.0, r7=50.0, now=self.now)
        env_path = self._write_envelope("env1.json", [good, repro])
        res = self._run(env_path, "202612110130")
        self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
        conn = self._db()
        positions = conn.execute(
            "SELECT * FROM positions WHERE status='open'").fetchall()
        self.assertEqual(len(positions), 1)
        self.assertEqual(positions[0]["mint"], MINT_A)
        cash = conn.execute("SELECT cash FROM state WHERE id=1").fetchone()[0]
        self.assertAlmostEqual(cash, 9900.0)
        skips = conn.execute(
            "SELECT eligibility, reasons_json FROM events"
            " WHERE action='SKIP'").fetchall()
        codes = {r[0] for r in skips}
        # REPRO scores ~64 under Formula v1 (liquidity component is 0):
        # above strategy v1.1.0's min_score 50, so the blocking
        # liquidity_unknown flag is the skip reason. The score-78 gate
        # rejection itself is covered by the unit test
        # test_mbud_repro_gate.
        self.assertIn("liquidity_unknown", codes)
        self.assertTrue(any("liquidity_unknown" in (r[1] or "")
                            for r in skips))
        cycle = conn.execute(
            "SELECT * FROM cycles WHERE cycle_id='202612110130'").fetchone()
        self.assertEqual(cycle["status"], "complete")
        self.assertEqual(cycle["opened_count"], 1)
        # At least one brief per cycle, grounded in the snapshot inputs.
        briefs = conn.execute(
            "SELECT action, brief FROM events WHERE brief IS NOT NULL"
        ).fetchall()
        conn.close()
        # Dashboard + exports exist and agree with the commit.
        self.assertTrue(os.path.exists(os.path.join(self.scout, "dashboard.html")))
        with open(os.path.join(self.scout, "state", "ledger.json")) as fh:
            led = json.load(fh)
        self.assertAlmostEqual(led["cash"], 9900.0)
        self.assertEqual(led["cycle_id"], "202612110130")
        self.assertTrue(led["event_head"])
        # ledger-export.json (v1): exact schema, same cycle, same numbers.
        exp_path = os.path.join(self.scout, "state", "ledger-export.json")
        self.assertTrue(os.path.exists(exp_path))
        with open(exp_path) as fh:
            exp = json.load(fh)
        self.assertEqual(exp["version"], 1)
        self.assertEqual(exp["cycle_id"], "202612110130")
        self.assertAlmostEqual(exp["cash"], 9900.0)
        self.assertEqual(len(exp["positions"]), 1)
        self.assertEqual(exp["positions"][0]["mint"], MINT_A)
        self.assertAlmostEqual(exp["positions"][0]["score"], 76.94)
        self.assertEqual(exp["positions"][0]["pool_side"], "base")
        self.assertEqual(exp["trades"], [])
        self.assertEqual(exp["event_head"], led["event_head"])
        self.assertGreaterEqual(len(briefs), 1)
        buy_brief = [b for a, b in briefs if a == "BUY"]
        self.assertEqual(len(buy_brief), 1)
        self.assertIn("Bought ALPHA", buy_brief[0])
        self.assertIn("76.94", buy_brief[0])
        self.assertIn("pool-ALPHA", buy_brief[0])
        # decisions.jsonl mirror carries the brief too.
        with open(os.path.join(self.scout, "state", "decisions.jsonl")) as fh:
            mirror = [json.loads(line) for line in fh if line.strip()]
        self.assertTrue(any(d.get("brief") and "Bought ALPHA" in d["brief"]
                            for d in mirror))
        # Dashboard renders with the new state present (reader migration
        # for ledger-export.json is Obon-dashboard's slice; render must
        # not crash and must show the traded symbol from the old export).
        with open(os.path.join(self.scout, "dashboard.html")) as fh:
            html = fh.read()
        self.assertIn("ALPHA", html)

    def test_skip_briefs_capped_at_three(self):
        # 1 buyable + 5 low scorers: at most 3 SKIP briefs, 1 BUY brief.
        cands = [_cand(MINT_A, "ALPHA", 1.0, now=self.now)]
        for i, mint in enumerate(
                ["So44444444444444444444444444444444444444444",
                 "So55555555555555555555555555555555555555555",
                 "So66666666666666666666666666666666666666666",
                 "So77777777777777777777777777777777777777777",
                 "So88888888888888888888888888888888888888888"]):
            # liq just above the $50k thin-liquidity gate keeps the
            # liquidity factor near 0, so these score well under
            # strategy v1.1.0's min_score 50 and all five skip.
            cands.append(_cand(mint, f"LOW{i}", 1.0, r24=-40.0, r7=-40.0,
                               vol=10_000.0, liq=60_000.0, now=self.now))
        env_path = self._write_envelope("env5.json", cands)
        res = self._run(env_path, "202612110130")
        self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
        conn = self._db()
        n_skip_briefs = conn.execute(
            "SELECT COUNT(*) FROM events WHERE action='SKIP'"
            " AND brief IS NOT NULL").fetchone()[0]
        n_buy_briefs = conn.execute(
            "SELECT COUNT(*) FROM events WHERE action='BUY'"
            " AND brief IS NOT NULL").fetchone()[0]
        n_skips = conn.execute(
            "SELECT COUNT(*) FROM events WHERE action='SKIP'").fetchone()[0]
        conn.close()
        self.assertEqual(n_skips, 5)
        self.assertEqual(n_skip_briefs, 3)
        self.assertEqual(n_buy_briefs, 1)
        self.assertIn("briefs: BUY=1 SKIP=3", res.stdout)

    def test_brief_gate_failure_never_blocks_cycle(self):
        import run as run_mod  # noqa: PLC0415

        def boom(decision, candidate, score):
            raise RuntimeError("explain exploded")

        gate = run_mod._BriefGate(boom)
        self.assertIsNone(gate({"action": "BUY", "symbol": "X"}, {}, {}))
        self.assertEqual(gate.failures, 1)
        self.assertEqual(gate.buy_briefs, 0)
        gate_none = run_mod._BriefGate(None)
        self.assertTrue(gate_none.unavailable)
        self.assertIsNone(gate_none({"action": "BUY"}, {}, {}))

    def test_duplicate_cycle_id_no_double_trade(self):
        good = _cand(MINT_A, "ALPHA", 1.0, now=self.now)
        env_path = self._write_envelope("env2.json", [good])
        res1 = self._run(env_path, "202612110130")
        self.assertEqual(res1.returncode, 0, res1.stdout + res1.stderr)
        res2 = self._run(env_path, "202612110130")
        self.assertNotEqual(res2.returncode, 0)
        self.assertIn("DUPLICATE", res2.stdout + res2.stderr)
        conn = self._db()
        n_pos = conn.execute(
            "SELECT COUNT(*) FROM positions").fetchone()[0]
        n_buy = conn.execute(
            "SELECT COUNT(*) FROM events WHERE action='BUY'").fetchone()[0]
        cash = conn.execute("SELECT cash FROM state WHERE id=1").fetchone()[0]
        conn.close()
        self.assertEqual(n_pos, 1)
        self.assertEqual(n_buy, 1)
        self.assertAlmostEqual(cash, 9900.0)

    def test_lock_second_invocation_refuses(self):
        good = _cand(MINT_A, "ALPHA", 1.0, now=self.now)
        env_path = self._write_envelope("env3.json", [good])
        lock_path = os.path.join(self.scout, "state", ".lock")
        with open(lock_path, "w", encoding="utf-8") as fh:
            fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            res = self._run(env_path, "202612110130")
            fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
        self.assertEqual(res.returncode, 2, res.stdout + res.stderr)
        self.assertIn("LOCKED", res.stdout)
        self.assertFalse(os.path.exists(
            os.path.join(self.scout, "state", "ledger.db")))

    def test_tp_exit_across_cycles(self):
        # Cycle 1: open ALPHA @ 1.0.
        good = _cand(MINT_A, "ALPHA", 1.0, now=self.now)
        env1 = self._write_envelope("env4a.json", [good])
        res = self._run(env1, "202612110130")
        self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
        # Cycle 2 (15 min later): pool price 1.30 -> TP close.
        later = self.now + timedelta(minutes=15)
        pumped = _cand(MINT_A, "ALPHA", 1.30, now=later)
        env2 = self._write_envelope("env4b.json", [pumped])
        res = self._run(env2, "202612110145")
        self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
        conn = self._db()
        pos = conn.execute("SELECT status FROM positions").fetchone()[0]
        self.assertEqual(pos, "closed")
        ex = conn.execute("SELECT * FROM exits").fetchone()
        self.assertEqual(ex["trigger"], "take_profit")
        qty = 99.70 / 1.005
        expect = qty * (1.30 * 0.995) * 0.997
        self.assertAlmostEqual(ex["proceeds"], expect)
        self.assertAlmostEqual(ex["net_pnl"], expect - 100.0)
        cash = conn.execute("SELECT cash FROM state WHERE id=1").fetchone()[0]
        self.assertAlmostEqual(cash, 9900.0 + expect)
        conn.close()

    def test_invalid_envelope_degraded_no_trade(self):
        bad = os.path.join(self.tmp, "bad.json")
        with open(bad, "w", encoding="utf-8") as fh:
            json.dump({"version": 99, "candidates": []}, fh)
        res = self._run(bad, "202612110130")
        self.assertNotEqual(res.returncode, 0)
        conn = self._db()
        cycle = conn.execute(
            "SELECT status FROM cycles WHERE cycle_id='202612110130'"
        ).fetchone()
        self.assertIsNotNone(cycle)
        self.assertEqual(cycle["status"], "degraded")
        n_buy = conn.execute(
            "SELECT COUNT(*) FROM events WHERE action='BUY'").fetchone()[0]
        self.assertEqual(n_buy, 0)
        conn.close()


class RefreshTest(unittest.TestCase):
    """refresh_holdings() against a stubbed coingecko module (in-process)."""

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="lt-refresh-")
        self.db = os.path.join(self.tmp, "ledger.db")
        self.ledger = PaperLedger.init(self.db, mode="fixture")
        self.now = _now()
        cand = _cand(MINT_A, "ALPHA", 1.0, now=self.now)
        scored = {"score": 80.0, "factors": {}, "flags": [], "reasons": []}
        pos, msg = self.ledger.open_position(cand, scored, "202612110130",
                                             _iso(self.now))
        self.assertIsNotNone(pos, msg)
        import run as run_mod  # noqa: PLC0415
        self.run_mod = run_mod
        self._real_cg = sys.modules.get("coingecko")

    def tearDown(self):
        try:
            self.ledger.close()
        except Exception:
            pass
        if self._real_cg is None:
            sys.modules.pop("coingecko", None)
        else:
            sys.modules["coingecko"] = self._real_cg
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _stub(self, fn):
        import types  # noqa: PLC0415
        mod = types.ModuleType("coingecko")
        mod.get_pool_for_mint = fn
        sys.modules["coingecko"] = mod

    def test_pool_lookup_ok_uses_correct_side(self):
        def fake(addr, mint, cache_dir=None):
            return {"status": "ok", "pool_address": addr, "mint": mint,
                    "pool_side": "base", "pool_price_usd": 1.30,
                    "fetched_at": _iso(self.now)}
        self._stub(fake)
        obs, mode = self.run_mod.refresh_holdings(
            self.ledger, {"candidates": []}, self.now)
        self.assertEqual(mode, "pool_lookup")
        self.assertEqual(obs[MINT_A], {"price": 1.30, "valid": True,
                                       "source": "pool_lookup",
                                       "fetched_at": _iso(self.now)})

    def test_pool_lookup_wrong_side_rejected(self):
        def fake(addr, mint, cache_dir=None):
            return {"status": "ok", "pool_address": addr, "mint": mint,
                    "pool_side": "quote", "pool_price_usd": 9.99,
                    "fetched_at": _iso(self.now)}
        self._stub(fake)
        obs, mode = self.run_mod.refresh_holdings(
            self.ledger, {"candidates": []}, self.now)
        self.assertFalse(obs[MINT_A]["valid"])
        self.assertEqual(obs[MINT_A]["source"], "missing")
        self.assertEqual(mode, "mixed:missing")

    def test_pool_lookup_error_falls_back_to_snapshot(self):
        def fake(addr, mint, cache_dir=None):
            return {"status": "error", "pool_address": addr,
                    "pool_price_usd": None, "error": "boom"}
        self._stub(fake)
        env = {"candidates": [_cand(MINT_A, "ALPHA", 1.25, now=self.now)]}
        obs, mode = self.run_mod.refresh_holdings(self.ledger, env, self.now)
        self.assertEqual(mode, "snapshot_fallback")
        self.assertEqual(obs[MINT_A]["price"], 1.25)
        self.assertTrue(obs[MINT_A]["valid"])


if __name__ == "__main__":
    unittest.main(verbosity=2)
