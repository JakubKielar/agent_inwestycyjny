"""Skaner spółek z watchlisty: fundamenty + cena + newsy -> ocena 0-100 i bezpieczna wielkość pozycji.

To filtr do dalszej, ręcznej analizy, a nie prognoza. Wynik "OKAZJA" oznacza tylko, że spółka
przechodzi sito jakości, wyceny i ceny. Nie oznacza, że jej kurs wzrośnie.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from typing import Any

from . import indicators
from .config import Config
from .llm import NewsAnalyst
from .market_data import MarketData
from .news import NewsFetcher

log = logging.getLogger(__name__)

OPPORTUNITY = "OKAZJA DO ROZWAŻENIA"
WATCH = "OBSERWUJ"
SKIP = "NIE TERAZ"

KEY_METRICS = ("revenueGrowth", "operatingMargins", "freeCashflow", "debtToEquity", "trailingPE", "marketCap",
               "earningsGrowth")
MIN_METRICS = 4


@dataclass
class StockIdea:
    ticker: str
    name: str
    currency: str
    price: float | None
    score: int
    verdict: str
    breakdown: dict[str, int]
    metrics: dict[str, Any]
    pros: list[str] = field(default_factory=list)
    cons: list[str] = field(default_factory=list)
    position_pln: float = 0.0
    position_pct: float = 0.0
    est_units: float | None = None
    stop_price: float | None = None
    stop_dist_pct: float | None = None
    alarm_price: float | None = None
    thesis: str = ""
    risks: list[str] = field(default_factory=list)
    invalidation: str = ""
    news_flag: str = ""
    headlines: list[str] = field(default_factory=list)


def _pct(v: Any) -> float | None:
    return None if v is None else float(v) * 100


def _score(f: dict[str, Any], t: indicators.Technicals | None) -> tuple[dict[str, int], list[str], list[str]]:
    pros, cons = [], []
    q = v = p = 0

    rg = _pct(f.get("revenueGrowth"))
    if rg is not None:
        q += 12 if rg > 10 else 8 if rg > 5 else 4 if rg > 0 else 0
        (pros if rg > 5 else cons).append(f"Wzrost przychodów r/r: {rg:.1f}%")
    om = _pct(f.get("operatingMargins"))
    if om is not None:
        q += 12 if om > 25 else 8 if om > 15 else 4 if om > 5 else 0
        (pros if om > 15 else cons).append(f"Marża operacyjna: {om:.1f}%")
    fcf = f.get("freeCashflow")
    if fcf is not None:
        q += 8 if fcf > 0 else 0
        (pros if fcf > 0 else cons).append("Dodatni FCF" if fcf > 0 else "Ujemny wolny przepływ gotówki (FCF)")
    de = f.get("debtToEquity")
    if de is not None:
        q += 8 if de < 50 else 5 if de < 100 else 2 if de < 200 else 0
        (pros if de < 100 else cons).append(f"Dług/kapitał: {de:.0f}%")

    pe = f.get("forwardPE") or f.get("trailingPE")
    if pe is not None and pe > 0:
        v += 12 if pe < 15 else 8 if pe < 25 else 4 if pe < 35 else 0
        (pros if pe < 25 else cons).append(f"C/Z: {pe:.1f}")
    elif pe is not None:
        cons.append("Ujemne zyski (C/Z nieistotne)")
    mcap = f.get("marketCap")
    if fcf and mcap:
        fy = fcf / mcap * 100
        v += 12 if fy > 5 else 8 if fy > 3 else 4 if fy > 1.5 else 0
        (pros if fy > 3 else cons).append(f"Stopa FCF: {fy:.1f}%")
    eg = _pct(f.get("earningsGrowth"))
    if eg is not None:
        v += 6 if eg > 0 else 0
        (pros if eg > 0 else cons).append(f"Wzrost zysku r/r: {eg:.1f}%")

    if t is not None:
        dd = t.drawdown_pct
        if dd is not None:
            if 15 <= dd <= 40:
                p += 15
                pros.append(f"{dd:.0f}% poniżej szczytu 52 tyg. – potencjalna asymetria")
            elif 8 <= dd < 15:
                p += 8
            elif dd > 50:
                p += 3
                cons.append(f"{dd:.0f}% poniżej szczytu – ryzyko 'spadającego noża'")
        if t.sma200 is not None:
            if t.price > t.sma200:
                p += 8
            else:
                cons.append("Cena poniżej średniej 200-sesyjnej (trend słaby)")
        if t.rsi14 is not None and 30 <= t.rsi14 <= 60:
            p += 7
    return {"jakość": q, "wycena": v, "cena": p}, pros, cons


class Screener:
    def __init__(self, cfg: Config, market: MarketData, news: NewsFetcher, analyst: NewsAnalyst):
        self.cfg, self.market, self.news, self.analyst = cfg, market, news, analyst

    def run(self, portfolio_total_pln: float, eurpln: float, stocks_value_pln: float = 0.0,
            held: dict[str, float] | None = None) -> list[StockIdea]:
        """held: wartość w PLN spółek, które już masz w IKE (ticker -> PLN)."""
        held = held or {}
        s = self.cfg.screener
        if not s.get("enabled", True):
            return []
        ideas: list[StockIdea] = []
        budget_left = max(0.0, float(s["max_total_stocks_pct"]) * portfolio_total_pln - stocks_value_pln)

        for ticker in s.get("watchlist", []):
            f = self.market.fundamentals(ticker)
            df = self.market.history(ticker)
            t = indicators.compute(df) if df is not None and len(df) > 30 else None
            if not f and t is None:
                ideas.append(StockIdea(ticker, ticker, "?", None, 0, SKIP, {}, {},
                                       cons=["Brak danych – sprawdź ticker w formacie Yahoo Finance."]))
                continue
            breakdown, pros, cons = _score(f, t)
            score = int(sum(breakdown.values()))
            verdict = OPPORTUNITY if score >= s["min_score_opportunity"] else WATCH if score >= s["min_score_watch"] else SKIP
            have = sum(1 for k in KEY_METRICS if f.get(k) is not None)
            if have < MIN_METRICS:
                cons.append(f"Niepełne dane fundamentalne ({have}/{len(KEY_METRICS)} wskaźników) – ocena niewiarygodna")
                if verdict == OPPORTUNITY:
                    verdict = WATCH
            if verdict == OPPORTUNITY and t and (t.drawdown_pct or 0) > 50 and t.trend == "spadkowy":
                verdict = WATCH
                cons.append("Silny trend spadkowy po >50% przecenie – najpierw poczekaj na stabilizację")
            idea = StockIdea(
                ticker=ticker,
                name=f.get("shortName") or f.get("longName") or ticker,
                currency=f.get("currency") or "?",
                price=t.price if t else None,
                score=score,
                verdict=verdict,
                breakdown=breakdown,
                metrics={k: f.get(k) for k in ("trailingPE", "forwardPE", "revenueGrowth", "operatingMargins",
                                                 "debtToEquity", "freeCashflow", "marketCap", "sector")},
                pros=pros,
                cons=cons,
            )
            if t:
                idea.metrics.update({"drawdown_pct": t.drawdown_pct, "rsi14": t.rsi14, "trend": t.trend})
            if held.get(ticker):
                idea.pros.insert(0, f"Masz już w IKE za ok. {held[ticker]:,.0f} zł".replace(",", " "))

            items = self.news.company(ticker)
            idea.headlines = [h.title for h in items[:5]]

            if verdict == OPPORTUNITY and t and t.atr14:
                stop = t.price - float(s["atr_stop_multiple"]) * t.atr14
                dist = (t.price - stop) / t.price
                dist = min(max(dist, 0.08), 0.30)
                stop = t.price * (1 - dist)
                by_risk = float(s["risk_per_position_pct"]) * portfolio_total_pln / dist
                by_cap = max(0.0, float(s["max_position_pct"]) * portfolio_total_pln - held.get(ticker, 0.0))
                size = max(0.0, min(by_risk, by_cap, budget_left))
                size = float(int(size // 10) * 10)
                idea.position_pln = size
                idea.position_pct = size / portfolio_total_pln if portfolio_total_pln else 0.0
                idea.stop_price = round(stop, 2)
                idea.stop_dist_pct = round(dist * 100, 1)
                idea.alarm_price = round(t.sma200, 2) if t.sma200 and t.sma200 < t.price else None
                fx = self.market.fx_to_pln(idea.currency, eurpln)
                if fx and size > 0:
                    idea.est_units = round(size / (fx * t.price), 4)
                budget_left -= size

                llm = self.analyst.stock_thesis(ticker, idea.metrics, items)
                if llm:
                    idea.thesis = llm.get("thesis", "")
                    idea.risks = list(llm.get("risks", []))[:4]
                    idea.invalidation = llm.get("invalidation", "")
                    idea.news_flag = llm.get("news_flag", "")
                else:
                    idea.thesis = "Spółka przechodzi sito jakości i wyceny, a kurs jest poniżej szczytu. " \
                                  "Teza wymaga Twojej własnej weryfikacji (raporty, konkurencja, perspektywy)."
                    idea.risks = cons[:3] or ["Ryzyko pojedynczej spółki – możliwa utrata większości kapitału."]
                    idea.invalidation = "Spadek przychodów r/r lub ujemny FCF w kolejnym raporcie."
                if idea.news_flag:
                    idea.verdict = WATCH
                    idea.cons.append("Newsy: " + idea.news_flag)
                    budget_left += idea.position_pln
                    idea.position_pln, idea.position_pct, idea.est_units = 0.0, 0.0, None
            ideas.append(idea)

        return sorted(ideas, key=lambda i: -i.score)
