"""Sync Alpaca orders/fills back into the journal; close trades; learning update."""
from __future__ import annotations
from datetime import datetime, timezone

from sqlalchemy import select

from broker import alpaca_client as ac, market_data as md, orders
from core import learning
from storage.models import Trade, now


def _val(x):
    return str(getattr(x, "value", x)).lower()


def _get(order_id: str):
    from alpaca.trading.requests import GetOrderByIdRequest
    return ac.retry(lambda: ac.trading().get_order_by_id(order_id, filter=GetOrderByIdRequest(nested=True)))


def _spy():
    try:
        return md.latest_price("SPY")
    except Exception:  # noqa: BLE001
        return None


def _et_date(dt) -> str:
    return dt.astimezone(ac._et()).date().isoformat()


def sync_trades(s, settings: dict) -> list[str]:
    log = []
    for t in s.execute(select(Trade).where(Trade.status.in_(["SUBMITTED", "OPEN", "CLOSING"]))).scalars():
        try:
            log.extend(_sync_one(s, t, settings))
        except Exception as e:  # noqa: BLE001
            log.append(f"sync {t.ticker} failed: {e}")
    return log


def _sync_one(s, t: Trade, settings) -> list[str]:
    out = []
    if t.status == "SUBMITTED":
        o = _get(t.buy_order_id)
        st = _val(o.status)
        if st == "filled":
            t.entry_price = float(o.filled_avg_price)
            t.shares = int(float(o.filled_qty))
            t.status = "OPEN"
            t.opened_at = o.filled_at
            t.buy_date = _et_date(o.filled_at)
            t.spy_entry = _spy()
            for leg in (o.legs or []):
                lt = _val(leg.order_type)
                if lt in ("stop", "stop_limit"):
                    t.stop_order_id = str(leg.id)
                elif lt == "limit":
                    t.target_order_id = str(leg.id)
            out.append(f"{t.ticker}: entry filled {t.shares} @ {t.entry_price}")
        elif st in ("canceled", "expired", "rejected"):
            t.status = "CANCELLED"
            t.exit_note += f"entry {st}; "
            out.append(f"{t.ticker}: entry {st}")
        return out
    # OPEN / CLOSING: look for leg or sell fills
    if t.status == "OPEN":
        for oid, reason in ((t.target_order_id, "TARGET_HIT"), (t.stop_order_id, "STOP_HIT")):
            if not oid:
                continue
            o = _get(oid)
            if _val(o.status) == "filled":
                learning.apply_close(s, t, float(o.filled_avg_price), reason, _spy(), settings, o.filled_at)
                out.append(f"{t.ticker}: {reason} @ {o.filled_avg_price}")
                return out
        # OCO re-placed orders carry client ids op-oco-*: check by scanning closed orders for the symbol
        o2 = _find_filled_sell(t)
        if o2 is not None:
            reason = "TARGET_HIT" if _val(o2.order_type) == "limit" else "STOP_HIT"
            learning.apply_close(s, t, float(o2.filled_avg_price), reason, _spy(), settings, o2.filled_at)
            out.append(f"{t.ticker}: {reason} @ {o2.filled_avg_price}")
    if t.status in ("OPEN", "CLOSING") and t.sell_order_id:
        o = _get(t.sell_order_id)
        if _val(o.status) == "filled":
            learning.apply_close(s, t, float(o.filled_avg_price), t.exit_reason or "DAY_3_EXIT", _spy(), settings, o.filled_at)
            out.append(f"{t.ticker}: {t.exit_reason} sold @ {o.filled_avg_price}")
        elif _val(o.status) in ("canceled", "expired", "rejected"):
            t.status = "OPEN"
            t.exit_note += f"sell order {_val(o.status)}; will retry; "
            t.sell_order_id = ""
    return out


def _find_filled_sell(t: Trade):
    from alpaca.trading.requests import GetOrdersRequest
    from alpaca.trading.enums import QueryOrderStatus
    if not t.opened_at:
        return None
    res = ac.retry(lambda: ac.trading().get_orders(GetOrdersRequest(status=QueryOrderStatus.CLOSED, symbols=[t.ticker],
                                                                    after=t.opened_at, limit=50)))
    for o in res:
        if _val(o.side) == "sell" and _val(o.status) == "filled" and (o.client_order_id or "").startswith(t.op_id):
            return o
    return None
