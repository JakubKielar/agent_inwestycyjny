"""Ranking okazji: co jest dziś tanie na tle WŁASNEJ historii i co po podobnych przecenach zwykle działo się dalej.

Dla każdego instrumentu (ETF-y z planu i spoza planu, spółki z watchlisty, krypto):
  1. Przecena (0–35 pkt): jak głęboko jest pod swoim szczytem na tle całej swojej historii (percentyl).
  2. Historia (0–30 pkt): gdy był równie głęboko pod szczytem, czy przez kolejne 12 mies. częściej niż zwykle
     zarabiał i z jaką medianą. Mało obserwacji = wynik neutralny (10 pkt), a nie wymyślony.
  3. Trend (0–15 pkt): ochrona przed „spadającym nożem” (cena i SMA50 względem SMA200).
  4. Jakość / dywersyfikacja (0–20 pkt): szeroki ETF > region/czynnik > sektor > pojedyncza spółka > altcoin.

Wynik to SITO, a nie prognoza: wskazuje, gdzie warto zacząć własną analizę. Kwoty zakupów w IKE dalej
liczy plan (rebalans), a instrumenty spoza planu to satelity (łącznie maks. 5% portfela).
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from typing import Any

import numpy as np
import pandas as pd

from .config import Config
from .facts import Bucket, BucketStat, FactsData, bucket_stats, drawdown, forward_returns, percentile_of, sample_dates

log = logging.getLogger(__name__)

DD_BUCKETS: list[Bucket] = [(0, 5, "0–5%"), (5, 10, "5–10%"), (10, 20, "10–20%"), (20, 35, "20–35%"),
                            (35, 50, "35–50%"), (50, 101, "≥50%")]
CRYPTO_DD_BUCKETS: list[Bucket] = [(0, 20, "0–20%"), (20, 40, "20–40%"), (40, 60, "40–60%"), (60, 75, "60–75%"),
                                   (75, 101, "≥75%")]
QUALITY = {"broad": 20, "region": 16, "factor": 16, "sector": 12, "defensive": 12}
CRYPTO_QUALITY = {"BTC": 12, "ETH": 8}
MIN_N = 12          # poniżej: brak oceny historii
FULL_N = 60         # od tylu obserwacji historia liczy się w pełni (mniej = słabsza waga)
CRYPTO_FULL_N = 36  # krypto ma krótką historię (ok. 140 mies.) – niższy próg pełnej wagi
MAX_YEARS = 25      # starsze dane pomijamy (inny rynek; mniejszy efekt „historii zwycięzcy”)

STRONG = "MOCNA OKAZJA"
CONSIDER = "DO ROZWAŻENIA"
NONE = "BRAK PRZEWAGI"


@dataclass
class Opportunity:
    ticker: str
    name: str
    kind: str              # "ETF w planie", "ETF spoza planu", "spółka", "krypto"
    venue: str             # "IKE (XTB)" albo "Bybit (poza IKE)"
    price: float
    currency: str
    score: int
    parts: dict[str, int]
    drawdown_pct: float
    dd_percentile: float
    trend: str
    since: str
    bucket: BucketStat | None
    baseline: BucketStat | None
    verdict: str = NONE
    in_plan: bool = False
    plan_priority: int | None = None
    reasons: list[str] = field(default_factory=list)
    risks: list[str] = field(default_factory=list)


@dataclass
class OpportunityReport:
    ike: list[Opportunity]
    crypto: list[Opportunity]
    notes: list[str] = field(default_factory=list)

    @property
    def top(self) -> list[Opportunity]:
        return [o for o in self.ike + self.crypto if o.verdict != NONE]


def _pp(v: float | None) -> str:
    return "–" if v is None else f"{v * 100:+.0f}%"


def _trend(s: pd.Series) -> tuple[str, int]:
    if len(s) < 200:
        return "brak danych", 7
    p, sma50, sma200 = float(s.iloc[-1]), float(s.iloc[-50:].mean()), float(s.iloc[-200:].mean())
    sma50_prev = float(s.iloc[-70:-20].mean())
    if p > sma200:
        return "wzrostowy", 15
    if sma50 > sma50_prev:
        return "odbicie (pod SMA200, ale SMA50 rośnie)", 8
    return "spadkowy", 0


def evaluate(ticker: str, name: str, series: pd.Series, *, kind: str, venue: str, currency: str,
             quality: int, buckets: list[Bucket], quality_note: str = "", full_n: int = FULL_N) -> Opportunity | None:
    s = series.dropna().sort_index()
    s = s[~s.index.duplicated()]
    s = s[s.index >= s.index[-1] - pd.Timedelta(days=int(MAX_YEARS * 365.25))] if len(s) else s
    if len(s) < 300:
        return None
    dd = drawdown(s)
    cur_dd = float(dd.iloc[-1])
    dd_pct = percentile_of(dd, cur_dd, strict=True)
    sampled = sample_dates(dd, "ME")
    fwd = forward_returns(s, sampled.index, 365)
    stats, base = bucket_stats(sampled, fwd, buckets, cur_dd)
    b = next((x for x in stats if x.current), None)

    discount = int(round(dd_pct * 0.35))
    if b and b.n >= MIN_N and base.n and b.pct_positive is not None and b.median is not None:
        x = (b.pct_positive - base.pct_positive) * 100 * 0.6 + (b.median - base.median) * 100 * 0.3
        full = 15 + float(np.clip(x, -15, 15))
        weight = min(1.0, b.n / full_n)       # mało obserwacji = wynik bliżej neutralnych 10 pkt
        hist = int(round(10 + weight * (full - 10)))
    else:
        hist = 10
    trend, trend_pts = _trend(s)
    score = discount + hist + trend_pts + quality

    o = Opportunity(ticker, name, kind, venue, float(s.iloc[-1]), currency, score,
                    {"przecena": discount, "historia": hist, "trend": trend_pts, "jakość": quality},
                    cur_dd, dd_pct, trend, f"{s.index[0]:%Y}", b, base)

    o.reasons.append(f"{cur_dd:.1f}% poniżej szczytu – głębiej niż przez {dd_pct:.0f}% czasu od {o.since}.".replace(".", ",", 1))
    if b and b.n >= MIN_N and b.pct_positive is not None:
        o.reasons.append(
            f"Po przecenach {b.label}: po 12 mies. na plusie w {b.pct_positive:.0%} przypadków "
            f"(zwykle {base.pct_positive:.0%}), mediana {_pp(b.median)} (zwykle {_pp(base.median)}), "
            f"najgorzej {_pp(b.worst)}; n={b.n} mies." + (" Mało danych – waga obniżona." if b.n < full_n else ""))
    else:
        o.risks.append(f"Za mało historii przy takiej przecenie (n={b.n if b else 0}) – brak przewagi statystycznej.")
    if trend == "spadkowy":
        o.risks.append("Trend spadkowy (cena i SMA50 pod SMA200) – ryzyko „spadającego noża”; rozważ zakup w częściach.")
    if quality_note:
        (o.reasons if quality >= 12 else o.risks).append(quality_note)

    if score >= 70 and trend != "spadkowy" and hist >= 18:
        o.verdict = STRONG
    elif score >= 60 and dd_pct >= 60 and hist >= 14:
        o.verdict = CONSIDER
    return o


def _plan_info(plan: Any) -> dict[str, tuple[int | None, str]]:
    if plan is None:
        return {}
    return {p.etf.ticker: (p.priority, p.category) for p in plan.positions}


def find_opportunities(cfg: Config, offline: bool = False, plan: Any = None, ideas: list[Any] | None = None,
                       crypto_coins: list[str] | None = None, crypto_prices: Any = None) -> OpportunityReport:
    oc = cfg.raw.get("opportunities", {})
    data = FactsData(cfg, offline=offline)
    plan_map = _plan_info(plan)
    notes: list[str] = []
    ike: list[Opportunity] = []

    # --- ETF-y: z planu + z listy w config.json
    universe: list[dict[str, Any]] = []
    for e in cfg.etfs:
        if e.target > 0:
            universe.append({"ticker": e.ticker, "name": e.name, "kind": "broad" if e.group == "global" else "region",
                             "plan": True})
    seen = {u["ticker"] for u in universe}
    universe += [dict(u, plan=False) for u in oc.get("etf_universe", []) if u["ticker"] not in seen]

    for u in universe:
        s = data.yahoo(u["ticker"])
        if s is None:
            notes.append(f"{u['ticker']}: brak notowań.")
            continue
        cur = "PLN" if u["ticker"].endswith(".WA") else "EUR"
        o = evaluate(u["ticker"], u.get("name", u["ticker"]), s,
                     kind="ETF w planie" if u["plan"] else "ETF spoza planu", venue="IKE (XTB)", currency=cur,
                     quality=QUALITY.get(u.get("kind", "region"), 14), buckets=DD_BUCKETS)
        if o is None:
            notes.append(f"{u['ticker']}: za krótka historia (< 300 sesji).")
            continue
        if u["plan"]:
            o.in_plan = True
            prio, cat = plan_map.get(u["ticker"], (None, ""))
            o.plan_priority = prio
            if prio:
                o.reasons.insert(0, f"W Twoim planie i niedoważony (priorytet #{prio}) – kupujesz go i tak w ramach rebalansu.")
            elif cat:
                o.reasons.insert(0, f"W Twoim planie, obecnie: {cat.lower()}.")
        else:
            o.risks.append("Spoza planu: tylko jako satelita (łącznie maks. 5% portfela). Sprawdź dostępność w IKE w XTB.")
        ike.append(o)

    # --- spółki z watchlisty (ocena fundamentów ze skanera)
    idea_map = {i.ticker: i for i in (ideas or [])}
    for t in cfg.screener.get("watchlist", []):
        s = data.yahoo(t)
        if s is None:
            continue
        idea = idea_map.get(t)
        if idea and idea.breakdown:
            q = int(round(idea.breakdown.get("jakość", 0) / 40 * 20))
            qn = f"Fundamenty: {idea.score}/100 w skanerze ({idea.verdict.lower()})."
        else:
            q, qn = 8, "Brak oceny fundamentów (uruchom pełny raport ze skanerem)."
        o = evaluate(t, idea.name if idea else t, s, kind="spółka", venue="IKE (XTB)",
                     currency=idea.currency if idea else "?", quality=q, buckets=DD_BUCKETS, quality_note=qn)
        if o is None:
            continue
        o.risks.append("Pojedyncza spółka: maks. 2% portfela; może stracić większość wartości.")
        o.risks.append("Efekt przetrwania: spółka jest na liście m.in. dlatego, że w przeszłości odniosła sukces, "
                       "więc jej historyczne statystyki są zawyżone.")
        if idea and idea.verdict == "NIE TERAZ" and o.verdict == STRONG:
            o.verdict = CONSIDER
        ike.append(o)

    # --- krypto (poza IKE)
    crypto: list[Opportunity] = []
    if crypto_prices is not None:
        coins = list(dict.fromkeys([c.upper() for c in oc.get("crypto_universe", ["BTC", "ETH"])] +
                                   [c.upper() for c in (crypto_coins or [])]))
        for c in coins:
            if c in ("USDT", "USDC", "USDE", "FDUSD", "DAI"):
                continue
            s = crypto_prices.history(c)
            if s is None:
                continue
            qual = CRYPTO_QUALITY.get(c, 4)
            o = evaluate(c, c, s, kind="krypto", venue="Bybit (poza IKE)", currency="USD", quality=qual,
                         buckets=CRYPTO_DD_BUCKETS, full_n=CRYPTO_FULL_N,
                         quality_note="" if c in CRYPTO_QUALITY else
                         "Altcoin: większość altcoinów nigdy nie wraca do szczytów – wysoka szansa trwałej straty.")
            if o is None:
                notes.append(f"{c}: za krótka historia.")
                continue
            crypto.append(o)

    order = {STRONG: 0, CONSIDER: 1, NONE: 2}
    key = lambda o: (order[o.verdict], -o.score, o.ticker)  # noqa: E731
    return OpportunityReport(sorted(ike, key=key), sorted(crypto, key=key), notes)
