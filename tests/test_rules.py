from datetime import date
import pytest
from core import rules as r

TIERS = [[5.0, 8.0], [4.0, 6.0], [3.0, 4.0]]
S = json_defaults = None


def defaults():
    import json, pathlib
    return json.loads((pathlib.Path(__file__).parent.parent / "config/settings_defaults.json").read_text())


def test_freshness_steps():
    st = [[30, 1.0], [120, 0.7], [720, 0.4]]
    assert r.freshness(10, st) == 1.0
    assert r.freshness(30, st) == 0.7
    assert r.freshness(119, st) == 0.7
    assert r.freshness(600, st) == 0.4
    assert r.freshness(720, st) == 0.0


def test_score():
    assert r.score(5, 1.0, 1.0) == 5.0
    assert r.score(4, 0.7, 0.7) == pytest.approx(1.96)


@pytest.mark.parametrize("sc,pct", [(5.5, 8.0), (5.0, 8.0), (4.2, 6.0), (3.0, 4.0), (2.99, 0.0)])
def test_size_tiers(sc, pct):
    assert r.size_pct_for_score(sc, TIERS, 8.0) == pct


def test_cap_applies_after_rule_change():
    assert r.size_pct_for_score(5, TIERS, 5.0) == 5.0
    assert r.size_pct_for_score(5, TIERS, 99) == 8.0  # tier 8 < hard 10


def test_hard_cap_10():
    assert r.size_pct_for_score(5, [[5, 20]], 50) == 10.0


def test_reduce_one_tier():
    assert r.reduce_one_tier(8, TIERS) == 6
    assert r.reduce_one_tier(4, TIERS) == 4


def test_shares_from_cash_whole_shares():
    # equity 100k, 8% = 8000, price 33 -> 242
    assert r.shares_for(100000, 100000, 33, 8) == 242


def test_cash_floor_limits_size():
    # cash 15k, floor 10k -> only 5k spendable
    assert r.shares_for(100000, 15000, 50, 8) == 100


def test_no_cash_no_shares():
    assert r.shares_for(100000, 9000, 50, 8) == 0


def test_stop_clamp():
    assert r.stop_price(100, 0.1) == 98.0      # 0.15% -> clamped to 2%
    assert r.stop_price(100, 2.0) == 97.0      # 3%
    assert r.stop_price(100, 10) == 94.0       # 15% -> clamped 6%


def test_target_1_5R():
    assert r.target_price(100, 97) == 104.5


def test_atr14():
    n = 20
    highs = [11] * n
    lows = [9] * n
    closes = [10] * n
    assert r.atr14(highs, lows, closes) == pytest.approx(2.0)
    assert r.atr14(highs[:10], lows[:10], closes[:10]) is None


def test_day_counting_buy_day_is_day_1():
    td = [date(2026, 3, d) for d in (2, 3, 4, 5, 6)]
    assert r.trading_day_number(date(2026, 3, 2), date(2026, 3, 2), td) == 1
    assert r.trading_day_number(date(2026, 3, 2), date(2026, 3, 4), td) == 3
    assert r.is_time_exit_due(date(2026, 3, 2), date(2026, 3, 4), td, 3)
    assert not r.is_time_exit_due(date(2026, 3, 2), date(2026, 3, 3), td, 3)


def test_day_counting_skips_weekend():
    td = [date(2026, 3, 5), date(2026, 3, 6), date(2026, 3, 9)]  # Thu Fri Mon
    assert r.trading_day_number(date(2026, 3, 5), date(2026, 3, 9), td) == 3


def pos(entry=100, stop=97, shares=100):
    return {"entry": entry, "stop": stop, "shares": shares}


def test_open_risk():
    assert r.open_risk([pos(), pos(50, 48, 10)]) == 300 + 20


def base_kwargs(**kw):
    d = dict(equity=100000, cash=100000, new_cost=8000, new_risk=240, open_positions=[],
             realised_pnls_today=[], new_trades_today=0, s=defaults())
    d.update(kw)
    return d


def test_can_open_ok():
    assert r.can_open_trade(**base_kwargs()) == (True, "OK")


def test_daily_cap():
    assert r.can_open_trade(**base_kwargs(new_trades_today=6))[1] == "DAILY_CAP"


def test_position_cap():
    assert r.can_open_trade(**base_kwargs(new_cost=9000))[1] == "POSITION_CAP"


def test_cash_floor_rule():
    assert r.can_open_trade(**base_kwargs(cash=17000, new_cost=8000))[1] == "CASH_FLOOR"


def test_daily_loss_plus_open_risk_limit():
    # open risk 1500 + realised loss 600 = 2100 > 2000
    res = r.can_open_trade(**base_kwargs(open_positions=[pos(100, 95, 300)], realised_pnls_today=[-600, 200]))
    assert res[1] == "DAILY_RISK_LIMIT"


def test_total_open_risk_limit():
    # open risk 1900 (<2000) + new 1200 > 3000
    res = r.can_open_trade(**base_kwargs(open_positions=[pos(100, 90, 190)], new_risk=1200))
    assert res[1] == "OPEN_RISK_LIMIT"


def test_pause():
    s = defaults(); s["pause_trading"] = True
    assert r.can_open_trade(**base_kwargs(s=s))[1] == "PAUSED"


def test_trim_after_cap_change():
    # 8% position (160 sh @ $50 of 100k), cap lowered to 5% -> max 100 shares
    assert r.trim_shares(160, 50, 100000, 5) == 60
    assert r.trim_shares(100, 50, 100000, 5) == 0


def test_validate_changes():
    assert r.validate_setting_change("max_position_pct", 5)[0]
    assert not r.validate_setting_change("max_position_pct", 15)[0]
    assert not r.validate_setting_change("max_holding_days", 5)[0]
    assert r.validate_setting_change("max_holding_days", 2)[0]
    assert not r.validate_setting_change("min_cash_pct", 0)[0]
    assert not r.validate_setting_change("score_bar", 1)[0]
