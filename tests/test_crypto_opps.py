"""Testy portfela krypto (Bybit na fałszywym serwerze) i rankingu okazji."""

import hashlib
import hmac
from urllib.parse import parse_qs, urlparse

import numpy as np
import pandas as pd
import pytest

from agent.crypto import BybitClient, CryptoHolding, CryptoPortfolio
from agent.opportunities import CONSIDER, DD_BUCKETS, NONE, STRONG, evaluate


class FakeResp:
    def __init__(self, data):
        self._d = data

    def json(self):
        return self._d


class FakeBybit:
    """Udaje Bybit: .eu odrzuca klucz (konto globalne), .com zwraca salda. Sprawdza podpis każdego zapytania."""

    def __init__(self, key, secret):
        self.key, self.secret, self.calls = key, secret, []
        self.headers = {}

    def get(self, url, headers=None, params=None, timeout=None):
        self.calls.append(url)
        if "/v5/market/time" in url:
            return FakeResp({"retCode": 0, "time": 1_700_000_000_000})
        u = urlparse(url)
        expected = hmac.new(self.secret.encode(), (headers["X-BAPI-TIMESTAMP"] + self.key + headers["X-BAPI-RECV-WINDOW"]
                                                   + u.query).encode(), hashlib.sha256).hexdigest()
        assert headers["X-BAPI-SIGN"] == expected and headers["X-BAPI-API-KEY"] == self.key
        if u.netloc == "api.bybit.eu":
            return FakeResp({"retCode": 10003, "retMsg": "API key is invalid."})
        q = {k: v[0] for k, v in parse_qs(u.query).items()}
        if u.path == "/v5/account/wallet-balance":
            assert q == {"accountType": "UNIFIED"}
            return FakeResp({"retCode": 0, "result": {"list": [{"coin": [
                {"coin": "BTC", "walletBalance": "0.1", "usdValue": "5000"},
                {"coin": "USDT", "walletBalance": "250.5", "usdValue": "250.5"},
                {"coin": "ETH", "walletBalance": "0", "usdValue": "0"}]}]}})
        if u.path == "/v5/asset/transfer/query-account-coins-balance":
            return FakeResp({"retCode": 0, "result": {"balance": [{"coin": "BTC", "walletBalance": "0.05"}]}})
        if u.path == "/v5/earn/position":
            if q["category"] == "FlexibleSaving":
                return FakeResp({"retCode": 0, "result": {"list": [{"coin": "USDT", "amount": "100"}]}})
            return FakeResp({"retCode": 10005, "retMsg": "Permission denied"})
        raise AssertionError(url)


def test_bybit_balances_signed_aggregated_and_domain_fallback():
    fake = FakeBybit("k123", "s456")
    cli = BybitClient("k123", "s456", session=fake)
    bal, notes = cli.balances()
    assert cli.base == "https://api.bybit.com"
    assert bal["BTC"]["amount"] == pytest.approx(0.15)        # Unified + Funding
    assert bal["USDT"]["amount"] == pytest.approx(350.5)      # Unified + Earn
    assert "ETH" not in bal                                    # zerowe salda pomijane
    assert len(notes) == 1 and "Earn" in notes[0]              # brak uprawnienia Earn jest jasno zgłoszony


def test_crypto_portfolio_values():
    cp = CryptoPortfolio([CryptoHolding("BTC", 0.1, 50000, "Bybit"), CryptoHolding("USDT", 1000, 1.0, "Bybit")],
                         usdpln=4.0, source="test", invested_pln=20000)
    assert cp.total_usd == 6000 and cp.total_pln == 24000 and cp.profit_pln == 4000
    assert cp.stable_share == pytest.approx(1 / 6)


def _series(values):
    return pd.Series(values, index=pd.date_range("2000-01-01", periods=len(values), freq="D"))


def test_evaluate_at_all_time_high_has_no_edge():
    s = _series(np.linspace(100, 300, 4000))                    # ciągły wzrost, dziś na szczycie
    o = evaluate("X", "X", s, kind="ETF spoza planu", venue="IKE (XTB)", currency="EUR", quality=20,
                 buckets=DD_BUCKETS)
    assert o.drawdown_pct == pytest.approx(0, abs=1e-9) and o.parts["trend"] == 15 and o.verdict == NONE


def test_evaluate_falling_knife_is_never_strong():
    up = np.linspace(100, 200, 3000)
    down = np.linspace(200, 100, 400)
    o = evaluate("X", "X", _series(np.concatenate([up, down])), kind="spółka", venue="IKE (XTB)", currency="USD",
                 quality=20, buckets=DD_BUCKETS)
    assert o.trend == "spadkowy" and o.verdict != STRONG and o.drawdown_pct == pytest.approx(50, abs=0.5)
    assert any("spadającego noża" in r for r in o.risks)


def test_evaluate_rewards_dips_that_historically_recovered():
    # Cykl: wzrost do szczytu -> korekta ~15% -> silne odbicie ponad szczyt. Po korektach zwrot 12m jest lepszy
    # niż przeciętnie, a dziś jesteśmy w takiej korekcie.
    vals, p = [], 100.0
    for _ in range(10):
        vals += list(np.linspace(p, p * 1.30, 300))
        vals += list(np.linspace(p * 1.30, p * 1.30 * 0.85, 180))
        vals += list(np.linspace(p * 1.30 * 0.85, p * 1.60, 250))
        p *= 1.60
    vals += list(np.linspace(p, p * 1.30, 300)) + list(np.linspace(p * 1.30, p * 1.30 * 0.86, 150))
    o = evaluate("X", "X", _series(vals), kind="ETF spoza planu", venue="IKE (XTB)", currency="EUR", quality=20,
                 buckets=DD_BUCKETS, full_n=12)
    assert o.bucket.label == "10–20%" and o.bucket.pct_positive == 1.0
    assert o.parts["przecena"] >= 25 and o.parts["historia"] >= 15 and o.verdict in (STRONG, CONSIDER)


def test_short_history_is_skipped():
    assert evaluate("X", "X", _series(np.linspace(1, 2, 200)), kind="krypto", venue="", currency="USD",
                    quality=4, buckets=DD_BUCKETS) is None


def test_bybit_unified_denied_still_reads_funding():
    class NoUnified(FakeBybit):
        def get(self, url, headers=None, params=None, timeout=None):
            if "wallet-balance" in url:
                self.calls.append(url)
                return FakeResp({"retCode": 10005, "retMsg": "Permission denied"})
            return super().get(url, headers, params, timeout)

    cli = BybitClient("k123", "s456", session=NoUnified("k123", "s456"))
    cli.base = "https://api.bybit.com"
    bal, notes = cli.balances()
    assert bal["BTC"]["amount"] == pytest.approx(0.05)
    assert any("Handluj" in n for n in notes)
