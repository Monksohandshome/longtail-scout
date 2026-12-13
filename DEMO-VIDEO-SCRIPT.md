# Longtail Scout — Demo Video Script (≤ 3 min)

Prepared 11 Dec 2026 ~08:45 WIB, ahead of the 14 Dec polish day in CONCEPT.md.
Submission deadline: **15 Dec 2026 23:59 UTC = 16 Dec 06:59 WIB** (Superteam Earn).
El records it himself from his laptop — same pattern as the GenLayer mission 107 video.

## Honesty rules (from RESEARCH-rubrik.md — do not break these on camera)

- Say **paper trades / simulated** every time P&L is shown. No real money, no wallet, no onchain transactions.
- Do NOT say "AI reasoning", "LLM-powered", "settles on Solana", or "verifiable / tamper-proof ledger".
  The scoring explanations are deterministic templates, not an LLM. The ledger is a local
  hash-chained JSON/SQLite record — say "auditable decision log", not "tamper-proof".
- Every number on screen must be read fresh from `scout/dashboard.html` at recording time.
  The figures below are the live state at 14 Dec 00:36 WIB (cycle 202612131736) — examples only,
  they will have moved by recording day.

## Narration script (~385 words, ~2:35 at a calm pace — inside the 3:00 limit)

**[0:00–0:15] Hook — screen: dashboard top, P&L summary**
> "Most Solana trackers watch the top 100 tokens. Longtail Scout watches the rest —
> the long tail between roughly a hundred thousand and a hundred million dollars in market cap —
> and it doesn't just alert. It scores every candidate, and it paper-trades the best ones,
> so you can check its track record instead of taking its word for it."

**[0:15–0:45] What it is — screen: architecture / README diagram**
> "Every fifteen minutes the agent senses the market through the public CoinGecko API —
> Solana ecosystem prices, trending tokens, and onchain pools from GeckoTerminal.
> No API key needed. Then it scores each candidate from zero to a hundred on five named factors:
> momentum, volume to market cap, liquidity depth, trend persistence, and a 24-hour move-risk proxy —
> plus risk flags for thin liquidity, extreme moves, and FDV to market-cap mismatch."

**[0:45–1:30] The dashboard — screen: Top Picks, then Open Positions**
> "Here is the live dashboard. Every pick shows its score and its reasons — why this token,
> why now. Picks below the minimum score of 50, or with a risk flag, are skipped, and the
> skip is logged with its reason too.
>
> Top picks become paper trades: a fixed hundred dollars each, take-profit at plus 25 percent,
> stop-loss at minus 10 percent, maximum hold 48 hours. [READ THE LIVE NUMBERS OFF THE DASHBOARD
> HERE — open positions, cash, and equity. As of 14 Dec 00:36 WIB: no open positions, six closed
> trades — one win, five losses — realized minus about 32 dollars, cash and equity about $9,968
> on $10,000 virtual starting cash. Say the losing numbers out loud; that honesty is the point.]"

**[1:30–2:15] Proof, not claims — screen: Decision Log, then ledger.json / decisions.jsonl**
> "Everything is written down. Every decision — buy, skip, sell, hold — goes into a
> hash-chained decision log with its score and reasons, and every simulated trade lands in
> the ledger with entry price, take-profit, stop-loss, and running P&L. Anyone can re-check
> the numbers from the same files the dashboard reads. Nothing here touches a wallet —
> all trading is simulated against real Solana pool prices."

**[2:15–2:50] Why it's different — screen: back to dashboard**
> "Most market agents stop at alerts. This one closes the loop: sense, score, trade on paper,
> and prove it. The next steps are cross-checking pool liquidity against a free Solana RPC
> and publishing signed checkpoints of the ledger."

**[2:50–3:00] Close — screen: repo**
> "Longtail Scout — built for the Long Tail Hackathon, AI Agents track. Code, dashboard,
> and the full decision log are in the public repo linked below."

## Shot list (record in this order)

1. `scout/dashboard.html` open in browser, full screen — P&L summary at top.
2. Scroll to Top Picks — hover/pause on one pick's reasons.
3. Scroll to Open Positions (may be empty — that is fine, say so), then Recent Trades
   (6 closed trades as of 14 Dec; SPCX closed +5.07%, the rest negative — show them honestly).
4. Scroll to Decision Log — show a BUY and a SKIP with reasons.
5. Terminal / file view: `scout/state/ledger.json` and `decisions.jsonl` (head) — 5 seconds, no keys on screen.
6. README architecture diagram (optional, 5 seconds).

## Recording checklist for el

- [ ] Laptop, quiet room, screen-record the dashboard + read the script as voiceover (same as GenLayer 107 video).
- [ ] Re-read the numbers off the dashboard right before recording — do not reuse the 11 Dec figures above.
- [ ] Keep it under 3:00 (aim 2:40–2:50). One take is fine; no editing polish needed.
- [ ] Upload as Unlisted YouTube (or Loom) and send Muse the link for the Superteam form.
- [ ] Muse checks the final cut against the honesty rules above before submit.

## Submission checklist (Superteam Earn, before 16 Dec 06:59 WIB)

- [ ] Public GitHub repo `Monksohandshome/longtail-scout` — **NOT DONE YET**: `~/workspace/longtail/` is not
      a git repo yet (checked 11 Dec 08:45 WIB). Needs: git init, push to GitHub, README as-is (min-score
      fixed to 50 on 11 Dec — matches live `ledger.py` config). Muse does this on el's go-ahead.
- [ ] Demo video ≤ 3 min (this script).
- [ ] Project name, CoinGecko API role, how it uses Solana — all already written in README.md.
- [ ] Team names on X — el (@monksohandshome) submits from his Superteam account.
- [ ] Optional, not blocking: Analyst key via tally form (el already submitted once, got a "duplicate"
      response — do NOT resubmit with another email; build runs fine on the public API).

## Live state at last update (14 Dec 2026 00:36 WIB, cycle 202612131736, from scout/state/ledger.json)

- Open positions: 0. Cash/equity $9,968.04, realized P&L -$31.96 on $10,000 virtual starting cash.
- Closed trades (6): STONK -12.02% (stop-loss), USELESS -11.74% (stop-loss), FARTCOIN -4.86%
  (max hold), ZEC -5.01% (max hold), SPCX +5.07% (max hold), SI -3.41% (max hold).
  All six exits were rule-driven (stop-loss / 48h max hold) — that is the honest story on camera:
  the rules fired exactly as frozen, wins and losses alike.
- Strategy v1.1.0, min_score 50, config hash `e4964912e8db0110cb5a0d457fbc388c156d140be121a85a9b07ea4a88079f8e`.
- Scout cycle runs every 15 min (cron `longtail-scout-cycle-15m`); ~185 candidates per cycle.
