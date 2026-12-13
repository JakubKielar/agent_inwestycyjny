"""Import stanu konta z wyciągu XTB (plik .xlsx).

Jak pobrać plik: xStation (przeglądarka/komputer) → Historia konta → wybierz rachunek IKE →
zakres dat „od początku” → Eksport → Excel (.xlsx). Aplikacja mobilna nie eksportuje wyciągu.

Wyciąg ma arkusze w rodzaju „OPEN POSITION …”, „CLOSED POSITION HISTORY”, „CASH OPERATION HISTORY”.
Parser jest tolerancyjny: szuka wierszy nagłówków po nazwach kolumn (angielskich lub polskich),
a nie po stałych numerach wierszy. Zawsze pokazuje podgląd przed zapisaniem.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, datetime
from pathlib import Path
from typing import IO, Any

from .config import Config

# Sufiks giełdy w XTB -> sufiks w Yahoo Finance
SUFFIX_MAP = {
    ".US": "", ".PL": ".WA", ".UK": ".L", ".NL": ".AS", ".FR": ".PA", ".DE": ".DE", ".IT": ".MI",
    ".ES": ".MC", ".BE": ".BR", ".FI": ".HE", ".PT": ".LS", ".CH": ".SW", ".DK": ".CO", ".SE": ".ST",
    ".NO": ".OL", ".IE": ".IR", ".AT": ".VI",
}

SYMBOL_COLS = ("symbol", "instrument")
VOLUME_COLS = ("volume", "wolumen", "ilość", "ilosc", "quantity")
TYPE_COLS = ("type", "typ")
AMOUNT_COLS = ("amount", "kwota")
TIME_COLS = ("time", "czas", "data", "date")
FREE_CASH_LABELS = ("free margin", "wolne środki", "wolne srodki", "free funds")
DEPOSIT_WORDS = ("deposit", "wpłata", "wplata")


def xtb_to_yahoo(symbol: str) -> str:
    s = symbol.strip().upper()
    for xs, ys in SUFFIX_MAP.items():
        if s.endswith(xs):
            return s[: -len(xs)] + ys
    return s


@dataclass
class ImportResult:
    positions: dict[str, float] = field(default_factory=dict)     # ticker Yahoo -> jednostki
    deposits: list[dict[str, Any]] = field(default_factory=list)
    free_cash: float | None = None
    sheets: list[str] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)

    def split(self, cfg: Config) -> tuple[dict[str, float], dict[str, float]]:
        etf_tickers = {e.ticker for e in cfg.etfs}
        etfs = {t: u for t, u in self.positions.items() if t in etf_tickers}
        stocks = {t: u for t, u in self.positions.items() if t not in etf_tickers}
        return etfs, stocks


def _norm(v: Any) -> str:
    return str(v).strip().lower() if v is not None else ""


def _find_col(header: list[str], names: tuple[str, ...]) -> int | None:
    for i, h in enumerate(header):
        if any(h == n or h.startswith(n) for n in names):
            return i
    return None


def _to_float(v: Any) -> float | None:
    if v is None or v == "":
        return None
    if isinstance(v, (int, float)):
        return float(v)
    try:
        return float(str(v).replace("\xa0", "").replace(" ", "").replace(",", "."))
    except ValueError:
        return None


def _to_date(v: Any) -> date | None:
    if isinstance(v, datetime):
        return v.date()
    if isinstance(v, date):
        return v
    s = str(v or "").strip()
    for fmt, length in (("%Y-%m-%d", 10), ("%d.%m.%Y", 10), ("%d/%m/%Y", 10)):
        try:
            return datetime.strptime(s[:length], fmt).date()
        except ValueError:
            continue
    return None


def _table(rows: list[list[Any]], required: tuple[tuple[str, ...], ...]) -> tuple[int, list[str]] | None:
    """Indeks wiersza nagłówka zawierającego wszystkie wymagane kolumny."""
    for i, row in enumerate(rows):
        header = [_norm(c) for c in row]
        if all(_find_col(header, names) is not None for names in required):
            return i, header
    return None


def _free_cash(rows: list[list[Any]]) -> float | None:
    for i, row in enumerate(rows):
        for j, cell in enumerate(row):
            if _norm(cell) in FREE_CASH_LABELS:
                below = _to_float(rows[i + 1][j]) if i + 1 < len(rows) and j < len(rows[i + 1]) else None
                right = _to_float(row[j + 1]) if j + 1 < len(row) else None
                return below if below is not None else right
    return None


def parse_rows(sheets: dict[str, list[list[Any]]]) -> ImportResult:
    res = ImportResult(sheets=list(sheets))
    for name, rows in sheets.items():
        lname = name.lower()
        if res.free_cash is None:
            res.free_cash = _free_cash(rows)

        if "open" in lname or "otwart" in lname:
            found = _table(rows, (SYMBOL_COLS, VOLUME_COLS))
            if found:
                hi, header = found
                cs, cv = _find_col(header, SYMBOL_COLS), _find_col(header, VOLUME_COLS)
                for row in rows[hi + 1:]:
                    sym = row[cs] if cs < len(row) else None
                    vol = _to_float(row[cv]) if cv < len(row) else None
                    if not sym or vol is None or _norm(sym) in ("total", "suma", "razem"):
                        continue
                    t = xtb_to_yahoo(str(sym))
                    res.positions[t] = round(res.positions.get(t, 0.0) + vol, 6)

        if "cash" in lname or "gotówk" in lname or "operac" in lname:
            found = _table(rows, (TYPE_COLS, AMOUNT_COLS, TIME_COLS))
            if found:
                hi, header = found
                ct, ca, cd = _find_col(header, TYPE_COLS), _find_col(header, AMOUNT_COLS), _find_col(header, TIME_COLS)
                for row in rows[hi + 1:]:
                    typ = _norm(row[ct] if ct < len(row) else "")
                    amt = _to_float(row[ca]) if ca < len(row) else None
                    when = _to_date(row[cd]) if cd < len(row) else None
                    if amt and amt > 0 and when and any(w in typ for w in DEPOSIT_WORDS):
                        res.deposits.append({"date": when.isoformat(), "amount_pln": round(amt, 2),
                                             "note": f"import XTB ({typ})"})
    res.deposits.sort(key=lambda d: d["date"])
    if not res.positions:
        res.notes.append("Nie znalazłem otwartych pozycji (arkusz „OPEN POSITION…”). Czy to wyciąg z rachunku IKE?")
    if not res.deposits:
        res.notes.append("Nie znalazłem wpłat (arkusz „CASH OPERATION HISTORY”). Wpłaty zostaną bez zmian.")
    if res.free_cash is None:
        res.notes.append("Nie znalazłem wolnych środków – wpisz je ręcznie.")
    return res


def parse_xlsx(src: str | Path | IO[bytes]) -> ImportResult:
    from openpyxl import load_workbook

    wb = load_workbook(src, read_only=True, data_only=True)
    sheets = {ws.title: [list(r) for r in ws.iter_rows(values_only=True)] for ws in wb.worksheets}
    wb.close()
    return parse_rows(sheets)


def apply_import(portfolio: dict[str, Any], cfg: Config, res: ImportResult, *,
                 positions: bool = True, deposits: bool = False, cash: bool = True) -> list[str]:
    """Nadpisuje wybrane części portfela danymi z XTB. Zwraca listę zmian do pokazania."""
    changes: list[str] = []
    if positions and res.positions:
        etfs, stocks = res.split(cfg)
        for e in cfg.etfs:
            new = etfs.get(e.ticker, 0.0)
            pos = portfolio.setdefault("positions", {}).setdefault(e.ticker, {"units": 0.0})
            if abs(float(pos.get("units", 0.0)) - new) > 1e-6:
                changes.append(f"{e.ticker}: {pos.get('units', 0)} → {new} j.")
            pos["units"] = new
        old_stocks = portfolio.get("stocks", {})
        new_stocks = {t: {**old_stocks.get(t, {}), "units": u} for t, u in stocks.items()}
        for t in set(old_stocks) | set(new_stocks):
            o, n = old_stocks.get(t, {}).get("units", 0), new_stocks.get(t, {}).get("units", 0)
            if abs(float(o) - float(n)) > 1e-6:
                changes.append(f"spółka {t}: {o} → {n} szt.")
        portfolio["stocks"] = new_stocks
    if deposits and res.deposits:
        changes.append(f"wpłaty: {len(portfolio.get('deposits', []))} wpisów → {len(res.deposits)} wpisów z XTB "
                       f"(suma {sum(d['amount_pln'] for d in res.deposits):,.2f} zł)".replace(",", " "))
        portfolio["deposits"] = list(res.deposits)
    if cash and res.free_cash is not None:
        changes.append(f"wolne środki: {portfolio.get('cash_pln')} → {res.free_cash}")
        portfolio["cash_pln"] = round(res.free_cash, 2)
    return changes
