"""Longtail Scout — paper-trade ledger v2 (SQLite, hash-chained events).

Rebuild per Mbud architecture review (11 Dec 2026, section 3). Replaces the
old JSON ledger (``state/ledger.json`` — kept untouched as an archived
fixture; it is NOT read or written by this module).

Rules (FROZEN — see CONFIG; any change creates a new strategy_version,
never rewrites old records):
- Virtual cash starts at $10,000. Fixed $100 debit per entry.
- Max 10 open positions; max 2 new positions per cycle; 1 position per mint.
- 24h cooldown after any close of a mint.
- Exits first, then entries. Entries: score >= 50 (v1.1.0; was 70 in v1.0.0), order by score desc
  then mint lexicographically. No entry while a required observation is
  degraded.
- Simulation costs: 0.5% adverse fill + 0.3% fee each side.
  Entry fill p*1.005, fee $100*0.003, quantity ($100-fee)/fill, debit
  exactly $100. Exit fill p*0.995, proceeds quantity*fill*(1-0.003),
  net P&L = proceeds - 100.
- Exits (fixed order): TP if raw pool price >= entry observed price x1.25;
  SL if <= x0.90; else close at age >= 48h. Trigger and fill recorded
  separately. No valid quote when an exit is due -> EXIT_PENDING, keep
  last mark + age, close at the next valid observation; never fabricate
  a fill. A valid numeric zero price is an explicit total-loss event.

Durability:
- stdlib sqlite3 only. One transaction covers portfolio changes, decision
  events and the completed cycle record.
- Every decision/event is hash-chained (previous_event_hash/event_hash).
- Process lock is owned by the orchestrator (run.py, fcntl.flock); this
  module assumes a single writer.
- A corrupt existing DB raises CorruptLedgerError and NEVER resets to
  $10,000. Initialization is explicit only (Ledger.init).

Paper-trade only: simulated, no real money, no wallet, no onchain tx.
Python 3.12, stdlib only.
"""

from __future__ import annotations

import hashlib
import json
import math
import os
import sqlite3
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone

# ------------------------------------------------------------------ config --
# v1.1.0 (11 Des 2026): min_score 70 -> 50. Alasan: 70 diambil dari contoh
# hipotetis Mbud (token kuat = 76.94) sebelum ada data live. Siklus live
# pertama (185 kandidat): skor maks 59.02, token bersih teratas 52.76 —
# threshold 70 praktis = tidak pernah trade. 50 tetap ketat (hanya ~1%
# teratas, dan semua risk flag tetap memblokir), tapi agen bisa bertindak.
# Perubahan versi ini TIDAK menulis ulang histori: ledger v1.0.0 (1 siklus,
# 0 trade, cash $10.000) diarsipkan utuh di state/archive-v1.0.0/.
STRATEGY_VERSION = "v1.1.0"

CONFIG = {
    "starting_cash_usd": 10000.0,
    "entry_size_usd": 100.0,
    "max_open_positions": 10,
    "max_new_per_cycle": 2,
    "min_score": 50.0,
    "take_profit_mult": 1.25,
    "stop_loss_mult": 0.90,
    "max_hold_hours": 48.0,
    "cooldown_hours": 24.0,
    "slippage_pct": 0.005,
    "fee_pct": 0.003,
    "min_liquidity_usd": 50000.0,
    # Freshness gates for entry (review section 1).
    "pool_quote_max_age_s": 300,
    "market_last_updated_max_age_s": 1200,
}

CONFIG_HASH = hashlib.sha256(
    json.dumps(CONFIG, sort_keys=True, separators=(",", ":")).encode("utf-8")
).hexdigest()

# Scorer flags that block entry in v1 (mirrors scoring.py BLOCKING_FLAGS).
_BLOCKING_FLAGS = frozenset({
    "thin_liquidity", "liquidity_unknown", "extreme_volatility",
    "fdv_mcap_mismatch", "fdv_unknown", "fdv_mcap_inconsistent",
    "turnover_outlier", "no_volume", "cap_unknown", "cap_out_of_range",
    "price_unknown", "quote_stale", "mint_unresolved",
})

GENESIS_PREV_HASH = "0" * 64

# Backwards-compatible names (old cycle.py imported these).
DEFAULT_CASH = CONFIG["starting_cash_usd"]
MIN_SCORE = CONFIG["min_score"]
TAKE_PROFIT_PCT = 25.0
STOP_LOSS_PCT = -10.0
MAX_HOLD_HOURS = CONFIG["max_hold_hours"]

SCHEMA = """
CREATE TABLE IF NOT EXISTS meta (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS runs (
    run_id TEXT PRIMARY KEY,
    started_at_utc TEXT NOT NULL,
    starting_cash_usd REAL NOT NULL,
    mode TEXT NOT NULL,
    strategy_version TEXT NOT NULL,
    config_hash TEXT NOT NULL,
    code_commit TEXT,
    rules_json TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS state (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    cash REAL NOT NULL,
    realized_pnl REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS cycles (
    cycle_id TEXT PRIMARY KEY,
    started_at TEXT NOT NULL,
    finished_at TEXT,
    status TEXT NOT NULL,
    snapshot_id TEXT,
    snapshot_hash TEXT,
    holdings_refresh TEXT,
    degraded_reason TEXT,
    candidates_count INTEGER,
    scored_count INTEGER,
    opened_count INTEGER,
    closed_count INTEGER,
    event_head TEXT
);
CREATE TABLE IF NOT EXISTS events (
    event_seq INTEGER PRIMARY KEY AUTOINCREMENT,
    event_id TEXT NOT NULL UNIQUE,
    cycle_id TEXT NOT NULL,
    ts TEXT NOT NULL,
    action TEXT NOT NULL,
    position_id TEXT,
    network TEXT,
    mint TEXT,
    cg_id TEXT,
    symbol TEXT,
    pool_address TEXT,
    pool_side TEXT,
    dex TEXT,
    score REAL,
    factors_json TEXT,
    flags_json TEXT,
    eligibility TEXT,
    rank INTEGER,
    reasons_json TEXT,
    observation_ref TEXT,
    brief TEXT,
    config_hash TEXT NOT NULL,
    previous_event_hash TEXT NOT NULL,
    event_hash TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS positions (
    position_id TEXT PRIMARY KEY,
    entry_event_id TEXT NOT NULL,
    cycle_id TEXT NOT NULL,
    network TEXT NOT NULL,
    mint TEXT NOT NULL,
    cg_id TEXT,
    symbol TEXT,
    name TEXT,
    pool_address TEXT NOT NULL,
    pool_side TEXT NOT NULL,
    dex TEXT,
    entry_observed_price REAL NOT NULL,
    entry_fill_price REAL NOT NULL,
    entry_fee REAL NOT NULL,
    quantity REAL NOT NULL,
    cash_debit REAL NOT NULL,
    entry_time TEXT NOT NULL,
    entry_score REAL,
    entry_factors_json TEXT,
    entry_flags_json TEXT,
    tp_price REAL NOT NULL,
    sl_price REAL NOT NULL,
    max_hold_deadline TEXT NOT NULL,
    status TEXT NOT NULL,
    last_mark_price REAL,
    last_mark_time TEXT,
    exit_pending INTEGER NOT NULL DEFAULT 0,
    cash_before REAL NOT NULL,
    cash_after REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS marks (
    mark_id INTEGER PRIMARY KEY AUTOINCREMENT,
    position_id TEXT NOT NULL,
    cycle_id TEXT NOT NULL,
    ts TEXT NOT NULL,
    raw_price REAL,
    age_hours REAL,
    pending INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS exits (
    exit_id INTEGER PRIMARY KEY AUTOINCREMENT,
    position_id TEXT NOT NULL UNIQUE,
    exit_event_id TEXT NOT NULL,
    cycle_id TEXT NOT NULL,
    trigger TEXT NOT NULL,
    observed_price REAL NOT NULL,
    fill_price REAL NOT NULL,
    quantity REAL NOT NULL,
    fee REAL NOT NULL,
    proceeds REAL NOT NULL,
    net_pnl REAL NOT NULL,
    net_pnl_pct REAL NOT NULL,
    cash_before REAL NOT NULL,
    cash_after REAL NOT NULL,
    exit_time TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS cooldowns (
    mint TEXT PRIMARY KEY,
    closed_at TEXT NOT NULL,
    cycle_id TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_events_cycle ON events (cycle_id, event_seq);
CREATE INDEX IF NOT EXISTS idx_events_mint ON events (mint, event_seq);
CREATE INDEX IF NOT EXISTS idx_positions_status ON positions (status);
CREATE INDEX IF NOT EXISTS idx_positions_mint ON positions (mint);
"""


class LedgerError(Exception):
    """Base ledger error."""


class CorruptLedgerError(LedgerError):
    """Existing DB is corrupt/unreadable — trading must stop, never reset."""


class DuplicateCycleError(LedgerError):
    """cycle_id already exists — a retry must not trade twice."""


class NotInitializedError(LedgerError):
    """DB file exists but was never initialized by Ledger.init."""


# ------------------------------------------------------------------ helpers --
def _utcnow_iso():
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def _parse_time(value):
    if isinstance(value, datetime):
        return value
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
    """Finite float or None. Rejects bools, NaN, inf, non-numeric."""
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


def _is_valid_price(value):
    """A usable quote: finite number. Zero is valid (total-loss event)
    and is handled explicitly by the caller, never treated as missing."""
    return _num(value) is not None


# ------------------------------------------------------------------- ledger --
class PaperLedger:
    """SQLite-backed paper-trade ledger. Single writer (lock held by run.py).

    Use Ledger.init(path, mode) once for a fresh DB, then Ledger.open(path).
    Mutating methods are transaction-safe: each runs inside
    ``with ledger.transaction():`` (re-entrant), so the orchestrator can
    wrap a whole cycle in one transaction.
    """

    def __init__(self, db_path, conn):
        self.db_path = str(db_path)
        self.conn = conn
        self.conn.row_factory = sqlite3.Row
        self._txn_depth = 0

    # -- lifecycle ----------------------------------------------------------
    @classmethod
    def init(cls, db_path, mode="live", run_id=None, code_commit=None):
        """Explicit initialization of a NEW database. Refuses to overwrite
        an existing file — that is never an implicit fresh start."""
        db_path = str(db_path)
        if os.path.exists(db_path):
            raise LedgerError(f"refusing to init over existing DB: {db_path}")
        os.makedirs(os.path.dirname(os.path.abspath(db_path)), exist_ok=True)
        conn = sqlite3.connect(db_path)
        try:
            conn.executescript(SCHEMA)
            now = _utcnow_iso()
            run_id = run_id or f"run-{now.replace(':', '').replace('-', '')}"
            conn.execute(
                "INSERT INTO runs (run_id, started_at_utc, starting_cash_usd,"
                " mode, strategy_version, config_hash, code_commit,"
                " rules_json) VALUES (?,?,?,?,?,?,?,?)",
                (run_id, now, CONFIG["starting_cash_usd"], mode,
                 STRATEGY_VERSION, CONFIG_HASH, code_commit,
                 _canonical(CONFIG)),
            )
            conn.execute("INSERT INTO meta (key, value) VALUES (?,?)",
                         ("run_id", run_id))
            conn.execute("INSERT INTO meta (key, value) VALUES (?,?)",
                         ("strategy_version", STRATEGY_VERSION))
            conn.execute("INSERT INTO meta (key, value) VALUES (?,?)",
                         ("config_hash", CONFIG_HASH))
            conn.execute("INSERT INTO meta (key, value) VALUES (?,?)",
                         ("mode", mode))
            conn.execute(
                "INSERT INTO state (id, cash, realized_pnl) VALUES (1,?,?)",
                (CONFIG["starting_cash_usd"], 0.0),
            )
            conn.commit()
        except Exception:
            conn.close()
            try:
                os.remove(db_path)
            except OSError:
                pass
            raise
        return cls(db_path, conn)

    @classmethod
    def open(cls, db_path):
        """Open an existing DB. Raises CorruptLedgerError on any corruption
        or missing schema — never silently resets to $10,000."""
        db_path = str(db_path)
        if not os.path.exists(db_path):
            raise NotInitializedError(
                f"ledger DB does not exist (explicit init required): {db_path}")
        try:
            conn = sqlite3.connect(db_path)
            integrity = conn.execute("PRAGMA integrity_check").fetchone()[0]
            if integrity != "ok":
                raise CorruptLedgerError(
                    f"ledger DB integrity check failed: {integrity}")
            tables = {r[0] for r in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table'")}
            required = {"meta", "runs", "state", "cycles", "events",
                        "positions", "marks", "exits", "cooldowns"}
            if not required.issubset(tables):
                raise CorruptLedgerError(
                    f"ledger DB missing tables: {sorted(required - tables)}")
            row = conn.execute("SELECT cash FROM state WHERE id=1").fetchone()
            if row is None:
                raise CorruptLedgerError("ledger DB has no state row")
            # Migration: DBs created before the brief column existed gain
            # it now (no data is rewritten, no reset).
            cols = {r[1] for r in conn.execute("PRAGMA table_info(events)")}
            if "brief" not in cols:
                conn.execute("ALTER TABLE events ADD COLUMN brief TEXT")
                conn.commit()
            stored = conn.execute(
                "SELECT value FROM meta WHERE key='config_hash'").fetchone()
            if stored is None or stored[0] != CONFIG_HASH:
                raise CorruptLedgerError(
                    "ledger DB config_hash does not match frozen CONFIG "
                    "(config changed: bump strategy_version, do not reuse)")
        except CorruptLedgerError:
            try:
                conn.close()
            except Exception:
                pass
            raise
        except sqlite3.Error as exc:
            try:
                conn.close()
            except Exception:
                pass
            raise CorruptLedgerError(f"ledger DB unreadable: {exc}") from exc
        return cls(db_path, conn)

    def close(self):
        try:
            self.conn.close()
        except sqlite3.Error:
            pass

    # -- transactions -------------------------------------------------------
    @contextmanager
    def transaction(self):
        """Re-entrant transaction: outermost entry BEGINs IMMEDIATE and
        COMMITs; inner entries are no-ops; any exception rolls back."""
        if self._txn_depth == 0:
            self.conn.execute("BEGIN IMMEDIATE")
        self._txn_depth += 1
        try:
            yield
        except Exception:
            self._txn_depth -= 1
            if self._txn_depth == 0:
                self.conn.rollback()
            raise
        else:
            self._txn_depth -= 1
            if self._txn_depth == 0:
                self.conn.commit()

    # -- internal state -----------------------------------------------------
    def _cash(self):
        return float(self.conn.execute(
            "SELECT cash FROM state WHERE id=1").fetchone()[0])

    def _realized(self):
        return float(self.conn.execute(
            "SELECT realized_pnl FROM state WHERE id=1").fetchone()[0])

    def _set_cash(self, cash, realized):
        self.conn.execute(
            "UPDATE state SET cash=?, realized_pnl=? WHERE id=1",
            (cash, realized))

    def _open_positions(self):
        return [dict(r) for r in self.conn.execute(
            "SELECT * FROM positions WHERE status='open'"
            " ORDER BY entry_time ASC")]

    def _event_head(self):
        row = self.conn.execute(
            "SELECT event_hash FROM events ORDER BY event_seq DESC LIMIT 1"
        ).fetchone()
        return row[0] if row else GENESIS_PREV_HASH

    def _record_event(self, cycle_id, ts, action, *, position_id=None,
                      network=None, mint=None, cg_id=None, symbol=None,
                      pool_address=None, pool_side=None, dex=None,
                      score=None, factors=None, flags=None, eligibility=None,
                      rank=None, reasons=None, observation_ref=None,
                      brief=None):
        prev = self._event_head()
        seq = self.conn.execute(
            "SELECT COALESCE(MAX(event_seq),0)+1 FROM events").fetchone()[0]
        event_id = f"evt-{cycle_id}-{seq:06d}"
        payload = {
            "event_id": event_id, "event_seq": seq, "cycle_id": cycle_id,
            "ts": ts, "action": action, "position_id": position_id,
            "network": network, "mint": mint, "cg_id": cg_id,
            "symbol": symbol, "pool_address": pool_address,
            "pool_side": pool_side, "dex": dex, "score": score,
            "factors": factors, "flags": flags, "eligibility": eligibility,
            "rank": rank, "reasons": reasons,
            "observation_ref": observation_ref, "brief": brief,
            "config_hash": CONFIG_HASH, "previous_event_hash": prev,
        }
        event_hash = hashlib.sha256(
            _canonical(payload).encode("utf-8")).hexdigest()
        self.conn.execute(
            "INSERT INTO events (event_seq, event_id, cycle_id, ts, action,"
            " position_id, network, mint, cg_id, symbol, pool_address,"
            " pool_side, dex, score, factors_json, flags_json, eligibility,"
            " rank, reasons_json, observation_ref, brief, config_hash,"
            " previous_event_hash, event_hash)"
            " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (seq, event_id, cycle_id, ts, action, position_id, network,
             mint, cg_id, symbol, pool_address, pool_side, dex, score,
             _canonical(factors) if factors is not None else None,
             _canonical(flags) if flags is not None else None,
             eligibility, rank,
             _canonical(reasons) if reasons is not None else None,
             observation_ref, brief, CONFIG_HASH, prev, event_hash),
        )
        return {"event_id": event_id, "event_seq": seq,
                "event_hash": event_hash, "previous_event_hash": prev}

    @staticmethod
    def _safe_brief(explain_fn, decision, candidate, score):
        """Call the orchestrator-supplied explain callable, if any.
        Any failure (or no callable) yields None — a missing brief must
        never fail a trade. The ledger never imports explain.py itself."""
        if explain_fn is None:
            return None
        try:
            brief = explain_fn(decision, candidate, score)
        except Exception:
            return None
        if isinstance(brief, str) and brief.strip():
            return brief
        return None

    # -- cycles -------------------------------------------------------------
    def begin_cycle(self, cycle_id, now=None, *, snapshot_id=None,
                    snapshot_hash=None, candidates_count=None):
        """Insert the cycle row. Raises DuplicateCycleError if cycle_id was
        already run — a retry must never trade twice."""
        now = now or _utcnow_iso()
        with self.transaction():
            exists = self.conn.execute(
                "SELECT 1 FROM cycles WHERE cycle_id=?", (cycle_id,)
            ).fetchone()
            if exists:
                raise DuplicateCycleError(
                    f"cycle_id {cycle_id} already exists — refusing re-run")
            self.conn.execute(
                "INSERT INTO cycles (cycle_id, started_at, status,"
                " snapshot_id, snapshot_hash, candidates_count)"
                " VALUES (?,?,?,?,?,?)",
                (cycle_id, now, "started", snapshot_id, snapshot_hash,
                 candidates_count),
            )

    def finish_cycle(self, cycle_id, status, now=None, *,
                     holdings_refresh=None, degraded_reason=None,
                     scored_count=None, opened_count=None, closed_count=None):
        now = now or _utcnow_iso()
        with self.transaction():
            self.conn.execute(
                "UPDATE cycles SET finished_at=?, status=?,"
                " holdings_refresh=?, degraded_reason=?, scored_count=?,"
                " opened_count=?, closed_count=?, event_head=?"
                " WHERE cycle_id=?",
                (now, status, holdings_refresh, degraded_reason,
                 scored_count, opened_count, closed_count,
                 self._event_head(), cycle_id),
            )

    def get_cycle(self, cycle_id):
        row = self.conn.execute(
            "SELECT * FROM cycles WHERE cycle_id=?", (cycle_id,)).fetchone()
        return dict(row) if row else None

    # -- entry gate ---------------------------------------------------------
    def _gate(self, cand, score_result, now_dt):
        """Hard entry gate (review sec. 2, v1 conservative policy).
        Returns (ok: bool, reason_code: str, reasons: [str]).
        Checks raw candidate fields, not only scorer flags, so the gate
        holds whichever scoring module is plugged in."""
        reasons = []
        mint = cand.get("mint")
        if cand.get("network") != "solana" or not mint:
            return False, "identity_unverified", [
                "identity not a verified Solana mint"]
        if not cand.get("identity_verified"):
            return False, "identity_unverified", [
                "identity_verified is not true"]
        if not cand.get("pool_address") or cand.get("pool_side") != "base":
            return False, "identity_unverified", [
                "no verified base-token pool (pool_address/pool_side)"]
        price = _num(cand.get("pool_price_usd"))
        if price is None or price <= 0:
            return False, "no_valid_price", [
                "no valid finite positive pool price for entry"]
        liq = _num(cand.get("liquidity_usd"))
        if liq is None:
            return False, "liquidity_unknown", [
                "liquidity_usd is null/unknown — entry BLOCKED"]
        if liq < CONFIG["min_liquidity_usd"]:
            return False, "thin_liquidity", [
                f"liquidity ${liq:,.0f} < ${CONFIG['min_liquidity_usd']:,.0f}"]
        if CONFIG["entry_size_usd"] / liq > 0.002:
            return False, "thin_liquidity", [
                "entry size > 0.2% of pool reserves"]
        mcap = _num(cand.get("mcap"))
        if mcap is None:
            return False, "cap_unknown", [
                "mcap unknown — cannot satisfy cap eligibility"]
        if mcap <= 0:
            return False, "cap_out_of_range", ["mcap <= 0"]
        fdv = _num(cand.get("fdv"))
        if fdv is None or fdv <= 0:
            return False, "fdv_unknown", ["fdv unknown — v1 blocks entry"]
        if mcap > 0 and fdv / mcap > 5.0:
            return False, "fdv_mcap_mismatch", [
                f"fdv/mcap {fdv / mcap:.2f} > 5"]
        if mcap > 0 and fdv / mcap < 0.9:
            return False, "fdv_mcap_inconsistent", [
                f"fdv/mcap {fdv / mcap:.2f} < 0.9"]
        vol = _num(cand.get("volume_24h"))
        if vol is None or vol <= 0:
            return False, "no_volume", ["volume_24h missing or zero"]
        if vol / mcap > 3.0:
            return False, "turnover_outlier", [
                f"volume/mcap {vol / mcap:.2f} > 3 (turnover outlier)"]
        r24 = _num(cand.get("price_change_24h"))
        h1 = _num(cand.get("price_change_1h"))
        if r24 is not None and abs(r24) >= 100:
            return False, "extreme_volatility", [
                f"|24h change| {abs(r24):.1f}% >= 100%"]
        if h1 is not None and abs(h1) >= 20:
            return False, "extreme_volatility", [
                f"|1h change| {abs(h1):.1f}% >= 20%"]
        high = _num(cand.get("high_24h"))
        low = _num(cand.get("low_24h"))
        if (high is not None and low is not None and low > 0
                and high >= low):
            if 100.0 * (high / low - 1.0) >= 100.0:
                return False, "extreme_volatility", [
                    "24h high/low range >= 100%"]
        fetched = _parse_time(cand.get("fetched_at"))
        if fetched is None:
            return False, "stale_quote", ["fetched_at missing/unparseable"]
        if (now_dt - fetched).total_seconds() > CONFIG["pool_quote_max_age_s"]:
            return False, "stale_quote", [
                f"pool quote age {(now_dt - fetched).total_seconds():.0f}s"
                f" > {CONFIG['pool_quote_max_age_s']}s"]
        last_upd = _parse_time(cand.get("last_updated"))
        if last_upd is None:
            # Mirrors scoring.py v1 (quote_stale): a verified token with a
            # price but no upstream timestamp cannot prove quote freshness.
            if cand.get("identity_verified") and (
                    _num(cand.get("cg_price_usd")) is not None
                    or _num(cand.get("pool_price_usd")) is not None):
                return False, "stale_quote", [
                    "last_updated missing — quote freshness unprovable"]
        elif ((now_dt - last_upd).total_seconds()
                > CONFIG["market_last_updated_max_age_s"]):
            return False, "stale_quote", [
                "market last_updated age >"
                f" {CONFIG['market_last_updated_max_age_s']}s"]
        return True, "eligible", reasons

    # -- entries ------------------------------------------------------------
    def open_position(self, cand, score_result, cycle_id, now=None, *,
                      rank=None, observation_ref=None, explain_fn=None):
        """Try to open a $100 paper position for one v2 candidate.

        Returns (position_dict|None, reason_str). Records a BUY event on
        success, a SKIP event on any rejection. When explain_fn is given
        (explain.decision callable from the orchestrator), the event's
        `brief` field carries the decision brief for the action actually
        taken (BUY, or SKIP with the rejection code). Must be called
        inside the cycle transaction (or it opens its own)."""
        now_dt = _parse_time(now) or datetime.now(timezone.utc)
        now = now_dt.isoformat().replace("+00:00", "Z")
        cand = dict(cand or {})
        score_result = dict(score_result or {})
        score = _num(score_result.get("score"))
        mint = cand.get("mint")
        symbol = cand.get("symbol") or mint or "?"
        flags = list(score_result.get("flags") or [])
        factors = score_result.get("factors")
        reasons = list(score_result.get("reasons") or [])
        base = dict(network=cand.get("network"), mint=mint,
                    cg_id=cand.get("cg_id"), symbol=symbol,
                    pool_address=cand.get("pool_address"),
                    pool_side=cand.get("pool_side"), dex=cand.get("dex"))

        def _skip(code, extra):
            all_reasons = [f"skip: {code}"] + list(extra) + reasons
            brief = self._safe_brief(
                explain_fn,
                {"action": "SKIP", "mint": mint, "symbol": symbol,
                 "reason": code},
                cand, score_result)
            self._record_event(cycle_id, now, "SKIP", score=score,
                               factors=factors, flags=flags, eligibility=code,
                               rank=rank, reasons=all_reasons,
                               observation_ref=observation_ref, brief=brief,
                               **base)
            return None, f"rejected {symbol}: {code}"

        with self.transaction():
            if score is None:
                return _skip("no_score", ["no score"])
            if score < CONFIG["min_score"]:
                return _skip("below_min_score",
                             [f"score {score:.2f} < {CONFIG['min_score']:.0f}"])
            # Honor the scorer's own v1 eligibility verdict (defense in
            # depth: every scorer flag blocks entry). Absent "eligible"
            # (synthetic/legacy score results) -> rely on the raw checks.
            if score_result.get("eligible") is False:
                blocking = [f for f in flags if f in _BLOCKING_FLAGS]
                code = blocking[0] if blocking else "scorer_ineligible"
                return _skip(code, [f"scorer flags entry ineligible: "
                                    f"{', '.join(flags) or code}"])
            ok, code, gate_reasons = self._gate(cand, score_result, now_dt)
            if not ok:
                return _skip(code, gate_reasons)
            if any(p["mint"] == mint for p in self._open_positions()):
                return _skip("already_open", ["position already open"])
            if len(self._open_positions()) >= CONFIG["max_open_positions"]:
                return _skip("max_open_positions",
                             [f"{CONFIG['max_open_positions']} open already"])
            n_new = self.conn.execute(
                "SELECT COUNT(*) FROM events WHERE cycle_id=? AND action='BUY'",
                (cycle_id,)).fetchone()[0]
            if n_new >= CONFIG["max_new_per_cycle"]:
                return _skip("max_new_per_cycle",
                             [f"{CONFIG['max_new_per_cycle']} new this cycle"])
            cool = self.conn.execute(
                "SELECT closed_at FROM cooldowns WHERE mint=?", (mint,)
            ).fetchone()
            if cool:
                closed_dt = _parse_time(cool[0])
                if closed_dt and (now_dt - closed_dt).total_seconds() < (
                        CONFIG["cooldown_hours"] * 3600):
                    return _skip("cooldown", [
                        f"closed {(now_dt - closed_dt).total_seconds() / 3600:.1f}h"
                        " ago; 24h cooldown"])
            cash_before = self._cash()
            size = CONFIG["entry_size_usd"]
            if cash_before < size:
                return _skip("insufficient_cash",
                             [f"cash ${cash_before:,.2f} < ${size:,.2f}"])
            price = _num(cand.get("pool_price_usd"))
            fill = price * (1.0 + CONFIG["slippage_pct"])
            fee = size * CONFIG["fee_pct"]
            qty = (size - fee) / fill
            cash_after = cash_before - size
            position_id = f"pos-{cycle_id}-{mint}"
            entry_dt = now_dt
            self.conn.execute(
                "INSERT INTO positions (position_id, entry_event_id,"
                " cycle_id, network, mint, cg_id, symbol, name,"
                " pool_address, pool_side, dex, entry_observed_price,"
                " entry_fill_price, entry_fee, quantity, cash_debit,"
                " entry_time, entry_score, entry_factors_json,"
                " entry_flags_json, tp_price, sl_price, max_hold_deadline,"
                " status, last_mark_price, last_mark_time, exit_pending,"
                " cash_before, cash_after)"
                " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (position_id, "", cycle_id, cand.get("network"), mint,
                 cand.get("cg_id"), symbol, cand.get("name"),
                 cand.get("pool_address"), cand.get("pool_side"),
                 cand.get("dex"), price, fill, fee, qty, size,
                 now, score,
                 _canonical(factors) if factors is not None else None,
                 _canonical(flags),
                 price * CONFIG["take_profit_mult"],
                 price * CONFIG["stop_loss_mult"],
                 (entry_dt + timedelta(
                     hours=CONFIG["max_hold_hours"])).isoformat().replace(
                         "+00:00", "Z"),
                 "open", price, now, 0, cash_before, cash_after),
            )
            ev = self._record_event(
                cycle_id, now, "BUY", position_id=position_id, score=score,
                factors=factors, flags=flags, eligibility="eligible",
                rank=rank, reasons=reasons, observation_ref=observation_ref,
                brief=self._safe_brief(
                    explain_fn,
                    {"action": "BUY", "mint": mint, "symbol": symbol},
                    cand, score_result),
                **base)
            self.conn.execute(
                "UPDATE positions SET entry_event_id=? WHERE position_id=?",
                (ev["event_id"], position_id))
            self._set_cash(cash_after, self._realized())
        position = dict(self.conn.execute(
            "SELECT * FROM positions WHERE position_id=?",
            (position_id,)).fetchone())
        return position, f"opened {symbol} @ ${price} fill ${fill:.6f} qty {qty:.6f}"

    def record_skip(self, cand, score_result, cycle_id, code, extra_reasons,
                    now=None, *, rank=None, observation_ref=None,
                    explain_fn=None):
        """SKIP event for a candidate not opened (below score, rank limit,
        degraded observation, ...). When explain_fn is given, the event's
        `brief` field carries the decision brief."""
        now_dt = _parse_time(now) or datetime.now(timezone.utc)
        now = now_dt.isoformat().replace("+00:00", "Z")
        cand = dict(cand or {})
        score_result = dict(score_result or {})
        with self.transaction():
            self._record_event(
                cycle_id, now, "SKIP",
                score=_num(score_result.get("score")),
                factors=score_result.get("factors"),
                flags=list(score_result.get("flags") or []),
                eligibility=code, rank=rank,
                reasons=[f"skip: {code}"] + list(extra_reasons or [])
                        + list(score_result.get("reasons") or []),
                observation_ref=observation_ref,
                brief=self._safe_brief(
                    explain_fn,
                    {"action": "SKIP", "mint": cand.get("mint"),
                     "symbol": cand.get("symbol"), "reason": code},
                    cand, score_result),
                network=cand.get("network"), mint=cand.get("mint"),
                cg_id=cand.get("cg_id"), symbol=cand.get("symbol"),
                pool_address=cand.get("pool_address"),
                pool_side=cand.get("pool_side"), dex=cand.get("dex"))

    # -- exits / marks ------------------------------------------------------
    def evaluate_exits(self, observations, cycle_id, now=None):
        """Refresh open positions against fresh held-pool observations.

        observations: {mint: {"price": float|None, "valid": bool,
        "fetched_at": str|None, "source": str}} — price 0.0 with valid=True
        is an explicit total-loss event; price None / valid False means no
        usable quote. Returns {"closed": [...], "pending": [...],
        "held": [...]} (trade dicts)."""
        now_dt = _parse_time(now) or datetime.now(timezone.utc)
        now = now_dt.isoformat().replace("+00:00", "Z")
        observations = observations or {}
        closed, pending, held = [], [], []
        with self.transaction():
            for pos in self._open_positions():
                mint = pos["mint"]
                obs = observations.get(mint) or {}
                raw = obs.get("price")
                valid = bool(obs.get("valid")) and _is_valid_price(raw)
                price = _num(raw) if valid else None
                entry_dt = _parse_time(pos["entry_time"])
                age_h = ((now_dt - entry_dt).total_seconds() / 3600.0
                         if entry_dt else 0.0)
                base = dict(network=pos["network"], mint=mint,
                            cg_id=pos["cg_id"], symbol=pos["symbol"],
                            pool_address=pos["pool_address"],
                            pool_side=pos["pool_side"], dex=pos["dex"])
                obs_ref = obs.get("source") or obs.get("observation_ref")
                if not valid:
                    self.conn.execute(
                        "INSERT INTO marks (position_id, cycle_id, ts,"
                        " raw_price, age_hours, pending) VALUES (?,?,?,?,?,?)",
                        (pos["position_id"], cycle_id, now, None, age_h,
                         1 if age_h >= CONFIG["max_hold_hours"] else 0))
                    if age_h >= CONFIG["max_hold_hours"]:
                        # Exit is due but there is no valid quote: pending,
                        # never a fabricated fill.
                        self.conn.execute(
                            "UPDATE positions SET exit_pending=1"
                            " WHERE position_id=?", (pos["position_id"],))
                        self._record_event(
                            cycle_id, now, "EXIT_PENDING",
                            position_id=pos["position_id"],
                            score=pos["entry_score"], eligibility="exit_due",
                            reasons=[f"exit due (age {age_h:.1f}h >= "
                                     f"{CONFIG['max_hold_hours']:.0f}h) but no"
                                     " valid quote — holding last mark"],
                            observation_ref=obs_ref, **base)
                        pending.append(dict(pos))
                    else:
                        self._record_event(
                            cycle_id, now, "HOLD",
                            position_id=pos["position_id"],
                            score=pos["entry_score"], eligibility="held",
                            reasons=["no valid quote this cycle; holding"],
                            observation_ref=obs_ref, **base)
                        held.append(dict(pos))
                    continue
                # Valid quote (zero included).
                self.conn.execute(
                    "UPDATE positions SET last_mark_price=?, last_mark_time=?,"
                    " exit_pending=0 WHERE position_id=?",
                    (price, now, pos["position_id"]))
                self.conn.execute(
                    "INSERT INTO marks (position_id, cycle_id, ts, raw_price,"
                    " age_hours, pending) VALUES (?,?,?,?,?,?)",
                    (pos["position_id"], cycle_id, now, price, age_h, 0))
                entry_obs = pos["entry_observed_price"]
                if price == 0.0:
                    trigger = "total_loss"
                elif price >= entry_obs * CONFIG["take_profit_mult"]:
                    trigger = "take_profit"
                elif price <= entry_obs * CONFIG["stop_loss_mult"]:
                    trigger = "stop_loss"
                elif age_h >= CONFIG["max_hold_hours"]:
                    trigger = "max_hold"
                else:
                    self._record_event(
                        cycle_id, now, "HOLD",
                        position_id=pos["position_id"],
                        score=pos["entry_score"], eligibility="held",
                        reasons=[f"holding: price ${price} vs entry"
                                 f" ${entry_obs}, age {age_h:.1f}h"],
                        observation_ref=obs_ref, **base)
                    held.append(dict(pos))
                    continue
                trade = self._close_position(pos, price, trigger, cycle_id,
                                             now_dt, now, obs_ref)
                closed.append(trade)
        return {"closed": closed, "pending": pending, "held": held}

    def _close_position(self, pos, observed_price, trigger, cycle_id,
                        now_dt, now, obs_ref):
        qty = pos["quantity"]
        fill = observed_price * (1.0 - CONFIG["slippage_pct"])
        proceeds = qty * fill * (1.0 - CONFIG["fee_pct"])
        fee = qty * fill * CONFIG["fee_pct"]
        net = proceeds - CONFIG["entry_size_usd"]
        net_pct = (net / CONFIG["entry_size_usd"]) * 100.0
        cash_before = self._cash()
        cash_after = cash_before + proceeds
        realized = self._realized() + net
        ev = self._record_event(
            cycle_id, now, "SELL", position_id=pos["position_id"],
            score=pos["entry_score"], eligibility="closed",
            reasons=[f"exit: {trigger} observed ${observed_price}"
                     f" fill ${fill:.6f} net ${net:+.2f} ({net_pct:+.2f}%)"],
            observation_ref=obs_ref, network=pos["network"], mint=pos["mint"],
            cg_id=pos["cg_id"], symbol=pos["symbol"],
            pool_address=pos["pool_address"], pool_side=pos["pool_side"],
            dex=pos["dex"])
        self.conn.execute(
            "INSERT INTO exits (position_id, exit_event_id, cycle_id,"
            " trigger, observed_price, fill_price, quantity, fee, proceeds,"
            " net_pnl, net_pnl_pct, cash_before, cash_after, exit_time)"
            " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (pos["position_id"], ev["event_id"], cycle_id, trigger,
             observed_price, fill, qty, fee, proceeds, net, net_pct,
             cash_before, cash_after, now))
        self.conn.execute(
            "UPDATE positions SET status='closed' WHERE position_id=?",
            (pos["position_id"],))
        self.conn.execute(
            "INSERT OR REPLACE INTO cooldowns (mint, closed_at, cycle_id)"
            " VALUES (?,?,?)", (pos["mint"], now, cycle_id))
        self._set_cash(cash_after, realized)
        trade = dict(pos)
        trade.update({
            "exit_event_id": ev["event_id"], "trigger": trigger,
            "exit_reason": trigger, "observed_price": observed_price,
            "exit_price": fill, "fill_price": fill, "fee": fee,
            "proceeds": proceeds, "net_pnl": net, "pnl_usd": net,
            "net_pnl_pct": net_pct, "pnl_pct": net_pct,
            "cash_before": cash_before, "cash_after": cash_after,
            "exit_time": now,
        })
        return trade

    # -- reporting ----------------------------------------------------------
    def pnl_summary(self):
        cash = self._cash()
        realized = self._realized()
        open_pos = self._open_positions()
        unrealized = 0.0
        positions_value = 0.0
        for pos in open_pos:
            mark = pos["last_mark_price"]
            if mark is None:
                mark = pos["entry_observed_price"]
            positions_value += pos["quantity"] * mark
            unrealized += pos["quantity"] * mark - CONFIG["entry_size_usd"]
        trades = [dict(r) for r in self.conn.execute(
            "SELECT * FROM exits ORDER BY exit_id ASC")]
        wins = sum(1 for t in trades if t["net_pnl"] > 0)
        losses = sum(1 for t in trades if t["net_pnl"] < 0)
        return {
            "cash": cash,
            "equity": cash + positions_value,
            "positions_value": positions_value,
            "realized_pnl": realized,
            "unrealized_pnl": unrealized,
            "open_positions": len(open_pos),
            "trades": len(trades),
            "wins": wins,
            "losses": losses,
            "win_rate": (wins / len(trades)) if trades else None,
            "event_head": self._event_head(),
            "strategy_version": STRATEGY_VERSION,
            "config_hash": CONFIG_HASH,
        }

    def verify_chain(self):
        """Replay the hash chain. Returns (ok, first_bad_seq|None)."""
        prev = GENESIS_PREV_HASH
        rows = self.conn.execute(
            "SELECT * FROM events ORDER BY event_seq ASC").fetchall()
        for r in rows:
            payload = {
                "event_id": r["event_id"], "event_seq": r["event_seq"],
                "cycle_id": r["cycle_id"], "ts": r["ts"],
                "action": r["action"], "position_id": r["position_id"],
                "network": r["network"], "mint": r["mint"],
                "cg_id": r["cg_id"], "symbol": r["symbol"],
                "pool_address": r["pool_address"],
                "pool_side": r["pool_side"], "dex": r["dex"],
                "score": r["score"],
                "factors": json.loads(r["factors_json"])
                if r["factors_json"] else None,
                "flags": json.loads(r["flags_json"])
                if r["flags_json"] else None,
                "eligibility": r["eligibility"], "rank": r["rank"],
                "reasons": json.loads(r["reasons_json"])
                if r["reasons_json"] else None,
                "observation_ref": r["observation_ref"],
                "brief": r["brief"],
                "config_hash": r["config_hash"],
                "previous_event_hash": r["previous_event_hash"],
            }
            if r["previous_event_hash"] != prev:
                return False, r["event_seq"]
            expect = hashlib.sha256(
                _canonical(payload).encode("utf-8")).hexdigest()
            if expect != r["event_hash"]:
                return False, r["event_seq"]
            prev = r["event_hash"]
        return True, None

    def replay_check(self):
        """Recompute cash/equity/realized from events+positions+exits.
        Returns dict of computed vs stored values."""
        cash = CONFIG["starting_cash_usd"]
        realized = 0.0
        for r in self.conn.execute(
                "SELECT * FROM exits ORDER BY exit_id ASC"):
            realized += r["net_pnl"]
            cash += r["proceeds"]
        n_open = self.conn.execute(
            "SELECT COUNT(*) FROM positions WHERE status='open'").fetchone()[0]
        cash -= CONFIG["entry_size_usd"] * n_open
        # Closed positions also debited $100 at entry; exits already added
        # proceeds, so subtract the entry debit for every closed position.
        n_closed = self.conn.execute(
            "SELECT COUNT(*) FROM positions WHERE status='closed'"
        ).fetchone()[0]
        cash -= CONFIG["entry_size_usd"] * n_closed
        positions_value = 0.0
        for pos in self._open_positions():
            mark = pos["last_mark_price"]
            if mark is None:
                mark = pos["entry_observed_price"]
            positions_value += pos["quantity"] * mark
        return {
            "replayed_cash": cash,
            "stored_cash": self._cash(),
            "replayed_realized": realized,
            "stored_realized": self._realized(),
            "replayed_equity": cash + positions_value,
            "open_positions": n_open,
            "closed_positions": n_closed,
        }

    def export_dashboard_json(self, cycle_id):
        """Dashboard export (state/ledger-export.json), version 1.

        Derived view of the COMMITTED ledger state — the SQLite DB stays
        the source of truth. Exact schema per the orchestrator contract:
        version/cycle_id/cash/positions/trades/realized_pnl/
        unrealized_pnl/win_rate/event_head. unrealized_pnl per position
        is quantity*last_valid_mark - $100 entry cost (mark falls back
        to the entry observed price when no mark exists yet)."""
        summary = self.pnl_summary()
        positions = []
        for pos in self._open_positions():
            mark = pos["last_mark_price"]
            ref = mark if mark is not None else pos["entry_observed_price"]
            positions.append({
                "position_id": pos["position_id"],
                "mint": pos["mint"],
                "cg_id": pos["cg_id"],
                "symbol": pos["symbol"],
                "pool_address": pos["pool_address"],
                "pool_side": pos["pool_side"],
                "dex": pos["dex"],
                "entry_price": pos["entry_observed_price"],
                "entry_fill_price": pos["entry_fill_price"],
                "quantity": pos["quantity"],
                "size_usd": CONFIG["entry_size_usd"],
                "score": pos["entry_score"],
                "opened_at": pos["entry_time"],
                "last_mark_price": pos["last_mark_price"],
                "last_mark_at": pos["last_mark_time"],
                "unrealized_pnl": pos["quantity"] * ref
                - CONFIG["entry_size_usd"],
                "tp_price": pos["tp_price"],
                "sl_price": pos["sl_price"],
                "max_hold_at": pos["max_hold_deadline"],
            })
        trades = []
        for r in self.conn.execute(
                "SELECT e.*, p.symbol AS symbol, p.entry_observed_price"
                " AS entry_price, p.mint AS mint FROM exits e"
                " JOIN positions p ON p.position_id=e.position_id"
                " ORDER BY e.exit_id ASC"):
            trades.append({
                "position_id": r["position_id"],
                "mint": r["mint"],
                "symbol": r["symbol"],
                "exit_reason": r["trigger"],
                "entry_price": r["entry_price"],
                "exit_price": r["fill_price"],
                "quantity": r["quantity"],
                "proceeds": r["proceeds"],
                "net_pnl": r["net_pnl"],
                "closed_at": r["exit_time"],
            })
        return {
            "version": 1,
            "cycle_id": cycle_id,
            "cash": summary["cash"],
            "positions": positions,
            "trades": trades,
            "realized_pnl": summary["realized_pnl"],
            "unrealized_pnl": summary["unrealized_pnl"],
            "win_rate": summary["win_rate"],
            "event_head": summary["event_head"],
        }

    # -- dashboard-compatible export (derived view, NOT the source of truth)
    def export_ledger_json(self, cycle_id=None):
        positions = []
        for pos in self._open_positions():
            positions.append({
                "token_id": pos["mint"], "id": pos["mint"],
                "symbol": pos["symbol"], "name": pos["name"],
                "entry_price": pos["entry_observed_price"],
                "entry_time": pos["entry_time"],
                "size_usd": CONFIG["entry_size_usd"],
                "quantity": pos["quantity"],
                "score": pos["entry_score"],
                "flags": json.loads(pos["entry_flags_json"] or "[]"),
                "last_price": pos["last_mark_price"],
                "pool_address": pos["pool_address"],
                "pool_side": pos["pool_side"], "dex": pos["dex"],
            })
        trades = []
        for r in self.conn.execute(
                "SELECT e.*, p.symbol AS symbol, p.entry_observed_price"
                " AS entry_price, p.mint AS mint FROM exits e"
                " JOIN positions p ON p.position_id=e.position_id"
                " ORDER BY e.exit_id ASC"):
            trades.append({
                "token_id": r["mint"], "id": r["mint"],
                "symbol": r["symbol"], "entry_price": r["entry_price"],
                "exit_price": r["fill_price"],
                "exit_time": r["exit_time"],
                "exit_reason": r["trigger"],
                "pnl_pct": r["net_pnl_pct"], "pnl_usd": r["net_pnl"],
            })
        summary = self.pnl_summary()
        return {
            "cash": summary["cash"],
            "starting_cash": CONFIG["starting_cash_usd"],
            "realized_pnl": summary["realized_pnl"],
            "positions": positions,
            "trades": trades,
            "cycle_id": cycle_id,
            "event_head": summary["event_head"],
            "strategy_version": STRATEGY_VERSION,
            "config_hash": CONFIG_HASH,
            "ledger_backend": "sqlite",
            "ledger_db": os.path.basename(self.db_path),
        }

    def export_decisions_jsonl(self, limit=None):
        q = ("SELECT * FROM events ORDER BY event_seq ASC"
             + (" LIMIT ?" if limit else ""))
        args = (limit,) if limit else ()
        out = []
        for r in self.conn.execute(q, args):
            out.append({
                "timestamp": r["ts"],
                "event_id": r["event_id"],
                "cycle_id": r["cycle_id"],
                "token_id": r["mint"],
                "symbol": r["symbol"],
                "action": r["action"],
                "score": r["score"],
                "reasons": json.loads(r["reasons_json"] or "[]"),
                "brief": r["brief"],
            })
        return out
