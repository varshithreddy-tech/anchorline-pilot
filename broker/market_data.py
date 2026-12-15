from __future__ import annotations
from datetime import datetime, timedelta, timezone

from broker import alpaca_client as ac
from core import rules


def daily_bars(symbol: str, days: int = 60):
    from alpaca.data.requests import StockBarsRequest
    from alpaca.data.timeframe import TimeFrame
    from alpaca.data.enums import DataFeed
    end = datetime.now(timezone.utc) - timedelta(minutes=16)  # free IEX data is fine; stay clear of the latest edge
    start = end - timedelta(days=days * 2)
    req = StockBarsRequest(symbol_or_symbols=symbol, timeframe=TimeFrame.Day, start=start, end=end, feed=DataFeed.IEX)
    res = ac.retry(lambda: ac.data().get_stock_bars(req))
    bars = res.data.get(symbol, []) if hasattr(res, "data") else []
    return bars


def atr_and_volume(symbol: str, period: int = 14):
    bars = daily_bars(symbol)
    if len(bars) < period + 1:
        return None, None, None
    highs = [float(b.high) for b in bars]
    lows = [float(b.low) for b in bars]
    closes = [float(b.close) for b in bars]
    vols = [float(b.volume) for b in bars][-20:]
    return rules.atr14(highs, lows, closes, period), sum(vols) / len(vols), closes[-1]


def latest_price(symbol: str) -> float | None:
    from alpaca.data.requests import StockLatestTradeRequest
    from alpaca.data.enums import DataFeed
    res = ac.retry(lambda: ac.data().get_stock_latest_trade(StockLatestTradeRequest(symbol_or_symbols=symbol, feed=DataFeed.IEX)))
    t = res.get(symbol)
    return float(t.price) if t else None


def price_at(symbol: str, when: datetime) -> float | None:
    """Close of the 1-minute bar at/just after `when` (used for 'already up 5% since the news')."""
    from alpaca.data.requests import StockBarsRequest
    from alpaca.data.timeframe import TimeFrame
    from alpaca.data.enums import DataFeed
    end = min(datetime.now(timezone.utc) - timedelta(minutes=16), when + timedelta(hours=6))
    if end <= when:
        return None
    req = StockBarsRequest(symbol_or_symbols=symbol, timeframe=TimeFrame.Minute, start=when, end=end, limit=5, feed=DataFeed.IEX)
    res = ac.retry(lambda: ac.data().get_stock_bars(req))
    bars = res.data.get(symbol, [])
    return float(bars[0].open) if bars else None


def reference_price_for_news(symbol: str, published: datetime) -> float | None:
    """Price when the news broke; if market was closed then, the last close before it."""
    p = price_at(symbol, published)
    if p:
        return p
    from alpaca.data.requests import StockBarsRequest
    from alpaca.data.timeframe import TimeFrame
    from alpaca.data.enums import DataFeed
    req = StockBarsRequest(symbol_or_symbols=symbol, timeframe=TimeFrame.Day, start=published - timedelta(days=7),
                           end=min(published, datetime.now(timezone.utc) - timedelta(minutes=16)), feed=DataFeed.IEX)
    bars = ac.retry(lambda: ac.data().get_stock_bars(req)).data.get(symbol, [])
    return float(bars[-1].close) if bars else None


def asset_tradable(symbol: str) -> tuple[bool, str]:
    try:
        a = ac.retry(lambda: ac.trading().get_asset(symbol))
    except Exception as e:  # noqa: BLE001
        return False, f"asset lookup failed: {e}"
    if not a.tradable:
        return False, "not tradable on Alpaca"
    if str(a.status).lower().endswith("inactive"):
        return False, "inactive"
    return True, "ok"
