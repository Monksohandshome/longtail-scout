"""Longtail Scout — static dashboard renderer (v2).

Reads the agent's state files (snapshot.json v1 envelope, scored-v1.json
v2 envelope, ledger-export.json, decisions.jsonl) and renders one
self-contained HTML file. No external resources, no JavaScript
libraries, no network access: the output opens offline in any browser.

Live mode has NO fixture fallback: if snapshot.json is missing or
invalid the Top Picks section shows "no data yet" instead of falling
back to an old snapshot-*.json file, and if ledger-export.json is
missing the P&L / positions sections show "no data yet" instead of
falling back to the old ledger.json. Fixture data must never appear
in a live render.

Usage:
    python3 dashboard.py            # render state/ -> dashboard.html
    python3 dashboard.py STATE_DIR OUT_PATH
"""

import html
import json
import sys
from datetime import datetime, timezone
from pathlib import Path

DEFAULT_STATE_DIR = Path(__file__).resolve().parent / "state"
DEFAULT_OUT_PATH = Path(__file__).resolve().parent / "dashboard.html"

CSS = """
body{font-family:system-ui,-apple-system,Segoe UI,Roboto,Arial,sans-serif;
margin:0 auto;max-width:1100px;padding:24px;color:#1a1a2e;background:#f7f7fa}
header{border-bottom:3px solid #14b8a6;padding-bottom:12px;margin-bottom:20px}
h1{margin:0;font-size:30px}h1 span{color:#14b8a6}
h2{margin-top:28px;border-bottom:1px solid #ddd;padding-bottom:4px}
p.sub{color:#555;margin:6px 0 0}.meta{color:#777;font-size:13px}
.cards{display:flex;flex-wrap:wrap;gap:12px;margin:16px 0}
.card{background:#fff;border:1px solid #e2e2ea;border-radius:10px;
padding:14px 18px;min-width:150px;flex:1}
.card .label{font-size:12px;text-transform:uppercase;letter-spacing:.05em;color:#777}
.card .value{font-size:24px;font-weight:700;margin-top:4px}
.pos{color:#15803d}.neg{color:#b91c1c}
table{width:100%;border-collapse:collapse;background:#fff;font-size:14px}
th,td{padding:8px 10px;border-bottom:1px solid #eee;text-align:left;vertical-align:top}
th{background:#1a1a2e;color:#fff}tr:nth-child(even) td{background:#fafafc}
.num{text-align:right;font-variant-numeric:tabular-nums}
.score{display:inline-block;min-width:38px;text-align:center;font-weight:700;
border-radius:6px;padding:2px 6px;color:#fff}
.score-high{background:#15803d}.score-mid{background:#ca8a04}.score-low{background:#b91c1c}
.flag{display:inline-block;background:#fef3c7;border:1px solid #f59e0b;border-radius:6px;
padding:1px 6px;margin:1px 2px 1px 0;font-size:12px}
.badge{display:inline-block;border-radius:6px;padding:2px 8px;font-weight:700;font-size:12px;color:#fff}
.badge-BUY{background:#15803d}.badge-SELL{background:#b91c1c}
.badge-SKIP{background:#6b7280}.badge-HOLD{background:#ca8a04}
.id-verified{display:inline-block;background:#dcfce7;border:1px solid #15803d;
color:#15803d;border-radius:6px;padding:1px 6px;font-size:12px;font-weight:700;white-space:nowrap}
.id-watch{display:inline-block;background:#f3f4f6;border:1px solid #9ca3af;
color:#6b7280;border-radius:6px;padding:1px 6px;font-size:12px;font-weight:700;white-space:nowrap}
.price-src{display:inline-block;background:#eef2ff;border:1px solid #818cf8;
color:#4338ca;border-radius:4px;padding:0 4px;margin-left:4px;font-size:11px;font-weight:700}
.mono{font-family:ui-monospace,SFMono-Regular,Menlo,Consolas,monospace;font-size:12px;word-break:break-all}
.empty{color:#777;font-style:italic;padding:12px;background:#fff;border:1px dashed #ccc;border-radius:8px}
footer{margin-top:32px;color:#777;font-size:13px;border-top:1px solid #ddd;padding-top:12px}
code{background:#eee;padding:1px 5px;border-radius:4px}
"""


def _load_json(path):
    """Return parsed JSON, or None when the file is missing/unreadable."""
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except (OSError, json.JSONDecodeError):
        return None


def _envelope_candidates(data):
    """Extract (meta, candidates) from a versioned envelope.

    Accepts the dict envelope {"version": N, ..., "candidates": [...]}
    and, defensively, a bare list (treated as an unversioned candidate
    list with no meta). Anything else yields ([], {}).
    """
    if isinstance(data, list):
        return {}, [c for c in data if isinstance(c, dict)]
    if isinstance(data, dict):
        cands = data.get("candidates")
        if isinstance(cands, list):
            meta = {k: v for k, v in data.items() if k != "candidates"}
            return meta, [c for c in cands if isinstance(c, dict)]
    return {}, []


def _load_snapshot(state_dir):
    """Load state/snapshot.json (v1 envelope) ONLY.

    No fallback to snapshot-*.json: those files are old fixture
    generations and must never appear in a live render. A missing or
    invalid snapshot.json means "no data yet".
    """
    data = _load_json(state_dir / "snapshot.json")
    if data is None:
        return {}, []
    return _envelope_candidates(data)


def _load_scored(state_dir):
    """Load state/scored-v1.json (v2 envelope) ONLY.

    The old scored.json holds fixture results from the first worker
    runs and is deliberately NOT read as a fallback.
    """
    data = _load_json(state_dir / "scored-v1.json")
    if data is None:
        return {}, []
    return _envelope_candidates(data)


def _load_ledger(state_dir):
    """Load state/ledger-export.json (written by the orchestrator) ONLY.

    Returns the export dict, or None when the file is missing/invalid.
    The old state/ledger.json holds fixture data and is deliberately
    NOT read as a fallback.
    """
    data = _load_json(state_dir / "ledger-export.json")
    return data if isinstance(data, dict) else None


def _load_jsonl(path, limit=20):
    """Return the last `limit` objects of a JSONL file, newest first."""
    rows = []
    try:
        with open(path, encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    rows.append(json.loads(line))
                except json.JSONDecodeError:
                    continue
    except OSError:
        return []
    return rows[-limit:][::-1]


def _num(value, default=0.0):
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


def _fmt_money(value, decimals=2):
    return f"${_num(value):,.{decimals}f}"


def _fmt_num(value, decimals=2):
    return f"{_num(value):,.{decimals}f}"


def _fmt_pct(value, decimals=2):
    return f"{_num(value):+,.{decimals}f}%"


def _fmt_price(value):
    v = _num(value)
    if v == 0:
        return "$0.00"
    if abs(v) < 0.01:
        return f"${v:,.6f}"
    if abs(v) < 1:
        return f"${v:,.4f}"
    return f"${v:,.2f}"


def _esc(value):
    return html.escape("" if value is None else str(value))


def _score_class(score):
    if score >= 80:
        return "score-high"
    if score >= 60:
        return "score-mid"
    return "score-low"


def _pnl_class(value):
    return "pos" if _num(value) >= 0 else "neg"


def _age(opened_at, now):
    """Human-readable age of an open position, e.g. '1h 5m' or '2d 3h'."""
    if not opened_at:
        return "—"
    try:
        opened = datetime.fromisoformat(str(opened_at).replace("Z", "+00:00"))
    except ValueError:
        return _esc(opened_at)
    if opened.tzinfo is None:
        opened = opened.replace(tzinfo=timezone.utc)
    delta = now - opened
    seconds = max(0, int(delta.total_seconds()))
    days, rem = divmod(seconds, 86400)
    hours, rem = divmod(rem, 3600)
    minutes = rem // 60
    if days:
        return f"{days}d {hours}h"
    if hours:
        return f"{hours}h {minutes}m"
    return f"{minutes}m"


def render(state_dir, out_path):
    """Render the dashboard HTML from state files into out_path.

    Missing state files are tolerated: the affected section shows
    "no data yet" instead of failing — and never falls back to
    fixture files.
    """
    state_dir = Path(state_dir)
    out_path = Path(out_path)
    now = datetime.now(timezone.utc)

    snap_meta, snapshot = _load_snapshot(state_dir)
    scored_meta, scored = _load_scored(state_dir)
    ledger = _load_ledger(state_dir)
    decisions = _load_jsonl(state_dir / "decisions.jsonl", limit=20)

    # --- snapshot lookup for Top Picks (join scored -> snapshot) ---------
    # Canonical identity is (network="solana", mint); markets-only rows
    # have no mint, so fall back to the CoinGecko id as a secondary key.
    snap_by_mint = {}
    snap_by_cg = {}
    for item in snapshot:
        if not isinstance(item, dict):
            continue
        if item.get("mint"):
            snap_by_mint[str(item["mint"])] = item
        if item.get("cg_id"):
            snap_by_cg[str(item["cg_id"])] = item

    # --- drop stale-generation decisions ----------------------------------
    # decisions.jsonl is append-only across runs; entries about tokens
    # that are absent from the CURRENT snapshot/scored universe belong
    # to an older generation (e.g. the pre-v2 fixture run) and must not
    # be mixed into a live render (review finding: "Dashboard and alerts
    # can mix generations"). A decision is current when its token id
    # (CoinGecko slug / mint) or its symbol matches the current universe.
    known_ids = set(snap_by_cg) | set(snap_by_mint)
    known_ids |= {str(c["cg_id"]) for c in scored if c.get("cg_id")}
    known_ids |= {str(c["mint"]) for c in scored if c.get("mint")}
    known_ids |= {str(c["id"]) for c in scored if c.get("id")}
    known_symbols = {str(c["symbol"]) for c in snapshot if c.get("symbol")}
    known_symbols |= {str(c["symbol"]) for c in scored if c.get("symbol")}

    def _decision_current(d):
        token_id = d.get("token_id") or d.get("cg_id") or d.get("mint")
        if token_id and str(token_id) in known_ids:
            return True
        sym = d.get("symbol")
        if sym and str(sym) in known_symbols:
            return True
        return False

    decisions = [d for d in decisions if _decision_current(d)]

    def _snap_for(cand):
        if cand.get("mint") and str(cand["mint"]) in snap_by_mint:
            return snap_by_mint[str(cand["mint"])]
        cg = cand.get("cg_id") or cand.get("id")
        if cg and str(cg) in snap_by_cg:
            return snap_by_cg[str(cg)]
        return None

    def _display_price(cand, snap):
        """(price, source) — pool price first, else CoinGecko price."""
        if snap is not None:
            pool = snap.get("pool_price_usd")
            if pool is not None:
                return _num(pool), "pool"
            cg = snap.get("cg_price_usd")
            if cg is not None:
                return _num(cg), "cg"
        # No snapshot row: fall back to the price embedded in scored.
        price = cand.get("price")
        if price is not None:
            src = "pool" if cand.get("volume_scope") == "pool" else "cg"
            return _num(price), src
        return 0.0, "cg"

    # --- P&L summary (ledger-export.json only) ---------------------------
    ledger_present = ledger is not None
    if ledger_present:
        cash = _num(ledger.get("cash"))
        realized = _num(ledger.get("realized_pnl"))
        positions = ledger.get("positions") or []
        trades = ledger.get("trades") or []
        if not isinstance(positions, list):
            positions = []
        if not isinstance(trades, list):
            trades = []
        positions = [p for p in positions if isinstance(p, dict)]
        trades = [t for t in trades if isinstance(t, dict)]

        def _position_qty(pos):
            qty = pos.get("quantity", pos.get("amount"))
            if qty is not None:
                return _num(qty)
            entry = _num(pos.get("entry_fill_price", pos.get("entry_price")))
            size = _num(pos.get("size_usd"))
            return (size / entry) if entry else 0.0

        def _position_current(pos):
            for field in ("last_mark_price", "last_price", "current_price"):
                if pos.get(field) is not None:
                    return _num(pos.get(field))
            return _num(pos.get("entry_fill_price", pos.get("entry_price")))

        unrealized = _num(ledger.get("unrealized_pnl"), None)
        if unrealized is None:
            unrealized = 0.0
            for pos in positions:
                pnl = pos.get("unrealized_pnl")
                if pnl is not None:
                    unrealized += _num(pnl)
                else:
                    qty = _position_qty(pos)
                    entry = _num(pos.get("entry_fill_price", pos.get("entry_price")))
                    unrealized += (_position_current(pos) - entry) * qty
        positions_value = 0.0
        for pos in positions:
            positions_value += _position_current(pos) * _position_qty(pos)

        total_value = cash + positions_value
        win_rate = _num(ledger.get("win_rate"), None)
        wins = sum(1 for t in trades
                   if _num(t.get("pnl", t.get("pnl_usd"))) > 0)
        if win_rate is None:
            win_rate = (100.0 * wins / len(trades)) if trades else 0.0
    else:
        cash = realized = unrealized = positions_value = total_value = 0.0
        win_rate = 0.0
        wins = 0
        positions = []
        trades = []

    def _trade_pnl(trade):
        return _num(trade.get("pnl", trade.get("pnl_usd")))

    # --- Top Picks ---------------------------------------------------------
    picks = sorted(
        (c for c in scored if isinstance(c, dict)),
        key=lambda c: _num(c.get("score")),
        reverse=True,
    )
    if not picks:
        # No scores yet: fall back to the raw snapshot, unscored.
        picks = list(snapshot)

    def top_picks_rows():
        rows = []
        for rank, cand in enumerate(picks, start=1):
            snap = _snap_for(cand)
            score = cand.get("score")
            # Colour by the rounded value that is actually displayed, so a
            # score of 59.68 (shown as "60") never renders in the red
            # "<60" colour while the legend says 60–79 is "watch".
            disp_score = int(round(_num(score))) if score is not None else None
            score_html = (
                f'<span class="score {_score_class(disp_score)}">{disp_score}</span>'
                if disp_score is not None
                else "—"
            )
            price, price_src = _display_price(cand, snap)
            if snap is not None:
                mcap = snap.get("mcap")
                volume = snap.get("volume_24h")
                chg24 = snap.get("price_change_24h")
                chg7 = snap.get("price_change_7d")
                name = snap.get("name")
                verified = bool(snap.get("identity_verified"))
            else:
                mcap = volume = chg24 = chg7 = None
                name = None
                verified = False
            identity_html = (
                '<span class="id-verified">&#10003; verified</span>'
                if verified
                else '<span class="id-watch">watch-only</span>'
            )
            flags = cand.get("flags") or []
            flags_html = "".join(
                f'<span class="flag">{_esc(f)}</span>' for f in flags
            ) or "—"
            reasons = cand.get("reasons") or []
            reasons_html = _esc("; ".join(str(r) for r in reasons)) or "—"
            rows.append(
                "<tr>"
                f"<td class=\"num\">{rank}</td>"
                f"<td><b>{_esc(cand.get('symbol'))}</b></td>"
                f"<td>{_esc(name) or '—'}</td>"
                f"<td class=\"num\">{_fmt_price(price)}"
                f"<span class=\"price-src\">{_esc(price_src)}</span></td>"
                f"<td class=\"num\">{_fmt_money(mcap, 0) if mcap is not None else '—'}</td>"
                f"<td class=\"num\">{_fmt_money(volume, 0) if volume is not None else '—'}</td>"
                f"<td class=\"num {_pnl_class(chg24)}\">"
                f"{_fmt_pct(chg24) if chg24 is not None else '—'}</td>"
                f"<td class=\"num {_pnl_class(chg7)}\">"
                f"{_fmt_pct(chg7) if chg7 is not None else '—'}</td>"
                f"<td>{score_html}</td>"
                f"<td>{identity_html}</td>"
                f"<td>{flags_html}</td>"
                f"<td>{reasons_html}</td>"
                "</tr>"
            )
        return "\n".join(rows)

    # --- Open Positions (with Solana provenance) --------------------------
    def positions_rows():
        rows = []
        for pos in positions:
            qty = _position_qty(pos)
            entry = _num(pos.get("entry_fill_price", pos.get("entry_price")))
            current = _position_current(pos)
            pnl = pos.get("unrealized_pnl")
            pnl = _num(pnl) if pnl is not None else (current - entry) * qty
            pnl_pct = ((current - entry) / entry * 100.0) if entry else 0.0
            opened = pos.get("opened_at") or pos.get("entry_time") or pos.get("timestamp")
            mint = pos.get("mint") or "—"
            pool = pos.get("pool_address") or "—"
            side = pos.get("pool_side") or "—"
            dex = pos.get("dex") or "—"
            if pos.get("mint"):
                mint_html = (
                    f'<span class="mono">{_esc(mint)}</span><br>'
                    f'<a href="https://explorer.solana.com/address/{_esc(mint)}">explorer</a>'
                )
            else:
                mint_html = "—"
            if pos.get("pool_address"):
                pool_html = (
                    f'<span class="mono">{_esc(pool)}</span><br>'
                    f'<a href="https://solscan.io/account/{_esc(pool)}">solscan</a>'
                )
            else:
                pool_html = "—"
            rows.append(
                "<tr>"
                f"<td><b>{_esc(pos.get('symbol'))}</b></td>"
                f"<td class=\"num\">{_fmt_price(entry)}</td>"
                f"<td class=\"num\">{_fmt_price(current)}</td>"
                f"<td class=\"num\">{_fmt_num(qty, 0)}</td>"
                f"<td class=\"num {_pnl_class(pnl_pct)}\">{_fmt_pct(pnl_pct)}</td>"
                f"<td class=\"num {_pnl_class(pnl)}\">{_fmt_money(pnl)}</td>"
                f"<td>{_age(opened, now)}</td>"
                f"<td>{mint_html}</td>"
                f"<td>{pool_html}</td>"
                f"<td>{_esc(side)}</td>"
                f"<td>{_esc(dex)}</td>"
                "</tr>"
            )
        return "\n".join(rows)

    # --- Closed Trades -----------------------------------------------------
    def trades_rows():
        rows = []
        for trade in trades:
            pnl = _trade_pnl(trade)
            pnl_pct = trade.get("pnl_pct")
            if pnl_pct is None:
                entry = _num(trade.get("entry_fill_price", trade.get("entry_price")))
                exit_p = _num(trade.get("exit_fill_price", trade.get("exit_price")))
                pnl_pct = ((exit_p - entry) / entry * 100.0) if entry else 0.0
            reason = (trade.get("reason") or trade.get("exit_reason")
                      or trade.get("trigger") or "—")
            rows.append(
                "<tr>"
                f"<td><b>{_esc(trade.get('symbol'))}</b></td>"
                f"<td class=\"num\">{_fmt_price(trade.get('entry_fill_price', trade.get('entry_price')))}</td>"
                f"<td class=\"num\">{_fmt_price(trade.get('exit_fill_price', trade.get('exit_price')))}</td>"
                f"<td class=\"num {_pnl_class(pnl)}\">{_fmt_money(pnl)}</td>"
                f"<td class=\"num {_pnl_class(pnl_pct)}\">{_fmt_pct(pnl_pct)}</td>"
                f"<td>{_esc(trade.get('exit_time') or trade.get('closed_at') or trade.get('timestamp') or '—')}</td>"
                f"<td>{_esc(reason)}</td>"
                "</tr>"
            )
        return "\n".join(rows)

    # --- Decision Log ------------------------------------------------------
    def decision_rows():
        rows = []
        for d in decisions:
            if not isinstance(d, dict):
                continue
            action = str(d.get("action", "")).upper()
            reasons = d.get("reasons") or []
            if isinstance(reasons, str):
                reasons = [reasons]
            rows.append(
                "<tr>"
                f"<td>{_esc(d.get('timestamp') or '—')}</td>"
                f"<td><b>{_esc(d.get('symbol'))}</b></td>"
                f"<td><span class=\"badge badge-{action}\">{_esc(action)}</span></td>"
                f"<td class=\"num\">{_num(d.get('score')):.0f}</td>"
                f"<td>{_esc('; '.join(str(r) for r in reasons)) or '—'}</td>"
                "</tr>"
            )
        return "\n".join(rows)

    # --- Agent brief (last 5 decisions.jsonl entries with a `brief`) ------
    briefs = [d for d in decisions
              if isinstance(d, dict) and d.get("brief")]
    briefs = briefs[:5]

    def brief_rows():
        rows = []
        for d in briefs:
            action = str(d.get("action", "")).upper()
            rows.append(
                "<tr>"
                f"<td>{_esc(d.get('cycle_id') or '—')}</td>"
                f"<td><b>{_esc(d.get('symbol'))}</b></td>"
                f"<td><span class=\"badge badge-{action}\">{_esc(action)}</span></td>"
                f"<td>{_esc(d.get('brief'))}</td>"
                "</tr>"
            )
        return "\n".join(rows)

    def section_or_empty(title, table_html, has_data):
        if has_data:
            return f"<h2>{title}</h2>\n{table_html}"
        return (
            f"<h2>{title}</h2>\n"
            f'<p class="empty">no data yet — run one agent cycle first.</p>'
        )

    updated = now.strftime("%Y-%m-%d %H:%M:%S UTC")
    cycle_id = (ledger.get("cycle_id") if ledger_present else None) \
        or snap_meta.get("snapshot_id") \
        or scored_meta.get("cycle_id")
    cycle_html = f" &nbsp;|&nbsp; Cycle: <code>{_esc(cycle_id)}</code>" if cycle_id else ""
    event_head = ledger.get("event_head") if ledger_present else None
    event_html = (f" &nbsp;|&nbsp; Ledger event head: <code>{_esc(event_head)}</code>"
                  if event_head else "")

    if ledger_present:
        pnl_section = f"""<h2>P&L Summary</h2>
<div class="cards">
<div class="card"><div class="label">Virtual Cash</div><div class="value">{_fmt_money(cash)}</div></div>
<div class="card"><div class="label">Open Positions Value</div><div class="value">{_fmt_money(positions_value)}</div></div>
<div class="card"><div class="label">Total Portfolio Value</div><div class="value">{_fmt_money(total_value)}</div></div>
<div class="card"><div class="label">Realized P&amp;L</div><div class="value {_pnl_class(realized)}">{_fmt_money(realized)}</div></div>
<div class="card"><div class="label">Unrealized P&amp;L</div><div class="value {_pnl_class(unrealized)}">{_fmt_money(unrealized)}</div></div>
<div class="card"><div class="label">Total P&amp;L</div><div class="value {_pnl_class(realized + unrealized)}">{_fmt_money(realized + unrealized)}</div></div>
<div class="card"><div class="label">Win Rate</div><div class="value">{win_rate:.1f}% ({wins}/{len(trades)})</div></div>
<div class="card"><div class="label">Closed Trades</div><div class="value">{len(trades)}</div></div>
<div class="card"><div class="label">Open Positions</div><div class="value">{len(positions)}</div></div>
</div>"""
    else:
        pnl_section = """<h2>P&amp;L Summary</h2>
<p class="empty">no data yet — the orchestrator has not committed a ledger export
(<code>state/ledger-export.json</code>) yet.</p>"""

    html_doc = f"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Longtail Scout — Dashboard</title>
<style>{CSS}</style>
</head>
<body>
<header>
<h1>Longtail <span>Scout</span></h1>
<p class="sub">Autonomous 24/7 scout for Solana long-tail tokens — data from the
CoinGecko API, explainable multi-factor scoring, paper-trade only
(no real money, no onchain transactions).</p>
<p class="meta">Last updated: {updated}{cycle_html}{event_html} &nbsp;|&nbsp; Source: CoinGecko API
(public, no key) + GeckoTerminal &nbsp;|&nbsp; Paper-trading ledger — not investment advice.</p>
</header>

{pnl_section}

{section_or_empty("Top Picks", """<table>
<thead><tr><th>#</th><th>Symbol</th><th>Name</th><th>Price</th><th>Market Cap</th>
<th>Volume 24h</th><th>Change 24h</th><th>Change 7d</th><th>Score</th><th>Identity</th><th>Flags</th><th>Why</th></tr></thead>
<tbody>
""" + top_picks_rows() + """
</tbody></table>
<p class="meta">Score 0–100: momentum, turnover, liquidity, persistence, drawdown risk.
<span class="score score-high">80+</span> strong,
<span class="score score-mid">60–79</span> watch,
<span class="score score-low">&lt;60</span> weak.
Price source: <span class="price-src">pool</span> = Solana pool price (GeckoTerminal),
<span class="price-src">cg</span> = CoinGecko aggregate price.
Identity: <span class="id-verified">&#10003; verified</span> = mint verified on Solana,
<span class="id-watch">watch-only</span> = identity not verified, no entry.</p>""", bool(picks))}

{section_or_empty("Open Positions", """<table>
<thead><tr><th>Symbol</th><th>Entry Price</th><th>Current Price</th><th>Quantity</th>
<th>P&L %</th><th>P&L</th><th>Age</th><th>Solana provenance — Mint</th><th>Solana provenance — Pool</th><th>Side</th><th>DEX</th></tr></thead>
<tbody>
""" + positions_rows() + """
</tbody></table>""", bool(positions))}

{section_or_empty("Recent Trades (Closed)", """<table>
<thead><tr><th>Symbol</th><th>Entry</th><th>Exit</th><th>P&L</th><th>P&L %</th>
<th>Exit Time</th><th>Reason</th></tr></thead>
<tbody>
""" + trades_rows() + """
</tbody></table>""", bool(trades))}

{section_or_empty("Decision Log (latest 20)", """<table>
<thead><tr><th>Timestamp</th><th>Symbol</th><th>Action</th><th>Score</th><th>Reasons</th></tr></thead>
<tbody>
""" + decision_rows() + """
</tbody></table>""", bool(decisions))}

{section_or_empty("Agent brief (latest 5)", """<table>
<thead><tr><th>Cycle</th><th>Symbol</th><th>Action</th><th>Brief</th></tr></thead>
<tbody>
""" + brief_rows() + """
</tbody></table>""", bool(briefs)) if briefs else """<h2>Agent brief (latest 5)</h2>
<p class="empty">no briefs yet — no decision entry carries a <code>brief</code> field.</p>"""}

<footer>
<p>Longtail Scout — Long Tail Hackathon (CoinGecko API × Superteam), AI Agents track.
Paper-trading only: every trade is simulated against CoinGecko / GeckoTerminal
pool prices. This dashboard is a static file regenerated each agent cycle;
state lives in <code>state/snapshot.json</code>, <code>state/scored-v1.json</code>,
<code>state/ledger-export.json</code> and <code>state/decisions.jsonl</code>.
Not investment advice.</p>
</footer>
</body>
</html>
"""

    out_path.parent.mkdir(parents=True, exist_ok=True)
    with open(out_path, "w", encoding="utf-8") as f:
        f.write(html_doc)
    return out_path


if __name__ == "__main__":
    state = Path(sys.argv[1]) if len(sys.argv) > 1 else DEFAULT_STATE_DIR
    out = Path(sys.argv[2]) if len(sys.argv) > 2 else DEFAULT_OUT_PATH
    result = render(state, out)
    print(f"dashboard written to {result}")
