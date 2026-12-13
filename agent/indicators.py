"""Wskaźniki techniczne liczone z dziennych notowań (DataFrame z kolumnami High, Low, Close)."""

from __future__ import annotations

import math
from dataclasses import asdict, dataclass

import numpy as np
import pandas as pd


@dataclass
class Technicals:
    price: float
    sma50: float | None
    sma200: float | None
    rsi14: float | None
    atr14: float | None
    high_52w: float | None
    low_52w: float | None
    drawdown_pct: float | None      # spadek od szczytu 52 tyg. (dodatni = przecena)
    ret_1m_pct: float | None
    ret_3m_pct: float | None
    ret_12m_pct: float | None
    vol_annual_pct: float | None

    @property
    def trend(self) -> str:
        if self.sma50 is None or self.sma200 is None:
            return "brak danych"
        if self.price > self.sma200 and self.sma50 > self.sma200:
            return "wzrostowy"
        if self.price < self.sma200 and self.sma50 < self.sma200:
            return "spadkowy"
        return "boczny"

    def dip_score(self) -> float:
        """Ocena 'przeceny' w zakresie -1..1. Dodatnia = tańszy niż zwykle (np. po spadku, niski RSI)."""
        score = 0.0
        if self.drawdown_pct is not None:
            # 0% od szczytu -> -0.3, 10% -> +0.2, 20%+ -> +0.7
            score += max(-0.3, min(0.7, (self.drawdown_pct - 6.0) / 20.0))
        if self.rsi14 is not None:
            # RSI 30 -> +0.3, 50 -> 0, 70 -> -0.3
            score += max(-0.3, min(0.3, (50.0 - self.rsi14) / 66.0))
        return max(-1.0, min(1.0, score))

    def to_dict(self) -> dict:
        d = asdict(self)
        d["trend"] = self.trend
        d["dip_score"] = round(self.dip_score(), 3)
        return d


def _last(series: pd.Series) -> float | None:
    if series is None or series.empty:
        return None
    v = series.iloc[-1]
    return None if v is None or (isinstance(v, float) and math.isnan(v)) else float(v)


def rsi(close: pd.Series, period: int = 14) -> pd.Series:
    delta = close.diff()
    gain = delta.clip(lower=0).ewm(alpha=1 / period, adjust=False, min_periods=period).mean()
    loss = (-delta.clip(upper=0)).ewm(alpha=1 / period, adjust=False, min_periods=period).mean()
    rs = gain / loss.replace(0, np.nan)
    out = 100 - 100 / (1 + rs)
    return out.fillna(100.0).where(loss.notna())


def atr(df: pd.DataFrame, period: int = 14) -> pd.Series:
    prev_close = df["Close"].shift(1)
    tr = pd.concat(
        [df["High"] - df["Low"], (df["High"] - prev_close).abs(), (df["Low"] - prev_close).abs()],
        axis=1,
    ).max(axis=1)
    return tr.ewm(alpha=1 / period, adjust=False, min_periods=period).mean()


def _ret(close: pd.Series, days: int) -> float | None:
    if len(close) <= days:
        return None
    return float((close.iloc[-1] / close.iloc[-1 - days] - 1) * 100)


def compute(df: pd.DataFrame) -> Technicals:
    df = df.dropna(subset=["Close"])
    close = df["Close"]
    price = float(close.iloc[-1])
    window = close.iloc[-252:]
    high = float(df["High"].iloc[-252:].max()) if "High" in df else float(window.max())
    low = float(df["Low"].iloc[-252:].min()) if "Low" in df else float(window.min())
    log_ret = np.log(close).diff().dropna().iloc[-252:]
    return Technicals(
        price=price,
        sma50=_last(close.rolling(50).mean()) if len(close) >= 50 else None,
        sma200=_last(close.rolling(200).mean()) if len(close) >= 200 else None,
        rsi14=_last(rsi(close)) if len(close) > 15 else None,
        atr14=_last(atr(df)) if {"High", "Low"} <= set(df.columns) and len(df) > 15 else None,
        high_52w=high,
        low_52w=low,
        drawdown_pct=(1 - price / high) * 100 if high else None,
        ret_1m_pct=_ret(close, 21),
        ret_3m_pct=_ret(close, 63),
        ret_12m_pct=_ret(close, 252),
        vol_annual_pct=float(log_ret.std() * math.sqrt(252) * 100) if len(log_ret) > 20 else None,
    )


def from_price_only(price: float) -> Technicals:
    """Gdy nie ma historii (tryb offline) – tylko cena, bez sygnałów."""
    return Technicals(price, None, None, None, None, None, None, None, None, None, None, None)
