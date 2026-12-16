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
    # IEX bars carry only ~2-5% of real volume (KO: 1.0M on IEX vs 19.7M consolidated), which made the volume floor reject almost every
    # stock. The free key may read consolidated (SIP) DAILY bars older than 15 minutes, so use SIP and fall back to IEX only on error.
    for feed in (DataFeed.SIP, DataFeed.IEX):
        try:
            req = StockBarsRequest(symbol_or_symbols=symbol, timeframe=TimeFrame.Day, start=start, end=end, feed=feed)
            res = ac.retry(lambda: ac.data().get_stock_bars(req))
            bars = res.data.get(symbol, []) if hasattr(res, "data") else []
            if bars:
                return bars
        except Exception:  # noqa: BLE001
            continue
    return []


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


_assets = None


def us_assets() -> dict:
    global _assets
    if _assets is None:
        from alpaca.trading.requests import GetAssetsRequest
        _assets = {a.symbol: a for a in ac.retry(lambda: ac.trading().get_all_assets(GetAssetsRequest(asset_class="us_equity", status="active")))}
    return _assets


LAST_CLOSE: dict[str, float] = {}      # filled by universe_check, reused for market cap


def universe_check(tickers: list[str], cur: dict) -> dict[str, tuple[str, str]]:
    """Cheap gate BEFORE any AI call. Returns {ticker: (decision_code, detail)} for tickers that can never trade
    (not US-listed on Alpaca, not tradable, price under the minimum, average volume under the floor, no price data)."""
    from alpaca.data.requests import StockBarsRequest
    from alpaca.data.timeframe import TimeFrame
    from alpaca.data.enums import DataFeed
    uniq = sorted(set(tickers))
    assets = us_assets()
    bad: dict[str, tuple[str, str]] = {}
    listed = []
    for t in uniq:
        a = assets.get(t)
        if a is None:
            bad[t] = ("NOT_US_LISTED", "not a US-listed stock on Alpaca (foreign listing or unmapped ticker)")
        elif not a.tradable:
            bad[t] = ("NOT_TRADABLE", "Alpaca marks this asset as not tradable")
        else:
            listed.append(t)
    end = datetime.now(timezone.utc) - timedelta(minutes=16)
    bars: dict = {}
    for i in range(0, len(listed), 100):
        chunk = listed[i:i + 100]
        try:
            r = ac.retry(lambda: ac.data().get_stock_bars(StockBarsRequest(symbol_or_symbols=chunk, timeframe=TimeFrame.Day,
                                                                           start=end - timedelta(days=45), end=end, feed=DataFeed.SIP)))
            bars.update(r.data)
        except Exception:  # noqa: BLE001
            continue          # no data for this chunk: the per-item checks after scoring still apply
    for t in listed:
        b = bars.get(t, [])
        if not b:
            continue          # unknown: let the later per-item check decide
        last = float(b[-1].close)
        LAST_CLOSE[t] = last
        vols = [float(x.volume) for x in b][-20:]
        avg = sum(vols) / len(vols)
        if last < cur["min_price"]:
            bad[t] = ("PRICE_BELOW_MIN", f"price {last:.2f} < {cur['min_price']}")
        elif avg < cur["min_avg_volume"]:
            bad[t] = ("LOW_VOLUME", f"avg volume {avg:,.0f} < {cur['min_avg_volume']:,} (consolidated)")
    return bad
