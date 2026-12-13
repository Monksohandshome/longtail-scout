"""Longtail Scout — orchestrator (one command, one full cycle).

    python3 run.py            # from the scout/ directory

Pipeline (P0-6, per Mbud architecture review):
  lock (fcntl.flock on state/.lock, whole cycle)
    -> sense() (coingecko.py, Obon's new versioned envelope)
    -> refresh open positions via pool lookup (coingecko.get_pool)
    -> score ONCE from the in-memory snapshot
    -> exits first, then entries (max 2, score >= 50 (v1.1.0))
    -> commit ledger + decisions + cycle status IN ONE transaction
    -> render dashboard from that commit

cycle_id is the same UTC slot (YYYYMMDDHHMM) in every output.

Live mode has NO fixture fallback: a missing/invalid envelope means
status degraded and no trade. Fixture envelopes are only used when the
test-only env var SCOUT_FIXTURE_SNAPSHOT points at one explicitly
(never implicitly); fixture mode is recorded in the cycle + run record.

Paper-trade only: simulated SQLite ledger, no real money, no wallet,
no onchain transactions, no API key (public CoinGecko API).
Python 3.12, stdlib + requests.
"""

from __future__ import annotations

import hashlib
import inspect
import json
import math
import os
import sys
import traceback
from datetime import datetime, timezone

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)

import fcntl  # noqa: E402

from ledger import (  # noqa: E402
    CONFIG, CONFIG_HASH, STRATEGY_VERSION, CorruptLedgerError,
    DuplicateCycleError, LedgerError, NotInitializedError, PaperLedger,
)

STATE_DIR = os.path.join(HERE, "state")
CACHE_DIR = os.path.join(STATE_DIR, "cache")
SNAPSHOT_PATH = os.path.join(STATE_DIR, "snapshot.json")
SCORED_PATH = os.path.join(STATE_DIR, "scored.json")
SCORED_V1_PATH = os.path.join(STATE_DIR, "scored-v1.json")
LEDGER_DB_PATH = os.path.join(STATE_DIR, "ledger.db")
LEDGER_JSON_PATH = os.path.join(STATE_DIR, "ledger.json")
LEDGER_EXPORT_PATH = os.path.join(STATE_DIR, "ledger-export.json")
DECISIONS_PATH = os.path.join(STATE_DIR, "decisions.jsonl")
DASHBOARD_PATH = os.path.join(HERE, "dashboard.html")
LOCK_PATH = os.path.join(STATE_DIR, ".lock")

# Test-only overrides (never used by the live cron path).
FIXTURE_SNAPSHOT = os.environ.get("SCOUT_FIXTURE_SNAPSHOT") or None
FORCED_CYCLE_ID = os.environ.get("SCOUT_CYCLE_ID") or None
DB_PATH_OVERRIDE = os.environ.get("SCOUT_DB_PATH") or None


def _utcnow():
    return datetime.now(timezone.utc)


def _utcnow_iso():
    return _utcnow().isoformat().replace("+00:00", "Z")


def _cycle_id_now():
    return _utcnow().strftime("%Y%m%d%H%M")


def _parse_time(value):
    if not value:
        return None
    try:
        dt = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt


def _num(value):
    if value is None or isinstance(value, bool):
        return None
    try:
        out = float(value)
    except (TypeError, ValueError):
        return None
    if math.isnan(out) or math.isinf(out):
        return None
    return out


def _canonical(obj):
    return json.dumps(obj, sort_keys=True, separators=(",", ":"),
                      ensure_ascii=False)


def _fmt_money(value):
    try:
        return f"${float(value):,.2f}"
    except (TypeError, ValueError):
        return "n/a"


def _fmt_pct(value):
    try:
        return f"{float(value):+.2f}%"
    except (TypeError, ValueError):
        return "n/a"


def _atomic_write_json(path, obj):
    tmp = f"{path}.{os.getpid()}.tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(obj, fh, indent=2, ensure_ascii=False)
    os.replace(tmp, path)


def _atomic_write_text(path, text):
    tmp = f"{path}.{os.getpid()}.tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        fh.write(text)
    os.replace(tmp, path)


# --------------------------------------------------------------------- briefs --
class _BriefGate:
    """explain() wrapper: every BUY gets a brief; at most 3 SKIP briefs
    per cycle (top-ranked skips first — the orchestrator calls skips in
    score order). A failed/missing explain() never fails the cycle:
    the brief is None and the failure is counted + logged."""

    MAX_SKIP_BRIEFS = 3

    def __init__(self, explain_fn):
        self._fn = explain_fn
        self.buy_briefs = 0
        self.skip_briefs = 0
        self.failures = 0
        self.unavailable = explain_fn is None

    def __call__(self, decision, candidate, score):
        if self._fn is None:
            return None
        action = str((decision or {}).get("action") or "").upper()
        if action == "SKIP" and self.skip_briefs >= self.MAX_SKIP_BRIEFS:
            return None
        try:
            brief = self._fn(decision, candidate, score)
        except Exception as exc:  # noqa: BLE001 - brief must not kill cycle
            self.failures += 1
            print(f"  WARNING: explain() failed ({type(exc).__name__}: "
                  f"{exc}) — brief skipped, cycle continues")
            return None
        if isinstance(brief, str) and brief.strip():
            if action == "SKIP":
                self.skip_briefs += 1
            elif action == "BUY":
                self.buy_briefs += 1
            return brief
        return None


def _load_brief_gate():
    """Load explain.explain; on any import failure return a gate that
    yields no briefs (cycle continues, logged once here)."""
    try:
        from explain import explain  # noqa: PLC0415
    except Exception as exc:  # noqa: BLE001
        print(f"  WARNING: explain.py unavailable ({type(exc).__name__}: "
              f"{exc}) — continuing without decision briefs")
        return _BriefGate(None)
    return _BriefGate(explain)


# ------------------------------------------------------------------ envelope --
def validate_envelope(env):
    """Validate the versioned snapshot envelope (contract v1).

    Returns (ok, reason). Required: version==1, snapshot_id, fetched_at,
    sources dict, candidates list."""
    if not isinstance(env, dict):
        return False, "envelope is not a JSON object"
    if env.get("version") != 1:
        return False, f"envelope version {env.get('version')!r} != 1"
    if not env.get("snapshot_id"):
        return False, "envelope missing snapshot_id"
    if _parse_time(env.get("fetched_at")) is None:
        return False, "envelope fetched_at missing/unparseable"
    if not isinstance(env.get("sources"), dict):
        return False, "envelope sources missing/not a dict"
    if not isinstance(env.get("candidates"), list):
        return False, "envelope candidates missing/not a list"
    return True, "ok"


def sense_envelope():
    """Run sense() and return the validated envelope dict.

    Supports Obon's new sense() (no-arg, returns the envelope) and the
    old sense(cache_dir, out_path) (writes state/snapshot.json, which is
    then read and validated as an envelope). Raises ValueError when the
    envelope is missing/invalid — live mode never falls back to fixtures.
    """
    import coingecko

    if FIXTURE_SNAPSHOT:
        with open(FIXTURE_SNAPSHOT, "r", encoding="utf-8") as fh:
            env = json.load(fh)
        ok, reason = validate_envelope(env)
        if not ok:
            raise ValueError(f"fixture envelope invalid: {reason}")
        _atomic_write_json(SNAPSHOT_PATH, env)
        return env, "fixture"

    sense = coingecko.sense
    try:
        params = list(inspect.signature(sense).parameters.values())
    except (TypeError, ValueError):
        params = []
    if len(params) == 0:
        env = sense()
        if isinstance(env, dict) and "candidates" in env:
            _atomic_write_json(SNAPSHOT_PATH, env)
        else:
            # New sense() wrote state/snapshot.json itself.
            with open(SNAPSHOT_PATH, "r", encoding="utf-8") as fh:
                env = json.load(fh)
    else:
        sense(CACHE_DIR, SNAPSHOT_PATH)
        with open(SNAPSHOT_PATH, "r", encoding="utf-8") as fh:
            env = json.load(fh)
    ok, reason = validate_envelope(env)
    if not ok:
        raise ValueError(f"snapshot envelope invalid: {reason}")
    return env, "live"


# ------------------------------------------------------------ holdings refresh --
def refresh_holdings(ledger, envelope, now):
    """Refresh every open position via pool lookup.

    Preferred: coingecko.get_pool(pool_address) (Obon's new function).
    Fallback (until get_pool lands): the current snapshot, matched by
    exact mint. Returns (observations, refresh_mode) where observations
    is {mint: {"price": float|None, "valid": bool, "source": str}} and
    refresh_mode is "pool_lookup" / "snapshot_fallback" / "mixed" /
    "none_open". A missing/invalid quote is reported as valid=False —
    never a fabricated price.
    """
    open_pos = ledger._open_positions()
    if not open_pos:
        return {}, "none_open"
    candidates_by_mint = {}
    for cand in envelope.get("candidates") or []:
        if isinstance(cand, dict) and cand.get("mint"):
            candidates_by_mint.setdefault(cand["mint"], cand)
    try:
        import coingecko
        get_pool_for_mint = getattr(coingecko, "get_pool_for_mint", None)
        get_pool = getattr(coingecko, "get_pool", None)
    except Exception:
        get_pool_for_mint = get_pool = None

    observations = {}
    modes = set()
    for pos in open_pos:
        mint = pos["mint"]
        obs = {"price": None, "valid": False, "source": "missing"}
        pool = None
        if callable(get_pool_for_mint):
            try:
                pool = get_pool_for_mint(pos["pool_address"], mint,
                                         cache_dir=CACHE_DIR)
            except Exception:
                pool = None
        elif callable(get_pool):
            try:
                pool = get_pool(pos["pool_address"], cache_dir=CACHE_DIR)
            except Exception:
                pool = None
        if isinstance(pool, dict) and pool.get("status") == "ok":
            price = _num(pool.get("pool_price_usd"))
            addr_ok = pool.get("pool_address") in (
                None, pos["pool_address"])
            side = pool.get("pool_side")
            side_ok = side in (None, pos["pool_side"])
            mint_ok = pool.get("mint") in (None, mint)
            if price is not None and addr_ok and side_ok and mint_ok:
                obs = {"price": price, "valid": True,
                       "source": "pool_lookup",
                       "fetched_at": pool.get("fetched_at")}
                modes.add("pool_lookup")
            else:
                modes.add("pool_lookup_invalid")
        elif pool is not None:
            modes.add("pool_lookup_invalid")
        if not obs["valid"]:
            cand = candidates_by_mint.get(mint)
            if cand is not None:
                price = _num(cand.get("pool_price_usd"))
                if price is not None:
                    obs = {"price": price, "valid": True,
                           "source": "snapshot_fallback",
                           "fetched_at": cand.get("fetched_at")}
                    modes.add("snapshot_fallback")
                else:
                    modes.add("snapshot_no_quote")
            else:
                modes.add("snapshot_missing")
        observations[mint] = obs
    sources = {o["source"] for o in observations.values()}
    if sources == {"pool_lookup"}:
        mode = "pool_lookup"
    elif sources == {"snapshot_fallback"}:
        mode = "snapshot_fallback"
    else:
        mode = "mixed:" + ",".join(sorted(sources))
    return observations, mode


# ------------------------------------------------------------------- scoring --
def score_once(candidates):
    """Score the in-memory snapshot exactly once. Returns the scored list
    (each entry = ORIGINAL candidate fields merged with the scorer's
    score/factors/flags/reasons/eligible — the scorer normalizes to a
    small dict, so merging back is what keeps pool identity, liquidity,
    fetched_at etc. available to the ledger gate), sorted by score desc
    then mint lexicographically (the ledger's entry order)."""
    import scoring

    scored = []
    if hasattr(scoring, "score_token"):
        results = [scoring.score_token(c) for c in (candidates or [])]
    else:
        by_key = {}
        for res in scoring.score_all(candidates):
            by_key[(res.get("mint"), res.get("cg_id"),
                    res.get("symbol"))] = res
        results = [by_key.get((c.get("mint"), c.get("cg_id"),
                               c.get("symbol")), {})
                   for c in (candidates or [])]
    for cand, res in zip(candidates or [], results):
        merged = dict(cand)
        merged.update(res or {})
        scored.append(merged)
    for entry in scored:
        if _num(entry.get("score")) is None:
            raise ValueError(
                f"scoring returned no numeric score for "
                f"{entry.get('mint') or entry.get('symbol')}")
    scored.sort(key=lambda t: (-(_num(t.get("score")) or 0.0),
                               str(t.get("mint") or "")))
    return scored


# ---------------------------------------------------------------------- main --
def main():
    print("=== Longtail Scout — one full cycle (ledger v2 / SQLite) ===")
    os.makedirs(STATE_DIR, exist_ok=True)
    cycle_id = FORCED_CYCLE_ID or _cycle_id_now()
    now = _utcnow()
    now_iso = now.isoformat().replace("+00:00", "Z")
    db_path = DB_PATH_OVERRIDE or LEDGER_DB_PATH
    print(f"cycle_id: {cycle_id}  mode: "
          f"{'fixture' if FIXTURE_SNAPSHOT else 'live'}")

    # -- Lock: exclusive, whole cycle, non-blocking ----------------------
    lock_fh = open(LOCK_PATH, "w", encoding="utf-8")
    try:
        fcntl.flock(lock_fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        print(f"LOCKED: another cycle holds {LOCK_PATH} — refusing to run.")
        lock_fh.close()
        return 2
    try:
        return _run_locked(cycle_id, now, now_iso, db_path)
    finally:
        try:
            fcntl.flock(lock_fh.fileno(), fcntl.LOCK_UN)
        except OSError:
            pass
        lock_fh.close()


def _open_ledger(db_path):
    """Open the ledger, or explicitly init a fresh one if none exists.
    A corrupt DB raises — never reset."""
    if os.path.exists(db_path):
        try:
            return PaperLedger.open(db_path), False
        except CorruptLedgerError:
            raise
        except LedgerError:
            raise
    mode = "fixture" if FIXTURE_SNAPSHOT else "live"
    ledger = PaperLedger.init(db_path, mode=mode)
    print(f"  ledger: explicit init (new DB, ${CONFIG['starting_cash_usd']:,.0f}"
          f" virtual cash, mode={mode})")
    return ledger, True


def _run_locked(cycle_id, now, now_iso, db_path):
    # -- Ledger open/init --------------------------------------------------
    try:
        ledger, _created = _open_ledger(db_path)
    except CorruptLedgerError as exc:
        print(f"DEGRADED: corrupt ledger DB — refusing to trade: {exc}")
        return 1
    except LedgerError as exc:
        print(f"DEGRADED: ledger unavailable: {exc}")
        return 1

    try:
        # -- Stage 1: sense (live API, versioned envelope) ----------------
        print("\n[1/4] SENSE — CoinGecko API (public, no key)")
        try:
            envelope, sense_mode = sense_envelope()
        except Exception as exc:  # noqa: BLE001 - degraded, no trade
            print(f"  FAILED: {type(exc).__name__}: {exc}")
            _record_degraded(ledger, cycle_id, now_iso,
                             f"sense failed: {exc}")
            return 1
        fetched_dt = _parse_time(envelope.get("fetched_at"))
        if sense_mode == "live" and fetched_dt is not None:
            age = (now - fetched_dt).total_seconds()
            if age > 1200:
                reason = (f"envelope fetched_at age {age:.0f}s > 1200s"
                          " (stale snapshot)")
                print(f"  DEGRADED: {reason}")
                _record_degraded(ledger, cycle_id, now_iso, reason)
                return 1
        snapshot_hash = hashlib.sha256(
            _canonical(envelope).encode("utf-8")).hexdigest()
        candidates = envelope.get("candidates") or []
        print(f"  snapshot_id: {envelope.get('snapshot_id')}"
              f"  candidates: {len(candidates)}"
              f"  snapshot_hash: {snapshot_hash[:16]}…")
        print(f"  snapshot: {SNAPSHOT_PATH}")

        # -- Stage 2: holdings refresh + score once -----------------------
        print("\n[2/4] REFRESH + SCORE — one in-memory snapshot")
        observations, refresh_mode = refresh_holdings(ledger, envelope, now)
        print(f"  holdings refresh: {refresh_mode}"
              f" ({len(observations)} open positions)")
        try:
            scored = score_once(candidates)
        except Exception as exc:  # noqa: BLE001
            print(f"  SCORE FAILED: {type(exc).__name__}: {exc}")
            traceback.print_exc()
            _record_degraded(ledger, cycle_id, now_iso,
                             f"scoring failed: {exc}")
            return 1
        print(f"  scored: {len(scored)} tokens")
        for rank, token in enumerate(scored[:3], start=1):
            flags = ",".join(token.get("flags") or []) or "-"
            print(f"    {rank}. {token.get('symbol')} ({token.get('mint')}) "
                  f"score={token.get('score'):.2f} flags={flags}")

        # -- Stage 3: exits first, then entries — ONE transaction --------
        print("\n[3/4] TRADE — paper-trade ledger (simulated, no real money)")
        brief_gate = _load_brief_gate()
        try:
            with ledger.transaction():
                ledger.begin_cycle(
                    cycle_id, now_iso, snapshot_id=envelope.get("snapshot_id"),
                    snapshot_hash=snapshot_hash,
                    candidates_count=len(candidates))
                outcome = ledger.evaluate_exits(observations, cycle_id, now_iso)
                closed = outcome["closed"]
                pending = outcome["pending"]
                opened = []
                n_new = 0
                for rank, token in enumerate(scored, start=1):
                    score = _num(token.get("score")) or 0.0
                    if score < CONFIG["min_score"]:
                        ledger.record_skip(
                            token, token, cycle_id, "below_min_score",
                            [f"score {score:.2f} < {CONFIG['min_score']:.0f}"],
                            now_iso, rank=rank,
                            observation_ref=envelope.get("snapshot_id"),
                            explain_fn=brief_gate)
                        continue
                    if n_new >= CONFIG["max_new_per_cycle"]:
                        ledger.record_skip(
                            token, token, cycle_id, "max_new_per_cycle",
                            [f"{CONFIG['max_new_per_cycle']} new this cycle"],
                            now_iso, rank=rank,
                            observation_ref=envelope.get("snapshot_id"),
                            explain_fn=brief_gate)
                        continue
                    position, message = ledger.open_position(
                        token, token, cycle_id, now_iso, rank=rank,
                        observation_ref=envelope.get("snapshot_id"),
                        explain_fn=brief_gate)
                    if position is not None:
                        opened.append(token.get("symbol"))
                        n_new += 1
                ledger.finish_cycle(
                    cycle_id, "complete", now_iso,
                    holdings_refresh=refresh_mode, scored_count=len(scored),
                    opened_count=len(opened), closed_count=len(closed))
        except DuplicateCycleError as exc:
            print(f"  DUPLICATE CYCLE: {exc} — no trade executed.")
            return 3
        summary = ledger.pnl_summary()
        if closed:
            print("  closed:")
            for trade in closed:
                print(f"    - {trade['symbol']}: {trade['trigger']} "
                      f"{_fmt_pct(trade['net_pnl_pct'])}"
                      f" ({_fmt_money(trade['net_pnl'])})")
        else:
            print("  closed: (none)")
        if pending:
            print(f"  exit pending (no valid quote): "
                  f"{', '.join(p['symbol'] for p in pending)}")
        print(f"  opened: {', '.join(opened) if opened else '(none)'}")
        print(f"  P&L: cash={_fmt_money(summary['cash'])} "
              f"equity={_fmt_money(summary['equity'])} "
              f"realized={_fmt_money(summary['realized_pnl'])} "
              f"unrealized={_fmt_money(summary['unrealized_pnl'])} "
              f"open={summary['open_positions']} "
              f"trades={summary['trades']} wins={summary['wins']} "
              f"losses={summary['losses']} "
              f"win_rate={summary['win_rate'] if summary['win_rate'] is not None else 'n/a'}")
        print(f"  event_head: {summary['event_head'][:16]}…")
        print(f"  briefs: BUY={brief_gate.buy_briefs} "
              f"SKIP={brief_gate.skip_briefs} "
              f"failed={brief_gate.failures}"
              + (" (explain.py unavailable)"
                 if brief_gate.unavailable else ""))

        # -- Stage 4: export + dashboard FROM the commit ------------------
        print("\n[4/4] EXPORT + DASHBOARD — from the committed cycle")
        _atomic_write_json(LEDGER_EXPORT_PATH,
                           ledger.export_dashboard_json(cycle_id))
        print(f"  ledger export: {LEDGER_EXPORT_PATH} (v1, cycle {cycle_id})")
        _atomic_write_json(SCORED_PATH, scored)
        # Dashboard reads state/scored-v1.json (v2 envelope) ONLY — the
        # old scored.json is a bare list and must not be its source.
        # Write the same scored list as the v2 envelope so the dashboard
        # shows THIS cycle's scores, not a stale verification file.
        _atomic_write_json(SCORED_V1_PATH, {
            "version": 2, "formula": "v1", "scored_at": now_iso,
            "count": len(scored), "cycle_id": cycle_id,
            "candidates": scored,
        })
        _atomic_write_json(LEDGER_JSON_PATH,
                           ledger.export_ledger_json(cycle_id))
        decisions = ledger.export_decisions_jsonl()
        _atomic_write_text(
            DECISIONS_PATH,
            "".join(json.dumps(d, ensure_ascii=False) + "\n" for d in decisions))
        print(f"  scored: {SCORED_PATH} + {SCORED_V1_PATH} (v2 envelope)")
        print(f"  ledger export: {LEDGER_JSON_PATH} (view only; truth is "
              f"{db_path})")
        print(f"  decisions: {DECISIONS_PATH} ({len(decisions)} events)")
        try:
            from dashboard import render  # noqa: PLC0415
            out = render(STATE_DIR, DASHBOARD_PATH)
            print(f"  dashboard: {out}")
        except Exception as exc:  # noqa: BLE001 - trading state is committed
            print(f"  WARNING: dashboard render failed ({exc}) — trading "
                  "state is committed; retry the export without re-running"
                  " trades.")
            traceback.print_exc()

        print("\n=== cycle complete ===")
        return 0
    finally:
        ledger.close()


def _record_degraded(ledger, cycle_id, now_iso, reason):
    """Record a degraded cycle (no trades) so the gap is visible, not
    silent. A duplicate cycle_id here is not an error — just report it."""
    try:
        with ledger.transaction():
            ledger.begin_cycle(cycle_id, now_iso)
            ledger.finish_cycle(cycle_id, "degraded", now_iso,
                                degraded_reason=reason)
    except DuplicateCycleError:
        print(f"  (cycle {cycle_id} already recorded — nothing to do)")
    except Exception as exc:  # noqa: BLE001
        print(f"  WARNING: could not record degraded cycle: {exc}")
    print(f"  status: degraded — {reason}")


if __name__ == "__main__":
    sys.exit(main())
