"""Wyniki portfela: zysk względem wpłat, roczna stopa zwrotu (XIRR) i historia wartości.

XIRR to roczna stopa zwrotu uwzględniająca, KIEDY wpłacałeś pieniądze. Przy regularnych
wpłatach to uczciwsza miara niż „zysk / suma wpłat”. Przy krótkiej historii (poniżej
ok. 3 miesięcy) XIRR jest bardzo niestabilny, więc agent go wtedy nie pokazuje.
"""

from __future__ import annotations

import csv
from dataclasses import dataclass
from datetime import date
from pathlib import Path
from typing import Any

from .config import ROOT, total_deposits

HISTORY_PATH = ROOT / "data" / "historia.csv"
HISTORY_FIELDS = ["date", "value_pln", "etf_pln", "stocks_pln", "cash_pln", "deposits_total_pln"]
MIN_DAYS_FOR_XIRR = 90


def xnpv(rate: float, flows: list[tuple[date, float]]) -> float:
    t0 = flows[0][0]
    return sum(cf / (1 + rate) ** ((d - t0).days / 365.0) for d, cf in flows)


def xirr(flows: list[tuple[date, float]]) -> float | None:
    """Wpłaty ujemne, obecna wartość dodatnia. Zwraca stopę roczną (0.08 = 8%) albo None."""
    flows = sorted((d, float(cf)) for d, cf in flows if cf)
    if len(flows) < 2 or not any(cf > 0 for _, cf in flows) or not any(cf < 0 for _, cf in flows):
        return None
    lo, hi = -0.9999, 10.0
    f_lo, f_hi = xnpv(lo, flows), xnpv(hi, flows)
    if f_lo * f_hi > 0:
        return None
    for _ in range(200):
        mid = (lo + hi) / 2
        f_mid = xnpv(mid, flows)
        if abs(f_mid) < 1e-7:
            break
        if f_lo * f_mid < 0:
            hi = mid
        else:
            lo, f_lo = mid, f_mid
    return mid


@dataclass
class Performance:
    value_pln: float
    deposits_pln: float
    first_deposit: date | None
    xirr: float | None
    xirr_note: str

    @property
    def profit_pln(self) -> float:
        return self.value_pln - self.deposits_pln

    @property
    def profit_pct(self) -> float | None:
        return self.profit_pln / self.deposits_pln if self.deposits_pln else None


def compute(portfolio: dict[str, Any], value_pln: float, today: date | None = None) -> Performance:
    today = today or date.today()
    deps = [(date.fromisoformat(str(d["date"])[:10]), float(d["amount_pln"])) for d in portfolio.get("deposits", [])]
    total = total_deposits(portfolio)
    first = min((d for d, _ in deps), default=None)
    rate, note = None, ""
    if first is None:
        note = "Brak zapisanych wpłat – dodaj je w zakładce „Historia i limit”."
    elif (today - first).days < MIN_DAYS_FOR_XIRR:
        note = (f"Historia wpłat ma {(today - first).days} dni. Roczną stopę pokażę po {MIN_DAYS_FOR_XIRR} dniach "
                "(wcześniej wynik byłby przypadkowy).")
    else:
        rate = xirr([(d, -a) for d, a in deps] + [(today, value_pln)])
        if rate is None:
            note = "Nie da się policzyć XIRR dla tych przepływów."
    if any("przed uruchomieniem" in str(d.get("note", "")) for d in portfolio.get("deposits", [])):
        note = (note + " " if note else "") + ("Wpłaty sprzed uruchomienia agenta są zapisane jedną kwotą – "
                                               "wpisz je z prawdziwymi datami, a XIRR będzie dokładny.")
    return Performance(value_pln, total, first, rate, note)


# --------------------------------------------------------------- historia

def load_history(path: Path = HISTORY_PATH) -> list[dict[str, Any]]:
    if not path.exists():
        return []
    with path.open(encoding="utf-8", newline="") as f:
        rows = list(csv.DictReader(f))
    for r in rows:
        for k in HISTORY_FIELDS[1:]:
            r[k] = float(r[k]) if r.get(k) not in (None, "") else None
    return rows


def record_history(row: dict[str, Any], path: Path = HISTORY_PATH) -> None:
    """Jeden wiersz na dzień (późniejszy przebieg tego samego dnia nadpisuje wcześniejszy)."""
    rows = [r for r in load_history(path) if r["date"] != row["date"]]
    rows.append(row)
    rows.sort(key=lambda r: r["date"])
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    with tmp.open("w", encoding="utf-8", newline="") as f:
        w = csv.DictWriter(f, fieldnames=HISTORY_FIELDS)
        w.writeheader()
        for r in rows:
            w.writerow({k: (round(r[k], 2) if isinstance(r.get(k), float) else r.get(k)) for k in HISTORY_FIELDS})
    tmp.replace(path)
