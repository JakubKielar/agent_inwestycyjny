"""Portfel krypto: salda z Bybit (klucz tylko do odczytu) + monety dopisane ręcznie.

Krypto jest POZA IKE: nie wlicza się do limitu IKE ani do wag ETF-ów. Agent pokazuje je osobno
oraz jako udział w całym majątku inwestycyjnym.

Bybit API v5 (podpis HMAC-SHA256). Agent używa wyłącznie zapytań GET do odczytu sald:
  - /v5/account/wallet-balance                      konto Unified (handel)
  - /v5/asset/transfer/query-account-coins-balance  konto Funding
  - /v5/earn/position                               Earn (Flexible Savings / On-Chain)
Klucz zakładaj z uprawnieniem „Read-Only”. Agent nigdy nie składa zleceń ani nie robi wypłat.
"""

from __future__ import annotations

import hashlib
import hmac
import logging
import time
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import urlencode

import pandas as pd
import requests

from .config import Config
from .market_data import Cache, MarketData

log = logging.getLogger(__name__)

BYBIT_BASES = ("https://api.bybit.eu", "https://api.bybit.com")
STABLE = {"USDT", "USDC", "USDE", "FDUSD", "DAI", "USD1", "PYUSD", "TUSD"}
FIAT = {"PLN", "EUR", "USD"}
DUST_USD = 1.0     # mniejsze salda pomijamy


class BybitError(RuntimeError):
    def __init__(self, code: int, msg: str):
        super().__init__(f"Bybit {code}: {msg}")
        self.code = code


# ---------------------------------------------------------------- Bybit API

class BybitClient:
    def __init__(self, key: str, secret: str, bases: tuple[str, ...] = BYBIT_BASES, recv_window: int = 10000,
                 session: requests.Session | None = None):
        self.key, self.secret = key.strip(), secret.strip()
        self.bases = list(bases)
        self.recv = str(recv_window)
        self.s = session or requests.Session()
        self.base: str | None = None
        self._offset_ms = 0

    def sign(self, ts: str, query: str) -> str:
        payload = ts + self.key + self.recv + query
        return hmac.new(self.secret.encode(), payload.encode(), hashlib.sha256).hexdigest()

    def _sync_time(self, base: str) -> None:
        try:
            r = self.s.get(f"{base}/v5/market/time", timeout=10)
            self._offset_ms = int(r.json()["time"]) - int(time.time() * 1000)
        except Exception:  # noqa: BLE001
            self._offset_ms = 0

    def _get_on(self, base: str, path: str, params: dict[str, Any]) -> dict[str, Any]:
        query = urlencode(params)
        ts = str(int(time.time() * 1000) + self._offset_ms)
        headers = {
            "X-BAPI-API-KEY": self.key, "X-BAPI-TIMESTAMP": ts, "X-BAPI-RECV-WINDOW": self.recv,
            "X-BAPI-SIGN": self.sign(ts, query), "X-BAPI-SIGN-TYPE": "2",
        }
        r = self.s.get(f"{base}{path}?{query}", headers=headers, timeout=20)
        j = r.json()
        if j.get("retCode") != 0:
            raise BybitError(int(j.get("retCode", -1)), str(j.get("retMsg", "")))
        return j.get("result") or {}

    def get(self, path: str, params: dict[str, Any]) -> dict[str, Any]:
        """Klucze Bybit EU działają tylko na api.bybit.eu, globalne na api.bybit.com – próbujemy obu."""
        if self.base:
            return self._get_on(self.base, path, params)
        last: Exception | None = None
        for base in self.bases:
            self._sync_time(base)
            try:
                res = self._get_on(base, path, params)
                self.base = base
                return res
            except BybitError as exc:
                last = exc
                if exc.code not in (10003, 10004, 33004):   # zły klucz / podpis dla tej domeny -> następna
                    self.base = base
                    raise
        raise last or RuntimeError("Bybit niedostępny")

    def balances(self) -> tuple[dict[str, dict[str, float]], list[str]]:
        """Zwraca {COIN: {"amount": x, "usd": y lub 0}} oraz listę uwag (np. brak uprawnień do Earn)."""
        out: dict[str, dict[str, float]] = {}
        notes: list[str] = []

        def add(coin: str, amount: float, usd: float = 0.0) -> None:
            if amount <= 0:
                return
            c = out.setdefault(coin.upper(), {"amount": 0.0, "usd": 0.0})
            c["amount"] += amount
            c["usd"] += usd

        # Unified (konto handlowe). Brak uprawnień nie przerywa – pokażemy przynajmniej Funding.
        unified_err: BybitError | None = None
        try:
            res = self.get("/v5/account/wallet-balance", {"accountType": "UNIFIED"})
            for acc in res.get("list", []):
                for c in acc.get("coin", []):
                    add(c.get("coin", ""), _f(c.get("walletBalance")), _f(c.get("usdValue")))
        except BybitError as exc:
            if exc.code != 10005:
                raise
            unified_err = exc
            notes.append("Klucz nie ma wglądu w konto Unified (handlowe), więc widzę tylko konto Funding. W Bybit: API → "
                         "edytuj klucz → zaznacz „Handluj” przy SPOT. Przy kluczu tylko do odczytu daje to wyłącznie "
                         "podgląd sald i zleceń, a nie możliwość handlu.")
        for path, params, label in (
            ("/v5/asset/transfer/query-account-coins-balance", {"accountType": "FUND"}, "Funding"),
        ):
            try:
                res = self.get(path, params)
                for c in res.get("balance", []):
                    add(c.get("coin", ""), _f(c.get("walletBalance")))
            except Exception as exc:  # noqa: BLE001
                if unified_err is not None:
                    raise unified_err from exc      # nic nie da się odczytać – zgłoś główny problem
                notes.append(f"Konto {label}: nie odczytano ({exc}).")
        earn_denied = False
        for cat in ("FlexibleSaving", "OnChain"):
            try:
                res = self.get("/v5/earn/position", {"category": cat})
                for p in res.get("list", []):
                    add(p.get("coin", ""), _f(p.get("amount")))
            except BybitError as exc:
                if exc.code == 10005:
                    earn_denied = True
                else:
                    log.info("Earn %s: %s", cat, exc)
            except Exception as exc:  # noqa: BLE001
                log.info("Earn %s: %s", cat, exc)
        if earn_denied:
            notes.append("Nie widzę środków w Bybit Earn (Flexible Savings, staking): klucz nie ma uprawnienia „Earn”, "
                         "a Bybit EU nie oferuje go dla API. Jeśli trzymasz tam krypto, wpisz ilości ręcznie w "
                         "zakładce „Krypto” (tabela „Monety poza Bybit”).")
        try:
            info = self.get("/v5/user/query-api", {})
            if not int(info.get("readOnly", 0)):
                notes.append("UWAGA: klucz Bybit NIE jest tylko do odczytu. Dla bezpieczeństwa ustaw w Bybit „Read-Only”.")
            exp = info.get("expiredAt")
            if exp:
                days = (pd.Timestamp(exp).tz_localize(None) - pd.Timestamp.now()).days
                if days <= 21:
                    notes.append(f"Klucz Bybit wygasa za {max(days, 0)} dni ({exp[:10]}) – wygeneruj nowy.")
        except Exception as exc:  # noqa: BLE001
            log.info("query-api: %s", exc)
        return out, notes


def _f(v: Any) -> float:
    try:
        return float(v) if v not in (None, "") else 0.0
    except (TypeError, ValueError):
        return 0.0


# ---------------------------------------------------------------- notowania

class CryptoPrices:
    """Cena bieżąca z publicznego API Bybit (każda moneta z giełdy), historia z Yahoo lub Bybit."""

    def __init__(self, cfg: Config, market: MarketData, offline: bool = False):
        self.cfg, self.market, self.offline = cfg, market, offline
        self.cache = Cache(cfg.path("cache_dir"), 15)
        self.s = requests.Session()

    def price_usd(self, coin: str) -> float | None:
        coin = coin.upper()
        if coin in ("USDT", "USD"):
            return 1.0
        if coin in ("PLN", "EUR"):          # gotówka fiat na giełdzie
            usdpln = self.market.fx_to_pln("USD", 0.0)
            if not usdpln:
                return None
            if coin == "PLN":
                return 1 / usdpln
            eurpln = self.market.fx_to_pln("EUR", 0.0) or None
            eurpln = eurpln or self.market._last_close("EURPLN=X")
            return eurpln / usdpln if eurpln else None
        cached = self.cache.get_json(f"cprice_{coin}")
        if cached is not None:
            return cached
        price = None
        if not self.offline:
            for base in BYBIT_BASES:
                try:
                    j = self.s.get(f"{base}/v5/market/tickers", params={"category": "spot", "symbol": f"{coin}USDT"},
                                   timeout=10).json()
                    lst = (j.get("result") or {}).get("list") or []
                    if j.get("retCode") == 0 and lst:
                        price = float(lst[0]["lastPrice"])
                        break
                except Exception:  # noqa: BLE001
                    continue
            if price is None:
                df = self.market.history(f"{coin}-USD", "1mo")
                if df is not None and not df.empty:
                    price = float(df["Close"].iloc[-1])
        if price is not None:
            self.cache.put_json(f"cprice_{coin}", price)
        else:
            stale = self.cache.get_json(f"cprice_{coin}", allow_stale=True)
            price = stale if stale is not None else (1.0 if coin in STABLE else None)
        return price

    def history(self, coin: str) -> pd.Series | None:
        """Dzienne zamknięcia w USD: Yahoo (długa historia), a gdy brak – Bybit (do ~3 lat)."""
        coin = coin.upper()
        df = self.market.history(f"{coin}-USD", "max")
        if df is not None and len(df) > 200:
            return df["Close"]
        cached = self.cache.get_df(f"chist_{coin}")
        if cached is not None:
            return cached.iloc[:, 0]
        if self.offline:
            stale = self.cache.get_df(f"chist_{coin}", allow_stale=True)
            return stale.iloc[:, 0] if stale is not None else None
        rows: dict[pd.Timestamp, float] = {}
        end = None
        for _ in range(3):
            params: dict[str, Any] = {"category": "spot", "symbol": f"{coin}USDT", "interval": "D", "limit": 1000}
            if end:
                params["end"] = end
            try:
                j = self.s.get(f"{BYBIT_BASES[1]}/v5/market/kline", params=params, timeout=15).json()
            except Exception:  # noqa: BLE001
                break
            lst = (j.get("result") or {}).get("list") or []
            if not lst:
                break
            for k in lst:
                rows[pd.Timestamp(int(k[0]), unit="ms").normalize()] = float(k[4])
            end = int(lst[-1][0]) - 1
            if len(lst) < 1000:
                break
        if not rows:
            return None
        s = pd.Series(rows).sort_index()
        self.cache.put_df(f"chist_{coin}", s.to_frame("Close"))
        return s


# ---------------------------------------------------------------- portfel

@dataclass
class CryptoHolding:
    coin: str
    amount: float
    price_usd: float | None
    source: str
    drawdown_pct: float | None = None      # od najwyższej ceny w dostępnej historii
    mayer: float | None = None             # cena / średnia 200 dni
    ret_30d_pct: float | None = None
    ret_1y_pct: float | None = None

    @property
    def value_usd(self) -> float | None:
        return None if self.price_usd is None else self.amount * self.price_usd

    @property
    def stable(self) -> bool:
        """Stablecoiny i gotówka fiat – „suchy proch” do kupowania w spadkach."""
        return self.coin in STABLE or self.coin in FIAT


@dataclass
class CryptoPortfolio:
    holdings: list[CryptoHolding]
    usdpln: float | None
    source: str
    notes: list[str] = field(default_factory=list)
    invested_pln: float | None = None

    @property
    def total_usd(self) -> float:
        return sum(h.value_usd or 0.0 for h in self.holdings)

    @property
    def total_pln(self) -> float | None:
        return None if self.usdpln is None else self.total_usd * self.usdpln

    def value_pln(self, h: CryptoHolding) -> float | None:
        return None if self.usdpln is None or h.value_usd is None else h.value_usd * self.usdpln

    def share(self, h: CryptoHolding) -> float:
        return (h.value_usd or 0.0) / self.total_usd if self.total_usd else 0.0

    @property
    def stable_share(self) -> float:
        return sum(self.share(h) for h in self.holdings if h.stable)

    @property
    def profit_pln(self) -> float | None:
        if self.invested_pln is None or self.total_pln is None:
            return None
        return self.total_pln - self.invested_pln


def _tech(series: pd.Series | None) -> dict[str, float | None]:
    if series is None or len(series) < 30:
        return {}
    s = series.dropna()
    p = float(s.iloc[-1])
    out: dict[str, float | None] = {"drawdown_pct": (1 - p / float(s.max())) * 100}
    if len(s) >= 200:
        out["mayer"] = p / float(s.iloc[-200:].mean())
    if len(s) > 30:
        out["ret_30d_pct"] = (p / float(s.iloc[-31]) - 1) * 100
    if len(s) > 365:
        out["ret_1y_pct"] = (p / float(s.iloc[-366]) - 1) * 100
    return out


def load_crypto(cfg: Config, portfolio: dict[str, Any], market: MarketData, eurpln: float,
                offline: bool = False) -> CryptoPortfolio | None:
    """None, gdy nie ma ani kluczy Bybit, ani monet dopisanych ręcznie."""
    crypto_cfg = portfolio.get("crypto") or {}
    manual = {k.upper(): float(v) for k, v in (crypto_cfg.get("manual") or {}).items() if float(v or 0) > 0}
    shot = crypto_cfg.get("bybit_screenshot") or {}
    shot_coins = {k.upper(): float(v) for k, v in (shot.get("coins") or {}).items() if float(v or 0) > 0}
    key, secret = cfg.api_key("bybit"), cfg.api_key("bybit_secret")
    if not (key and secret) and not manual and not shot_coins:
        return None

    notes: list[str] = []
    amounts: dict[str, tuple[float, str]] = {}
    bybit_usd: dict[str, float] = {}
    sources = []
    cache = Cache(cfg.path("cache_dir"), 10)
    bal = None
    if key and secret:
        bal = None if offline else _fetch_bybit(key, secret, notes)
        if bal is not None:
            cache.put_json("bybit_balances", bal)
            sources.append("Bybit (na żywo)")
            if shot_coins:
                notes.append("Salda Bybit pobrane na żywo z API – odczyt ze screenów pominięty.")
        elif not shot_coins:
            bal = cache.get_json("bybit_balances", allow_stale=True)
            if bal:
                sources.append("Bybit (ostatni odczyt)")
                notes.append("Salda Bybit z ostatniego udanego odczytu.")
        for coin, v in (bal or {}).items():
            amounts[coin] = (v["amount"], "Bybit")
            if v.get("usd"):
                bybit_usd[coin] = v["usd"]
    if bal is None and shot_coins:
        # Brak API albo API nie odpowiada → salda ze screenów (dokładniejsze niż stary cache).
        label = f"Bybit (screen {shot.get('date', '?')})"
        for coin, amt in shot_coins.items():
            amounts[coin] = (amt, label)
        sources.append(label)
    if key and not secret:
        notes.append("Brak BYBIT_API_SECRET w .env – podaj oba: klucz i sekret.")
    for coin, amt in manual.items():
        prev = amounts.get(coin, (0.0, ""))
        amounts[coin] = (prev[0] + amt, "Bybit + ręcznie" if prev[1] else "ręcznie")
    if manual:
        sources.append("wpisane ręcznie")

    prices = CryptoPrices(cfg, market, offline)
    holdings: list[CryptoHolding] = []
    for coin, (amt, src) in amounts.items():
        price = prices.price_usd(coin)
        if price is None and coin in bybit_usd and amt:
            price = bybit_usd[coin] / amt
        h = CryptoHolding(coin, amt, price, src)
        if h.value_usd is not None and h.value_usd < DUST_USD:
            continue
        if price is None:
            notes.append(f"{coin}: brak ceny – nie wliczono do wartości.")
        if not h.stable:
            for k, v in _tech(prices.history(coin)).items():
                setattr(h, k, v)
        holdings.append(h)
    holdings.sort(key=lambda h: -(h.value_usd or 0))
    usdpln = market.fx_to_pln("USD", eurpln)
    invested = crypto_cfg.get("invested_pln")
    return CryptoPortfolio(holdings, usdpln, " + ".join(sources) or "brak", notes,
                           float(invested) if invested not in (None, "") else None)


def _fetch_bybit(key: str, secret: str, notes: list[str]) -> dict[str, dict[str, float]] | None:
    try:
        bal, n = BybitClient(key, secret).balances()
        notes.extend(n)
        return bal
    except BybitError as exc:
        hint = {
            10003: "Nieprawidłowy klucz API – sprawdź, czy skopiowałeś go w całości.",
            10004: "Błędny podpis – sprawdź BYBIT_API_SECRET (bez spacji na końcu).",
            10005: "Klucz nie ma uprawnień do odczytu sald (zaznacz Read-Only: Wallet/Assets).",
            10010: "Klucz jest przypisany do innego adresu IP – usuń ograniczenie IP albo dodaj swoje.",
            33004: "Klucz wygasł – wygeneruj nowy w Bybit.",
        }.get(exc.code, "")
        notes.append(f"Nie odczytano sald Bybit: {exc}. {hint}".strip())
    except Exception as exc:  # noqa: BLE001
        notes.append(f"Nie odczytano sald Bybit: {exc}")
    return None
