"""Daily pre-open report (3.6): built from the DB + Alpaca, sent via SMTP, stored for Karthik's page."""
from __future__ import annotations
from collections import Counter
from datetime import date, datetime, timedelta, timezone

from sqlalchemy import select

from core import config, settings as settings_store
from core.config import env
from storage.db import kv_get
from storage.models import Candidate, EmailMsg, LLMCall, Report, Snapshot, Source, Trade, TrustChange, now

START_EQUITY = 100000.0
CAVEAT = ("Caveat: paper fills assume stops fill at the stop price; in real markets overnight gaps can make losses larger.")


def cost_for_day(s, day: str) -> dict:
    rows = s.execute(select(LLMCall).where(LLMCall.day == day)).scalars().all()
    llm = sum(r.cost for r in rows)
    return dict(day=day, calls=len(rows), tokens_in=sum(r.tokens_in for r in rows), tokens_out=sum(r.tokens_out for r in rows),
                llm=round(llm, 4), hosting=config.HOSTING_COST_PER_DAY, total=round(llm + config.HOSTING_COST_PER_DAY, 4))


def spy_baseline(s, snaps):
    """(open_ts, spy_price) = SPY at the market open of the first snapshot's day. The pre-open run reads a stale pre-market print,
    so the benchmark starts at the official open instead. Cached in kv; falls back to the first snapshot if data is unavailable."""
    from storage.db import kv_get, kv_set
    day = str(snaps[0].day)
    c = kv_get(s, "spy_baseline")
    if c and c.get("day") == day:
        return c["open_ts"], c["price"]
    try:
        from datetime import date as _d, datetime as _dt
        from zoneinfo import ZoneInfo
        from broker import alpaca_client as ac, market_data as md
        d = _d.fromisoformat(day)
        cal = ac.get_calendar(d, d)
        open_ts = cal[0].open.replace(tzinfo=ZoneInfo("America/New_York")).timestamp()
        bar = next((b for b in md.daily_bars("SPY", 10) if b.timestamp.astimezone(ZoneInfo("America/New_York")).date() == d), None)
        if bar is not None:
            kv_set(s, "spy_baseline", {"day": day, "open_ts": open_ts, "price": float(bar.open)})
            return open_ts, float(bar.open)
        after = next((x for x in snaps if x.spy and x.at.timestamp() >= open_ts), None)
        if after:
            return open_ts, after.spy
    except Exception:  # noqa: BLE001
        pass
    return snaps[0].at.timestamp(), snaps[0].spy


def perf(s):
    snaps = s.execute(select(Snapshot).order_by(Snapshot.at)).scalars().all()
    if not snaps:
        return START_EQUITY, None
    return snaps[0].equity, spy_baseline(s, snaps)[1]


def build(s, ctx, equity: float, cash: float, spy_now: float | None, positions: dict, ver: int, cur: dict) -> tuple[str, str]:
    day = ctx["day"]
    subject = f"Anchorline pilot — {day} pre-open report"
    L = ["PAPER TRADING PILOT — no real money", ""]
    start_eq, spy0 = perf(s)
    start_eq = start_eq if start_eq else START_EQUITY
    ret = (equity / START_EQUITY - 1) * 100
    spyr = f"{(spy_now / spy0 - 1) * 100:+.2f}%" if spy0 and spy_now else "n/a yet"
    L += ["1. PORTFOLIO", f"   Equity ${equity:,.2f} | cash ${cash:,.2f} | return since start {ret:+.2f}% | SPY since start {spyr}", ""]
    opened = s.execute(select(Trade).where(Trade.opened_at.is_not(None), Trade.reported.is_(False))).scalars().all()
    closed = s.execute(select(Trade).where(Trade.status == "CLOSED", Trade.reported_close.is_(False))).scalars().all()
    L.append("2. TRADES SINCE LAST REPORT")
    if not opened and not closed:
        L.append("   None.")
    for t in opened:
        L.append(f"   BUY  {t.ticker} {t.shares} sh @ ${t.entry_price:.2f} | stop {t.stop:.2f} target {t.target:.2f} | score {t.score:.2f}")
        L.append(f"        Why: {t.reason}")
        L.append(f"        News: {t.news_url}")
    for t in closed:
        L.append(f"   SELL {t.ticker} {t.shares} sh @ ${t.exit_price:.2f} | {t.exit_reason} | return {t.return_pct:+.2f}% (SPY {t.spy_return_pct if t.spy_return_pct is not None else 0:+.2f}%)")
        L.append(f"        Bought for: {t.reason} | score {t.score:.2f} | {t.news_url}")
    L.append("")
    L.append("3. OPEN POSITIONS")
    openp = s.execute(select(Trade).where(Trade.status.in_(["OPEN", "CLOSING", "SUBMITTED"]))).scalars().all()
    if not openp:
        L.append("   None.")
    for t in openp:
        p = positions.get(t.ticker)
        pl = f"{float(p.unrealized_pl):+,.2f} ({float(p.unrealized_plpc) * 100:+.2f}%)" if p is not None else "n/a"
        from core import engine
        try:
            dn = engine.day_number(t, ctx)
        except Exception:  # noqa: BLE001
            dn = "?"
        L.append(f"   {t.ticker}: {t.shares} sh, entry {t.entry_price} stop {t.stop} target {t.target} | P&L {pl} | day {dn} of {cur['max_holding_days']}")
    L.append("")
    L.append("4. TONIGHT'S PLAN")
    queued = s.execute(select(Trade).where(Trade.status == "QUEUED")).scalars().all()
    if queued:
        for t in queued:
            L.append(f"   Queued: {t.ticker} {t.shares} sh near ${t.plan_price:.2f}, stop {t.stop:.2f}, target {t.target:.2f}, score {t.score:.2f}")
            L.append(f"           {t.reason} ({t.news_url})")
    else:
        cands = s.execute(select(Candidate).where(Candidate.run_date == day)).scalars().all()
        if cands:
            top = ", ".join(f"{k} x{v}" for k, v in Counter(c.decision for c in cands).most_common(4))
            why = f"{len(cands)} news items scored, none passed every rule ({top})"
        else:
            why = "no company news with new hard facts qualified today"
        if cur.get("pause_trading"):
            why = "trading is paused by a rule change"
        L.append(f"   No trades planned — {why}.")
    warn = kv_get(s, f"warnings:{day}", {"items": []})["items"]
    for w in warn:
        L.append(f"   {w}")
    L.append("")
    L.append("5. SOURCE TRUST")
    tcs = s.execute(select(TrustChange).where(TrustChange.reported.is_(False))).scalars().all()
    if not tcs:
        L.append("   No trust changes.")
    for tc in tcs:
        L.append(f"   {tc.source.name}: {tc.old:.2f} -> {tc.new:.2f} ({tc.note})")
    muted = [x.name for x in s.execute(select(Source).where(Source.muted.is_(True))).scalars()]
    L.append(f"   Muted sources: {', '.join(muted) if muted else 'none'}")
    failing = [f"{x.key} ({x.last_error[:60]})" for x in s.execute(select(Source).where(Source.last_status == "failed")).scalars()]
    if failing:
        L.append(f"   Sources failing: {', '.join(failing)}")
    L.append("")
    L.append("6. EMAILS RECEIVED")
    ems = s.execute(select(EmailMsg).where(EmailMsg.reported.is_(False))).scalars().all()
    if not ems:
        L.append("   None.")
    for e in ems:
        flag = "   *** UNVERIFIED SENDER (SPF/DKIM failed): only stricter rule changes were applied *** \n" if e.status == "UNVERIFIED_SENDER" else ""
        if flag:
            L.append(flag.rstrip())
        L.append(f"   From {e.sender}: \"{e.subject[:70]}\" -> {e.handling}")
    L.append(f"   Current rules version: {ver}")
    L.append("")
    done = s.query(Trade).filter(Trade.status == "CLOSED").count()
    L.append("7. PROGRESS")
    L.append(f"   {done} of {cur['target_completed_trades']} completed trades. {_pilot_day_text(ctx)}")
    L.append("")
    cd = cost_for_day(s, (now() - timedelta(days=1)).date().isoformat())
    L.append("8. COST OF RUNNING YESTERDAY")
    L.append(f"   AI: {cd['calls']} calls, {cd['tokens_in']:,} tokens in / {cd['tokens_out']:,} out = ${cd['llm']:.4f}; hosting ${cd['hosting']:.2f}; total ${cd['total']:.4f}")
    L += ["", CAVEAT]
    if env("APP_URL"):
        L.append(f"Dashboard: {env('APP_URL')}/karthik")
    for t in opened:
        t.reported = True
    for t in closed:
        t.reported_close = True
    for tc in tcs:
        tc.reported = True
    for e in ems:
        e.reported = True
    return subject, "\n".join(L)


def _pilot_day_text(ctx) -> str:
    a, b = env("PILOT_START"), env("PILOT_END")
    if not (a and b):
        return "Pilot dates not set."
    try:
        from broker import alpaca_client as ac
        days = ac.trading_days_between(date.fromisoformat(a), date.fromisoformat(b))
        n = len([d for d in days if d <= ctx["et_today"]])
        return f"Day {n} of {len(days)}."
    except Exception:  # noqa: BLE001
        return ""


def send_daily(s, ctx) -> dict:
    from broker import market_data as md
    from mail import send
    ver, cur = settings_store.current(s)
    if s.query(Report).filter(Report.for_date == ctx["day"], Report.sent.is_(True)).count():
        return {"sent": False, "why": "already sent today"}
    from core import engine
    eq, cash = engine.account_state()
    try:
        spy = md.latest_price("SPY")
    except Exception:  # noqa: BLE001
        spy = None
    pos = engine.positions_map()
    subject, body = build(s, ctx, eq, cash, spy, pos, ver, cur)
    to = cur.get("report_to") or config.report_to_default()
    rep = Report(for_date=ctx["day"], subject=subject, body=body, to=to)
    s.add(rep)
    try:
        send.send(to, subject, body)
        rep.sent = True
    except Exception as e:  # noqa: BLE001
        rep.error = str(e)[:300]
        s.flush()
        raise
    s.flush()
    return {"sent": True, "to": to}
