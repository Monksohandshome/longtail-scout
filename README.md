# Longtail Scout

> An agent that runs every 15 minutes, hunts Solana long-tail tokens, and
> records every decision in a re-checkable paper-trading ledger.

**Long Tail Hackathon — CoinGecko API × Superteam, AI Agents track.**
Build window 1–15 Dec 2026. Submission deadline: **15 Dec 2026, 23:59 UTC**.

## What it is

Longtail Scout watches Solana tokens with a market cap roughly between
$100K and $100M — the long tail that most trackers ignore — through the
public CoinGecko API, scores every candidate with an explainable
multi-factor model, and paper-trades the best picks under fixed rules.
Every decision is logged with its reasons, and every simulated trade is
recorded in a local ledger, so the track record can be re-checked from
the same files instead of taken on trust.

## Why it is different

Many market agents stop at alerts: they tell you a token is trending
and stop there. Longtail Scout is different in two ways:

1. **Explainable scoring, not a black box.** Each candidate gets a score
   from 0–100 built from five named, weighted factors (Formula v1):
   momentum (max 25), turnover — volume/market-cap (max 20), liquidity
   depth (max 30), trend persistence (max 15), and a 24h move-risk proxy
   (max 10). A missing input scores 0 for its factor; scores are never
   renormalized. Risk flags (thin liquidity, extreme 24h moves,
   FDV/market-cap mismatch, stale quotes, unresolved mint, …) all block
   entry. Explanations are deterministic templates built from the captured
   CoinGecko / GeckoTerminal facts — no LLM is involved. The dashboard
   shows *why* a token was picked or skipped.
2. **A recorded paper-trade ledger, not just alerts.** Top picks become
   simulated trades with a fixed size ($100) and fixed rules (minimum
   score 50, max 10 open positions, max 2 new entries per cycle,
   take-profit +25% / stop-loss −10% / max hold 48h, 24h cooldown after a
   close, simulated 0.5% slippage + 0.3% fee per side). Every decision is
   an event in a local SQLite ledger (`state/ledger.db`), hash-chained to
   the previous event, with a JSON export (`state/ledger.json`) and a
   decision log (`state/decisions.jsonl`) the dashboard reads — anyone can
   re-check the numbers from the same files. The hash chain is local and
   not externally anchored, so it shows internal consistency, not proof
   against a rebuilt file; publishing signed checkpoints is a next step.

## Live paper-trading record (honest numbers)

The agent has been running live on a 15-minute schedule since
11 Dec 2026, paper-trading only. Snapshot at **14 Dec 2026, 00:36 WIB**
(cycle `202612131736`) — the dashboard and `state/ledger.json` carry the
current figures, which move every cycle:

- Starting virtual cash: **$10,000** → cash/equity **$9,968.04**
  (no open positions at snapshot time)
- Realized P&L: **−$31.96** over **6 closed trades** (1 win, 5 losses)
- Every exit was rule-driven — stop-loss or the 48h max-hold rule fired
  exactly as frozen; no discretionary overrides:

| Symbol | Exit rule | P&L |
| --- | --- | --- |
| STONK | stop-loss | −12.02% |
| USELESS | stop-loss | −11.74% |
| FARTCOIN | max hold 48h | −4.86% |
| ZEC | max hold 48h | −5.01% |
| SPCX | max hold 48h | +5.07% |
| SI | max hold 48h | −3.41% |

That is a small, slightly negative sample — reported as-is. The point of
the ledger is that wins and losses are both on the record.

Two version names appear below: **Formula v1** is the scoring model
(M25/T20/L30/P15/D10); **strategy v1.1.0** is the frozen trading-rule
set around it (entry size, min score 50, TP/SL/hold/cooldown, costs).
Strategy v1.1.0 lowered the minimum score from 70 to 50 on 11 Dec 2026;
the scoring formula itself did not change.

## Architecture

```
                ┌─────────────┐
                │  CoinGecko  │
                │  public API │
                └──────┬──────┘
                       │  sense (every 15 min)
                       ▼
┌──────────┐    ┌─────────────┐    ┌────────────┐    ┌──────────────┐
│ snapshot │───▶│   scoring   │───▶│   ledger   │───▶│  dashboard   │
│  (raw    │    │  (0–100 +   │    │  (paper    │    │  (static     │
│  market  │    │  reasons &  │    │  trades,   │    │  HTML,       │
│  data)   │    │  flags)     │    │  P&L)      │    │  regenerated │
└──────────┘    └─────────────┘    └────────────┘    └──────────────┘
  state/            state/             state/           dashboard.html
snapshot.json    scored-v1.json      ledger.db (SQLite,
                                  hash-chained) +
                                  ledger.json export +
                                  decisions.jsonl
```

**The cycle — sense → score → ledger → dashboard:**

1. **Sense** (`coingecko.py`): fetch the Solana token universe, prices,
   market caps, volumes, 24h/7d changes, trending lists, and onchain pool
   data. Results are saved to `state/snapshot.json`.
2. **Score** (`scoring.py`): compute the 0–100 multi-factor score, risk
   flags, and human-readable reasons for each candidate. Results are saved
   to `state/scored-v1.json`.
3. **Ledger** (`ledger.py`): apply the frozen trading rules (strategy
   v1.1.0) — exits first, then entries: buy top picks at a fixed simulated
   size ($100) when score ≥ 50 and no risk flag is present, exit on
   take-profit +25% / stop-loss −10% / max hold 48h. Every decision
   (BUY / SKIP / SELL / HOLD) is committed as a hash-chained event in
   `state/ledger.db` (SQLite) in the same transaction as the portfolio
   change, and exported to `state/ledger.json` +
   `state/decisions.jsonl` with its score and reasons (starting virtual
   cash $10,000).
4. **Dashboard** (`dashboard.py`): regenerate a single self-contained
   static HTML file (`dashboard.html`) from the state files — P&L summary,
   Top Picks, Open Positions, Recent Trades, and the Decision Log.

**Modules:**

| Module | Role |
| --- | --- |
| `scout/run.py` | Orchestrator: one full cycle (lock → sense → score → ledger → dashboard) |
| `scout/coingecko.py` | CoinGecko + GeckoTerminal API client (sense) |
| `scout/scoring.py` | Formula v1 scoring (M25/T20/L30/P15/D10), flags, reasons (score) |
| `scout/explain.py` | Deterministic decision briefs from captured facts (no LLM) |
| `scout/ledger.py` | SQLite paper-trade ledger, exit rules, hash-chained decision log |
| `scout/dashboard.py` | Static HTML dashboard renderer (dashboard) |

State is local: a SQLite ledger plus JSON / JSONL exports, so the whole
track record can be inspected and re-checked without any server.

## Role of the CoinGecko API

The CoinGecko family (CoinGecko + GeckoTerminal) is the agent's only
signal source, not decoration — every input comes from it:

| Endpoint | Used for |
| --- | --- |
| `GET /coins/markets?category=solana-ecosystem` | Prices, market cap, FDV, 24h volume, 24h/7d price changes for the Solana universe |
| `GET /search/trending` | Which tokens are trending right now (persistence factor) |
| GeckoTerminal `GET /networks/solana/trending_pools` | Onchain Solana pools: liquidity, FDV, 24h volume, DEX |
| `GET /coins/{id}` | Detail on a candidate before scoring |

The **public CoinGecko API works without any key** — no credentials are
stored in this project. A free CoinGecko **Analyst key** (available to
registered hackathon builders) is optional: if present it raises the rate
limit, but the agent runs fine without it.

## How it uses Solana

- **Solana-only universe.** Candidates come from the `solana-ecosystem`
  category and from Solana onchain pools via GeckoTerminal — no other chain
  is ever considered.
- **Paper trades are priced from Solana pool prices.** Entry, marks, and
  exits use the pinned pool's reported price (`pool_price_usd` from
  GeckoTerminal for a Solana DEX pool — Raydium, Orca, Meteora, …), not
  the aggregate CoinGecko price; a missing or stale pool quote blocks
  entry, and simulated costs (0.5% slippage + 0.3% fee per side) are
  applied on top. No trade touches the chain — the trades exist only in
  the local ledger.
- **No onchain transactions.** Nothing in this project sends a transaction,
  signs anything, or touches a wallet. All trading is simulated in the
  local ledger. (Stretch goal: verify pool existence / liquidity onchain
  via a free Solana RPC.)

## Getting started

### Prerequisites

- Python **3.12**
- `requests` (`pip install requests`)
- No API key required. No wallet, no seed phrase, no real money.

### Run one agent cycle

```bash
cd scout
pip install requests
python3 run.py   # one full cycle: sense -> score -> ledger -> dashboard
```

### Run every 15 minutes (the agent loop)

One cycle is a single sense → score → ledger → dashboard pass. For the
24/7 loop, run it on a 15-minute schedule, e.g. with cron:

```cron
*/15 * * * * cd /path/to/longtail-scout/scout && python3 run.py
```

### Regenerate the dashboard only

```bash
cd scout
python3 dashboard.py  # renders state/ -> dashboard.html
```

Then open `scout/dashboard.html` in any browser — it is a single
self-contained file (inline CSS, no CDN, no external libraries) and works
offline.

### Re-check the ledger

```bash
cd scout
python3 -c "from ledger import PaperLedger; print(PaperLedger.open('state/ledger.db').verify_chain())"
# -> (True, None) when every hash-chained event replays cleanly
python3 -m unittest test_scoring_v1 test_ledger_e2e
```

### Project layout

```
longtail-scout/
├── README.md
├── CONCEPT.md
└── scout/
    ├── run.py            # orchestrator: one full agent cycle
    ├── coingecko.py      # CoinGecko / GeckoTerminal client
    ├── scoring.py        # Formula v1 multi-factor scoring
    ├── explain.py        # deterministic decision briefs (no LLM)
    ├── ledger.py         # SQLite paper-trade ledger + hash-chained log
    ├── dashboard.py      # static dashboard renderer
    ├── dashboard.html    # generated dashboard (open in a browser)
    └── state/
        ├── snapshot.json       # raw market snapshot
        ├── scored-v1.json      # scored candidates + factors/flags/reasons
        ├── ledger.db           # SQLite ledger (hash-chained events)
        ├── ledger.json         # export: cash, positions, closed trades, P&L
        ├── ledger-export.json  # dashboard-facing export of the same ledger
        └── decisions.jsonl     # one JSON decision per line
```

## Submission (Long Tail Hackathon)

Submit on **Superteam Earn** before **15 Dec 2026, 23:59 UTC**
(16 Dec 2026, 06:59 WIB). The submission is: a public GitHub repo
(this project), a demo video ≤ 3 minutes, the project name, the role of
the CoinGecko API (see above), how it uses Solana (see above), and team
names on X. Results are announced 22 Dec 2026, 12:00 UTC.

## Paper trading only — not investment advice

Longtail Scout is a hackathon research agent. All trades are simulated
against public market data; no real money is ever at risk, and nothing
here is investment advice. Long-tail tokens are extremely volatile — a
high score is a signal to investigate, not a recommendation to buy.
