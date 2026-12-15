"""Order placement. Idempotent: stable client_order_id = op_id; look the order up before any retry."""
from __future__ import annotations
import hashlib
import time
from datetime import datetime, timezone

from broker import alpaca_client as ac
from storage.models import Trade


def make_op_id(ticker: str, news_url: str, day: str) -> str:
    return hashlib.sha1(f"{ticker}|{news_url}|{day}".encode()).hexdigest()[:32]


def find_by_client_id(coid: str):
    try:
        return ac.trading().get_order_by_client_id(coid)
    except Exception:  # noqa: BLE001
        return None


def _submit(req, coid: str):
    """Submit with up to 3 attempts; after any failure first check whether Alpaca already has the order."""
    last = None
    for i in range(3):
        try:
            return ac.trading().submit_order(req)
        except Exception as e:  # noqa: BLE001
            last = e
            existing = find_by_client_id(coid)
            if existing is not None:
                return existing
            msg = str(e).lower()
            if any(x in msg for x in ("insufficient", "forbidden", "422", "not allowed", "time_in_force", "invalid")):
                raise
            time.sleep(0.8 * (2 ** i))
    raise last


def place_bracket(trade: Trade) -> tuple[object, str]:
    """Market entry + stop + take-profit as ONE bracket order. Returns (order, note)."""
    from alpaca.trading.requests import MarketOrderRequest, StopLossRequest, TakeProfitRequest
    from alpaca.trading.enums import OrderClass, OrderSide, TimeInForce
    existing = find_by_client_id(trade.op_id)
    if existing is not None:
        return existing, "adopted existing order"
    note = ""
    for tif in (TimeInForce.GTC, TimeInForce.DAY):
        req = MarketOrderRequest(symbol=trade.ticker, qty=trade.shares, side=OrderSide.BUY, time_in_force=tif,
                                 order_class=OrderClass.BRACKET, client_order_id=trade.op_id,
                                 take_profit=TakeProfitRequest(limit_price=round(trade.target, 2)),
                                 stop_loss=StopLossRequest(stop_price=round(trade.stop, 2)))
        try:
            return _submit(req, trade.op_id), note or f"bracket time_in_force={tif.value}"
        except Exception as e:  # noqa: BLE001
            if tif == TimeInForce.GTC and "time_in_force" in str(e).lower():
                note = "GTC bracket rejected; used DAY - stop/target are re-placed at each open run"
                continue
            raise
    raise RuntimeError("bracket not placed")


def open_sell_orders(symbol: str):
    from alpaca.trading.requests import GetOrdersRequest
    from alpaca.trading.enums import QueryOrderStatus
    orders = ac.retry(lambda: ac.trading().get_orders(GetOrdersRequest(status=QueryOrderStatus.OPEN, symbols=[symbol], nested=True)))
    flat = []
    for o in orders:
        flat.append(o)
        flat.extend(getattr(o, "legs", None) or [])
    return [o for o in flat if str(getattr(o.side, "value", o.side)).lower() == "sell"
            and str(getattr(o.status, "value", o.status)).lower() in ("new", "accepted", "held", "pending_new", "partially_filled")]


def cancel_exits(symbol: str, wait_s: float = 8.0) -> int:
    n = 0
    for o in open_sell_orders(symbol):
        try:
            ac.trading().cancel_order_by_id(o.id)
            n += 1
        except Exception:  # noqa: BLE001
            pass
    deadline = time.time() + wait_s
    while time.time() < deadline and open_sell_orders(symbol):
        time.sleep(0.6)
    return n


def place_oco_exit(trade: Trade, qty: int | None = None, tag: str = ""):
    """Re-place stop + target for an open position (used when a DAY bracket expired, or after a trim)."""
    from alpaca.trading.requests import LimitOrderRequest, StopLossRequest, TakeProfitRequest
    from alpaca.trading.enums import OrderClass, OrderSide, TimeInForce
    coid = f"{trade.op_id}-oco-{tag or datetime.now(timezone.utc).strftime('%Y%m%d%H%M')}"
    req = LimitOrderRequest(symbol=trade.ticker, qty=qty or trade.shares, side=OrderSide.SELL, time_in_force=TimeInForce.GTC,
                            order_class=OrderClass.OCO, limit_price=round(trade.target, 2),
                            take_profit=TakeProfitRequest(limit_price=round(trade.target, 2)),
                            stop_loss=StopLossRequest(stop_price=round(trade.stop, 2)), client_order_id=coid)
    return _submit(req, coid)


def market_sell(trade: Trade, qty: int, tag: str):
    from alpaca.trading.requests import MarketOrderRequest
    from alpaca.trading.enums import OrderSide, TimeInForce
    coid = f"{trade.op_id}-{tag}"
    existing = find_by_client_id(coid)
    if existing is not None:
        return existing
    cancel_exits(trade.ticker)
    req = MarketOrderRequest(symbol=trade.ticker, qty=qty, side=OrderSide.SELL, time_in_force=TimeInForce.DAY, client_order_id=coid)
    return _submit(req, coid)
