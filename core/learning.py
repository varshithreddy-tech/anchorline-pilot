"""Closing a trade: returns, SPY comparison, trust update (3.4)."""
from __future__ import annotations
from core import config, rules
from storage.models import Source, TrustChange, now


def apply_close(s, trade, exit_price: float, reason: str, spy_exit: float | None, settings: dict, closed_at=None):
    trade.exit_price = exit_price
    trade.exit_reason = reason
    trade.status = "CLOSED"
    trade.closed_at = closed_at or now()
    trade.return_pct = rules.trade_return_pct(trade.entry_price, exit_price)
    trade.pnl = (exit_price - trade.entry_price) * trade.shares
    if trade.spy_entry and spy_exit:
        trade.spy_return_pct = rules.trade_return_pct(trade.spy_entry, spy_exit)
    spy = trade.spy_return_pct if trade.spy_return_pct is not None else 0.0
    excess = trade.return_pct - spy
    src = s.get(Source, trade.source_id) if trade.source_id else None
    if src:
        old = src.trust
        new = rules.update_trust(old, excess, settings["trust_step"], settings["trust_ref_excess_pct"],
                                 settings["trust_min"], settings["trust_max"])
        src.trust = new
        src.trades += 1
        if excess > 0:
            src.wins += 1
        was_muted = src.muted
        src.muted = rules.is_muted(new, settings["mute_below"])
        note = f"trade #{trade.id} {trade.ticker}: return {trade.return_pct:+.2f}% vs SPY {spy:+.2f}% (excess {excess:+.2f}%)"
        if src.muted and not was_muted:
            note += "; source is now MUTED (cannot trigger trades)"
        if was_muted and not src.muted:
            note += "; source un-muted"
        s.add(TrustChange(source_id=src.id, trade_id=trade.id, old=old, new=new, excess_pct=excess, note=note))
    try:   # manager feedback on this trade gets its outcome once the trade closes
        from storage.models import Feedback
        from sqlalchemy import select as _sel
        for fb in s.execute(_sel(Feedback).where(Feedback.trade_id == trade.id)).scalars():
            fb.outcome_pct = trade.return_pct
    except Exception:  # noqa: BLE001
        pass
    s.flush()
    return excess
