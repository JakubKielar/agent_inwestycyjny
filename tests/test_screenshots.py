"""Odczyt stanu ze screenów: interpretacja odpowiedzi modelu, zapis do portfela, krypto ze screenów (bez sieci)."""

import copy
import json

import pytest

from agent import crypto as crypto_mod
from agent.config import ROOT, load_config
from agent.screenshot_import import (VisionReader, XtbRow, _num, apply_bybit, apply_xtb, match_ticker,
                                     parse_bybit_response, read_xtb)


@pytest.fixture
def cfg():
    return load_config()


@pytest.fixture
def portfolio():
    p = json.loads((ROOT / "tests" / "fixtures" / "portfolio_demo.json").read_text(encoding="utf-8"))
    p.setdefault("stocks", {})
    return p


def test_num_handles_polish_and_english_formats():
    assert _num("12,3456") == 12.3456
    assert _num("1 234,56 zł") == 1234.56
    assert _num("1,234.56") == 1234.56
    assert _num("1.234,56") == 1234.56
    assert _num(None) is None and _num("—") is None


def test_match_ticker_by_name_ticker_and_xtb_symbol(cfg):
    assert match_ticker(cfg, None, "Core MSCI World") == ("EUNL.DE", True)
    assert match_ticker(cfg, "eunl.de", "") == ("EUNL.DE", True)
    assert match_ticker(cfg, "SXRV", "") == ("SXRV.DE", True)
    assert match_ticker(cfg, None, "iShares NASDAQ 100 UCITS ETF") == ("SXRV.DE", True)
    assert match_ticker(cfg, "CDR.PL", "CD Projekt") == ("CDR.WA", False)
    assert match_ticker(cfg, None, "Nieznany instrument") == ("", False)


class FakeReader(VisionReader):
    def __init__(self, cfg, answer):
        super().__init__(cfg)
        self.answer, self.prompts = answer, []

    def ask(self, prompt, images):
        self.prompts.append(prompt)
        self.model_used = "fake"
        return self.answer


def test_read_xtb_merges_duplicates_and_maps_names(cfg):
    answer = {
        "positions": [
            {"ticker": "EUNL.DE", "name": "Core MSCI World", "units": "17,0138"},
            {"ticker": None, "name": "Core MSCI EM IMI", "units": 3.0},
            {"ticker": None, "name": "Core MSCI EM IMI", "units": 1.5687},
            {"ticker": "MSFT.US", "name": "Microsoft", "units": 2},
            {"ticker": None, "name": "Coś", "units": None},
        ],
        "free_cash_pln": "6,72",
        "notes": [],
    }
    reader = FakeReader(cfg, answer)
    res = read_xtb(cfg, [(b"x", "image/png")], reader)
    by = {r.ticker: r for r in res.rows}
    assert by["EUNL.DE"].units == 17.0138 and by["EUNL.DE"].is_plan_etf
    assert by["IS3N.DE"].units == pytest.approx(4.5687)
    assert by["MSFT"].is_plan_etf is False
    assert res.free_cash == 6.72
    assert any("Coś" in n for n in res.notes)
    assert "Core MSCI World" in reader.prompts[0]      # model dostaje listę funduszy z planu


def test_apply_xtb_changes_only_visible_positions(cfg, portfolio):
    before = copy.deepcopy(portfolio)
    rows = [XtbRow("EUNL.DE", "Core MSCI World", 20.0, True), XtbRow("MSFT", "Microsoft", 1.0, False)]
    changes = apply_xtb(portfolio, cfg, rows, 100.0)
    assert portfolio["positions"]["EUNL.DE"]["units"] == 20.0
    assert portfolio["positions"]["SXRV.DE"]["units"] == before["positions"]["SXRV.DE"]["units"]
    assert portfolio["stocks"]["MSFT"]["units"] == 1.0
    assert portfolio["cash_pln"] == 100.0
    assert len(changes) == 3


def test_apply_xtb_zero_missing(cfg, portfolio):
    apply_xtb(portfolio, cfg, [XtbRow("EUNL.DE", "", 20.0, True)], None, zero_missing=True)
    assert portfolio["positions"]["SXRV.DE"]["units"] == 0.0
    assert portfolio["positions"]["EUNL.DE"]["units"] == 20.0


def test_parse_bybit_sums_accounts(cfg):
    res = parse_bybit_response({"coins": [
        {"coin": "btc", "amount": "0,05", "usd_value": 5000},
        {"coin": "BTC", "amount": 0.01, "usd_value": 1000},
        {"coin": "USDT", "amount": 0},
    ], "total_usd": "6 000"})
    assert res.coins == {"BTC": pytest.approx(0.06)}
    assert res.usd_values["BTC"] == 6000 and res.total_usd == 6000


class FakePrices:
    def __init__(self, *a, **k):
        pass

    def price_usd(self, coin):
        return {"BTC": 100000.0, "USDT": 1.0}.get(coin)

    def history(self, coin):
        return None


class FakeMarket:
    def fx_to_pln(self, cur, eurpln):
        return 4.0


def test_load_crypto_uses_screenshot_without_api(cfg, monkeypatch, tmp_path):
    monkeypatch.setattr(crypto_mod, "CryptoPrices", FakePrices)
    monkeypatch.setattr(cfg, "api_key", lambda name: "")
    cfg.raw["output"]["cache_dir"] = str(tmp_path)
    p = {"crypto": {}}
    apply_bybit(p, {"BTC": 0.1, "USDT": 50})
    cp = crypto_mod.load_crypto(cfg, p, FakeMarket(), 4.3)
    assert {h.coin: h.amount for h in cp.holdings} == {"BTC": 0.1, "USDT": 50}
    assert cp.total_usd == pytest.approx(10050)
    assert "screen" in cp.source


def test_load_crypto_prefers_live_api(cfg, monkeypatch, tmp_path):
    monkeypatch.setattr(crypto_mod, "CryptoPrices", FakePrices)
    monkeypatch.setattr(cfg, "api_key", lambda name: "k")
    monkeypatch.setattr(crypto_mod, "_fetch_bybit", lambda k, s, n: {"BTC": {"amount": 0.2, "usd": 20000}})
    cfg.raw["output"]["cache_dir"] = str(tmp_path)
    p = {"crypto": {"bybit_screenshot": {"date": "2026-12-01", "coins": {"BTC": 0.1}}}}
    cp = crypto_mod.load_crypto(cfg, p, FakeMarket(), 4.3)
    assert {h.coin: h.amount for h in cp.holdings} == {"BTC": 0.2}
    assert any("screenów pominięty" in n for n in cp.notes)
