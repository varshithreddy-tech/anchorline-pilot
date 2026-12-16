"""Pure, unit-tested rule code. The LLM never computes any of these numbers."""
from __future__ import annotations

import math
from datetime import datetime, timezone
from typing import Iterable, Sequence

HARD_MAX_POSITION_PCT = 10.0  # committee brief limit; no setting may exceed this
HARD_MIN_CASH_PCT = 0.0       # cash may never go negative


# ---------------------------------------------------------------- scoring
MIN_SCORE_BAR = 2.5


def freshness(age_minutes: float, steps: Sequence[Sequence[float]]) -> float:
    """steps: [[max_age_min, factor], ...] ascending; older than last -> 0."""
    if age_minutes < 0:
        age_minutes = 0
    for max_age, factor in sorted(steps, key=lambda s: s[0]):
        if age_minutes < max_age:
            return float(factor)
    return 0.0


def session_freshness(pub, now_, prev_close, open_, close_, job: str, steps, late: float = 0.5, overnight: float = 1.0) -> float:
    """Freshness by market session (all datetimes aware, UTC).
    - Published after the previous regular-session close and before today's open, seen by the pre-open or open run: `overnight` (1.0).
      (The 'already moved more than 5%' check stays separate in the engine.)
    - During the session: age under steps[0] min -> 1.0, under steps[1] min -> 0.8 ... (age steps from settings);
      older but still within the current trading day (after the previous close) -> `late` (0.5); anything from an earlier session -> 0."""
    from datetime import timedelta
    if prev_close is None:
        prev_close = open_ - timedelta(hours=17)
    age = max(0.0, (now_ - pub).total_seconds() / 60.0)
    if prev_close <= pub < open_ and job in ("preopen", "open"):
        return float(overnight)
    for max_age, factor in sorted(steps, key=lambda x: x[0]):
        if age < max_age:
            return float(factor)
    return float(late) if pub >= prev_close else 0.0


def score(materiality: int, source_trust: float, fresh: float) -> float:
    return round(materiality * source_trust * fresh, 4)


# ---------------------------------------------------------------- sizing
def size_pct_for_score(sc: float, tiers: Sequence[Sequence[float]], cap_pct: float) -> float:
    """Tier percent for a score, hard-capped. 0 when below the lowest tier."""
    cap = min(cap_pct, HARD_MAX_POSITION_PCT)
    for min_score, pct in sorted(tiers, key=lambda t: -t[0]):
        if sc >= min_score:
            return min(pct, cap)
    return 0.0


def reduce_one_tier(pct: float, tiers: Sequence[Sequence[float]]) -> float:
    """Used on major economic release days: step down one size tier."""
    pcts = sorted({t[1] for t in tiers})
    lower = [p for p in pcts if p < pct]
    return lower[-1] if lower else pcts[0] if pcts else pct


def shares_for(equity: float, cash: float, price: float, pct: float,
               min_cash_pct: float = 10.0, open_cost_reserved: float = 0.0) -> int:
    """Whole shares, sized from CASH (never buying power), obeying the cash floor.

    Target dollars = pct% of equity. Cannot spend more than cash above the floor.
    """
    if price <= 0 or equity <= 0:
        return 0
    target = equity * pct / 100.0
    spendable = cash - open_cost_reserved - equity * min_cash_pct / 100.0
    dollars = min(target, spendable)
    if dollars <= 0:
        return 0
    return max(0, math.floor(dollars / price))


# ---------------------------------------------------------------- stops / targets
def stop_price(entry: float, atr: float, mult: float = 1.5,
               min_pct: float = 2.0, max_pct: float = 6.0) -> float:
    raw_dist = mult * atr
    dist_pct = raw_dist / entry * 100.0 if entry else 0.0
    dist_pct = min(max(dist_pct, min_pct), max_pct)
    return round(entry * (1 - dist_pct / 100.0), 2)


def target_price(entry: float, stop: float, r: float = 1.5) -> float:
    return round(entry + r * (entry - stop), 2)


def risk_per_share(entry: float, stop: float) -> float:
    return max(0.0, entry - stop)


def atr14(highs: Sequence[float], lows: Sequence[float], closes: Sequence[float], period: int = 14) -> float | None:
    """Wilder ATR from daily bars (oldest -> newest)."""
    n = len(closes)
    if n < period + 1:
        return None
    trs = []
    for i in range(1, n):
        trs.append(max(highs[i] - lows[i], abs(highs[i] - closes[i - 1]), abs(lows[i] - closes[i - 1])))
    atr = sum(trs[:period]) / period
    for tr in trs[period:]:
        atr = (atr * (period - 1) + tr) / period
    return atr


# ---------------------------------------------------------------- day counting
def trading_day_number(buy_date, today, trading_days: Iterable) -> int:
    """Buy day counts as day 1. trading_days: iterable of dates that were trading days."""
    days = sorted(d for d in set(trading_days) if buy_date <= d <= today)
    if buy_date not in days:
        days.insert(0, buy_date)
    return len([d for d in days if d <= today])


def is_time_exit_due(buy_date, today, trading_days, max_days: int = 3) -> bool:
    return trading_day_number(buy_date, today, trading_days) >= max_days


# ---------------------------------------------------------------- portfolio limits
def open_risk(positions: Iterable[dict]) -> float:
    """positions: dicts with entry, stop, shares."""
    return sum(max(0.0, p["entry"] - p["stop"]) * p["shares"] for p in positions)


def realised_loss_today(closed_pnls: Iterable[float]) -> float:
    return sum(-p for p in closed_pnls if p < 0)


def can_open_trade(*, equity: float, cash: float, new_cost: float, new_risk: float,
                   open_positions: Sequence[dict], realised_pnls_today: Sequence[float],
                   new_trades_today: int, s: dict) -> tuple[bool, str]:
    """Check every portfolio rule in 3.3. Returns (ok, rule_code)."""
    if s.get("pause_trading"):
        return False, "PAUSED"
    if new_trades_today >= s["max_new_trades_per_day"]:
        return False, "DAILY_CAP"
    if new_cost <= 0:
        return False, "CASH_FLOOR"
    cap = min(s["max_position_pct"], HARD_MAX_POSITION_PCT)
    if new_cost > equity * cap / 100.0 + 1e-6:
        return False, "POSITION_CAP"
    if new_cost > cash:
        return False, "CASH_FLOOR"
    if cash - new_cost < equity * s["min_cash_pct"] / 100.0 - 1e-6:
        return False, "CASH_FLOOR"
    day_loss = realised_loss_today(realised_pnls_today)
    cur_risk = open_risk(open_positions)
    if day_loss + cur_risk > equity * s["daily_loss_plus_risk_limit_pct"] / 100.0 + 1e-6:
        return False, "DAILY_RISK_LIMIT"
    if cur_risk + new_risk > equity * s["total_open_risk_limit_pct"] / 100.0 + 1e-6:
        return False, "OPEN_RISK_LIMIT"
    return True, "OK"


def trim_shares(shares: int, price: float, equity: float, cap_pct: float) -> int:
    """Shares to sell so the position is <= cap_pct of equity. 0 if fine."""
    cap = min(cap_pct, HARD_MAX_POSITION_PCT)
    max_shares = math.floor(equity * cap / 100.0 / price) if price > 0 else shares
    return max(0, shares - max_shares)


# ---------------------------------------------------------------- learning
def sign(x: float) -> int:
    return (x > 0) - (x < 0)


def update_trust(trust: float, excess_return_pct: float, step: float = 0.1, ref_pct: float = 2.0,
                 lo: float = 0.1, hi: float = 1.2) -> float:
    """trust = clamp(trust + step * sign(excess) * min(|excess|/ref, 1), lo, hi). Excess in percent."""
    delta = step * sign(excess_return_pct) * min(abs(excess_return_pct) / ref_pct, 1.0)
    return round(min(max(trust + delta, lo), hi), 4)


def is_muted(trust: float, mute_below: float = 0.4) -> bool:
    return trust < mute_below


def trade_return_pct(entry: float, exit_: float) -> float:
    return (exit_ / entry - 1.0) * 100.0


# ---------------------------------------------------------------- safety validation of setting changes
def validate_setting_change(key: str, value) -> tuple[bool, str]:
    """Hard safety limits. Returns (ok, explanation)."""
    if key == "max_position_pct":
        try:
            v = float(value)
        except (TypeError, ValueError):
            return False, "not a number"
        if v > HARD_MAX_POSITION_PCT:
            return False, f"above the committee's {HARD_MAX_POSITION_PCT:.0f}% single-stock limit"
        if v <= 0:
            return False, "must be positive"
    if key == "min_cash_pct":
        try:
            v = float(value)
        except (TypeError, ValueError):
            return False, "not a number"
        if v < 0:
            return False, "cash floor cannot be negative"
        if v < 10.0:
            return False, "the committee requires keeping at least 10% cash"
    if key == "max_holding_days":
        try:
            v = int(value)
        except (TypeError, ValueError):
            return False, "not a whole number"
        if v < 1 or v > 3:
            return False, "positions must be sold within three trading days"
    if key == "max_new_trades_per_day":
        try:
            v = int(value)
        except (TypeError, ValueError):
            return False, "not a whole number"
        if v < 0 or v > 6:
            return False, "the committee cap is 6 new trades per day"
    if key == "score_bar":
        try:
            v = float(value)
        except (TypeError, ValueError):
            return False, "not a number"
        if v < MIN_SCORE_BAR:
            return False, f"the score bar cannot go below the committee's {MIN_SCORE_BAR}"
    return True, "ok"


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


def offer_cap_check(price: float, stop: float, offer: float, target_r: float = 1.5) -> tuple[bool, float, float]:
    """Target of a CASH offer: the upside is capped at (offer - price). Returns (ok, upside, needed) where needed is the
    1.5R target distance. ok is False when the upside is smaller than the target distance (decision CAPPED_BY_OFFER)."""
    need = target_r * (price - stop)
    up = offer - price
    return up >= need, up, need
