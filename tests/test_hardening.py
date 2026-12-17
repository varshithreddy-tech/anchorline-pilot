"""AI failure handling + hard banned-sector filter."""
import pytest
from ai import failures, llm, qualify
from news import sectors
from core import engine


# ------------------------------------------------------------ sectors
@pytest.mark.parametrize("sic,sector", [("3571", "Technology"), ("7372", "Technology"), ("3674", "Technology"), ("2834", "Healthcare"),
                                         ("3841", "Healthcare"), ("8000", "Healthcare"), ("6021", "Financials"), ("6311", "Financials"),
                                         ("1311", "Energy"), ("2911", "Energy"), ("4911", "Utilities"), ("6798", "Real Estate"),
                                         ("2080", "Consumer Staples"), ("5812", "Consumer Discretionary"), ("4813", "Communication Services"),
                                         ("3711", "Consumer Discretionary"), ("1040", "Materials"), ("3721", "Industrials"), ("", "Unknown")])
def test_sic_to_sector(sic, sector):
    assert sectors.sector_for_sic(sic) == sector


def test_banned_match_rules():
    tech = {"sic": "3571", "desc": "Electronic Computers", "sector": "Technology"}
    assert sectors.banned_match(tech, ["Technology"])
    assert sectors.banned_match(tech, ["tech"])                       # alias, case-insensitive
    assert sectors.banned_match(tech, ["Energy", "Financials"]) is None
    assert sectors.banned_match(tech, []) is None                     # no ban -> nothing blocked
    assert sectors.banned_match({"sic": "2911", "desc": "Petroleum Refining", "sector": "Energy"}, ["petroleum"])   # matches SIC description
    unknown = {"sic": "", "desc": "", "sector": "Unknown"}
    assert "blocked to be safe" in sectors.banned_match(unknown, ["Energy"])   # unknown + active sector ban -> block
    assert sectors.banned_match(unknown, []) is None                           # unknown + no ban -> fine


def test_banned_reason_blocks_ticker_and_sector(monkeypatch):
    monkeypatch.setattr(sectors, "lookup", lambda s, t, m=None: {"XOM": {"sic": "2911", "desc": "Petroleum Refining", "sector": "Energy"},
                                                                  "AAPL": {"sic": "3571", "desc": "Electronic Computers", "sector": "Technology"},
                                                                  "ZZZ": {"sector": "Unknown"}}[t])
    cur = {"banned_sectors": ["Energy"], "banned_tickers": ["tsla"]}
    assert engine.banned_reason(None, "TSLA", cur)[0] == "BANNED_TICKER"          # ticker ban is case-insensitive
    assert engine.banned_reason(None, "XOM", cur)[0] == "BANNED_SECTOR"
    assert engine.banned_reason(None, "AAPL", cur) is None
    assert engine.banned_reason(None, "ZZZ", cur)[0] == "BANNED_SECTOR"           # unknown sector, ban active
    assert engine.banned_reason(None, "ZZZ", {"banned_sectors": [], "banned_tickers": []}) is None


def test_sector_lookup_failure_blocks_when_ban_active(monkeypatch):
    def boom(*a, **k):
        raise RuntimeError("SEC down")
    monkeypatch.setattr(sectors, "lookup", boom)
    assert engine.banned_reason(None, "AAPL", {"banned_sectors": ["Energy"]})[0] == "BANNED_SECTOR"


# ------------------------------------------------------------ judge
ITEM = dict(title="Acme wins contract", summary="s", text="", ticker="ACME", company="Acme", url="http://x/1",
            published_at="2026-12-16T10:00:00+00:00", source="PR")


def row(i, **kw):
    d = dict(index=i, ticker="ACME", event_type="large_contract", is_new_information=True, is_fact_not_opinion=True, direction="positive",
             materiality=4, reason="r", violates_constraints=False, constraint_note="")
    d.update(kw)
    return d


def test_null_constraint_note_is_accepted(monkeypatch):
    monkeypatch.setattr(llm, "generate_json", lambda *a, **k: {"results": [row(0, constraint_note=None, reason=None)]})
    out = qualify.judge(None, [ITEM], {})
    assert isinstance(out[0], qualify.Form) and out[0].constraint_note == ""


def test_missing_rows_are_reasked_one_by_one(monkeypatch):
    calls = []
    def fake(s, model, purpose, prompt, schema=None, **k):
        calls.append(prompt.count("### ITEM"))
        return {"results": [row(0)]} if len(calls) == 1 else {"results": [row(0)]}
    monkeypatch.setattr(llm, "generate_json", fake)
    out = qualify.judge(None, [ITEM, ITEM, ITEM], {})
    assert all(isinstance(v, qualify.Form) for v in out.values()) and calls[0] == 3 and calls[1:] == [1, 1]


def test_persistent_failure_becomes_ai_failure_not_silence(monkeypatch):
    def fake(*a, **k):
        raise llm.LLMError("rate_limit_429", "quota")
    monkeypatch.setattr(llm, "generate_json", fake)
    out = qualify.judge(None, [ITEM, ITEM], {})
    assert set(out) == {0, 1} and all(isinstance(v, qualify.AIFailure) and v.kind == "rate_limit_429" for v in out.values())


# ------------------------------------------------------------ generate_json retries
class FakeResp:
    def __init__(self, text, finish="STOP"):
        self.text = text
        self.usage_metadata = None
        self.prompt_feedback = None
        self.candidates = [type("C", (), {"finish_reason": finish})()]


class FakeModels:
    def __init__(self, script):
        self.script = list(script)
        self.n = 0
    def generate_content(self, **kw):
        self.n += 1
        x = self.script.pop(0)
        if isinstance(x, Exception):
            raise x
        return x


def run_with(monkeypatch, script):
    fm = FakeModels(script)
    monkeypatch.setattr(llm, "client", lambda: type("Cl", (), {"models": fm})())
    monkeypatch.setattr(llm.time, "sleep", lambda *_: None)
    failures.LOG.clear()
    return fm


def test_429_backs_off_then_succeeds(monkeypatch):
    fm = run_with(monkeypatch, [RuntimeError("429 RESOURCE_EXHAUSTED retryDelay: 2s"), FakeResp('{"ok": 1}')])
    assert llm.generate_json(None, "m", "p", "x") == {"ok": 1} and fm.n == 2
    assert failures.LOG[0]["kind"] == "rate_limit_429" and failures.LOG[0]["recovered"]


def test_invalid_json_retried_once_only(monkeypatch):
    fm = run_with(monkeypatch, [FakeResp("not json"), FakeResp('{"ok": 2}')])
    assert llm.generate_json(None, "m", "p", "x") == {"ok": 2}
    fm = run_with(monkeypatch, [FakeResp("bad"), FakeResp("still bad"), FakeResp('{"ok": 3}')])
    with pytest.raises(llm.LLMError) as e:
        llm.generate_json(None, "m", "p", "x")
    assert e.value.kind == "invalid_json" and fm.n == 2                 # exactly one retry


def test_truncated_and_safety(monkeypatch):
    fm = run_with(monkeypatch, [FakeResp('{"a":', finish="MAX_TOKENS"), FakeResp('{"ok": 4}')])
    assert llm.generate_json(None, "m", "p", "x") == {"ok": 4}
    fm = run_with(monkeypatch, [FakeResp("", finish="SAFETY")])
    with pytest.raises(llm.LLMError) as e:
        llm.generate_json(None, "m", "p", "x")
    assert e.value.kind == "safety_block" and fm.n == 1                 # not retried


# ------------------------------------------------------------ universe gate (before any AI call)
def test_universe_gate_uses_consolidated_volume_and_rejects_foreign(monkeypatch):
    from broker import market_data as md
    from types import SimpleNamespace as NS
    assets = {"SYY": NS(tradable=True), "PENNY": NS(tradable=True), "THIN": NS(tradable=True), "NOTRADE": NS(tradable=False), "NODATA": NS(tradable=True)}
    bar = lambda close, vol: NS(close=close, volume=vol)
    bars = {"SYY": [bar(80, 3_200_000)] * 25, "PENNY": [bar(0.5, 9_000_000)] * 25, "THIN": [bar(20, 40_000)] * 25}
    monkeypatch.setattr(md, "us_assets", lambda: assets)
    monkeypatch.setattr(md.ac, "retry", lambda f: f())
    monkeypatch.setattr(md.ac, "data", lambda: NS(get_stock_bars=lambda req: NS(data=bars)))
    cur = {"min_price": 5.0, "min_avg_volume": 500_000}
    bad = md.universe_check(["SYY", "PENNY", "THIN", "NOTRADE", "SALT.B", "NODATA"], cur)
    assert "SYY" not in bad                                           # large cap passes (3.2M consolidated volume)
    assert bad["PENNY"][0] == "PRICE_BELOW_MIN" and bad["THIN"][0] == "LOW_VOLUME"
    assert bad["NOTRADE"][0] == "NOT_TRADABLE" and bad["SALT.B"][0] == "NOT_US_LISTED"
    assert "NODATA" not in bad                                        # unknown -> the later per-item check decides


def test_alpaca_news_outlets_take_alpaca_trust():
    from types import SimpleNamespace as NS
    from news import sources
    base = NS(key="alpaca_news", trust=0.7)
    it = NS(url="https://www.marketscreener.com/quote/x")
    assert sources.source_for_item(None, base, it) is base                 # no per-outlet source at 0.3
    assert sources.source_for_item(None, base, NS(url="https://www.wsj.com/a")) is None   # paywalled stays excluded
    other = NS(key="sec_8k", trust=1.0)
    assert sources.source_for_item(None, other, it) is other


def test_item_hint_marks_completion_as_not_new():
    from news import edgar
    assert "ANNOUNCED EARLIER" in edgar.item_hint(["2.01", "9.01"])


def test_link_article_check():
    from news import links
    assert not links.article_check("https://stocknewslive.com/theme/ai-semiconductors/")[0]
    assert not links.article_check("https://www.barchart.com/")[0]
    assert not links.article_check("https://finance.example.com/quote/AAPL")[0]
    assert links.article_check("https://www.sec.gov/Archives/edgar/data/1/2/3-index.htm")[0]
    assert not links.article_check("https://www.sec.gov/cgi-bin/browse-edgar?action=getcompany")[0]
    assert links.article_check("https://www.prnewswire.com/news-releases/fda-approves-grails-galleri-as-the-first-302968104.html")[0]
    assert links.article_check("https://www.barchart.com/press-releases/9309089/applovin-submits-binding-offer-to-acquire-criteo")[0]


def test_known_publisher_and_trust_rule():
    from types import SimpleNamespace as NS
    from news import links, sources
    assert links.is_known_publisher("benzinga.com") and links.is_known_publisher("ir.acme.com") and links.is_known_publisher("investors.acme.com")
    assert not links.is_known_publisher("stocknewslive.com")
    assert sources.source_for_item(None, NS(key="alpaca_news", trust=0.7), NS(url="https://www.benzinga.com/news/x-y-z")).trust == 0.7


def test_contract_under_two_percent_of_market_cap_is_capped():
    from core import engine
    from types import SimpleNamespace as NS
    f = NS(materiality=4, contract_value_usd=15e6)
    assert engine._eff_materiality(f, "QBTS", {"mcap": {"QBTS": 8e9}}) == 2
    assert engine._eff_materiality(NS(materiality=4, contract_value_usd=500e6), "QBTS", {"mcap": {"QBTS": 8e9}}) == 4
    assert engine._eff_materiality(f, "QBTS", {}) == 4          # market cap unknown -> AI's rating stands


def test_overnight_news_reference_is_previous_close_not_premarket_print():
    from datetime import datetime, timezone
    from types import SimpleNamespace as NS
    from broker import market_data as md
    bar = lambda d, c: NS(timestamp=datetime.fromisoformat(d + "T05:00:00+00:00"), close=c)
    bars = [bar("2026-12-15", 5.50), bar("2026-12-16", 5.69), bar("2026-12-17", 7.39)]
    pre = datetime(2026, 12, 17, 11, 40, tzinfo=timezone.utc)          # 06:40 New York, before the open
    assert md._market_closed_at(pre) and md.ref_close_before(bars, pre) == 5.69     # MEI case: gap-up measured from 5.69
    after = datetime(2026, 12, 16, 22, 0, tzinfo=timezone.utc)         # 17:00 New York, after the close
    assert md.ref_close_before(bars, after) == 5.69
    mid = datetime(2026, 12, 17, 16, 0, tzinfo=timezone.utc)           # 11:00 New York, in session
    assert not md._market_closed_at(mid)
    assert md._market_closed_at(datetime(2026, 12, 19, 15, 0, tzinfo=timezone.utc))    # Saturday
