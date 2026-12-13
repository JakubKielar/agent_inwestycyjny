"""Testy silnika rebalansu na fikcyjnym portfelu testowym (offline, bez internetu)."""

import json
import math

import pytest

from agent.config import ROOT, load_config
from agent.indicators import Technicals, from_price_only
from agent.market_data import MarketSnapshot
from agent.rebalance import HOLD, MUST_BUY, SELL, allocate, build_plan


@pytest.fixture
def cfg():
    c = load_config()
    c.raw["rebalance"]["dip_tilt_strength"] = 0.0
    return c


@pytest.fixture
def portfolio():
    return json.loads((ROOT / "tests" / "fixtures" / "portfolio_demo.json").read_text(encoding="utf-8"))


def snap_from(portfolio, techs=None):
    techs = techs or {t: from_price_only(p["last_price_eur"]) for t, p in portfolio["positions"].items()}
    return MarketSnapshot(portfolio["last_eurpln_mid"], "test", techs, {})


def test_matches_manual_calculation(cfg, portfolio):
    """Wynik dla 420 zł wolnych środków, sprawdzony ręcznie (test regresji)."""
    plan = build_plan(cfg, portfolio, snap_from(portfolio), deposit_pln=0)
    got = {o.ticker: o.amount_pln for o in plan.orders}
    assert got == {"IS3N.DE": 140, "ZPRV.DE": 135, "EUNL.DE": 75, "ZPRX.DE": 65}
    assert "SXRV.DE" not in got and "SXR8.DE" not in got
    assert math.isclose(plan.leftover_pln, 5.00, abs_tol=0.01)


def test_categories(cfg, portfolio):
    plan = build_plan(cfg, portfolio, snap_from(portfolio), deposit_pln=0)
    cat = {p.etf.ticker: p.category for p in plan.positions}
    assert cat["SXR8.DE"] == HOLD                       # waga 0%, tylko trzymasz
    assert cat["SXRV.DE"] == HOLD                       # przeważony, ale wpłaty naprawią
    assert cat["ZPRV.DE"] == MUST_BUY and cat["IS3N.DE"] == MUST_BUY
    assert not plan.sell_orders


def test_never_exceeds_gap_and_spends_budget(cfg, portfolio):
    plan = build_plan(cfg, portfolio, snap_from(portfolio), deposit_pln=2000)
    for p in plan.positions:
        assert p.buy_pln <= max(0, p.gap_pln) + cfg.rebalance["round_step_pln"]
    assert plan.leftover_pln < cfg.rebalance["round_step_pln"] + cfg.rebalance["keep_cash_pln"] + 0.01
    assert all(o.amount_pln % 5 == 0 for o in plan.orders)


def test_big_deposit_fills_all_gaps_then_by_weights():
    values = {"A": 100.0, "B": 0.0}
    targets = {"A": 600.0, "B": 400.0}
    out = allocate(values, targets, budget=2000, min_order=25, step=5)
    # Braki 900 zł, nadwyżka 1100 dzielona 60/40
    assert sum(out.values()) == 2000
    assert out["A"] == 500 + 660 and out["B"] == 400 + 440


def test_min_order_drops_tiny(cfg):
    out = allocate({"A": 0.0, "B": 990.0}, {"A": 1000.0, "B": 1000.0}, budget=200, min_order=25, step=5)
    assert out == {"A": 200}


def test_dip_tilt_shifts_money_but_respects_caps():
    values = {"A": 0.0, "B": 0.0}
    targets = {"A": 1000.0, "B": 1000.0}
    out = allocate(values, targets, 500, tilts={"A": 0.15, "B": -0.15}, min_order=25, step=5)
    assert out["A"] > out["B"] and sum(out.values()) == 500


def test_sell_only_when_deposits_cannot_fix(cfg, portfolio):
    cfg.raw["rebalance"]["expected_monthly_deposit_pln"] = 100   # prawie bez wpłat
    plan = build_plan(cfg, portfolio, snap_from(portfolio), deposit_pln=0)
    nasdaq = next(p for p in plan.positions if p.etf.ticker == "SXRV.DE")
    assert nasdaq.category == SELL and plan.sell_orders


def test_drawdown_promotes_priority(cfg, portfolio):
    techs = {t: from_price_only(p["last_price_eur"]) for t, p in portfolio["positions"].items()}
    t = techs["EUNL.DE"]
    techs["EUNL.DE"] = Technicals(t.price, None, None, 45.0, None, t.price / 0.8, None, 20.0, None, None, None, None)
    plan = build_plan(cfg, portfolio, snap_from(portfolio, techs), deposit_pln=0)
    eunl = next(p for p in plan.positions if p.etf.ticker == "EUNL.DE")
    assert eunl.category == MUST_BUY
