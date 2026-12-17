"""Read-only view models for the dashboard."""
from __future__ import annotations
from collections import Counter, defaultdict
from datetime import timedelta

from sqlalchemy import func, select
from sqlalchemy.orm import joinedload

from core import config, settings as settings_store
from core.config import env
from mail.report import CAVEAT, START_EQUITY, cost_for_day, perf
from storage.db import kv_get, session
from storage.models import Candidate, EmailMsg, LLMCall, NewsItem, Report, RunLog, Setting, Snapshot, Source, Trade, TrustChange, LLMFailure, now


def svg_chart(series: list[tuple[str, list[tuple[float, float]]]], w=720, h=220) -> str:
    """Minimal inline SVG line chart. series: [(label, [(x, y), ...])] with y in index points."""
    pts = [p for _, s in series for p in s]
    if len(pts) < 2:
        return '<p class="muted">Chart appears after the first few runs.</p>'
    xs, ys = [p[0] for p in pts], [p[1] for p in pts]
    x0, x1, y0, y1 = min(xs), max(xs), min(ys), max(ys)
    if y1 - y0 < 0.5:
        y0, y1 = y0 - 0.5, y1 + 0.5
    pad = 28
    sx = lambda x: pad + (x - x0) / ((x1 - x0) or 1) * (w - 2 * pad)  # noqa: E731
    sy = lambda y: h - pad - (y - y0) / (y1 - y0) * (h - 2 * pad)  # noqa: E731
    colors = ["#1f5fbf", "#9a9a9a"]
    out = [f'<svg viewBox="0 0 {w} {h}" role="img" aria-label="chart" style="width:100%;height:auto">']
    out.append(f'<line x1="{pad}" y1="{sy(100)}" x2="{w - pad}" y2="{sy(100)}" stroke="#ccc" stroke-dasharray="4"/>' if y0 < 100 < y1 else "")
    for i, (label, s) in enumerate(series):
        if len(s) < 2:
            continue
        d = " ".join(f"{sx(x):.1f},{sy(y):.1f}" for x, y in s)
        out.append(f'<polyline fill="none" stroke="{colors[i % 2]}" stroke-width="2" points="{d}"/>')
        out.append(f'<text x="{w - pad - 4}" y="{16 + 14 * i}" text-anchor="end" font-size="12" fill="{colors[i % 2]}">{label}</text>')
    out.append(f'<text x="{pad}" y="{h - 8}" font-size="11" fill="#777">index, start = 100 (min {y0:.1f}, max {y1:.1f})</text></svg>')
    return "".join(out)


def curves(s):
    snaps = s.execute(select(Snapshot).order_by(Snapshot.at)).scalars().all()
    if not snaps:
        return [], []
    e0 = snaps[0].equity
    spy0 = next((x.spy for x in snaps if x.spy), None)
    eq = [(x.at.timestamp(), x.equity / e0 * 100) for x in snaps]
    sp = [(x.at.timestamp(), x.spy / spy0 * 100) for x in snaps if x.spy and spy0]
    return eq, sp


def portfolio(s):
    last = s.execute(select(Snapshot).order_by(Snapshot.at.desc()).limit(1)).scalar_one_or_none()
    equity = last.equity if last else START_EQUITY
    cash = last.cash if last else START_EQUITY
    e0, spy0 = perf(s)
    spy_ret = ((last.spy / spy0 - 1) * 100) if last and last.spy and spy0 else None
    ret = (equity / START_EQUITY - 1) * 100
    return dict(equity=equity, cash=cash, ret=ret, spy_ret=spy_ret, as_of=last.at if last else None)


def home():
    return {}


def trade_stats(s):
    closed = s.execute(select(Trade).where(Trade.status == "CLOSED")).scalars().all()
    wins = [t for t in closed if (t.pnl or 0) > 0]
    best = max(closed, key=lambda t: t.pnl or 0, default=None)
    worst = min(closed, key=lambda t: t.pnl or 0, default=None)
    return dict(n=len(closed), wins=len(wins), win_rate=(len(wins) / len(closed) * 100 if closed else None), best=best, worst=worst)


def karthik():
    with session() as s:
        ver, cur = settings_store.current(s)
        eq, sp = curves(s)
        trades = s.execute(select(Trade).order_by(Trade.created_at.desc())).scalars().all()
        for t in trades:
            _ = t.source, t.candidate
        src = s.execute(select(Source).order_by(Source.tier, Source.key)).scalars().all()
        costs = defaultdict(lambda: dict(calls=0, tin=0, tout=0, llm=0.0))
        for c in s.execute(select(LLMCall)).scalars():
            d = costs[c.day]
            d["calls"] += 1
            d["tin"] += c.tokens_in
            d["tout"] += c.tokens_out
            d["llm"] += c.cost
        cost_rows = [dict(day=k, hosting=config.HOSTING_COST_PER_DAY, total=v["llm"] + config.HOSTING_COST_PER_DAY, **v)
                     for k, v in sorted(costs.items(), reverse=True)]
        done = s.query(Trade).filter(Trade.status == "CLOSED").count()
        return dict(
            pf=portfolio(s), px=_prices(s), chart=svg_chart([("Portfolio", eq), ("SPY", sp)]), trades=trades,
            open_trades=[t for t in trades if t.status in ("OPEN", "CLOSING", "SUBMITTED", "QUEUED")],
            sources=src, settings_history=settings_store.history(s), cur=cur, ver=ver,
            emails=s.execute(select(EmailMsg).order_by(EmailMsg.received_at.desc()).limit(50)).scalars().all(),
            costs=cost_rows, done=done, target=cur["target_completed_trades"],
            reports=s.execute(select(Report).order_by(Report.created_at.desc()).limit(30)).scalars().all(),
            runs=s.execute(select(RunLog).order_by(RunLog.started_at.desc()).limit(30)).scalars().all(),
            trust_changes=s.execute(select(TrustChange).options(joinedload(TrustChange.source)).order_by(TrustChange.created_at.desc()).limit(40)).scalars().all(),
            caveat=CAVEAT, pilot=(env("PILOT_START"), env("PILOT_END")),
            failing=[x for x in src if x.last_status == "failed"],
        )


DECISIONS = [
    ("TRADED", "bought (or queued for the open)"), ("QUEUED", "passed every rule; waiting for the market to open"),
    ("NOT_US_LISTED", "gate before the AI: foreign listing / ticker not on Alpaca's US list"), ("LOW_VOLUME", "gate: average daily volume (consolidated) under 500,000 shares"),
    ("PRICE_BELOW_MIN", "gate: share price under $5"), ("MATERIALITY_TOO_LOW", "AI rated the news below 3 of 5: never trades"),
    ("UNVERIFIED_SENDER", "email from the rules address that failed SPF/DKIM: only stricter changes applied"),
    ("SHELL_COMPANY", "blank-check / shell company (SIC 6770): never traded"),
    ("LINK_NOT_ARTICLE", "the link is a topic / listing / quote page, not the article or filing"),
    ("CAPPED_BY_OFFER", "takeover target: upside to the offer price is below the 1.5R target distance"),
    ("BANNED_SECTOR", "HARD block in code: the company's SEC sector (SIC code) is banned, or unknown while a sector ban is active"),
    ("BANNED_TICKER", "HARD block in code: ticker banned by rule"), ("AI_ERROR", "the AI could not score this item after retries; reason shown, never skipped silently"),
    ("NOT_POSITIVE", "long-only: bad or neutral news"), ("NOT_NEW_INFO", "not new information"), ("NOT_FACT", "opinion, not a verifiable fact"),
    ("SCORE_BELOW_BAR", "score under the committee bar"), ("FREE_TEXT_CONSTRAINT", "breaks a committee constraint"),
    ("SOURCE_MUTED", "source trust fell below 0.4"), ("ALREADY_HELD", "already in the portfolio"),
]


def candidates(day: str, decision: str):
    with session() as s:
        q = select(Candidate).order_by(Candidate.created_at.desc()).limit(400)
        if day:
            q = q.where(Candidate.run_date == day)
        if decision:
            q = q.where(Candidate.decision == decision)
        rows = s.execute(q).scalars().all()
        for c in rows:
            _ = c.news, c.news.source
        traded_rows = s.execute(select(Candidate).where(Candidate.decision == "TRADED").order_by(Candidate.created_at.desc())).scalars().all()
        for c in traded_rows:
            _ = c.news, c.news.source
        days = [d for (d,) in s.execute(select(Candidate.run_date).distinct().order_by(Candidate.run_date.desc()))]
        decisions = [d for (d,) in s.execute(select(Candidate.decision).distinct().order_by(Candidate.decision))]
        daily = []
        for d in days[:14]:
            read = s.query(NewsItem).filter(func.date(NewsItem.fetched_at) == d).count()
            cands = s.query(Candidate).filter(Candidate.run_date == d).count()
            traded = s.query(Candidate).filter(Candidate.run_date == d, Candidate.decision == "TRADED").count()
            daily.append(dict(day=d, read=read, cands=cands, traded=traded))
        since = now() - timedelta(hours=24)
        calls = s.query(LLMCall).filter(LLMCall.created_at >= since).count()
        fails = s.query(LLMFailure).filter(LLMFailure.created_at >= since).all()
        by_kind: dict[str, int] = {}
        for f in fails:
            by_kind[f.kind] = by_kind.get(f.kind, 0) + 1
        ai_err = s.query(Candidate).filter(Candidate.created_at >= since, Candidate.decision == "AI_ERROR").count()
        scored = s.query(Candidate).filter(Candidate.created_at >= since).count()
        health = dict(calls=calls, failures=len(fails), recovered=sum(1 for f in fails if f.recovered), by_kind=by_kind,
                      ai_error=ai_err, scored=scored, rate=(100 * ai_err / scored) if scored else 0.0)
        counts = s.execute(select(Candidate.decision, func.count()).group_by(Candidate.decision).order_by(func.count().desc())).all()
        decision_counts = [dict(code=c, n=n) for c, n in counts]
        n_read = s.query(NewsItem).count()
        return dict(decision_counts=decision_counts, n_read=n_read, rows=rows, traded_rows=traded_rows, days=days, decisions=decisions, sel_day=day, sel_dec=decision, daily=daily, health=health, legend=DECISIONS)


def family(fid: str):
    fam = next((f for f in config.families()["families"] if f["id"] == fid), None)
    if fam is None:
        return None
    with session() as s:
        eq, _ = curves(s)
        pf = portfolio(s)
        share = fam["stake_pct"] / 100
        value = pf["equity"] * share
        invested = fam["invested"]
        ret = (value / invested - 1) * 100
        series = [(x, y) for x, y in eq]
        chart = svg_chart([("Your share (index)", series)])
        recent = s.execute(select(Trade).where(Trade.status.in_(["OPEN", "CLOSED", "CLOSING"])).order_by(Trade.created_at.desc()).limit(8)).scalars().all()
        lines = []
        for t in recent:
            if t.status == "CLOSED":
                lines.append(f"Sold {t.ticker}: {'gain' if (t.return_pct or 0) > 0 else 'loss'} of {abs(t.return_pct or 0):.1f}% (exit reason: {t.exit_reason.replace('_', ' ').lower()}). "
                             f"Your family's slice of that trade: {t.pnl * share:+,.0f} USD. Bought because: {t.reason}")
            else:
                lines.append(f"Holding {t.ticker} since {t.buy_date}. Bought because: {t.reason}")
        mine = []
        for x in s.execute(select(Trade).where(Trade.status.in_(["OPEN", "CLOSING", "CLOSED"])).order_by(Trade.id.desc())).scalars():
            cost = (x.shares or 0) * (x.entry_price or x.plan_price or 0)
            mine.append(dict(ticker=x.ticker, status=x.status, buy_date=x.buy_date, cost_share=cost * share,
                             pnl_share=(x.pnl * share) if x.pnl is not None else None, return_pct=x.return_pct, reason=x.reason, news_url=x.news_url))
        return dict(fam=fam, value=value, invested=invested, ret=ret, chart=chart, lines=lines, pf=pf, note=config.families()["note"], mine=mine,
                    stake=fam["stake_pct"], profit=value - invested)


def _prices(s) -> dict:
    from storage.db import kv_get
    return kv_get(s, "position_prices") or {}


def _trade_dict(t, px=None) -> dict:
    cur = ((px or {}).get("prices") or {}).get(t.ticker) if t.status in ("OPEN", "CLOSING") else None
    return dict(current_price=cur, price_as_of=(px or {}).get("as_of"), ticker=t.ticker, status=t.status, shares=t.shares, entry_price=t.entry_price, plan_price=t.plan_price, stop=t.stop, target=t.target,
                return_pct=t.return_pct, pnl=t.pnl, exit_reason=t.exit_reason, exit_price=t.exit_price, reason=t.reason, news_url=t.news_url,
                buy_date=t.buy_date or t.queued_date, closed_at=t.closed_at)


def anand():
    with session() as s:
        pf = portfolio(s)
        st = trade_stats(s)
        ver, cur = settings_store.current(s)
        open_n = s.query(Trade).filter(Trade.status == "OPEN").count()
        allt = s.execute(select(Trade).where(Trade.status.in_(["OPEN", "CLOSING", "CLOSED"])).order_by(Trade.id.desc())).scalars().all()
        px = _prices(s)
        open_list = [_trade_dict(x, px) for x in allt if x.status in ("OPEN", "CLOSING")]
        closed_list = [_trade_dict(x, px) for x in allt if x.status == "CLOSED"]
        return dict(pf=pf, st=st, open_n=open_n, cap=min(cur["max_position_pct"], 10), target=cur["target_completed_trades"],
                    open_list=open_list, closed_list=closed_list, wins=sum(1 for x in closed_list if (x["pnl"] or 0) > 0),
                    losses=sum(1 for x in closed_list if (x["pnl"] or 0) <= 0))
