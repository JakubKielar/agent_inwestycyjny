"""Testy nowych funkcji: zatwierdzanie planu, cofanie, wyniki, limit IKE, import XTB, barometr, spółki."""

import json
from datetime import date, datetime

import numpy as np
import pandas as pd
import pytest

from agent import ledger
from agent.config import ROOT, load_config, save_portfolio, undo_last_save
from agent.facts import bucket_stats, drawdown, forward_returns, percentile_of
from agent.indicators import from_price_only
from agent.market_data import MarketSnapshot, StockHolding, guess_currency
from agent.performance import compute, load_history, record_history, xirr
from agent.rebalance import MUST_BUY, WORTH_BUY, build_plan
from agent.report import IkeStatus
from agent.xtb_import import apply_import, parse_rows, xtb_to_yahoo


@pytest.fixture
def cfg():
    c = load_config()
    c.raw["rebalance"]["dip_tilt_strength"] = 0.0
    return c


@pytest.fixture
def portfolio():
    p = json.loads((ROOT / "tests" / "fixtures" / "portfolio_demo.json").read_text(encoding="utf-8"))
    p.setdefault("confirmed_plans", [])
    p.setdefault("stocks", {})
    return p


def snap_from(portfolio, stocks=None):
    techs = {t: from_price_only(p["last_price_eur"]) for t, p in portfolio["positions"].items()}
    return MarketSnapshot(portfolio["last_eurpln_mid"], "test", techs, {}, stocks=stocks or {})


def _saved_plan(cfg, portfolio, deposit=2000.0):
    plan = build_plan(cfg, portfolio, snap_from(portfolio), deposit_pln=deposit)
    return ledger.plan_from_report_plan(plan, now=datetime(2026, 12, 8, 12, 0))


# ------------------------------------------------------------ zatwierdzanie

def test_confirm_uses_saved_plan_and_blocks_second_confirmation(cfg, portfolio):
    saved = _saved_plan(cfg, portfolio)
    cash0, deps0 = portfolio["cash_pln"], len(portfolio["deposits"])
    o = saved.orders[0]
    ledger.apply_confirmation(portfolio, saved, [ledger.Execution(o.ticker, 1.0, o.amount_pln)], deposit_made=True,
                              today=date(2026, 12, 8))
    assert len(portfolio["deposits"]) == deps0 + 1
    assert portfolio["cash_pln"] == pytest.approx(cash0 + 2000 - o.amount_pln, abs=0.01)
    with pytest.raises(ValueError, match="już zatwierdzony"):
        ledger.apply_confirmation(portfolio, saved, [], deposit_made=True)
    assert len(portfolio["deposits"]) == deps0 + 1     # wpłata nie policzona drugi raz


def test_confirm_skips_unexecuted_orders(cfg, portfolio):
    saved = _saved_plan(cfg, portfolio)
    before = {t: p["units"] for t, p in portfolio["positions"].items()}
    o = saved.orders[0]
    ledger.apply_confirmation(portfolio, saved, [ledger.Execution(o.ticker, 0.5, 100)], deposit_made=False)
    changed = {t for t, p in portfolio["positions"].items() if p["units"] != before[t]}
    assert changed == {o.ticker}


def test_plan_roundtrip(tmp_path, cfg, portfolio):
    saved = _saved_plan(cfg, portfolio)
    ledger.save_plan(saved, tmp_path / "plan.json")
    loaded = ledger.load_plan(tmp_path / "plan.json")
    assert loaded.id == saved.id and [o.amount_pln for o in loaded.orders] == [o.amount_pln for o in saved.orders]


def test_backup_and_undo(tmp_path):
    path, bdir = tmp_path / "portfolio.json", tmp_path / "backups"
    path.write_text(json.dumps({"cash_pln": 1}), encoding="utf-8")
    save_portfolio({"cash_pln": 2}, path, bdir)
    save_portfolio({"cash_pln": 3}, path, bdir)
    undo_last_save(path, bdir)
    assert json.loads(path.read_text(encoding="utf-8"))["cash_pln"] == 2
    undo_last_save(path, bdir)
    assert json.loads(path.read_text(encoding="utf-8"))["cash_pln"] == 1
    with pytest.raises(RuntimeError):
        undo_last_save(path, bdir)


def test_stock_buy_reduces_cash():
    p = {"cash_pln": 1000.0}
    ledger.record_stock_buy(p, "MSFT", 0.5, 900.0, "USD")
    assert p["cash_pln"] == 100.0 and p["stocks"]["MSFT"] == {"units": 0.5, "currency": "USD"}


# ------------------------------------------------------------- rebalans

def test_categories_do_not_depend_on_deposit_size(cfg, portfolio):
    cats = [{v.etf.ticker: v.category for v in build_plan(cfg, portfolio, snap_from(portfolio), d).positions}
            for d in (0, 2000, 10000)]
    assert cats[0] == cats[1] == cats[2]


def test_priority_and_large_fund_not_red(cfg, portfolio):
    plan = build_plan(cfg, portfolio, snap_from(portfolio), 2000)
    v = {p.etf.ticker: p for p in plan.positions}
    assert v["EUNL.DE"].category == WORTH_BUY          # -3,5 pp przy wadze 60% to nie alarm
    assert v["ZPRV.DE"].category == MUST_BUY
    prios = sorted(p.priority for p in plan.positions if p.priority)
    assert prios == list(range(1, len(prios) + 1))


def test_stocks_are_counted_but_not_in_etf_weights(cfg, portfolio):
    base = build_plan(cfg, portfolio, snap_from(portfolio), 0)
    stocks = {"MSFT": StockHolding("MSFT", 1, 400.0, "USD", 4.0, "test")}
    with_st = build_plan(cfg, portfolio, snap_from(portfolio, stocks), 0)
    assert with_st.stocks_value_pln == pytest.approx(1600)
    assert with_st.portfolio_total_pln == pytest.approx(base.portfolio_total_pln + 1600)
    assert [o.amount_pln for o in with_st.orders] == [o.amount_pln for o in base.orders]


def test_guess_currency():
    assert guess_currency("CDR.WA") == "PLN" and guess_currency("ASML.AS") == "EUR"
    assert guess_currency("MSFT") == "USD" and guess_currency("SHEL.L") == "GBp"


# ---------------------------------------------------------------- wyniki

def test_xirr_simple_year():
    assert xirr([(date(2025, 1, 1), -1000), (date(2026, 1, 1), 1100)]) == pytest.approx(0.10, abs=1e-4)


def test_xirr_none_for_bad_flows():
    assert xirr([(date(2025, 1, 1), -1000)]) is None


def test_performance_hides_xirr_for_short_history():
    p = {"deposits": [{"date": "2026-12-01", "amount_pln": 1000}]}
    perf = compute(p, 1050, today=date(2026, 12, 8))
    assert perf.xirr is None and perf.profit_pln == 50 and "dni" in perf.xirr_note
    perf2 = compute(p, 1050, today=date(2027, 12, 1))
    assert perf2.xirr == pytest.approx(0.05, abs=1e-3)


def test_history_one_row_per_day(tmp_path):
    path = tmp_path / "h.csv"
    row = {"date": "2026-12-08", "value_pln": 100.0, "etf_pln": 90.0, "stocks_pln": 0.0, "cash_pln": 10.0,
           "deposits_total_pln": 100.0}
    record_history(row, path)
    record_history({**row, "value_pln": 110.0}, path)
    record_history({**row, "date": "2026-12-09"}, path)
    h = load_history(path)
    assert [r["date"] for r in h] == ["2026-12-08", "2026-12-09"] and h[0]["value_pln"] == 110.0


# ------------------------------------------------------------- limit IKE

def test_ike_december_reminder():
    s = IkeStatus(2026, 28260, 15000.0, 2000, today=date(2026, 12, 8))
    msg = " ".join(s.reminders())
    assert "23 dni" in msg and "przepada" in msg


def test_ike_monthly_pace_before_december():
    s = IkeStatus(2027, 30000, 0, 0, today=date(2027, 7, 1))
    assert "5 000 zł miesięcznie" in s.reminders()[0]


def test_ike_no_reminder_when_full():
    assert IkeStatus(2026, 1000, 1000, 0, today=date(2026, 12, 1)).reminders() == []


# ------------------------------------------------------------- import XTB

def _fake_xtb():
    return {
        "OPEN POSITION 08122026": [
            ["Name and surname", "Jan Test"],
            [None, "Balance", "Equity", "Margin", "Free margin"],
            [None, 12000.0, 12000.0, 0, 420.0],
            [],
            ["Position", "Symbol", "Type", "Volume", "Open time", "Open price"],
            [1, "EUNL.DE", "BUY", 10.0, "2026-01-02 10:00:00", 110],
            [2, "EUNL.DE", "BUY", 2.3456, "2026-06-02 10:00:00", 120],
            [3, "MSFT.US", "BUY", 0.5, "2026-06-02 10:00:00", 400],
            [4, "CDR.PL", "BUY", 3, "2026-06-02 10:00:00", 200],
            ["Total", None, None, None],
        ],
        "CLOSED POSITION HISTORY": [
            ["Position", "Symbol", "Type", "Volume"],
            [9, "SXR8.DE", "BUY", 5.0],
        ],
        "CASH OPERATION HISTORY": [
            ["ID", "Type", "Time", "Comment", "Symbol", "Amount"],
            [1, "IKE Deposit", "2026-01-02 09:00:00", "", "", 5000],
            [2, "Stocks/ETF purchase", "2026-01-02 10:00:00", "", "EUNL.DE", -1100],
            [3, "deposit", datetime(2026, 3, 1, 9), "", "", "2 000,50"],
        ],
    }


def test_xtb_parse(cfg):
    res = parse_rows(_fake_xtb())
    assert res.positions == {"EUNL.DE": 12.3456, "MSFT": 0.5, "CDR.WA": 3.0}   # zamknięte pozycje pominięte
    assert res.free_cash == 420.0
    assert [(d["date"], d["amount_pln"]) for d in res.deposits] == [("2026-01-02", 5000.0), ("2026-03-01", 2000.5)]
    etfs, stocks = res.split(cfg)
    assert etfs == {"EUNL.DE": 12.3456} and stocks == {"MSFT": 0.5, "CDR.WA": 3.0}


def test_xtb_apply(cfg, portfolio):
    res = parse_rows(_fake_xtb())
    changes = apply_import(portfolio, cfg, res, deposits=True)
    assert portfolio["positions"]["SXRV.DE"]["units"] == 0.0     # brak w XTB = sprzedany
    assert portfolio["stocks"]["MSFT"]["units"] == 0.5
    assert len(portfolio["deposits"]) == 2 and portfolio["cash_pln"] == 420.0
    assert changes


def test_xtb_symbol_map():
    assert xtb_to_yahoo("PKO.PL") == "PKO.WA" and xtb_to_yahoo("AAPL.US") == "AAPL" and xtb_to_yahoo("EUNL.DE") == "EUNL.DE"


# --------------------------------------------------------------- barometr

def test_forward_returns_and_buckets():
    idx = pd.date_range("2000-01-01", periods=800, freq="D")
    price = pd.Series(np.linspace(100, 200, 800), index=idx)
    fwd = forward_returns(price, idx[:5], 365)
    assert len(fwd) == 5 and (fwd > 0).all()
    assert forward_returns(price, idx[-5:], 365).empty          # brak przyszłości = brak próbki
    levels = pd.Series([10, 20, 30, 40, 50], index=idx[:5])
    stats, base = bucket_stats(levels, fwd, [(0, 25, "niski"), (25, 99, "wysoki")], current=45)
    assert [s.n for s in stats] == [2, 3] and stats[1].current and base.n == 5


def test_drawdown_and_percentile():
    s = pd.Series([100, 120, 90, 130], index=pd.date_range("2020-01-01", periods=4))
    assert list(drawdown(s).round(1)) == [0.0, 0.0, 25.0, 0.0]
    assert percentile_of(pd.Series([1, 2, 3, 4]), 3) == 75.0


def test_macro_filter_drops_speeches_and_interviews():
    from agent.news import is_official_decision

    assert is_official_decision("Monetary policy decisions")
    assert is_official_decision("Federal Reserve issues FOMC statement")
    assert is_official_decision("Minutes of the Federal Open Market Committee, October 27-28, 2026")
    assert not is_official_decision("Philip R. Lane: Interview with Le Monde")
    assert not is_official_decision("Boris Vujčić: The AI opportunity for the euro area and the ECB")


def test_paused_deposits_no_push_and_shows_rebalance_cost(cfg, portfolio):
    portfolio["deposits_paused"] = True
    plan = build_plan(cfg, portfolio, snap_from(portfolio), 0)
    notes = " ".join(plan.notes)
    assert "Wpłaty wstrzymane" in notes and "NASDAQ 100" in notes and "kosztowałoby" in notes
    nasdaq = next(p for p in plan.positions if p.etf.ticker == "SXRV.DE")
    assert "samo się nie zmniejszy" in " ".join(nasdaq.reasons)
    assert not plan.sell_orders                                   # tylko informacja, bez zlecenia sprzedaży
    assert sum(o.amount_pln for o in plan.orders) <= portfolio["cash_pln"]


def test_paused_ike_reminder_is_not_pushy():
    s = IkeStatus(2026, 28260, 15000.0, 0, today=date(2026, 12, 8), deposits_paused=True)
    msg = " ".join(s.reminders())
    assert "Nie tracisz przez to pieniędzy" in msg and "przelew" not in msg
    assert IkeStatus(2027, 30000, 0, 0, today=date(2027, 7, 1), deposits_paused=True).reminders() == []


def test_short_history_not_in_fear_score():
    from agent.facts import build_indicator

    idx = pd.date_range("2023-01-01", periods=1000, freq="D")
    lvl = pd.Series(np.linspace(1, 5, 1000), index=idx)
    ind = build_indicator(key="x", name="x", level=lvl, price=lvl, buckets=[(0, 99, "all")], higher_is_fear=True,
                          explanation="", source="", asset="", fmt=str)
    assert ind.percentile == 100.0 and ind.fear_points is None
