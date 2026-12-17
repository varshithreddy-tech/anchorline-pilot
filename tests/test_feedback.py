"""Manager feedback loop: skip -> buy override (needs a reason, re-checks safety rules, buy yes/no) and 'should not have been bought'."""
from datetime import date, datetime, timezone
from types import SimpleNamespace

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from core import feedback
from storage.models import Base, Candidate, Feedback, NewsItem, Source, Trade


@pytest.fixture()
def s(monkeypatch):
    e = create_engine("sqlite://")
    Base.metadata.create_all(e)
    with sessionmaker(e, expire_on_commit=False)() as sess:
        src = Source(key="sec", name="SEC EDGAR 8-K filings", trust=1.0)
        sess.add(src)
        sess.flush()
        n = NewsItem(source_id=src.id, url="https://example.com/a", title="t", published_at=datetime(2026, 12, 17, 13, 0, tzinfo=timezone.utc), ticker="ABC")
        sess.add(n)
        sess.flush()
        sess.add(Candidate(news_item_id=n.id, ticker="ABC", run_date="2026-12-17", form={"reason": "AI said minor"}, trust=1.0, freshness=1.0,
                           score=1.5, decision="SCORE_BELOW_BAR", detail="score 1.5 < bar 2.5"))
        sess.commit()
        monkeypatch.setattr(feedback, "build_ctx", lambda: dict(day="2026-12-17", et_today=date(2026, 12, 17), market_open=False, job="manual"))
        monkeypatch.setattr(feedback.settings_store, "current", lambda s_: (1, dict(score_bar=2.5, trust_min=0.1, mute_below=0.4)))
        yield sess


def _ok_plan(*a, **k):
    return None, "", dict(shares=10, price=50.0, cost=500.0, pct=4, stop=47.0, target=54.5, atr=1.2, score=2.5)


def test_reason_is_required(s):
    assert feedback.check_override(s, 1, "  ")["ok"] is False
    assert s.query(Feedback).count() == 0


def test_blocked_by_safety_rule_saves_feedback_but_no_trade(s, monkeypatch):
    monkeypatch.setattr(feedback, "_safety", lambda *a, **k: ("CASH_FLOOR", "no room above the cash floor", None))
    d = feedback.check_override(s, 1, "strong guidance raise, I want it")
    assert d["blocked"] and d["code"] == "CASH_FLOOR"
    assert s.query(Trade).count() == 0 and s.query(Feedback).one().status == "BLOCKED"


def test_no_means_no_order(s, monkeypatch):
    monkeypatch.setattr(feedback, "_safety", _ok_plan)
    d = feedback.check_override(s, 1, "strong guidance raise, I want it")
    assert d["blocked"] is False and d["shares"] == 10
    r = feedback.decide_override(s, d["feedback_id"], False)
    assert r["status"] == "DECLINED" and s.query(Trade).count() == 0
    assert s.query(Candidate).one().decision == "SCORE_BELOW_BAR"
    assert feedback.decide_override(s, d["feedback_id"], True)["ok"] is False        # cannot decide twice


def test_yes_queues_a_manual_override_trade_when_market_closed(s, monkeypatch):
    from broker import orders
    monkeypatch.setattr(feedback, "_safety", _ok_plan)
    monkeypatch.setattr(orders, "make_op_id", lambda *a: "op1")
    d = feedback.check_override(s, 1, "strong guidance raise, I want it")
    r = feedback.decide_override(s, d["feedback_id"], True)
    t = s.query(Trade).one()
    assert r["status"] == "QUEUED" and t.status == "QUEUED" and t.breakdown["manual_override"] is True
    assert "MANUAL OVERRIDE" in t.reason and t.shares == 10
    assert s.query(Candidate).one().decision == "QUEUED"
    assert s.query(Feedback).one().trade_id == t.id


def test_flag_trade_saves_lesson_and_penalises_repeat_source(s):
    for i in range(2):
        t = Trade(op_id=f"o{i}", source_id=1, ticker=f"T{i}", status="OPEN", shares=1, reason="x")
        s.add(t)
    s.commit()
    r1 = feedback.flag_trade(s, 1, "news was already priced in", "Already priced in", False)
    assert r1["ok"] and s.get(Source, 1).trust == 1.0                                   # first flag: no penalty
    r2 = feedback.flag_trade(s, 2, "same problem again with this source", "", False)
    assert s.get(Source, 1).trust == pytest.approx(0.95)                                # repeat flag: small penalty
    assert "lost a little trust" in r2["message"]
    assert "should NOT have been bought" in feedback.lessons_text(s)


def test_lessons_text_empty_without_feedback(s):
    assert feedback.lessons_text(s) == ""
