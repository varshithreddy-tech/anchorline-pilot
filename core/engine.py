"""The four jobs. AI reads; code decides. Every job is idempotent and time-budgeted."""
from __future__ import annotations
import time
from datetime import date, datetime, timedelta, timezone

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError

from core import config, rules, schedule, settings as settings_store
from core.config import env
from storage.db import init_db, kv_get, kv_set, session
from storage.models import Candidate, EmailMsg, NewsItem, RunLog, Snapshot, Source, Trade, now

MAX_DETAIL_FETCH = 40      # SEC filing pages opened per run (rate-limited, budgeted)
JUDGE_CHUNK = 6            # items per budget check; the model call itself is batched by 3
STALE_RUN_MINUTES = 10


class Budget:
    def __init__(self, seconds=None):
        self.end = time.monotonic() + (seconds or config.RUN_BUDGET_SECONDS)

    def left(self):
        return self.end - time.monotonic()

    def expired(self, reserve: float = 0):
        return self.left() <= reserve


# ------------------------------------------------------------------ job runner
def run_job(job: str, force: bool = False) -> dict:
    assert job in ("preopen", "open", "intraday", "close")
    from broker import alpaca_client as ac
    ac.assert_paper()
    init_db()
    budget = Budget()
    nowu = datetime.now(timezone.utc)
    cal, clock, open_utc, close_utc = ac.today_session()
    et_today = clock.timestamp.astimezone(ac._et()).date()
    day = et_today.isoformat()
    try:
        prev_close = ac.previous_close(et_today)
    except Exception:  # noqa: BLE001
        prev_close = None
    ctx = dict(day=day, et_today=et_today, clock=clock, open_utc=open_utc, close_utc=close_utc, budget=budget, force=force, job=job,
               prev_close_utc=prev_close, trading_day=cal is not None, market_open=bool(clock.is_open))
    in_pilot = _in_pilot(et_today)
    if cal is None or not in_pilot:
        return _run_inbox_only(job, ctx, "not a trading day" if cal is None else "outside pilot window")
    if not force and not schedule.in_window(job, nowu, open_utc, close_utc):
        return {"job": job, "status": "skipped", "why": "outside this job's window today (cron fires at both DST times)"}
    slot = schedule.slot_for(job, nowu, day) if not force else f"{day}:{job}:force:{int(nowu.timestamp())}"
    with session() as s:
        row = _claim(s, job, slot, day)
        if row is None:
            return {"job": job, "status": "already_ran", "slot": slot}
        rid = row.id
    detail, status = {}, "OK"
    try:
        with session() as s:
            fn = {"preopen": job_preopen, "open": job_open, "intraday": job_intraday, "close": job_close}[job]
            detail = fn(s, ctx) or {}
            if detail.get("errors"):
                status = "PARTIAL"
    except Exception as e:  # noqa: BLE001
        status, detail = "ERROR", {"error": f"{type(e).__name__}: {e}"[:500]}
    with session() as s:
        r = s.get(RunLog, rid)
        r.status, r.detail, r.finished_at = status, detail, now()
    return {"job": job, "status": status.lower(), "slot": slot, "detail": detail}


def _in_pilot(d: date) -> bool:
    a, b = env("PILOT_START"), env("PILOT_END")
    if a and d < date.fromisoformat(a):
        return False
    if b and d > date.fromisoformat(b):
        return False
    return True


def _claim(s, job, slot, day):
    row = s.execute(select(RunLog).where(RunLog.job == job, RunLog.slot == slot)).scalar_one_or_none()
    if row:
        stale = row.status == "RUNNING" and (now() - row.started_at.replace(tzinfo=timezone.utc)) > timedelta(minutes=STALE_RUN_MINUTES)
        if row.status in ("ERROR",) or stale:
            row.status, row.started_at, row.detail = "RUNNING", now(), {"retry": True}
            s.flush()
            return row
        return None
    row = RunLog(job=job, slot=slot, run_date=day, status="RUNNING")
    s.add(row)
    try:
        s.flush()
    except IntegrityError:
        s.rollback()
        return None
    return row


def _run_inbox_only(job, ctx, why):
    """Non-trading day / outside the pilot: do nothing except the inbox check."""
    init_db()
    try:
        with session() as s:
            _, cur = settings_store.current(s)
            ib = inbox_step(s, ctx, cur, allow_trading=False)
        return {"job": job, "status": "inbox_only", "why": why, "inbox": ib}
    except Exception as e:  # noqa: BLE001
        return {"job": job, "status": "inbox_only", "why": why, "inbox_error": str(e)[:200]}


# ------------------------------------------------------------------ account helpers
def account_state():
    from broker import alpaca_client as ac
    a = ac.get_account()
    return float(a.equity), float(a.cash)


def positions_map():
    from broker import alpaca_client as ac
    return {p.symbol: p for p in ac.retry(lambda: ac.trading().get_all_positions())}


def take_snapshot(s, ctx):
    from broker import market_data as md
    eq, cash = account_state()
    try:
        spy = md.latest_price("SPY")
    except Exception:  # noqa: BLE001
        spy = None
    s.add(Snapshot(day=ctx["day"], equity=eq, cash=cash, spy=spy))
    try:  # display only: remember each position's price for the dashboard
        from storage.db import kv_set
        from storage.models import now as _now
        kv_set(s, "position_prices", {"as_of": _now().isoformat(),
                                      "prices": {sym: float(p.current_price) for sym, p in positions_map().items()}})
    except Exception:  # noqa: BLE001
        pass
    s.flush()
    return eq, cash


def trading_days(ctx, start: date) -> list[date]:
    from broker import alpaca_client as ac
    return ac.trading_days_between(start, ctx["et_today"])


def day_number(t: Trade, ctx) -> int:
    if not t.buy_date:
        return 0
    bd = date.fromisoformat(t.buy_date)
    return rules.trading_day_number(bd, ctx["et_today"], trading_days(ctx, bd))


# ------------------------------------------------------------------ inbox
def inbox_step(s, ctx, cur, allow_trading=True) -> dict:
    from ai import parse_email
    from core import email_rules
    from mail import inbox, send
    if not env("SYSTEM_EMAIL") or not env("SYSTEM_EMAIL_APP_PASSWORD") or not env("SYSTEM_EMAIL_INBOX_ADDRESS"):
        return {"checked": False, "why": "email credentials / SYSTEM_EMAIL_INBOX_ADDRESS not configured"}
    res = {"checked": True, "messages": 0, "handled": []}
    try:
        msgs = inbox.fetch_unread()
    except Exception as e:  # noqa: BLE001
        return {"checked": False, "why": f"IMAP failed: {e}"[:200]}
    done = []
    for m in msgs:
        res["messages"] += 1
        out = email_rules.process(s, m, lambda sub, body: parse_email.parse(s, sub, body))
        if out.status == "DUPLICATE":
            done.append(m.message_id)
            continue
        res["handled"].append({"from": m.sender, "subject": m.subject[:80], "status": out.status})
        if out.recheck:
            res["recheck"] = True
        if out.reply:
            try:
                send.send(m.sender, f"Re: {m.subject}", out.reply, in_reply_to=m.message_id)
            except Exception as e:  # noqa: BLE001
                res.setdefault("errors", []).append(f"ack failed: {e}"[:150])
        done.append(m.message_id)
        s.commit()
    if not allow_trading:
        res.pop("recheck", None)
    return res


# ------------------------------------------------------------------ position enforcement
def enforce_positions(s, ctx, cur) -> list[str]:
    """Trim over-cap positions, sell banned tickers / over-age positions after a rule change. Market hours only."""
    from broker import orders
    log = []
    if not ctx["market_open"]:
        return log
    eq, _ = account_state()
    pos = positions_map()
    for t in s.execute(select(Trade).where(Trade.status == "OPEN")).scalars():
        p = pos.get(t.ticker)
        if p is None:
            continue
        qty, price = int(float(p.qty)), float(p.current_price)
        ban = banned_reason(s, t.ticker, cur)
        if ban:
            o = orders.market_sell(t, qty, "rulechg")
            t.sell_order_id, t.exit_reason, t.status = str(o.id), "RULE_CHANGE", "CLOSING"
            t.exit_note += f"{ctx['day']}: sold - banned by new rule ({ban[1]}); "
            log.append(f"{t.ticker}: sold ({ban[0].lower()})")
            continue
        if cur.get("max_holding_days", 3) < 3 and day_number(t, ctx) >= cur["max_holding_days"]:
            o = orders.market_sell(t, qty, "rulechg")
            t.sell_order_id, t.exit_reason, t.status = str(o.id), "RULE_CHANGE", "CLOSING"
            t.exit_note += f"{ctx['day']}: sold - holding limit now {cur['max_holding_days']} days; "
            log.append(f"{t.ticker}: sold (holding limit)")
            continue
        n = rules.trim_shares(qty, price, eq, cur["max_position_pct"])
        if n > 0:
            orders.market_sell(t, n, f"trim{ctx['day']}")
            time.sleep(2)
            remaining = qty - n
            t.exit_note += f"{ctx['day']}: trimmed {n} sh - position {qty * price / eq * 100:.1f}% > cap {cur['max_position_pct']}% (RULE_CHANGE); "
            t.shares = remaining
            try:
                orders.place_oco_exit(t, remaining, tag=f"trim{ctx['day']}")
                t.exits_replaced += f"{ctx['day']}: stop/target re-placed after trim; "
            except Exception as e:  # noqa: BLE001
                log.append(f"{t.ticker}: could not re-place exits: {e}")
            log.append(f"{t.ticker}: trimmed {n} shares (RULE_CHANGE)")
    return log


def ensure_exits(s, ctx) -> list[str]:
    """If a position has no live stop/target (e.g. a DAY bracket expired), re-place them and record that we did."""
    from broker import orders
    log = []
    pos = positions_map()
    for t in s.execute(select(Trade).where(Trade.status == "OPEN")).scalars():
        if t.ticker not in pos:
            continue
        try:
            if not orders.open_sell_orders(t.ticker):
                orders.place_oco_exit(t, int(float(pos[t.ticker].qty)), tag=f"re{ctx['day']}")
                t.exits_replaced += f"{ctx['day']}: no live exits found, stop {t.stop} / target {t.target} re-placed; "
                log.append(f"{t.ticker}: exits re-placed")
        except Exception as e:  # noqa: BLE001
            log.append(f"{t.ticker}: ensure_exits failed: {e}"[:150])
    return log


# ------------------------------------------------------------------ news -> candidates
def news_pipeline(s, ctx, cur, queue_only: bool) -> dict:
    """Fetch -> dedupe -> filter (fast model) -> judge (strong model) -> code decides. Returns stats."""
    from ai import qualify
    from news import edgar, sources
    stats = {"sources": [], "read": 0, "candidates": 0, "queued": 0, "placed": 0, "errors": []}
    last = kv_get(s, "last_news_fetch")
    since = datetime.fromisoformat(last["at"]) if last else now() - timedelta(hours=24)
    since = max(since - timedelta(minutes=20), now() - timedelta(hours=36))
    stats["sources"] = sources.fetch_all(s, since, ctx["budget"])
    kv_set(s, "last_news_fetch", {"at": now().isoformat()})
    sources.dedupe_recent(s)
    stats["read"] = sum(x["fetched"] for x in stats["sources"])
    stats["errors"] += [f"{x['source']}: {x['failure']}" for x in stats["sources"] if x["failure"]]
    # everything published since the previous regular-session close can still matter (overnight news counts as fresh at the open)
    pc = ctx.get("prev_close_utc")
    cutoff = min(now() - timedelta(hours=12), pc) if pc else now() - timedelta(hours=24)
    cutoff = max(cutoff, now() - timedelta(hours=96))
    rows = s.execute(select(NewsItem).where(NewsItem.status == "NEW", NewsItem.ticker.is_not(None), NewsItem.published_at >= cutoff)
                     .order_by(NewsItem.published_at.desc())).scalars().all()
    rows.sort(key=lambda r: (r.source.tier, -(r.published_at if r.published_at.tzinfo else r.published_at.replace(tzinfo=timezone.utc)).timestamp()))
    # old / blocked items never reach the AI
    work = []
    for r in rows:
        why = banned_reason(s, r.ticker, cur)
        if why:
            _reject(s, r, ctx, why[0], why[1])
        elif r.source.muted:
            _reject(s, r, ctx, "SOURCE_MUTED", "source trust below 0.4: read and logged, cannot trigger trades")
        else:
            work.append(r)
    # cheap universe gate BEFORE any AI call: foreign tickers, penny stocks and illiquid names never use an AI slot
    try:
        from broker import market_data as md
        gate = md.universe_check([r.ticker for r in work], cur)
        keep_rows = []
        for r in work:
            g = gate.get(r.ticker)
            if g:
                _reject(s, r, ctx, g[0], g[1])
            else:
                keep_rows.append(r)
        work = keep_rows
    except Exception as e:  # noqa: BLE001
        stats["errors"].append(f"universe gate skipped: {e}"[:160])
    # blank-check / shell companies (SIC 6770): never traded, never sent to the AI
    from news import sectors as _sec
    keep_rows = []
    for r in work:
        try:
            info = _sec.lookup(s, r.ticker)
        except Exception:  # noqa: BLE001
            info = {}
        if str(info.get("sic") or "") == "6770":
            _reject(s, r, ctx, "SHELL_COMPANY", f"blank-check / shell company (SIC 6770 {info.get('desc', '')}): never traded")
        else:
            keep_rows.append(r)
    work = keep_rows
    # EVERY tradable item is scored: no headline pre-filter and no per-run item cap. The run budget is the only limit;
    # anything not reached stays NEW and is picked up first by the next run.
    stats["scored"] = 0
    if not work or ctx["budget"].expired(60):
        stats["backlog"] = len(work)
        return stats
    held_warn = []
    judged: list = []
    for k in range(0, len(work), JUDGE_CHUNK):
        if ctx["budget"].expired(50):
            break
        items = []
        for r in work[k:k + JUDGE_CHUNK]:
            text, filing_items = "", []
            if r.source.key == "sec_8k" and stats.get("_details", 0) < MAX_DETAIL_FETCH and not ctx["budget"].expired(90):
                try:
                    filing_items, text = edgar.fetch_detail(r.url)
                    stats["_details"] = stats.get("_details", 0) + 1
                except Exception as e:  # noqa: BLE001
                    stats["errors"].append(f"edgar detail {r.ticker}: {e}"[:120])
                if filing_items and not edgar.relevant(filing_items):
                    _reject(s, r, ctx, "NOT_NEW_INFO", f"8-K items {filing_items} are not market-moving events")
                    continue
            from broker import market_data as _md
            from news import fundamentals
            try:
                mc = fundamentals.market_cap(s, r.ticker, _md.LAST_CLOSE.get(r.ticker))
            except Exception:  # noqa: BLE001
                mc = None
            ctx.setdefault("mcap", {})[r.ticker] = mc
            hint = edgar.item_hint(filing_items)
            items.append(dict(row=r, title=r.title, summary=(("8-K items: " + ", ".join(filing_items) + (f" ({hint})" if hint else "") + ". ") if filing_items else "") + r.summary,
                              text=text, ticker=r.ticker, company=r.company, url=r.url, published_at=r.published_at.isoformat(),
                              source=r.source.name, market_cap=mc))
        if not items:
            continue
        try:
            forms = qualify.judge(s, items, cur)
        except Exception as e:  # noqa: BLE001
            stats["errors"].append(f"judge failed: {e}"[:200])
            break
        s.commit()
        for idx, it in enumerate(items):
            it["row"].status = "SCORED"
            judged.append((it["row"], forms.get(idx)))
    # highest score first: the daily slots are filled best-first, not in arrival order
    judged.sort(key=lambda p_: -_prelim_score(p_[0], p_[1], ctx, cur))
    for r, form in judged:
        decide_and_act(s, ctx, cur, r, form, queue_only, stats, held_warn)
        stats["scored"] += 1
    s.commit()
    stats["backlog"] = sum(1 for r in work if r.status == "NEW")
    stats.pop("_details", None)
    if held_warn:
        k = f"warnings:{ctx['day']}"
        kv_set(s, k, {"items": (kv_get(s, k, {"items": []})["items"]) + held_warn})
    return stats


def _eff_materiality(form, ticker: str, ctx) -> int:
    """Size vs company: a contract / purchase agreement worth under 2% of market cap cannot have materiality >= 3 (code backs the prompt)."""
    mc = (ctx.get("mcap") or {}).get(ticker)
    if form.contract_value_usd and mc and form.contract_value_usd < 0.02 * mc:
        return min(form.materiality, 2)
    return form.materiality


def _prelim_score(r, form, ctx, cur) -> float:
    if form is None or hasattr(form, "kind"):
        return -1.0
    pub = r.published_at if r.published_at.tzinfo else r.published_at.replace(tzinfo=timezone.utc)
    fr = rules.session_freshness(pub, now(), ctx.get("prev_close_utc"), ctx["open_utc"], ctx["close_utc"], ctx.get("job", ""),
                                 cur["freshness_steps"], cur.get("freshness_late", 0.5), cur.get("freshness_overnight", 1.0))
    return rules.score(_eff_materiality(form, r.ticker, ctx), r.source.trust, fr)


def banned_reason(s, ticker: str, cur) -> tuple[str, str] | None:
    """HARD filter (code, before any AI): banned ticker or banned sector. Returns (decision, detail) or None."""
    from news import sectors
    if (ticker or "").upper() in {x.upper() for x in (cur.get("banned_tickers") or [])}:
        return "BANNED_TICKER", "ticker banned by rule"
    bans = cur.get("banned_sectors") or []
    if bans:
        try:
            info = sectors.lookup(s, ticker)
        except Exception as e:  # noqa: BLE001
            info = {"sector": "Unknown", "desc": str(e)[:80]}
        why = sectors.banned_match(info, bans)
        if why:
            return "BANNED_SECTOR", why
    return None


def _reject(s, news: NewsItem, ctx, code: str, detail: str, form: dict | None = None, **kw):
    news.status = "SCORED" if form else news.status if news.status != "NEW" else "FILTERED_OUT"
    c = Candidate(news_item_id=news.id, ticker=news.ticker or "", run_date=ctx["day"], form=form or {}, decision=code, detail=detail, **kw)
    s.add(c)
    s.flush()
    return c


def decide_and_act(s, ctx, cur, r: NewsItem, form, queue_only: bool, stats: dict, held_warn: list):
    from broker import market_data as md, orders
    from news import http
    if form is None or hasattr(form, "kind"):      # None or qualify.AIFailure
        why = str(form) if form is not None else "model returned no usable form"
        stats["errors"].append(f"AI_ERROR {r.ticker}: {why}"[:160])
        _reject(s, r, ctx, "AI_ERROR", why)
        return
    fd = form.model_dump()
    pub = r.published_at if r.published_at.tzinfo else r.published_at.replace(tzinfo=timezone.utc)
    fr = rules.session_freshness(pub, now(), ctx.get("prev_close_utc"), ctx["open_utc"], ctx["close_utc"], ctx.get("job", ""),
                                 cur["freshness_steps"], cur.get("freshness_late", 0.5), cur.get("freshness_overnight", 1.0))
    mat = _eff_materiality(form, r.ticker, ctx)
    sc = rules.score(mat, r.source.trust, fr)
    kw = dict(trust=r.source.trust, freshness=fr, score=sc)
    stats["candidates"] += 1
    held = s.execute(select(Trade).where(Trade.ticker == r.ticker, Trade.status.in_(["QUEUED", "SUBMITTED", "OPEN", "CLOSING"]))).scalars().first()
    if form.direction == "negative" and held is not None:
        held_warn.append(f"WARNING: negative news on held position {r.ticker}: {form.reason} ({r.url})")
    if form.direction != "positive":
        return _reject(s, r, ctx, "NOT_POSITIVE", f"direction {form.direction}; long-only", fd, **kw)
    if not form.is_new_information:
        return _reject(s, r, ctx, "NOT_NEW_INFO", "not new information", fd, **kw)
    if form.previously_announced and not form.terms_changed:
        return _reject(s, r, ctx, "NOT_NEW_INFO", "completion / approval / repeat of something already announced, terms unchanged", fd, **kw)
    if not form.is_fact_not_opinion:
        return _reject(s, r, ctx, "NOT_FACT", "opinion, not a verifiable fact", fd, **kw)
    if form.violates_constraints:
        return _reject(s, r, ctx, "FREE_TEXT_CONSTRAINT", form.constraint_note or "violates a committee constraint", fd, **kw)
    if mat < cur.get("min_materiality", 3):
        extra = f" (AI said {form.materiality}; contract ${form.contract_value_usd:,.0f} is under 2% of market cap)" if mat != form.materiality else ""
        return _reject(s, r, ctx, "MATERIALITY_TOO_LOW", f"materiality {mat} < {cur.get('min_materiality', 3)}: never trades{extra}", fd, **kw)
    if sc < cur["score_bar"]:
        return _reject(s, r, ctx, "SCORE_BELOW_BAR",
                       f"score {sc:.2f} = materiality {mat} x trust {r.source.trust:.2f} x freshness {fr} < bar {cur['score_bar']}", fd, **kw)
    if cur.get("pause_trading"):
        return _reject(s, r, ctx, "PAUSED", "trading paused by rule", fd, **kw)
    pilot_end = env("PILOT_END")
    if pilot_end and ctx["et_today"].isoformat() >= pilot_end:
        return _reject(s, r, ctx, "PILOT_ENDING", "pilot ends today; no new positions", fd, **kw)
    if held is not None:
        return _reject(s, r, ctx, "ALREADY_HELD", "already held or queued", fd, **kw)
    ok, why = md.asset_tradable(r.ticker)
    if not ok:
        return _reject(s, r, ctx, "NOT_TRADABLE", why, fd, **kw)
    atr, avgvol, last_close = md.atr_and_volume(r.ticker, cur["atr_period"])
    price = None
    try:
        price = md.latest_price(r.ticker) or last_close
    except Exception:  # noqa: BLE001
        price = last_close
    if not price or atr is None:
        return _reject(s, r, ctx, "NO_PRICE_DATA", "no price/ATR data", fd, **kw)
    if price < cur["min_price"]:
        return _reject(s, r, ctx, "PRICE_BELOW_MIN", f"price {price:.2f} < {cur['min_price']}", fd, **kw)
    if avgvol < cur["min_avg_volume"]:
        return _reject(s, r, ctx, "LOW_VOLUME", f"avg volume {avgvol:,.0f} < {cur['min_avg_volume']:,}", fd, **kw)
    if form.is_takeover_target:       # cash, or cash + rights: upside is capped at the offer; if the price is not stated it cannot be shown
        stop_ = rules.stop_price(price, atr, cur["stop_atr_mult"], cur["stop_min_pct"], cur["stop_max_pct"])
        if form.offer_price_per_share <= 0:
            return _reject(s, r, ctx, "CAPPED_BY_OFFER", "target of an offer whose per-share price is not stated: upside cannot be shown", fd, **kw)
        ok_, up, need = rules.offer_cap_check(price, stop_, form.offer_price_per_share, cur["target_r"])
        if not ok_:
            return _reject(s, r, ctx, "CAPPED_BY_OFFER",
                           f"cash offer {form.offer_price_per_share:.2f} - price {price:.2f} = upside {up:.2f} < target distance {need:.2f} ({cur['target_r']}R)", fd, **kw)
    ref = md.reference_price_for_news(r.ticker, r.published_at)
    if ref and (price / ref - 1) * 100 > cur["max_move_since_news_pct"]:
        return _reject(s, r, ctx, "ALREADY_MOVED_5PCT", f"up {(price / ref - 1) * 100:.1f}% since the news (ref {ref:.2f} -> {price:.2f})", fd, **kw)
    from news import links as _links
    oka, whya = _links.article_check(r.url)
    if not oka:
        return _reject(s, r, ctx, "LINK_NOT_ARTICLE", f"link is not the article/filing/press release itself: {whya} ({r.url})", fd, **kw)
    okl, whyl = http.link_opens(r.url)
    if not okl:
        return _reject(s, r, ctx, "LINK_NOT_OPEN", f"news link does not open: {whyl}", fd, **kw)
    plan = plan_trade(s, ctx, cur, score_=sc, price=price, atr=atr)
    if plan["code"] != "OK":
        return _reject(s, r, ctx, plan["code"], plan["detail"], fd, **kw)
    op = orders.make_op_id(r.ticker, r.url, ctx["day"])
    if s.execute(select(Trade).where(Trade.op_id == op)).scalar_one_or_none():
        return _reject(s, r, ctx, "ALREADY_HELD", "same operation already recorded", fd, **kw)
    cand = Candidate(news_item_id=r.id, ticker=r.ticker, run_date=ctx["day"], form=fd, decision="QUEUED", op_id=op,
                     detail=f"{plan['pct']}% size, {plan['shares']} sh @ ~{price:.2f}", **kw)
    s.add(cand)
    s.flush()
    t = Trade(op_id=op, candidate_id=cand.id, source_id=r.source_id, ticker=r.ticker, status="QUEUED", shares=plan["shares"],
              plan_price=price, stop=plan["stop"], target=plan["target"], atr=atr, queued_date=ctx["day"],
              reason=form.reason, news_url=r.url, score=sc,
              breakdown=dict(materiality=form.materiality, trust=r.source.trust, freshness=fr, score=sc, size_pct=plan["pct"],
                             event_type=form.event_type, source=r.source.name, published_at=pub.isoformat()))
    s.add(t)
    s.flush()
    stats["queued"] += 1
    if not queue_only and ctx["market_open"]:
        place_queued(s, ctx, cur, t, cand)
        if t.status == "SUBMITTED":
            stats["placed"] += 1


def plan_trade(s, ctx, cur, score_, price, atr, exclude_trade_id=None) -> dict:
    eq, cash = account_state()
    tiers = cur["size_tiers"]
    pct = rules.size_pct_for_score(score_, tiers, cur["max_position_pct"])
    if cur.get("major_release_day"):
        pct = rules.reduce_one_tier(pct, tiers)
    if pct <= 0:
        return dict(code="SCORE_BELOW_BAR", detail="below lowest size tier")
    queued = [t for t in s.execute(select(Trade).where(Trade.status == "QUEUED")).scalars() if t.id != exclude_trade_id]
    reserved = sum(t.shares * t.plan_price for t in queued)
    shares = rules.shares_for(eq, cash, price, pct, cur["min_cash_pct"], reserved)
    if shares < 1:
        return dict(code="CASH_FLOOR", detail=f"cash {cash:,.0f} (minus {reserved:,.0f} reserved) leaves no room above the {cur['min_cash_pct']}% floor")
    stop = rules.stop_price(price, atr, cur["stop_atr_mult"], cur["stop_min_pct"], cur["stop_max_pct"])
    target = rules.target_price(price, stop, cur["target_r"])
    open_pos = [dict(entry=t.entry_price or t.plan_price, stop=t.stop, shares=t.shares)
                for t in s.execute(select(Trade).where(Trade.status.in_(["QUEUED", "SUBMITTED", "OPEN", "CLOSING"]))).scalars()
                if t.id != exclude_trade_id]
    today_closed = [t.pnl for t in s.execute(select(Trade).where(Trade.status == "CLOSED")).scalars()
                    if t.closed_at and t.closed_at.astimezone(timezone.utc).date().isoformat() == ctx["day"] and t.pnl is not None]
    n_today = s.query(Trade).filter(Trade.queued_date == ctx["day"], Trade.status.in_(["QUEUED", "SUBMITTED", "OPEN", "CLOSING", "CLOSED"]),
                                    Trade.id != (exclude_trade_id or -1)).count()
    ok, code = rules.can_open_trade(equity=eq, cash=cash - reserved, new_cost=shares * price, new_risk=(price - stop) * shares,
                                    open_positions=open_pos, realised_pnls_today=today_closed, new_trades_today=n_today, s=cur)
    if not ok:
        return dict(code=code, detail=f"portfolio rule {code} (equity {eq:,.0f}, cash {cash:,.0f})")
    return dict(code="OK", pct=pct, shares=shares, stop=stop, target=target, price=price)


def place_queued(s, ctx, cur, t: Trade, cand: Candidate | None):
    """Open-run re-check: price not already up >5%, rules still pass; then ONE bracket order."""
    from broker import market_data as md, orders
    cand = cand or s.get(Candidate, t.candidate_id)
    if cur.get("pause_trading"):
        return _cancel(s, t, cand, "PAUSED", "trading paused before placement")
    price = md.latest_price(t.ticker)
    ref = md.reference_price_for_news(t.ticker, datetime.fromisoformat(t.breakdown["published_at"]))
    if not price:
        return _cancel(s, t, cand, "NO_PRICE_DATA", "no live price at open")
    if ref and (price / ref - 1) * 100 > cur["max_move_since_news_pct"]:
        return _cancel(s, t, cand, "ALREADY_MOVED_5PCT", f"up {(price / ref - 1) * 100:.1f}% since the news at the open")
    if price < cur["min_price"]:
        return _cancel(s, t, cand, "PRICE_BELOW_MIN", f"price {price:.2f}")
    plan = plan_trade(s, ctx, cur, score_=t.score, price=price, atr=t.atr, exclude_trade_id=t.id)
    if plan["code"] != "OK":
        return _cancel(s, t, cand, plan["code"], plan["detail"])
    t.shares, t.plan_price, t.stop, t.target = plan["shares"], price, plan["stop"], plan["target"]
    try:
        o, note = orders.place_bracket(t)
    except Exception as e:  # noqa: BLE001
        t.status = "FAILED"
        t.exit_note += f"order failed: {e}"[:300]
        if cand:
            cand.decision, cand.detail = "ORDER_FAILED", str(e)[:200]
        return
    t.buy_order_id, t.status, t.buy_date = str(o.id), "SUBMITTED", ctx["day"]
    if "DAY" in note:
        t.exits_replaced += note + "; "
    if cand:
        cand.decision, cand.detail = "TRADED", f"{plan['shares']} sh bracket order {o.id}"


def _cancel(s, t, cand, code, detail):
    t.status = "CANCELLED"
    t.exit_note += f"{code}: {detail}"
    if cand:
        cand.decision, cand.detail = code, detail


# ------------------------------------------------------------------ jobs
def sync_all(s, ctx, cur) -> list[str]:
    from broker import sync
    return sync.sync_trades(s, cur)


def job_preopen(s, ctx):
    from mail import report
    _, cur = settings_store.current(s)
    errors, out = [], {}
    try:
        take_snapshot(s, ctx)
    except Exception as e:  # noqa: BLE001
        errors.append(f"snapshot: {e}"[:150])
    out["sync"] = _safe(lambda: sync_all(s, ctx, cur), errors)
    out["inbox"] = _safe(lambda: inbox_step(s, ctx, cur), errors) or {}
    _, cur = settings_store.current(s)  # rules may just have changed
    out["news"] = _safe(lambda: news_pipeline(s, ctx, cur, queue_only=True), errors)
    out["report"] = _safe(lambda: report.send_daily(s, ctx), errors)
    out["errors"] = errors
    return out


def job_open(s, ctx):
    _, cur = settings_store.current(s)
    errors, out = [], {}
    out["inbox"] = _safe(lambda: inbox_step(s, ctx, cur), errors)
    _, cur = settings_store.current(s)
    out["enforce"] = _safe(lambda: enforce_positions(s, ctx, cur), errors)
    placed = []
    for t in s.execute(select(Trade).where(Trade.status == "QUEUED")).scalars().all():
        if t.queued_date and t.queued_date < ctx["day"] and (date.fromisoformat(ctx["day"]) - date.fromisoformat(t.queued_date)).days > 4:
            _cancel(s, t, s.get(Candidate, t.candidate_id), "STALE_QUEUE", "queued too long ago")
            continue
        _safe(lambda t=t: place_queued(s, ctx, cur, t, None), errors)
        s.commit()
        placed.append(f"{t.ticker}:{t.status}")
    time.sleep(3)
    out["placed"] = placed
    out["sync"] = _safe(lambda: sync_all(s, ctx, cur), errors)
    out["exits"] = _safe(lambda: ensure_exits(s, ctx), errors)
    _safe(lambda: take_snapshot(s, ctx), errors)
    out["errors"] = errors
    return out


def job_intraday(s, ctx):
    _, cur = settings_store.current(s)
    errors, out = [], {}
    out["inbox"] = _safe(lambda: inbox_step(s, ctx, cur), errors)
    _, cur = settings_store.current(s)
    out["enforce"] = _safe(lambda: enforce_positions(s, ctx, cur), errors)
    out["news"] = _safe(lambda: news_pipeline(s, ctx, cur, queue_only=False), errors)
    out["sync"] = _safe(lambda: sync_all(s, ctx, cur), errors)
    out["exits"] = _safe(lambda: ensure_exits(s, ctx), errors)
    _safe(lambda: take_snapshot(s, ctx), errors)
    out["errors"] = errors
    return out


def job_close(s, ctx):
    from broker import orders
    _, cur = settings_store.current(s)
    errors, out = [], {}
    out["inbox"] = _safe(lambda: inbox_step(s, ctx, cur), errors)
    _, cur = settings_store.current(s)
    out["sync_before"] = _safe(lambda: sync_all(s, ctx, cur), errors)
    pilot_end = env("PILOT_END")
    last_day = bool(pilot_end) and ctx["et_today"].isoformat() >= pilot_end
    sold = []
    pos = positions_map()
    for t in s.execute(select(Trade).where(Trade.status == "OPEN")).scalars().all():
        due_pilot = last_day
        due_day = day_number(t, ctx) >= cur["max_holding_days"]
        if not (due_pilot or due_day):
            continue
        p = pos.get(t.ticker)
        if p is None:
            continue
        reason = "PILOT_END" if due_pilot else "DAY_3_EXIT"
        try:
            o = orders.market_sell(t, int(float(p.qty)), "exit")
            t.sell_order_id, t.exit_reason, t.status = str(o.id), reason, "CLOSING"
            sold.append(f"{t.ticker}:{reason}")
        except Exception as e:  # noqa: BLE001
            errors.append(f"{t.ticker} exit failed: {e}"[:200])
        s.commit()
    for t in s.execute(select(Trade).where(Trade.status == "QUEUED")).scalars().all():
        if last_day:
            _cancel(s, t, s.get(Candidate, t.candidate_id), "PILOT_ENDING", "pilot over")
    time.sleep(6)
    out["sold"] = sold
    out["sync_after"] = _safe(lambda: sync_all(s, ctx, cur), errors)
    _safe(lambda: take_snapshot(s, ctx), errors)
    from storage.models import LLMCall
    out["cost_today"] = round(sum(c for (c,) in s.execute(select(LLMCall.cost).where(LLMCall.day == now().date().isoformat()))) + config.HOSTING_COST_PER_DAY, 4)
    out["errors"] = errors
    return out


def _safe(fn, errors):
    try:
        return fn()
    except Exception as e:  # noqa: BLE001
        errors.append(f"{getattr(fn, '__name__', 'step')}: {type(e).__name__}: {e}"[:250])
        return None
