"""Notowania, kurs EUR/PLN, dane makro i fundamenty – z prostym cache na dysku.

Źródła (darmowe):
- Yahoo Finance przez bibliotekę yfinance (ceny, VIX, rentowność 10-latek USA, fundamenty spółek),
- API NBP (kurs średni EUR/PLN, bez klucza),
- FRED (opcjonalnie, darmowy klucz): stopa Fed, inflacja CPI w USA, stopa depozytowa EBC.
Każde źródło może zawieść – wtedy agent przechodzi na ostatnie znane dane i to zaznacza.
"""

from __future__ import annotations

import json
import logging
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import pandas as pd
import requests

from . import indicators
from .config import Config

log = logging.getLogger(__name__)
HTTP_TIMEOUT = 15


@dataclass
class MarketSnapshot:
    eurpln_mid: float
    eurpln_source: str
    technicals: dict[str, indicators.Technicals]
    price_source: dict[str, str]
    macro: dict[str, Any] = field(default_factory=dict)
    warnings: list[str] = field(default_factory=list)
    stocks: dict[str, "StockHolding"] = field(default_factory=dict)
    live: bool = True   # False = choć jedna cena ETF z pliku zamiast z rynku

    def eurpln_buy(self, margin: float) -> float:
        return self.eurpln_mid * (1 + margin)

    @property
    def stocks_value_pln(self) -> float:
        return sum(s.value_pln or 0.0 for s in self.stocks.values())


@dataclass
class StockHolding:
    ticker: str
    units: float
    price: float | None
    currency: str
    fx_to_pln: float | None
    source: str

    @property
    def value_pln(self) -> float | None:
        if self.price is None or self.fx_to_pln is None:
            return None
        return self.units * self.price * self.fx_to_pln


def guess_currency(ticker: str) -> str:
    t = ticker.upper()
    if t.endswith(".WA"):
        return "PLN"
    if t.endswith(".L"):
        return "GBp"
    if any(t.endswith(s) for s in (".DE", ".AS", ".PA", ".MI", ".MC", ".BR", ".HE", ".VI", ".LS", ".F")):
        return "EUR"
    if t.endswith(".SW"):
        return "CHF"
    return "USD"


class Cache:
    def __init__(self, directory: Path, minutes: int):
        self.dir = directory
        self.ttl = minutes * 60

    def _p(self, key: str, ext: str) -> Path:
        safe = "".join(c if c.isalnum() or c in "-_." else "_" for c in key)
        return self.dir / f"{safe}.{ext}"

    def get_df(self, key: str, allow_stale: bool = False) -> pd.DataFrame | None:
        p = self._p(key, "csv")
        if p.exists() and (allow_stale or time.time() - p.stat().st_mtime < self.ttl):
            return pd.read_csv(p, index_col=0, parse_dates=True)
        return None

    def put_df(self, key: str, df: pd.DataFrame) -> None:
        df.to_csv(self._p(key, "csv"))

    def get_json(self, key: str, allow_stale: bool = False) -> Any:
        p = self._p(key, "json")
        if p.exists() and (allow_stale or time.time() - p.stat().st_mtime < self.ttl):
            return json.loads(p.read_text(encoding="utf-8"))
        return None

    def put_json(self, key: str, data: Any) -> None:
        self._p(key, "json").write_text(json.dumps(data, ensure_ascii=False, default=str), encoding="utf-8")


class MarketData:
    def __init__(self, cfg: Config, offline: bool = False):
        self.cfg = cfg
        self.offline = offline
        self.cache = Cache(cfg.path("cache_dir"), int(cfg.raw["output"].get("cache_minutes", 30)))

    # ------------------------------------------------------------ notowania
    def history(self, ticker: str, period: str = "2y") -> pd.DataFrame | None:
        cached = self.cache.get_df(f"hist_{ticker}_{period}")
        if cached is not None:
            return cached
        if not self.offline:
            try:
                import yfinance as yf

                df = yf.Ticker(ticker).history(period=period, auto_adjust=True)
                if df is not None and not df.empty:
                    df.index = pd.to_datetime(df.index).tz_localize(None)
                    df = df[["Open", "High", "Low", "Close", "Volume"]]
                    self.cache.put_df(f"hist_{ticker}_{period}", df)
                    return df
            except Exception as exc:  # noqa: BLE001
                log.warning("Brak notowań %s: %s", ticker, exc)
        return self.cache.get_df(f"hist_{ticker}_{period}", allow_stale=True)

    def eurpln(self, fallback: float | None) -> tuple[float, str]:
        if not self.offline:
            try:
                r = requests.get(
                    "https://api.nbp.pl/api/exchangerates/rates/A/EUR/?format=json",
                    timeout=HTTP_TIMEOUT,
                )
                r.raise_for_status()
                rate = float(r.json()["rates"][0]["mid"])
                self.cache.put_json("eurpln", {"rate": rate})
                return rate, "NBP (kurs średni)"
            except Exception as exc:  # noqa: BLE001
                log.warning("NBP niedostępne: %s", exc)
            df = self.history("EURPLN=X", "1mo")
            if df is not None and not df.empty:
                return float(df["Close"].iloc[-1]), "Yahoo EURPLN=X"
        cached = self.cache.get_json("eurpln", allow_stale=True)
        if cached:
            return float(cached["rate"]), "cache (ostatni znany)"
        if fallback:
            return float(fallback), "portfolio.json (ostatni zapisany)"
        raise RuntimeError("Nie znam kursu EUR/PLN – uzupełnij last_eurpln_mid w portfolio.json.")

    # ----------------------------------------------------------------- makro
    def macro(self) -> dict[str, Any]:
        out: dict[str, Any] = {}
        for key, ticker, label in [
            ("vix", "^VIX", "VIX (strach na rynku USA)"),
            ("us10y", "^TNX", "Rentowność 10-letnich obligacji USA (%)"),
            ("msci_world_proxy", "EUNL.DE", None),
        ]:
            df = self.history(ticker, "1y")
            if df is None or df.empty or label is None:
                continue
            last = float(df["Close"].iloc[-1])
            month_ago = float(df["Close"].iloc[-22]) if len(df) > 22 else None
            out[key] = {"label": label, "value": round(last, 2),
                        "change_1m": round(last - month_ago, 2) if month_ago else None}
        if "vix" in out:
            v = out["vix"]["value"]
            out["vix"]["regime"] = (
                "spokój" if v < 15 else "normalnie" if v < 20 else "nerwowo" if v < 30 else "panika"
            )
        out.update(self._fred())
        return out

    def _fred(self) -> dict[str, Any]:
        key = self.cfg.api_key("fred")
        if not key or self.offline:
            return {}
        cached = self.cache.get_json("fred")
        if cached:
            return cached
        series = {
            "fed_rate": ("FEDFUNDS", "Stopa Fed (%)", False),
            "ecb_rate": ("ECBDFR", "Stopa depozytowa EBC (%)", False),
            "us_cpi_yoy": ("CPIAUCSL", "Inflacja CPI w USA r/r (%)", True),
        }
        out: dict[str, Any] = {}
        for k, (sid, label, yoy) in series.items():
            try:
                r = requests.get(
                    "https://api.stlouisfed.org/fred/series/observations",
                    params={"series_id": sid, "api_key": key, "file_type": "json",
                            "sort_order": "desc", "limit": 14},
                    timeout=HTTP_TIMEOUT,
                )
                r.raise_for_status()
                obs = [o for o in r.json()["observations"] if o["value"] != "."]
                if yoy and len(obs) >= 13:
                    val = (float(obs[0]["value"]) / float(obs[12]["value"]) - 1) * 100
                else:
                    val = float(obs[0]["value"])
                out[k] = {"label": label, "value": round(val, 2), "date": obs[0]["date"]}
            except Exception as exc:  # noqa: BLE001
                log.warning("FRED %s: %s", sid, exc)
        self.cache.put_json("fred", out)
        return out

    # ------------------------------------------------------------ fundamenty
    def fundamentals(self, ticker: str) -> dict[str, Any]:
        cached = self.cache.get_json(f"fund_{ticker}")
        if cached is not None:
            return cached
        info: dict[str, Any] = {}
        if not self.offline:
            try:
                import yfinance as yf

                raw = yf.Ticker(ticker).info or {}
                keys = ["shortName", "longName", "sector", "industry", "currency", "marketCap",
                        "trailingPE", "forwardPE", "revenueGrowth", "earningsGrowth",
                        "operatingMargins", "profitMargins", "grossMargins", "debtToEquity",
                        "freeCashflow", "totalRevenue", "returnOnEquity", "currentRatio"]
                info = {k: raw.get(k) for k in keys}
                self.cache.put_json(f"fund_{ticker}", info)
            except Exception as exc:  # noqa: BLE001
                log.warning("Brak fundamentów %s: %s", ticker, exc)
        return info or self.cache.get_json(f"fund_{ticker}", allow_stale=True) or {}

    # ---------------------------------------------------------------- waluty
    def fx_to_pln(self, currency: str, eurpln: float) -> float | None:
        cur = (currency or "").strip()
        if cur.upper() == "PLN":
            return 1.0
        if cur.upper() == "EUR":
            return eurpln
        if cur in ("GBp", "GBX"):          # notowania w pensach
            rate = self._last_close("GBPPLN=X")
            return rate / 100 if rate else None
        return self._last_close(f"{cur.upper()}PLN=X")

    def _last_close(self, ticker: str) -> float | None:
        df = self.history(ticker, "1mo")
        return float(df["Close"].iloc[-1]) if df is not None and not df.empty else None

    def stock_holdings(self, portfolio: dict[str, Any], eurpln: float, warnings: list[str]) -> dict[str, StockHolding]:
        out: dict[str, StockHolding] = {}
        for ticker, s in (portfolio.get("stocks") or {}).items():
            units = float(s.get("units", 0.0))
            if units <= 0:
                continue
            df = self.history(ticker)
            if df is not None and not df.empty:
                price, src = float(df["Close"].dropna().iloc[-1]), "Yahoo Finance"
            else:
                price, src = s.get("last_price"), "ostatnia zapisana cena"
                price = float(price) if price else None
            cur = s.get("currency") or guess_currency(ticker)
            fx = self.fx_to_pln(cur, eurpln)
            h = StockHolding(ticker, units, price, cur, fx, src)
            if h.value_pln is None:
                warnings.append(f"Spółka {ticker}: brak ceny lub kursu {cur}/PLN – nie wliczona do wartości portfela.")
            out[ticker] = h
        return out

    # -------------------------------------------------------------- snapshot
    def snapshot(self, portfolio: dict[str, Any]) -> MarketSnapshot:
        warnings: list[str] = []
        rate, rate_src = self.eurpln(portfolio.get("last_eurpln_mid"))
        if "cache" in rate_src or "portfolio" in rate_src:
            warnings.append(f"Kurs EUR/PLN z: {rate_src}. Sprawdź połączenie z internetem.")
        techs: dict[str, indicators.Technicals] = {}
        sources: dict[str, str] = {}
        live = True
        for etf in self.cfg.etfs:
            df = self.history(etf.ticker)
            if df is not None and len(df) > 5:
                techs[etf.ticker] = indicators.compute(df)
                sources[etf.ticker] = "Yahoo Finance"
            else:
                last = portfolio.get("positions", {}).get(etf.ticker, {}).get("last_price_eur")
                if not last:
                    raise RuntimeError(f"Brak ceny dla {etf.ticker} – podaj last_price_eur w portfolio.json.")
                techs[etf.ticker] = indicators.from_price_only(float(last))
                sources[etf.ticker] = "ostatnia zapisana cena (offline)"
                warnings.append(f"{etf.ticker}: brak notowań na żywo, użyto ceny z portfolio.json.")
                live = False
        stocks = self.stock_holdings(portfolio, rate, warnings)
        macro = {} if self.offline else self.macro()
        return MarketSnapshot(rate, rate_src, techs, sources, macro, warnings, stocks, live and not self.offline)
