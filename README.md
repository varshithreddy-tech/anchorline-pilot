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
scores every tradable item (no headline pre-filter, no item cap), batches LLM calls by 3 and stops at the budget; unfinished items stay `NEW` and are picked up first by the next run.

## The rules (numbers live in the versioned `settings` table; `config/settings_defaults.json` holds the starting values)
* **Sources** (`news/`), chosen by the system. A source must be public and free, carry a timestamp and a company/ticker, and arrive before or during US hours.
  Tier 1 (trust 1.0): SEC EDGAR 8-K Atom feed (the SEC User-Agent uses `SYSTEM_EMAIL`), PR Newswire RSS (GlobeNewswire is **blocked from the server**, Business Wire hangs on automated requests: both logged and dropped), FDA press releases RSS.
  Tier 2 (trust 0.7): Alpaca News API, but only items from a **known publisher** (Benzinga, Reuters, AP, the wires, sec.gov, fda.gov, company investor-relations sites). An Alpaca News item from any other domain becomes its own source at
  **trust 0.3**. Social media, forums and paywalled outlets (Bloomberg, WSJ, FT ...) are excluded. BLS/Fed releases are background only (`major_release_day` reduces size by one tier). Tickers come from SEC `company_tickers.json` (cached). Duplicates keep the earliest original.
* **Qualification:** Gemini (`google-genai`, `GEMINI_API_KEY`) fills a Pydantic-validated form (prompt `ai/prompts/qualify.txt`; `MODEL_JUDGE` = `gemini-3.8-flash`, `MODEL_FAST` = `gemini-3.5-flash-lite`).
  Code computes `score = materiality x trust x freshness`. **Freshness is by market session:** news published after the previous regular-session close and before the open counts 1.0 at the pre-open and open runs;
  during the session 1.0 under 30 min, 0.8 under 2 h, 0.5 later the same session, 0 from an earlier session. A trade needs: positive direction (long only), new information, fact not opinion,
  **materiality >= 3**, **score >= 2.5**, tradable, price >= $5, average (consolidated) volume >= 500,000, not up >5% since the news, not already held, not a shell company, a link that is the actual article/filing, a link that opens, and every portfolio rule.
  Every rejection stores the exact rule on `/candidates`.
* **Sizing:** score >= 4 -> 8%, >= 3 -> 6%, >= 2.5 -> 4% of equity; hard cap 8% per stock (committee limit 10%, enforced in code even if an email asks for more). Whole shares, sized from **cash**, at least 10% cash kept.
  At pre-open/open the 6 daily slots go to the **highest scores first**.
* **Stop and target:** stop = entry - 1.5xATR(14) from daily bars, clamped 2-6% below entry; target = entry + 1.5x(entry - stop). One bracket order (market entry + stop + take-profit), `time_in_force=GTC`; if GTC is rejected it falls back to DAY and re-places exits at every open run (recorded on the trade).
* **Portfolio limits:** max 6 new trades per day; no new trades if today's realised losses + open risk exceed 2% of equity; open risk never above 3%. Positions above a lowered cap are trimmed (`RULE_CHANGE`).
* **"Within three trading days":** the buy day is day 1; the position is sold at the close run (15 min before the close) of trading day 3, counted with Alpaca's trading calendar. On `PILOT_END` everything is sold.
  Sell reasons: `STOP_HIT | TARGET_HIT | DAY_3_EXIT | RULE_CHANGE | PILOT_END`.
* **Learning:** on close, `trust = clamp(trust + 0.1×sign(excess)×min(|excess|/2%, 1), 0.1, 1.2)`, where excess = trade return − SPY return over the holding period. Below 0.4 a source is muted (still read, cannot trigger). Every change is stored with its trade.
* **Emails:** checked on every run. A rule change is accepted only from `RULES_FROM` **and** with SPF or DKIM = pass for that domain; anything else becomes `IGNORED_UNTRUSTED`, is reported, and is never acted on.
  Gemini parses changes against the settings keys; code validates the hard limits (no margin, shorting, options or live trading; ≤ 10% per stock; ≥ 10% cash; ≤ 3 days; ≤ 6 trades/day; score bar >= 2.5) and rejects what breaks them,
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

## Run schedule
Jobs fire from cron-job.org (jobs named `anchorline-<job>`) and the GitHub Actions backup at fixed UTC times; each run checks Alpaca's calendar and acts only inside its window. Times for the pilot (US standard time, EST = UTC-5, IST = UTC+5:30):

| Job | UTC | New York (EST) | IST |
|---|---|---|---|
| preopen (report, queue) | 14:00 (backup 14:15) | 09:00 | 19:30 |
| open (place orders) | 14:37 (backup 14:50) | 09:37 | 20:07 |
| intraday (every 30 min) | 15:05, 15:35 ... 20:05 | 10:05 ... 15:05 | 20:35 ... 01:35 |
| close (exits, snapshot) | 20:45 (backup 20:52) | 15:45 | 02:15 |

The same jobs also fire an hour earlier in UTC (13:xx, 19:xx) to cover US daylight time; they skip themselves when outside the window. Early-close days move the close run automatically.
Pilot window: **17-23 Dec 2026** (US trading days 17, 18, 21, 22, 23 = 5 days); everything is sold at the close run of 23 Dec.

## Changes during build (honest log)
* **Volume feed fix:** Alpaca's free IEX feed carries only 2-5% of real volume (KO 1.0M vs 19.7M), so the 500,000-share floor rejected almost every stock except mega caps. Daily bars now use the consolidated (SIP) feed.
* **Freshness fix:** freshness was age-based (0.7 under 2 h, 0.4 under 12 h), which made overnight 8-Ks nearly untradable at the pre-open. Now session-based (see rules); the 5% price-move check stays.
* **Bar 2.5 and tiers 8/6/4%** (was bar 3.0 and 8/6/4 at 5/4/3); **materiality floor 3**: nothing below materiality 3 trades.
* **AI scoring gaps:** structured output, batches of 3, retries, failure log and `AI_ERROR`; an earlier strict parser dropped answers with a null note. Every tradable item is scored now (the old headline pre-filter and 12-item cap discarded about 60%).
* **Universe gate before the AI:** foreign/unmapped tickers, untradable assets, price < $5 and low volume never use an AI slot.
* **`NOT_NEW_INFO`:** completion/closing/approval of an already-announced deal and repeats do not trade unless the terms changed.
* **`CAPPED_BY_OFFER`:** for a takeover target, upside = offer price - price must reach the 1.5R target distance, else rejected (also rejected if the per-share price is not stated).
* **`SHELL_COMPANY`:** blank-check companies (SEC SIC 6770) are excluded in code before the AI.
* **`LINK_NOT_ARTICLE`:** the link must be the article, filing or press release, not a topic/tag/quote/listing page. Alpaca News items from unknown domains get trust 0.3.
* **Acquirer side:** a company announcing it is buying another is `neutral` unless the same release raises guidance or states accretion.
* **Size vs company:** the AI sees the market cap (SEC shares outstanding x last price); a contract or purchase agreement under 2% of market cap cannot have materiality >= 3 (enforced in code too).
* **Best score first:** at pre-open/open the daily slots are filled by highest score, not arrival order.
* **Unverified sender:** mail from exactly `RULES_FROM` that fails SPF/DKIM may only tighten the rules.
* **Reset before the pilot:** database cleared (settings version 1 = the rules above), sources back to starting trust; `scripts/reset_pilot.py`.

**About the KO order:** the KO buy and sell in the Alpaca paper account's history are build tests made before the pilot (a 5-share bracket order and its manual close on 16 Dec 2026). They are not pilot trades.

## Scripts
`scripts/simulate.py` re-scores recent news under the current rules without placing orders (result of the final run: `sim_out.txt`); `scripts/funnel.py` shows the news funnel; `scripts/reset_pilot.py --dry-run | --yes`.

## Manager feedback loop

* **Skip → BUY (Screening page).** Every SKIP row has a "Change to BUY" button. The manager must type a reason; the system then re-checks the hard
  safety rules (8%/10% cap, cash floor, daily and risk limits, tradable/price/volume gates, shell companies, banned names, offer-capped targets,
  already up 5% since the news, link must open, pilot window) and shows the planned order. Judgement rules (not positive, not new, score below the bar,
  materiality) can be overridden. The manager then answers "Buy now?": Yes places the paper order (or queues it for the next open if the market is
  closed) with the usual stop, target and 3-day exit, labelled MANUAL OVERRIDE; No places nothing and keeps the reason as feedback.
* **"Should not have been bought" (Manager page, trade journal).** A reason (and optional category) is stored; optionally the open position is sold at
  market or a queued buy is cancelled. If the same source is flagged again its trust drops by 0.05 (recorded as a trust change).
* **Learning.** All feedback is stored in the `feedback` table with the outcome once the trade closes, listed on the Manager page, and the latest ten
  items are added to the scoring prompt as "lessons from the manager" (they inform judgement and never override the rules).
