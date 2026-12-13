"""Barometr strachu oparty na danych, nie na opiniach.

Zamiast pytać „co piszą media”, agent sprawdza na historii:
    „Gdy wskaźnik X był na takim poziomie jak dziś, jaki był zwrot przez następne 12 miesięcy?”

Akcje (S&P 500 jako najdłuższa dostępna historia, proxy dla rynku globalnego):
  - VIX (implikowana zmienność, od 1990)             – Yahoo Finance, bez klucza
  - spadek S&P 500 od szczytu wszech czasów (od 1928) – Yahoo Finance, bez klucza
  - spread obligacji korporacyjnych Baa (od 1986)    – FRED, darmowy klucz
  - krzywa rentowności 10Y-2Y (od 1976)               – FRED, darmowy klucz
Bitcoin:
  - Crypto Fear & Greed Index (od 2018)               – alternative.me, bez klucza
  - MVRV = cena / średnia cena zakupu wszystkich BTC  – CoinMetrics Community, bez klucza
  - Mayer Multiple = cena / średnia 200-dniowa        – liczone z notowań
  - spadek od szczytu wszech czasów                   – liczone z notowań

Uczciwie o ograniczeniach (pokazywane też w raporcie):
  - próbki miesięczne/tygodniowe nakładają się (12-mies. okna), więc niezależnych epizodów
    skrajnego strachu jest zwykle kilka–kilkanaście, a nie tyle, ile wynosi „n”,
  - S&P 500 bez dywidend (zwrot cenowy), Bitcoin ma krótką historię i zmieniający się rynek,
  - przeszłe zależności nie gwarantują przyszłych wyników.
"""

from __future__ import annotations

import logging
from dataclasses import asdict, dataclass, field
from datetime import datetime
from typing import Any, Callable

import numpy as np
import pandas as pd
import requests

from .config import Config
from .market_data import HTTP_TIMEOUT, Cache

log = logging.getLogger(__name__)

Bucket = tuple[float, float, str]   # [lo, hi) i etykieta


@dataclass
class BucketStat:
    label: str
    n: int
    mean: float | None
    median: float | None
    pct_positive: float | None
    worst: float | None
    current: bool = False


@dataclass
class Indicator:
    key: str
    name: str
    value: float
    value_text: str
    percentile: float | None          # 0–100: jaki odsetek historii był niżej lub równo
    fear_points: float | None         # 0–100: 100 = największy strach w historii
    explanation: str
    source: str
    horizon: str
    asset: str                        # na czym liczony zwrot
    buckets: list[BucketStat] = field(default_factory=list)
    baseline: BucketStat | None = None
    since: str = ""
    sample: str = ""

    @property
    def current_bucket(self) -> BucketStat | None:
        return next((b for b in self.buckets if b.current), None)

    def verdict(self) -> str:
        """Jedno zdanie z liczbami: co historycznie działo się po takim odczycie."""
        # Mediana i odsetek dodatnich wyników zamiast średniej: średnią zawyżają pojedyncze skrajne lata
        # (np. BTC +1000% w 2013), więc porównanie średnich wprowadzałoby w błąd.
        b, base = self.current_bucket, self.baseline
        if not b or b.n == 0 or b.median is None or base is None or base.median is None:
            return "Za mało danych historycznych dla obecnego poziomu."
        hit_diff = (b.pct_positive - base.pct_positive) * 100
        hit_txt = (f"o {abs(hit_diff):.0f} pp {'częściej' if hit_diff > 0 else 'rzadziej'} niż zwykle"
                   if abs(hit_diff) >= 3 else "mniej więcej tak często jak zwykle")
        warn = " Uwaga: mało obserwacji, traktuj ostrożnie." if b.n < 20 else ""
        return (f"Gdy {self.name} był w przedziale {b.label}, {self.asset} po {self.horizon} był na plusie w "
                f"{b.pct_positive:.0%} przypadków ({hit_txt}; wszystkie okresy: {base.pct_positive:.0%}). "
                f"Mediana zwrotu {_p(b.median)} (wszystkie okresy: {_p(base.median)}), najgorszy wynik {_p(b.worst)}; "
                f"n={b.n} {self.sample.rstrip('.')}.{warn}")


@dataclass
class FactsReport:
    stocks: list[Indicator]
    btc: list[Indicator]
    warnings: list[str]
    generated: datetime = field(default_factory=datetime.now)

    @staticmethod
    def _score(items: list[Indicator]) -> float | None:
        pts = [i.fear_points for i in items if i.fear_points is not None]
        return float(np.mean(pts)) if pts else None

    @property
    def stock_fear(self) -> float | None:
        return self._score(self.stocks)

    @property
    def btc_fear(self) -> float | None:
        return self._score(self.btc)

    def to_dict(self) -> dict[str, Any]:
        return {
            "generated": self.generated.isoformat(timespec="seconds"),
            "stock_fear": self.stock_fear, "btc_fear": self.btc_fear,
            "stocks": [asdict(i) for i in self.stocks], "btc": [asdict(i) for i in self.btc],
            "warnings": self.warnings,
        }


def fear_label(score: float | None) -> str:
    if score is None:
        return "brak danych"
    if score >= 80:
        return "skrajny strach"
    if score >= 60:
        return "strach"
    if score > 40:
        return "neutralnie"
    if score > 20:
        return "chciwość"
    return "skrajna chciwość / euforia"


def _p(v: float | None) -> str:
    return "–" if v is None else f"{v * 100:+.1f}%".replace(".", ",")


# ------------------------------------------------------------------ obliczenia

def percentile_of(series: pd.Series, value: float, strict: bool = False) -> float:
    """Odsetek historii z wartością <= value (strict=True: < value, np. dla przeceny – szczyt to 0%, nie 100%)."""
    s = series.dropna()
    if not len(s):
        return float("nan")
    return float(((s < value) if strict else (s <= value)).mean() * 100)


def sample_dates(series: pd.Series, freq: str) -> pd.Series:
    """Wartość wskaźnika na koniec każdego tygodnia/miesiąca."""
    s = series.dropna().sort_index()
    return s.resample(freq).last().dropna()


def forward_returns(price: pd.Series, dates: pd.Index, days: int) -> pd.Series:
    price = price.dropna().sort_index()
    if price.empty:
        return pd.Series(dtype=float)
    last = price.index[-1]
    out: dict[pd.Timestamp, float] = {}
    for d in dates:
        end = d + pd.Timedelta(days=days)
        if end > last or d < price.index[0]:
            continue
        p0, p1 = price.asof(d), price.asof(end)
        if p0 and p1 and not (np.isnan(p0) or np.isnan(p1)):
            out[d] = float(p1 / p0 - 1)
    return pd.Series(out, dtype=float)


def _stat(label: str, r: pd.Series, current: bool = False) -> BucketStat:
    if r.empty:
        return BucketStat(label, 0, None, None, None, None, current)
    return BucketStat(label, int(len(r)), float(r.mean()), float(r.median()), float((r > 0).mean()), float(r.min()), current)


def bucket_stats(levels: pd.Series, fwd: pd.Series, buckets: list[Bucket], current: float) -> tuple[list[BucketStat], BucketStat]:
    df = pd.concat([levels.rename("lvl"), fwd.rename("ret")], axis=1).dropna()
    stats = []
    for lo, hi, label in buckets:
        sel = df[(df["lvl"] >= lo) & (df["lvl"] < hi)]["ret"]
        stats.append(_stat(label, sel, lo <= current < hi))
    return stats, _stat("wszystkie okresy", df["ret"])


def build_indicator(
    *, key: str, name: str, level: pd.Series, price: pd.Series, buckets: list[Bucket],
    higher_is_fear: bool, explanation: str, source: str, asset: str, fmt: Callable[[float], str],
    horizon_days: int = 365, freq: str = "ME", sample: str = "mies.", min_years_for_score: float = 6.0,
) -> Indicator:
    level = level.dropna().sort_index()
    current = float(level.iloc[-1])
    pct = percentile_of(level, current)
    sampled = sample_dates(level, freq)
    fwd = forward_returns(price, sampled.index, horizon_days)
    stats, base = bucket_stats(sampled, fwd, buckets, current)
    years = (level.index[-1] - level.index[0]).days / 365.25
    # Percentyl z krótkiej historii nie mówi, czy poziom jest „wysoki” – taki wskaźnik nie wchodzi do wyniku.
    fear = round(pct if higher_is_fear else 100 - pct, 1) if years >= min_years_for_score else None
    if fear is None:
        explanation += f" Historia ma tylko {years:.0f} lat, więc wskaźnik nie wlicza się do wyniku barometru."
    return Indicator(
        key=key, name=name, value=current, value_text=fmt(current),
        percentile=round(pct, 1),
        fear_points=fear,
        explanation=explanation, source=source,
        horizon="12 mies." if horizon_days == 365 else f"{horizon_days} dni",
        asset=asset, buckets=stats, baseline=base,
        since=f"{level.index[0]:%Y}", sample=sample,
    )


def drawdown(price: pd.Series) -> pd.Series:
    p = price.dropna().sort_index()
    return (1 - p / p.cummax()) * 100


def mayer_multiple(price: pd.Series) -> pd.Series:
    p = price.dropna().sort_index()
    return (p / p.rolling(200).mean()).dropna()


# ------------------------------------------------------------------- źródła

class FactsData:
    """Pobiera długie historie z dziennym cache (dane zmieniają się raz dziennie)."""

    def __init__(self, cfg: Config, offline: bool = False):
        self.cfg = cfg
        self.offline = offline
        self.cache = Cache(cfg.path("cache_dir"), 12 * 60)
        self.session = requests.Session()
        self.session.headers["User-Agent"] = "ike-agent/1.0"

    def _cached(self, key: str, fetch: Callable[[], pd.Series]) -> pd.Series | None:
        df = self.cache.get_df(key)
        if df is not None:
            return df.iloc[:, 0]
        if not self.offline:
            try:
                s = fetch().dropna()
                if not s.empty:
                    self.cache.put_df(key, s.to_frame("v"))
                    return s
            except Exception as exc:  # noqa: BLE001
                log.warning("Fakty %s: %s", key, exc)
        df = self.cache.get_df(key, allow_stale=True)
        return df.iloc[:, 0] if df is not None else None

    def yahoo(self, ticker: str) -> pd.Series | None:
        def fetch() -> pd.Series:
            import yfinance as yf

            df = yf.Ticker(ticker).history(period="max", auto_adjust=True)
            s = df["Close"]
            s.index = pd.to_datetime(s.index).tz_localize(None).normalize()
            return s
        return self._cached(f"facts_yahoo_{ticker}", fetch)

    def fred(self, series_id: str) -> pd.Series | None:
        key = self.cfg.api_key("fred")
        if not key:
            return None

        def fetch() -> pd.Series:
            r = self.session.get(
                "https://api.stlouisfed.org/fred/series/observations",
                params={"series_id": series_id, "api_key": key, "file_type": "json"},
                timeout=HTTP_TIMEOUT * 2,
            )
            r.raise_for_status()
            obs = [o for o in r.json()["observations"] if o["value"] not in (".", "")]
            return pd.Series({pd.Timestamp(o["date"]): float(o["value"]) for o in obs})
        return self._cached(f"facts_fred_{series_id}", fetch)

    def crypto_fng(self) -> pd.Series | None:
        def fetch() -> pd.Series:
            r = self.session.get("https://api.alternative.me/fng/", params={"limit": 0, "format": "json"},
                                 timeout=HTTP_TIMEOUT * 2)
            r.raise_for_status()
            data = r.json()["data"]
            return pd.Series({pd.Timestamp(int(d["timestamp"]), unit="s").normalize(): float(d["value"]) for d in data})
        return self._cached("facts_crypto_fng", fetch)

    def coinmetrics(self, metric: str) -> pd.Series | None:
        def fetch() -> pd.Series:
            url = "https://community-api.coinmetrics.io/v4/timeseries/asset-metrics"
            params: dict[str, Any] = {"assets": "btc", "metrics": metric, "frequency": "1d", "page_size": 10000}
            out: dict[pd.Timestamp, float] = {}
            for _ in range(10):
                r = self.session.get(url, params=params, timeout=HTTP_TIMEOUT * 2)
                r.raise_for_status()
                j = r.json()
                for d in j.get("data", []):
                    if d.get(metric) is not None:
                        out[pd.Timestamp(d["time"][:10])] = float(d[metric])
                url, params = j.get("next_page_url"), {}
                if not url:
                    break
            return pd.Series(out)
        return self._cached(f"facts_cm_{metric}", fetch)


# ------------------------------------------------------------------ składanie

VIX_BUCKETS: list[Bucket] = [(0, 15, "<15"), (15, 20, "15–20"), (20, 25, "20–25"), (25, 30, "25–30"),
                             (30, 40, "30–40"), (40, 999, "≥40")]
SPX_DD_BUCKETS: list[Bucket] = [(0, 5, "0–5%"), (5, 10, "5–10%"), (10, 20, "10–20%"), (20, 30, "20–30%"),
                                (30, 101, "≥30%")]
CREDIT_BUCKETS: list[Bucket] = [(0, 1.75, "<1,75 pp"), (1.75, 2.25, "1,75–2,25 pp"), (2.25, 2.75, "2,25–2,75 pp"),
                                (2.75, 3.5, "2,75–3,5 pp"), (3.5, 99, "≥3,5 pp")]
CURVE_BUCKETS: list[Bucket] = [(-9, 0, "odwrócona (<0)"), (0, 1, "0–1 pp"), (1, 2, "1–2 pp"), (2, 9, "≥2 pp")]
FNG_BUCKETS: list[Bucket] = [(0, 25, "0–24 skrajny strach"), (25, 45, "25–44 strach"), (45, 56, "45–55 neutralnie"),
                             (56, 76, "56–75 chciwość"), (76, 101, "76–100 skrajna chciwość")]
MVRV_BUCKETS: list[Bucket] = [(0, 1, "<1"), (1, 1.5, "1–1,5"), (1.5, 2.5, "1,5–2,5"), (2.5, 3.5, "2,5–3,5"), (3.5, 99, "≥3,5")]
MAYER_BUCKETS: list[Bucket] = [(0, 0.8, "<0,8"), (0.8, 1.0, "0,8–1,0"), (1.0, 1.5, "1,0–1,5"), (1.5, 2.4, "1,5–2,4"),
                               (2.4, 99, "≥2,4")]
BTC_DD_BUCKETS: list[Bucket] = [(0, 20, "0–20%"), (20, 40, "20–40%"), (40, 60, "40–60%"), (60, 75, "60–75%"),
                                (75, 101, "≥75%")]


def _num(dec: int, suffix: str = "") -> Callable[[float], str]:
    return lambda v: f"{v:.{dec}f}".replace(".", ",") + suffix


def build_facts(cfg: Config, offline: bool = False) -> FactsReport:
    d = FactsData(cfg, offline=offline)
    warnings: list[str] = []
    stocks: list[Indicator] = []
    btc: list[Indicator] = []

    def safe(label: str, fn: Callable[[], Indicator | None], into: list[Indicator]) -> None:
        try:
            ind = fn()
            if ind is not None:
                into.append(ind)
        except Exception as exc:  # noqa: BLE001
            log.warning("Wskaźnik %s: %s", label, exc)
            warnings.append(f"{label}: nie udało się policzyć ({exc}).")

    spx = d.yahoo("^GSPC")
    if spx is None:
        warnings.append("Brak historii S&P 500 – sekcja akcji niedostępna.")
    else:
        vix = d.yahoo("^VIX")
        if vix is not None:
            safe("VIX", lambda: build_indicator(
                key="vix", name="VIX", level=vix, price=spx, buckets=VIX_BUCKETS, higher_is_fear=True,
                explanation="Oczekiwana przez rynek zmienność S&P 500 na 30 dni (z cen opcji). Rośnie, gdy inwestorzy "
                            "płacą za ochronę przed spadkami, czyli gdy się boją.",
                source="Yahoo Finance (^VIX, ^GSPC)", asset="S&P 500", fmt=_num(1)), stocks)
        safe("Spadek S&P 500 od szczytu", lambda: build_indicator(
            key="spx_dd", name="spadek S&P 500 od szczytu", level=drawdown(spx), price=spx, buckets=SPX_DD_BUCKETS,
            higher_is_fear=True,
            explanation="O ile procent indeks jest poniżej swojego najwyższego poziomu w historii.",
            source="Yahoo Finance (^GSPC)", asset="S&P 500", fmt=_num(1, "%")), stocks)
        # Spread Baa (Moody's) zamiast high-yield ICE: FRED udostępnia ICE tylko za ostatnie 3 lata
        # (licencja), a krótka historia dawała mylący percentyl. Baa10Y ma dane od 1986 r.
        credit = d.fred("BAA10Y")
        if credit is not None:
            safe("Spread kredytowy", lambda: build_indicator(
                key="credit", name="spread obligacji korporacyjnych Baa", level=credit, price=spx,
                buckets=CREDIT_BUCKETS, higher_is_fear=True,
                explanation="Ile więcej niż rząd USA płacą za 10-letni kredyt firmy o średniej jakości (rating Baa). "
                            "Rośnie, gdy inwestorzy boją się bankructw. To strach wyrażony pieniędzmi na rynku długu, "
                            "a nie w ankietach.",
                source="FRED (BAA10Y)", asset="S&P 500", fmt=_num(2, " pp")), stocks)
            curve = d.fred("T10Y2Y")
            if curve is not None:
                safe("Krzywa rentowności", lambda: _no_fear(build_indicator(
                    key="curve", name="spread 10Y–2Y", level=curve, price=spx, buckets=CURVE_BUCKETS,
                    higher_is_fear=False,
                    explanation="Różnica rentowności obligacji USA 10-letnich i 2-letnich. Odwrócenie (<0) wyprzedzało "
                                "recesje, ale z opóźnieniem od kilku do kilkunastu miesięcy. Nie wlicza się do barometru.",
                    source="FRED (T10Y2Y)", asset="S&P 500", fmt=_num(2, " pp"))), stocks)
        else:
            warnings.append("Bez klucza FRED brakuje spreadu kredytowego i krzywej rentowności "
                            "(darmowy klucz: fred.stlouisfed.org, instrukcja w README).")

    # --- Bitcoin
    cm_price = d.coinmetrics("PriceUSD")
    y_btc = d.yahoo("BTC-USD")
    btc_price = cm_price if cm_price is not None and len(cm_price) > 1000 else y_btc
    if btc_price is None:
        warnings.append("Brak historii ceny BTC – sekcja Bitcoina niedostępna.")
    else:
        if y_btc is not None and not y_btc.empty and y_btc.index[-1] > btc_price.index[-1]:
            btc_price = pd.concat([btc_price, y_btc[y_btc.index > btc_price.index[-1]]])
        btc_price = btc_price[btc_price.index >= "2012-01-01"]
        fng = d.crypto_fng()
        if fng is not None:
            safe("Crypto Fear & Greed", lambda: build_indicator(
                key="fng", name="Crypto Fear & Greed", level=fng, price=btc_price, buckets=FNG_BUCKETS,
                higher_is_fear=False, freq="W", sample="tyg.",
                explanation="Indeks 0–100 łączący zmienność, wolumen, dominację BTC i trendy wyszukiwań. "
                            "0 = skrajny strach, 100 = skrajna chciwość.",
                source="alternative.me", asset="BTC", fmt=_num(0)), btc)
        mvrv = d.coinmetrics("CapMVRVCur")
        if mvrv is not None:
            mvrv = mvrv[mvrv.index >= "2012-01-01"]
            safe("MVRV", lambda: build_indicator(
                key="mvrv", name="MVRV", level=mvrv, price=btc_price, buckets=MVRV_BUCKETS, higher_is_fear=False,
                explanation="Cena rynkowa / średnia cena, po której wszystkie istniejące BTC ostatnio zmieniały "
                            "właściciela (dane z blockchaina). Poniżej 1 = przeciętny posiadacz jest na stracie.",
                source="CoinMetrics Community API", asset="BTC", fmt=_num(2)), btc)
        safe("Mayer Multiple", lambda: build_indicator(
            key="mayer", name="Mayer Multiple", level=mayer_multiple(btc_price), price=btc_price,
            buckets=MAYER_BUCKETS, higher_is_fear=False,
            explanation="Cena / średnia z 200 dni. Poniżej 1 = cena niższa niż średnio w ostatnich ~7 miesiącach.",
            source="liczone z notowań BTC", asset="BTC", fmt=_num(2)), btc)
        safe("Spadek BTC od szczytu", lambda: build_indicator(
            key="btc_dd", name="spadek BTC od szczytu", level=drawdown(btc_price), price=btc_price,
            buckets=BTC_DD_BUCKETS, higher_is_fear=True,
            explanation="O ile procent BTC jest poniżej najwyższej ceny w historii.",
            source="liczone z notowań BTC", asset="BTC", fmt=_num(1, "%")), btc)

    return FactsReport(stocks, btc, warnings)


def _no_fear(ind: Indicator) -> Indicator:
    ind.fear_points = None
    return ind
