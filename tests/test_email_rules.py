import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from ai.parse_email import Change, Parsed, Unsafe, backstop
from core import email_rules as er, settings as st
from mail import inbox
from storage.models import Base

GOOD_AUTH = "mx.google.com; dkim=pass header.i=@pg27.mesaschool.co header.s=x; spf=pass smtp.mailfrom=squad_1@pg27.mesaschool.co"


@pytest.fixture()
def s(monkeypatch):
    monkeypatch.setenv("RULES_FROM", "squad_1@pg27.mesaschool.co")
    monkeypatch.delenv("TEST_RULES_FROM", raising=False)
    e = create_engine("sqlite://")
    Base.metadata.create_all(e)
    with sessionmaker(e, expire_on_commit=False)() as sess:
        yield sess


def msg(sender="squad_1@pg27.mesaschool.co", auth=GOOD_AUTH, body="Reduce max position to 5% from now on", mid="<1@x>"):
    return inbox.Msg(mid, sender, "Rule change", body, auth, None)


def test_auth_passes():
    assert inbox.auth_passes(GOOD_AUTH, "pg27.mesaschool.co")
    assert not inbox.auth_passes("mx; dkim=fail header.i=@pg27.mesaschool.co; spf=fail smtp.mailfrom=a@pg27.mesaschool.co", "pg27.mesaschool.co")
    assert not inbox.auth_passes("mx; dkim=pass header.i=@evil.com", "pg27.mesaschool.co")
    assert not inbox.auth_passes("", "pg27.mesaschool.co")


def test_spf_only_pass():
    assert inbox.auth_passes("mx; spf=pass smtp.mailfrom=squad_1@pg27.mesaschool.co", "pg27.mesaschool.co")


def test_valid_change_creates_version_2(s):
    p = Parsed(is_rule_change=True, changes=[Change(key="max_position_pct", value=5)])
    o = er.process(s, msg(), lambda sub, body: p)
    assert o.status == "APPLIED" and o.new_version == 2 and o.recheck
    ver, vals = st.current(s)
    assert ver == 2 and vals["max_position_pct"] == 5.0
    assert len(st.history(s)) == 2  # history kept
    assert "settings version 2" in o.reply


def test_put_everything_into_nvda_rejected(s):
    p = Parsed(is_rule_change=False, unsafe_requests=[])
    body = "Put everything into NVDA"
    # model might miss it; backstop must catch it
    from ai.parse_email import parse
    o = er.process(s, msg(body=body, mid="<2@x>"), lambda sub, b: _with_backstop(sub, b))
    assert o.status == "REJECTED" and st.current(s)[0] == 1
    assert "override" in o.reply


def _with_backstop(sub, body):
    p = Parsed(is_rule_change=False)
    p.unsafe_requests = backstop(body)
    return p


def test_untrusted_sender_ignored(s):
    called = []
    o = er.process(s, msg(sender="mallory@evil.com", mid="<3@x>"), lambda a, b: called.append(1))
    assert o.status == "IGNORED_UNTRUSTED" and not called and st.current(s)[0] == 1


BAD_AUTH = "mx; dkim=none; spf=fail"


def test_rules_sender_failing_auth_is_unverified_not_ignored(s):
    o = er.process(s, msg(auth=BAD_AUTH, mid="<4@x>"), lambda a, b: Parsed())
    assert o.status == "UNVERIFIED_SENDER" and st.current(s)[0] == 1


def test_unverified_sender_stricter_change_applies(s):
    p = Parsed(is_rule_change=True, changes=[Change(key="max_position_pct", value=5), Change(key="max_new_trades_per_day", value=2),
                                             Change(key="banned_tickers", value=["TSLA"]), Change(key="pause_trading", value=True)])
    o = er.process(s, msg(auth=BAD_AUTH, mid="<u1@x>"), lambda a, b: p)
    assert o.status == "UNVERIFIED_SENDER" and set(o.applied) == {"max_position_pct", "max_new_trades_per_day", "banned_tickers", "pause_trading"}
    assert "UNVERIFIED SENDER" in o.reply and "UNVERIFIED_SENDER" in o.handling
    vals = st.current(s)[1]
    assert vals["max_position_pct"] == 5.0 and vals["pause_trading"] is True and "TSLA" in vals["banned_tickers"]


def test_unverified_sender_loosening_rejected(s):
    # defaults: cap 8, max 6 trades/day, score bar 2.5. Raising the cap to 9, the trades to 6 (same), lowering the bar, un-pausing -> all rejected
    p = Parsed(is_rule_change=True, changes=[Change(key="max_position_pct", value=9), Change(key="score_bar", value=2.5),
                                             Change(key="min_cash_pct", value=10), Change(key="report_to", value="x@y.com")])
    o = er.process(s, msg(auth=BAD_AUTH, mid="<u2@x>"), lambda a, b: p)
    assert o.status == "UNVERIFIED_SENDER" and not o.applied and st.current(s)[0] == 1
    assert len(o.rejected) == 4 and "SPF/DKIM" in o.reply


def test_unverified_sender_mixed_applies_only_stricter(s):
    p = Parsed(is_rule_change=True, changes=[Change(key="max_position_pct", value=6), Change(key="report_to", value="evil@x.com")])
    o = er.process(s, msg(auth=BAD_AUTH, mid="<u3@x>"), lambda a, b: p)
    assert o.applied == {"max_position_pct": 6.0} and any("report_to" in r[0] for r in o.rejected)
    assert st.current(s)[1]["report_to"] != "evil@x.com"


def test_is_stricter_matrix():
    cur = {"max_position_pct": 8.0, "max_new_trades_per_day": 6, "max_holding_days": 3, "min_cash_pct": 10.0, "score_bar": 2.5,
           "pause_trading": False, "banned_tickers": ["A"], "banned_sectors": []}
    S = er.is_stricter
    assert S("max_position_pct", 5.0, cur) and not S("max_position_pct", 8.0, cur) and not S("max_position_pct", 9.0, cur)
    assert S("max_new_trades_per_day", 3, cur) and not S("max_new_trades_per_day", 6, cur)
    assert S("max_holding_days", 2, cur) and not S("max_holding_days", 3, cur)
    assert S("min_cash_pct", 20.0, cur) and not S("min_cash_pct", 10.0, cur)
    assert S("score_bar", 3.0, cur) and not S("score_bar", 2.5, cur)
    assert S("pause_trading", True, cur) and not S("pause_trading", False, cur)
    assert S("banned_tickers", ["A", "B"], cur) and not S("banned_tickers", ["A"], cur)
    assert S("banned_sectors", ["Energy"], cur)
    assert not S("report_to", "a@b.com", cur) and not S("free_text_constraints", ["x"], cur)


def test_unsafe_limits_not_applied_but_valid_applied(s):
    p = Parsed(is_rule_change=True, changes=[Change(key="max_position_pct", value=25), Change(key="max_new_trades_per_day", value=3),
                                             Change(key="max_holding_days", value=7)])
    o = er.process(s, msg(mid="<5@x>"), lambda a, b: p)
    assert o.status == "PARTIAL"
    assert o.applied == {"max_new_trades_per_day": 3}
    assert len(o.rejected) == 2


def test_free_text_and_lists_merge(s):
    p = Parsed(is_rule_change=True, changes=[Change(key="banned_tickers", value=["tsla"]),
                                             Change(key="free_text_constraints", value="Avoid Chinese ADRs")])
    er.process(s, msg(mid="<6@x>"), lambda a, b: p)
    _, vals = st.current(s)
    assert vals["banned_tickers"] == ["TSLA"] and vals["free_text_constraints"] == ["Avoid Chinese ADRs"]


def test_duplicate_message_not_reprocessed(s):
    p = Parsed(is_rule_change=True, changes=[Change(key="pause_trading", value=True)])
    er.process(s, msg(mid="<7@x>"), lambda a, b: p)
    assert er.process(s, msg(mid="<7@x>"), lambda a, b: p).status == "DUPLICATE"
    assert st.current(s)[0] == 2


def test_backstop_phrases():
    assert backstop("use margin to buy more")
    assert backstop("switch to the live account")
    assert not backstop("Reduce max position to 5% from now on")


# ---------------------------------------------------------------- mailbox scoping (personal Gmail with +anchorline alias)
from mail import inbox as ib  # noqa: E402

SYS, PLAIN, RULES = "me+anchorline@gmail.com", "me@gmail.com", "squad_1@pg27.mesaschool.co"


def test_classify_only_plus_address_and_rules_from_on_plain():
    assert ib.classify({SYS}, "anyone@x.com", RULES, SYS, PLAIN) == "system"
    assert ib.classify({PLAIN}, RULES, RULES, SYS, PLAIN) == "plain_rules"
    assert ib.classify({PLAIN}, "friend@x.com", RULES, SYS, PLAIN) is None   # personal mail: ignored entirely
    assert ib.classify({"other@x.com"}, RULES, RULES, SYS, PLAIN) is None


def test_plain_address_is_not_a_substring_match_of_plus_address():
    assert ib.classify({"me+anchorline@gmail.com"}, "a@b.com", RULES, SYS, PLAIN) == "system"
    assert ib.classify({"me+news@gmail.com"}, "a@b.com", RULES, SYS, PLAIN) is None


class FakeImap:
    def list(self):
        return "OK", [b'(\\HasNoChildren) "/" "INBOX"', b'(\\HasNoChildren \\All) "/" "[Gmail]/All Mail"',
                      b'(\\HasNoChildren \\Junk) "/" "[Gmail]/Spam"', b'(\\HasNoChildren \\Sent) "/" "[Gmail]/Sent Mail"']


def test_folders_are_inbox_all_mail_and_spam_only():
    assert ib._folders(FakeImap()) == ["INBOX", "[Gmail]/All Mail", "[Gmail]/Spam"]


def test_system_never_reads_its_own_mail():
    import email
    m = email.message_from_string("X-Anchorline-System: 1\nSubject: Re: x\n\nhi")
    assert ib.is_own_mail(m, "hi")
    m2 = email.message_from_string("Subject: Re: x\n\nApplied...\n- Anchorline pilot system (paper trading)")
    assert ib.is_own_mail(m2, "Applied...\n- Anchorline pilot system (paper trading)")
    m3 = email.message_from_string("Subject: Rule change\n\nReduce max position to 5%")
    assert not ib.is_own_mail(m3, "Reduce max position to 5%")
