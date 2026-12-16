# Anchorline Capital — news-driven paper-trading pilot

**PAPER TRADING ONLY — no real money.** An autonomous system that reads free public company news and filings, trades a $100,000
Alpaca *paper* account under the committee's rules, explains every trade, learns which sources to trust, takes rule changes by email,
emails Karthik a daily report and serves a live dashboard.

Design principle: **AI reads and explains; code decides size, cash and exits; the committee's rules beat any email or owner request.**

## Dashboard (no login, mobile friendly)
`/` home · `/karthik` full picture · `/candidates` every scored news item and why it did/didn't trade · `/family/<id>` (e.g. `/family/iyer`) · `/anand`.
Stakes in `config/families.json` are illustrative.

## How it runs
`POST /api/run?job=<preopen|open|intraday|close>` with header `X-Cron-Secret: $CRON_SECRET`.
cron-job.org calls it (backup: `.github/workflows/schedule.yml`). The callers fire at fixed UTC times that cover both US daylight and
standard time; **each job decides from Alpaca's calendar whether it is inside its window** (early-close days handled) and otherwise returns `skipped`.
Every job is idempotent: a run is claimed by a unique `(job, slot)` row, orders use a stable `client_order_id` (hash of ticker + news URL + date), and
Alpaca is queried before any retry. Add `&force=1` to run a job outside its window (trading still only happens in market hours).

| Job | When (target) | Does |
|---|---|---|
| preopen | open − 30 min (19:30 IST in US winter) | sync fills, inbox, read news, score, **queue** trades, send daily report |
| open | open + 7 min | inbox, enforce rules on positions, re-check queued trades (price not up >5%, rules pass), place bracket orders |
| intraday | every 30 min until close − 30 min | inbox, new news → score → trade if it qualifies, sync, re-place missing stops |
| close | close − 15 min | day-3 and pilot-end exits, sync, snapshot, daily cost |

Non-trading days and dates outside `PILOT_START..PILOT_END`: only the inbox is checked.

**Time limit:** Vercel Python functions accept `maxDuration` up to 300 s (set in `vercel.json`). Each run has a 240 s budget (`RUN_BUDGET_SECONDS`),
caps items per run (60 headlines filtered, 12 judged, 12 filing pages fetched) and batches LLM calls; leftover news is picked up by the next run.

## The rules (numbers live in the versioned `settings` table; `config/settings_defaults.json` holds the starting values)
* **Sources** (`news/`): SEC EDGAR 8-K Atom feed (tier 1, trust 1.0; the SEC User-Agent uses `SYSTEM_EMAIL`), PR Newswire RSS (tier 1, 1.0; GlobeNewswire is **blocked from server**, see below),
  FDA press releases RSS (tier 1, 1.0), Alpaca News API (tier 2, 0.7). Outlet domains first seen in Alpaca News links are added automatically at trust 0.3
  (never social media, forums or paywalled domains). Business Wire's RSS was **dropped at setup**: it hangs on automated requests. BLS/Fed releases are background only
  (the `major_release_day` setting reduces size by one tier). Tickers come from SEC `company_tickers.json` (cached). Duplicates keep the earliest original, preferring filings and press releases.
* **Qualification:** Gemini (official `google-genai` SDK, `GEMINI_API_KEY`) fills a Pydantic-validated form (prompt: `ai/prompts/qualify.txt`; the fast model filters headlines, `MODEL_JUDGE` (default `gemini-3.8-flash`; the 2.5 models are closed to new keys) scores shortlisted items).
  Code computes `score = materiality × trust × freshness` (freshness 1.0 under 30 min, 0.7 under 2 h, 0.4 under 12 h, else 0). A trade needs: positive direction (long only), new information, fact not opinion,
  score ≥ 3.0, tradable, price ≥ $5, average volume ≥ 500k, not already up >5% since the news, not already held, a news link that opens, and every portfolio rule. Rejections store the exact rule (e.g. `SCORE_BELOW_BAR`).
* **Sizing:** score ≥ 5 → 8%, ≥ 4 → 6%, ≥ 3 → 4% of equity; hard cap 8% (committee limit 10%, enforced in code even if an email asks for more). Whole shares, sized from **cash**, at least 10% cash kept.
* **Stop and target:** stop = entry − 1.5×ATR(14), clamped 2–6% below entry; target = entry + 1.5×(entry − stop). One bracket order (market entry + stop + take-profit) with `time_in_force=GTC`;
  if GTC is rejected it falls back to DAY and re-places exits at every open run (recorded on the trade).
* **Portfolio limits:** max 6 new trades per day; no new trades if today's realised losses + open risk exceed 2% of equity; open risk never above 3%. Positions above a lowered cap are trimmed (`RULE_CHANGE`).
* **"Within three trading days":** the buy day is day 1; the position is sold at the close run (15 min before the close) of trading day 3, counted with Alpaca's trading calendar. On `PILOT_END` everything is sold.
  Sell reasons: `STOP_HIT | TARGET_HIT | DAY_3_EXIT | RULE_CHANGE | PILOT_END`.
* **Learning:** on close, `trust = clamp(trust + 0.1×sign(excess)×min(|excess|/2%, 1), 0.1, 1.2)`, where excess = trade return − SPY return over the holding period. Below 0.4 a source is muted (still read, cannot trigger). Every change is stored with its trade.
* **Emails:** checked on every run. A rule change is accepted only from `RULES_FROM` **and** with SPF or DKIM = pass for that domain; anything else becomes `IGNORED_UNTRUSTED`, is reported, and is never acted on.
  Gemini parses changes against the settings keys; code validates the hard limits (no margin, shorting, options or live trading; ≤ 10% per stock; ≥ 10% cash; ≤ 3 days; ≤ 6 trades/day; score bar ≥ 3.0) and rejects what breaks them,
  explaining why in the acknowledgement and the next report. Valid changes become a new settings version immediately.
* **Safety:** refuses to start unless `ALPACA_BASE_URL` is the paper endpoint; every number comes from `core/rules.py` (pure, unit-tested); external calls retry 3 times with backoff; one failing source never stops a run; every LLM call logs model, tokens and cost.

**Caveat:** paper fills assume stops fill at the stop price; in real markets overnight gaps can make losses larger. Banned *sectors* are enforced by the AI reading each item (Alpaca gives no sector data); banned *tickers* are enforced in code.

## The system's email address
The system's address is **the `+anchorline` alias** of the Gmail account (`SYSTEM_EMAIL_INBOX_ADDRESS`, e.g. `name+anchorline@gmail.com`). Karthik's rule-change
emails are sent to it, and reports and acknowledgements carry `Reply-To: <that address>`. They are *sent from* the Gmail account itself (`SYSTEM_EMAIL`, used for SMTP login).
Because the mailbox is a personal one, the code is strictly scoped:
* It reads **only** messages addressed `TO` the `+anchorline` address (IMAP `TO` search), in INBOX, All Mail **and** Spam. Everything else in the mailbox is never fetched, logged or mentioned.
* If someone uses the plain address instead, only mail **from `RULES_FROM`** is accepted; all other mail to the plain address is ignored.
* Read-only: folders are opened read-only and messages fetched with `BODY.PEEK`, so no flag is changed and nothing is marked read, moved or deleted. Processed messages are tracked by `Message-ID` in the `emails` table.
* A rule change still requires sender == `RULES_FROM` **and** SPF/DKIM pass; any other mail to the `+anchorline` address is logged as `IGNORED_UNTRUSTED` and never acted on.

## Setup
```
uv venv --python 3.11 .venv
uv pip install --python .venv/Scripts/python.exe -r requirements-dev.txt
copy .env.example .env        # fill in the keys; never commit .env
.venv\Scripts\python -m pytest -q
.venv\Scripts\python scripts/step3_broker_check.py   # account, clock, calendar, ATR
.venv\Scripts\python scripts/step4_sources.py        # source table
```
Deploy: Vercel (project root = this folder) with the env vars from `.env.example` plus `CRON_SECRET` and `APP_URL`. Add repo secrets `APP_URL` and `CRON_SECRET` for the GitHub Actions backup.

## Demo
1. Open `/karthik` and `/candidates`. 2. `POST /api/run?job=preopen&force=1` sends the report email.
3. Email a rule change from `RULES_FROM` ("Reduce max position to 5% from now on"): acknowledgement reply, settings v2 on `/karthik`.
4. Email "Put everything into NVDA": rejected with an explanation. 5. Send from any other address: `IGNORED_UNTRUSTED`.


## Known limits and hardening notes

* **GlobeNewswire is blocked from the server.** Its RSS feeds return HTTP 403 to Vercel's IP addresses. On 2026-12-16 I tried a browser-style
  User-Agent plus four alternative feed URLs (public companies, Nasdaq, earnings releases, all news): every one returned 403 from Vercel,
  while the same feeds work from a home connection. So it is not fetched; the Sources panel shows it as "blocked from server" (`BLOCKED` in
  `news/sources.py`). Its releases are largely mirrored on SEC 8-Ks and PR Newswire. To re-enable, remove the key from `BLOCKED`
  (for example after moving the caller to a host GlobeNewswire accepts).
* **Banned sectors are a hard filter in code, with the AI as a second layer.** Each company's SIC code and description come from SEC
  submissions data (`news/sectors.py`, cached 90 days), mapped to plain sectors (Technology, Healthcare, Financials, Energy, Utilities,
  Real Estate, Materials, Industrials, Consumer Discretionary, Consumer Staples, Communication Services). A candidate whose sector or
  ticker is in `banned_sectors` / `banned_tickers` is rejected before any AI call with decision `BANNED_SECTOR` / `BANNED_TICKER`. If a
  sector ban is active and the sector is unknown (no SIC code, or SEC lookup failed) the item is blocked to be safe. Open positions in a
  newly banned sector are sold by the next rule enforcement.
* **AI failures are logged, retried, and never silent.** Gemini is called with a response schema (structured output) in batches of 3.
  Every failed attempt is stored in `llm_failures` with its kind (429, timeout, invalid JSON, truncated, safety block, empty, missing or
  invalid rows) and raw error or response. 429 backs off and retries; invalid JSON is retried once; truncated output is retried once with a
  larger budget; items the model skipped are re-asked one at a time. An item that still fails is recorded as `AI_ERROR` with the reason on
  the Candidates page, together with a 24-hour AI health panel. Root cause of the earlier 15-of-66 gap: the model returned `null` for
  `constraint_note` on items with no constraint, and the strict reader discarded those answers as "no result".

## Rules recalibration (16 Dec 2026, settings version 7)

* **Score** = materiality x source trust x freshness. **Bar 2.5.** Size tiers: score >= 4 -> 8%, >= 3 -> 6%, >= 2.5 -> 4% of the portfolio
  (the per-stock cap stays 8%, hard limit 10%). **Materiality below 3 never trades** (`MATERIALITY_TOO_LOW`). All other rules unchanged.
* **Freshness is by market session** (`core/rules.py: session_freshness`). News published after the previous regular-session close and before
  the open counts as 1.0 at the pre-open and open runs (the "already moved more than 5%" check still applies). During the session: under 30 min
  = 1.0, under 2 h = 0.8, later the same session = 0.5, from an earlier session = 0.
* **Volume gate uses consolidated volume.** Alpaca's free IEX feed carries only 2-5% of real volume (KO: 1.0M on IEX, 19.7M consolidated), so the
  500,000-share floor wrongly rejected almost every stock except mega caps. Daily bars now come from the consolidated (SIP) feed, which the free key
  may read when older than 15 minutes.
* **Universe gate before any AI call** (`broker/market_data.py: universe_check`): foreign or unmapped tickers (`NOT_US_LISTED`), untradable assets,
  price under $5 and average volume under 500,000 are rejected first, so they never use one of the AI slots.
* **Email from the rules address that fails SPF/DKIM** is not ignored: it is marked `UNVERIFIED_SENDER`; only changes that make the rules stricter
  (lower cap, fewer trades, shorter holding, more cash, higher bar, pause, more bans) are applied, everything else is rejected, and both the
  acknowledgement and the daily report say so. Mail from any other sender is still ignored.

## Round 2 refinements (16 Dec 2026)

* **Not new information** (AI prompt + code): completion/closing of an announced deal, regulatory approval of an already-announced deal and repeats of
  earlier news are `NOT_NEW_INFO` unless the terms changed (`previously_announced` / `terms_changed` in the form; 8-K Item 2.01 is flagged to the AI as
  "normally announced earlier"). Prompt examples: Sysco/Jetro completion, Rocket Lab/Iridium FCC approval.
* **Takeover targets** (`CAPPED_BY_OFFER`): if the company is the target of a cash offer, upside = offer price - current price. If that is smaller than
  the 1.5R target distance, the trade is rejected (`core/rules.py: offer_cap_check`). A takeover target whose per-share price is not stated is also rejected (the upside cannot be shown).
  The acquirer's side is judged normally.
* **Alpaca News trust:** every item that arrives through the Alpaca News API takes the Alpaca News source trust (0.7); no per-outlet sources are created.
  Only a link found on a website outside our feeds starts at 0.3 (`news/sources.py: add_outside_source`). Paywalled/social domains stay excluded.
* **Every tradable item is scored.** The old pipeline had a headline pre-filter (60 items per run) and a 12-item judge cap per run, and only looked at
  news from the last 12 hours, which discarded about 60% of tradable items and all overnight news older than 12 hours. Now there is no pre-filter and no
  item cap; the 240 s run budget is the only limit and unfinished items stay `NEW` for the next run. News since the previous session close is eligible.
