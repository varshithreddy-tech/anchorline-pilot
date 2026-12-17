"""Manager feedback loop: (1) turn a skipped item into a BUY after re-checking the hard safety rules, (2) record that a bought
stock should not have been bought. Both are stored with their reasons and shown to the AI as lessons when it scores new news."""
from __future__ import annotations
from datetime import datetime, timezone

from sqlalchemy import select

from core import rules, settings as settings_store
from core.config import env
from storage.models import Candidate, Feedback, Source, Trade, TrustChange, now

MIN_REASON = 8


def build_ctx() -> dict:
    from broker import alpaca_client as ac
    cal, clock, open_utc, close_utc = ac.today_session()
    et_today = clock.timestamp.astimezone(ac._et()).date()
    return dict(day=et_today.isoformat(), et_today=et_today, clock=clock, open_utc=open_utc, close_utc=close_utc, job="manual",
                trading_day=cal is not None, market_open=bool(clock.is_open), force=False)


def _safety(s, ctx, cur, c: Candidate):
    """Hard safety/committee rules that a manual BUY can NOT override. Returns (code, detail, None) if blocked, else (None, '', plan)."""
    from broker import market_data as md
    from core import engine
    from news import http, links, sectors
    r = c.news
    fd = c.form or {}
    if cur.get("pause_trading"):
        return "PAUSED", "trading is paused by a rule", None
    pe = env("PILOT_END")
    if not engine._in_pilot(ctx["et_today"]):
        return "OUTSIDE_PILOT", "the pilot is not running today", None
    if pe and ctx["et_today"].isoformat() >= pe:
        return "PILOT_ENDING", "the pilot ends today: no new positions", None
    ban = engine.banned_reason(s, c.ticker, cur)
    if ban:
        return ban[0], ban[1], None
    if s.execute(select(Trade).where(Trade.ticker == c.ticker, Trade.status.in_(["QUEUED", "SUBMITTED", "OPEN", "CLOSING"]))).scalars().first():
        return "ALREADY_HELD", "this stock is already held or queued", None
    try:
        info = sectors.lookup(s, c.ticker)
    except Exception:  # noqa: BLE001
        info = {}
    if str(info.get("sic") or "") == "6770":
        return "SHELL_COMPANY", "blank-check / shell company: never traded", None
    ok, why = md.asset_tradable(c.ticker)
    if not ok:
        return "NOT_TRADABLE", why, None
    atr, avgvol, last_close = md.atr_and_volume(c.ticker, cur["atr_period"])
    try:
        price = md.latest_price(c.ticker) or last_close
    except Exception:  # noqa: BLE001
        price = last_close
    if not price or atr is None:
        return "NO_PRICE_DATA", "no price/ATR data", None
    if price < cur["min_price"]:
        return "PRICE_BELOW_MIN", f"price {price:.2f} is under the ${cur['min_price']} minimum", None
    if avgvol < cur["min_avg_volume"]:
        return "LOW_VOLUME", f"average volume {avgvol:,.0f} is under {cur['min_avg_volume']:,}", None
    if fd.get("is_takeover_target"):
        stop_ = rules.stop_price(price, atr, cur["stop_atr_mult"], cur["stop_min_pct"], cur["stop_max_pct"])
        offer = fd.get("offer_price_per_share") or 0
        if offer <= 0:
            return "CAPPED_BY_OFFER", "target of an offer with no stated price: upside cannot be shown", None
        ok_, up, need = rules.offer_cap_check(price, stop_, offer, cur["target_r"])
        if not ok_:
            return "CAPPED_BY_OFFER", f"cash offer caps the upside ({up:.2f} < {need:.2f} needed)", None
    ref = md.reference_price_for_news(c.ticker, r.published_at)
    if ref and (price / ref - 1) * 100 > cur["max_move_since_news_pct"]:
        return "ALREADY_MOVED_5PCT", f"already up {(price / ref - 1) * 100:.1f}% since the news", None
    oka, whya = links.article_check(r.url)
    if not oka:
        return "LINK_NOT_ARTICLE", f"the news link is not the article itself: {whya}", None
    okl, whyl = http.link_opens(r.url)
    if not okl:
        return "LINK_NOT_OPEN", f"the news link does not open: {whyl}", None
    sc = max(c.score or 0, cur["score_bar"])
    plan = engine.plan_trade(s, ctx, cur, score_=sc, price=price, atr=atr)
    if plan["code"] != "OK":
        return plan["code"], plan["detail"], None
    plan.update(atr=atr, score=sc, cost=plan["shares"] * price)
    return None, "", plan


def check_override(s, candidate_id: int, reason: str) -> dict:
    reason = (reason or "").strip()
    if len(reason) < MIN_REASON:
        return dict(ok=False, error=f"Write a reason first (at least {MIN_REASON} characters).")
    c = s.get(Candidate, candidate_id)
    if c is None:
        return dict(ok=False, error="That item was not found.")
    if c.decision in ("TRADED", "QUEUED"):
        return dict(ok=False, error="This item is already a BUY.")
    ctx = build_ctx()
    _, cur = settings_store.current(s)
    fb = Feedback(kind="OVERRIDE_BUY", status="PENDING", candidate_id=c.id, news_item_id=c.news_item_id, source_id=c.news.source_id,
                  ticker=c.ticker, reason=reason, original_decision=c.decision, original_detail=c.detail[:500])
    s.add(fb)
    s.flush()
    code, detail, plan = _safety(s, ctx, cur, c)
    if code:
        fb.status, fb.result, fb.decided_at = "BLOCKED", f"{code}: {detail}", now()
        s.commit()
        return dict(ok=True, blocked=True, feedback_id=fb.id, code=code, detail=detail)
    fb.plan = dict(shares=plan["shares"], price=round(plan["price"], 2), cost=round(plan["cost"], 2), pct=plan["pct"],
                   stop=plan["stop"], target=plan["target"])
    s.commit()
    return dict(ok=True, blocked=False, feedback_id=fb.id, market_open=ctx["market_open"], **fb.plan)


def decide_override(s, feedback_id: int, buy: bool) -> dict:
    from broker import orders
    from core import engine
    fb = s.get(Feedback, feedback_id)
    if fb is None or fb.kind != "OVERRIDE_BUY":
        return dict(ok=False, error="Feedback not found.")
    if fb.status != "PENDING":
        return dict(ok=False, error=f"Already decided ({fb.status}).")
    if not buy:
        fb.status, fb.result, fb.decided_at = "DECLINED", "No order placed; the reason is saved as feedback.", now()
        s.commit()
        return dict(ok=True, status="DECLINED", message="No order placed. Your reason is saved as feedback.")
    c = s.get(Candidate, fb.candidate_id)
    ctx = build_ctx()
    _, cur = settings_store.current(s)
    code, detail, plan = _safety(s, ctx, cur, c)          # re-check: prices and time have moved since the preview
    if code:
        fb.status, fb.result, fb.decided_at = "BLOCKED", f"{code}: {detail}", now()
        s.commit()
        return dict(ok=True, status="BLOCKED", message=f"Not bought. {code}: {detail}")
    r = c.news
    op = orders.make_op_id(c.ticker, r.url, ctx["day"])
    if s.execute(select(Trade).where(Trade.op_id == op)).scalar_one_or_none():
        return dict(ok=False, error="This trade already exists.")
    pub = r.published_at if r.published_at.tzinfo else r.published_at.replace(tzinfo=timezone.utc)
    fd = c.form or {}
    t = Trade(op_id=op, candidate_id=c.id, source_id=r.source_id, ticker=c.ticker, status="QUEUED", shares=plan["shares"],
              plan_price=plan["price"], stop=plan["stop"], target=plan["target"], atr=plan["atr"], queued_date=ctx["day"],
              reason=f"MANUAL OVERRIDE by the manager: {fb.reason}. AI's original read ({fb.original_decision}): {fd.get('reason', fb.original_detail)}"[:900],
              news_url=r.url, score=plan["score"],
              breakdown=dict(manual_override=True, materiality=fd.get("materiality"), trust=c.trust, freshness=c.freshness, score=plan["score"],
                             size_pct=plan["pct"], event_type=fd.get("event_type"), source=r.source.name, published_at=pub.isoformat()))
    s.add(t)
    c.decision, c.detail = "QUEUED", f"MANUAL OVERRIDE: {fb.reason}"[:300]
    s.flush()
    fb.trade_id = t.id
    if ctx["market_open"]:
        engine.place_queued(s, ctx, cur, t, c)
    if t.status == "SUBMITTED":
        fb.status, msg = "BOUGHT", f"Order placed: {t.shares} shares of {t.ticker} (about ${t.shares * t.plan_price:,.0f}) with a stop and target."
    elif t.status == "CANCELLED":
        fb.status, msg = "BLOCKED", f"Not bought: {t.exit_note}"
    elif t.status == "FAILED":
        fb.status, msg = "BLOCKED", f"The order failed: {t.exit_note}"
    else:
        fb.status, msg = "QUEUED", "The market is closed. The buy is queued and will be placed at the next market open."
    fb.result, fb.decided_at = msg, now()
    s.commit()
    return dict(ok=True, status=fb.status, message=msg)


def flag_trade(s, trade_id: int, reason: str, category: str, sell_now: bool) -> dict:
    from broker import orders
    from core import engine
    reason = (reason or "").strip()
    if len(reason) < MIN_REASON:
        return dict(ok=False, error=f"Write a reason first (at least {MIN_REASON} characters).")
    t = s.get(Trade, trade_id)
    if t is None:
        return dict(ok=False, error="Trade not found.")
    cand = s.get(Candidate, t.candidate_id) if t.candidate_id else None
    fb = Feedback(kind="SHOULD_NOT_BUY", status="RECORDED", candidate_id=t.candidate_id, trade_id=t.id,
                  news_item_id=cand.news_item_id if cand else None, source_id=t.source_id, ticker=t.ticker, reason=reason,
                  category=(category or "")[:40], original_decision=t.status, decided_at=now(),
                  result="Feedback saved.", outcome_pct=t.return_pct if t.status == "CLOSED" else None)
    s.add(fb)
    s.flush()
    msg = "Feedback saved. The AI will see it as a lesson when it scores similar news."
    if sell_now:
        ctx = build_ctx()
        _, cur = settings_store.current(s)
        if t.status == "QUEUED":
            engine._cancel(s, t, cand, "MANUAL_CANCEL", f"cancelled by the manager: {reason}"[:200])
            fb.status, fb.result = "SOLD", "Queued buy cancelled."
            msg += " The queued buy was cancelled."
        elif t.status == "OPEN" and ctx["market_open"]:
            p = engine.positions_map().get(t.ticker)
            if p is not None:
                o = orders.market_sell(t, int(float(p.qty)), "manual")
                t.sell_order_id, t.exit_reason, t.status = str(o.id), "MANUAL_FEEDBACK", "CLOSING"
                t.exit_note += f"{ctx['day']}: sold at the manager's request: {reason}; "
                fb.status, fb.result = "SOLD", "Sold at market."
                msg += " The position is being sold at market."
        else:
            msg += " It could not be sold now (market closed or not an open position), so it stays until its normal exit."
    prior = s.query(Feedback).filter(Feedback.kind == "SHOULD_NOT_BUY", Feedback.source_id == t.source_id, Feedback.id != fb.id).count()
    if prior >= 1 and t.source_id:        # the same source flagged again: a small trust penalty, recorded like any other trust change
        src = s.get(Source, t.source_id)
        _, cur = settings_store.current(s)
        old, new = src.trust, max(cur["trust_min"], src.trust - 0.05)
        if new < old:
            src.trust = new
            src.muted = rules.is_muted(new, cur["mute_below"])
            s.add(TrustChange(source_id=src.id, trade_id=t.id, old=old, new=new, excess_pct=0,
                              note=f"manager flagged trade #{t.id} {t.ticker} as 'should not have been bought' (source flagged {prior + 1} times)"))
            msg += f" {src.name} lost a little trust ({old:.2f} to {new:.2f}) because it has been flagged before."
    s.commit()
    return dict(ok=True, status=fb.status, message=msg)


def lessons_text(s, limit: int = 10) -> str:
    """Recent manager feedback as short lessons for the scoring prompt."""
    try:
        rows = s.execute(select(Feedback).where(Feedback.status.not_in(["PENDING"])).order_by(Feedback.created_at.desc()).limit(limit)).scalars().all()
    except Exception:  # noqa: BLE001
        return ""
    out = []
    for f in rows:
        res = f" (result: {f.outcome_pct:+.1f}%)" if f.outcome_pct is not None else ""
        src = f.source.name if f.source else "?"
        if f.kind == "OVERRIDE_BUY":
            out.append(f"- Manager wanted {f.ticker} ({src}) bought although it was skipped as {f.original_decision}: \"{f.reason[:200]}\"{res}")
        else:
            out.append(f"- Manager said {f.ticker} ({src}) should NOT have been bought: \"{f.reason[:200]}\"{res}")
    if not out:
        return ""
    return ("\n\nLESSONS FROM THE MANAGER (human feedback on past decisions; use them to judge similar news, they never override the rules):\n"
            + "\n".join(out))
