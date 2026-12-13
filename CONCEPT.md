# Longtail Scout — Long Tail Hackathon, AI Agents track

## Hackathon facts (verified 11 Dec 2026)
- Organizer: CoinGecko API × Superteam. Build window 1–15 Dec 2026.
- **Deadline submit: 15 Dec 2026 23:59 UTC = 16 Dec 2026 06:59 WIB.** Results 22 Dec 12:00 UTC.
- Prize pool: $31,250 USDC + CoinGecko API plans ($90,432 value) + 8 Seeker phones, 5 tracks × 5 winners.
  - AI Agents track: $6,250 USDC total — 1st $3,000, 2nd $2,000, 3rd $1,250 (each + 1-year CoinGecko API Lite plan, $5,988 value); 4th–5th get API plan only, no USDC. Target realistis: juara 3 ($1,250) atau minimal 4–5 (Lite plan).
- Submission via Superteam Earn: public GitHub repo + demo video ≤ 3 min + project name + role of CoinGecko API + how it uses Solana + team names on X.
- Work must be built during the hackathon (1–15 Dec). One submission per team (per stated rules).
- Free Analyst plan access for registered builders through 31 Dec 2026 (REST + WebSocket, no webhooks) — claim via tally.so form (asks country of residence etc.). Public CoinGecko API works WITHOUT a key (verified 11 Dec: /coins/markets, /search/trending, GeckoTerminal trending_pools all live).

## Concept: Longtail Scout
A 24/7 autonomous agent that hunts Solana long-tail tokens (mcap roughly $100K–$100M) and keeps a verifiable paper-trading record.

**Agent loop (every 15 min):**
1. **Sense (CoinGecko API is the brain, not decoration):**
   - `GET /coins/markets?category=solana-ecosystem` — prices, mcap, volume, 24h/7d changes
   - `GET /search/trending` — what's hot
   - GeckoTerminal `GET /networks/solana/trending_pools` — onchain pools, liquidity, FDV, 24h volume
   - `GET /coins/{id}` for detail on candidates
2. **Reason (multi-factor score 0–100, explainable):**
   - Momentum (24h/7d change), volume/mcap ratio, liquidity depth, trend persistence, volatility
   - Risk flags: thin liquidity, extreme volatility, FDV/mcap mismatch
   - Every decision logged WITH reasons (explainable agent, not a black box)
3. **Act:**
   - Top picks → paper-trade ledger (simulated buy, fixed size, tracked exit rules, running P&L)
   - Alert feed (JSON + simple web dashboard)
   - All state in local JSON/SQLite so the track record is auditable

**How it uses Solana (must be real, not decoration):**
- Token universe is Solana-only (Solana ecosystem filter + Solana onchain pools via GeckoTerminal)
- Paper trades settle against Solana onchain pool prices
- Stretch (only if time allows): verify pool existence/liquidity onchain via free Solana RPC

**Differentiation (a rival entry 'solana-long-tail-agent' is just a 24/7 market agent):**
- Risk scoring + explainable decisions (why this token, why now)
- Verifiable paper-trading ledger with P&L (not just alerts)
- Multi-signal cross-check, not a single trending list

## Tech
- Python 3.12, stdlib + requests, no paid services, no keys committed
- CoinGecko public API first (no key needed); Analyst key optional if el claims it
- Scheduler: simple loop + cron; dashboard: static HTML regenerated each cycle (or tiny Flask)
- Repo: public GitHub under Monksohandshome (name: longtail-scout) — create when code is ready
- Demo video ≤ 3 min (el records; same pattern as GenLayer mission 107 video)

## Timeline (to 16 Dec 06:59 WIB)
- 11 Dec (today): concept lock, repo scaffold, API layer working, Analyst form for el
- 12–13 Dec: build core (sense → score → ledger → dashboard)
- 14 Dec: polish, README, demo video script + recording
- 15 Dec: submit via Superteam Earn (el submits from his account; buffer before 23:59 UTC)

## Team split
- Muse (main): coordination, verification, reporting, Mbud calls for heavy design
- Coordinator subagent: runs the build, fans out to worker subagents (data layer, scoring+ledger, dashboard)
- Mbud: architecture review + hardest code (via Muse directly, subagents can't call Codex)
- Ember: independent review before submit
- El: claim Analyst plan (tally form), review demo video, record voiceover if needed, submit on Superteam Earn

## El's action items
1. Claim free Analyst plan via the tally form on the hackathon page (asks country of residence + contact; free, no payment).
2. Review the demo video when ready.
3. Submit the entry on Superteam Earn (his account) before 15 Dec 23:59 UTC.
