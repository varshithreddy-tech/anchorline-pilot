"""Step 3 check: account, clock, next 10 trading days, ATR for AAPL/TSLA/KO."""
from broker import alpaca_client as ac, market_data as md
a = ac.get_account()
print("equity", a.equity, "cash", a.cash, "status", a.status)
c = ac.get_clock()
print("clock", c.timestamp, "is_open", c.is_open, "next_open", c.next_open, "next_close", c.next_close)
for d in ac.next_trading_days(10):
    print(d.date, d.open, d.close)
for sym in ("AAPL", "TSLA", "KO"):
    atr, vol, last = md.atr_and_volume(sym)
    print(sym, "ATR14", round(atr, 3) if atr else None, "avgvol20", int(vol) if vol else None, "last close", last)
