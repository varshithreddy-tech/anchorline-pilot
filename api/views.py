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
from storage.models import Candidate, EmailMsg, LLMCall, NewsItem, Report, RunLog, Setting, Snapshot, Source, Trade, TrustChange, LLMFailure, now, Feedback


def svg_chart(series: list[tuple[str, list[tuple[float, float]]]], w=720, h=260) -> str:
    """Inline SVG line chart with legend, gridlines, axis labels and hover tooltip (JS in base.html).
    series: [(label, [(unix_ts, index_value), ...])], index points with start = 100."""
    import json
    pts = [p for _, s in series for p in s]
    if len(pts) < 2:
        return '<p class="muted">Chart appears after the first few runs.</p>'
    xs, ys = [p[0] for p in pts], [p[1] for p in pts]
    x0, x1 = min(xs), max(xs)
    y0, y1 = min(ys), max(ys)
    span = max(y1 - y0, 0.6)
    y0, y1 = y0 - span * 0.12, y1 + span * 0.12
    pl, pr, pt, pb = 46, 16, 12, 30
    sx = lambda x: pl + (x - x0) / ((x1 - x0) or 1) * (w - pl - pr)  # noqa: E731
    sy = lambda y: h - pb - (y - y0) / (y1 - y0) * (h - pt - pb)  # noqa: E731
    colors = ["#C9A961", "#4DA3FF"]
    out = [f'<svg viewBox="0 0 {w} {h}" role="img" aria-label="chart" style="width:100%;height:auto" '
           f'data-x0="{x0}" data-x1="{x1}" data-y0="{y0}" data-y1="{y1}" data-pl="{pl}" data-pr="{pr}" data-pt="{pt}" data-pb="{pb}" '
           f'data-w="{w}" data-h="{h}" data-series="{json.dumps([[l, [[round(x), round(y, 3)] for x, y in s]] for l, s in series]).replace(chr(34), "&quot;")}">']
    for k in range(5):  # horizontal gridlines + y labels
        v = y0 + (y1 - y0) * k / 4
        out.append(f'<line x1="{pl}" y1="{sy(v):.1f}" x2="{w - pr}" y2="{sy(v):.1f}" stroke-dasharray="{"" if k == 0 else "3 5"}"/>')
        out.append(f'<text x="{pl - 8}" y="{sy(v) + 4:.1f}" text-anchor="end" font-size="11">{v:.1f}</text>')
    if y0 < 100 < y1:
        out.append(f'<line class="base" x1="{pl}" y1="{sy(100):.1f}" x2="{w - pr}" y2="{sy(100):.1f}" stroke="#5C6675" stroke-dasharray="6 4"/>')
        out.append(f'<text x="{w - pr}" y="{sy(100) - 5:.1f}" text-anchor="end" font-size="10">start = 100</text>')
    import datetime as _dt
    same_day = (x1 - x0) < 2 * 86400
    for frac, anc in ((0, "start"), (0.5, "middle"), (1, "end")):
        ts = x0 + (x1 - x0) * frac
        d = _dt.datetime.fromtimestamp(ts, _dt.timezone.utc)
        lab = d.strftime("%H:%M UTC") if same_day else d.strftime("%d %b")
        out.append(f'<text x="{sx(ts):.1f}" y="{h - 8}" text-anchor="{anc}" font-size="11">{lab}</text>')
    for i, (label, s) in enumerate(series):
        if len(s) < 2:
            continue
        d = " ".join(f"{sx(x):.1f},{sy(y):.1f}" for x, y in s)
        out.append(f'<polyline fill="none" stroke="{colors[i % 2]}" stroke-width="2" stroke-linejoin="round" points="{d}"/>')
    out.append('<line class="cur" x1="0" y1="0" x2="0" y2="0" style="display:none"/></svg>')
    legend = "".join(
        f'<span class="lg"><i style="background:{colors[i % 2]}"></i>{label} <b>{s[-1][1]:.1f}</b></span>'
        for i, (label, s) in enumerate(series) if s)
    note = ('<div class="muted note">SPY = SPDR S&amp;P 500 ETF Trust, a fund that tracks the S&amp;P 500 (the 500 largest US companies). We use it as the market benchmark.</div>'
            if any(l == "SPY" for l, _ in series) else "")
    return f'<div class="chartwrap"><div class="legend">{legend}<span class="muted">index, start = 100 &middot; hover for values</span></div>{note}{"".join(out)}<div class="tip" style="display:none"></div></div>'


def curves(s):
    snaps = s.execute(select(Snapshot).order_by(Snapshot.at)).scalars().all()
    if not snaps:
        return [], []
    e0 = snaps[0].equity
    from mail.report import spy_baseline
    open_ts, spy0 = spy_baseline(s, snaps)
    eq = [(x.at.timestamp(), x.equity / e0 * 100) for x in snaps]
    sp = [(x.at.timestamp(), x.spy / spy0 * 100) for x in snaps if x.spy and spy0 and x.at.timestamp() >= open_ts]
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
            feedback=s.execute(select(Feedback).order_by(Feedback.created_at.desc()).limit(50)).scalars().all(),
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
