"""Inwestycje w LEGO: zestawy kupione do odsprzedaży (plan: sprzedaż wszystkiego ok. listopada 2027).

LEGO jest POZA IKE – nie wlicza się do limitu ani wag ETF-ów.

Wycena jest celowo ręczna. Strony z „wartością rynkową” (BrickEconomy itp.) liczą ją z ofert i sprzedaży
głównie w USA/UE, więc w Polsce zwykle nie da się sprzedać za tyle. Allegro i Promoklocki nie mają
darmowego API i blokują automatyczne pobieranie. Dlatego:
  - wpisujesz realną cenę sprzedaży za sztukę (np. z zakończonych aukcji Allegro, Promoklocki, fanklocki.pl),
  - agent liczy z niej wynik po prowizji platformy i kosztach pakowania,
  - bez Twojej ceny pokazuje scenariusz „sprzedaż po cenie katalogowej” i próg opłacalności.

Stan trzymany jest w portfolio.json → "lego": {"sets": [...]}. Ustawienia (prowizja, termin) w config.json → "lego".
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date
from pathlib import Path
from typing import Any
from urllib.parse import quote_plus

from .config import Config

DEFAULT_SELL_TARGET = "2027-11"
DEFAULT_FEE = 0.10        # orientacyjna prowizja Allegro w kategorii klocków – sprawdź aktualny cennik
DEFAULT_PACKAGING = 3.0   # karton / folia na sztukę; wysyłkę zwykle płaci kupujący
DAC7_SALES = 30           # tyle transakcji w roku na jednej platformie = zgłoszenie do urzędu skarbowego (DAC7)
DAC7_EUR = 2000.0


# ---------------------------------------------------------------- ustawienia

@dataclass
class LegoSettings:
    sell_target: date
    fee_pct: float = DEFAULT_FEE
    packaging_pln: float = DEFAULT_PACKAGING

    @classmethod
    def from_config(cls, cfg: Config | None) -> LegoSettings:
        raw = (cfg.raw.get("lego") if cfg else None) or {}
        return cls(sell_target=parse_month(raw.get("sell_target") or DEFAULT_SELL_TARGET),
                   fee_pct=float(raw.get("fee_pct", DEFAULT_FEE)),
                   packaging_pln=float(raw.get("packaging_pln", DEFAULT_PACKAGING)))


def parse_month(s: str) -> date:
    """„2027-11” albo „2027-11-15” → data (przy samym miesiącu: 1. dzień miesiąca)."""
    s = str(s).strip()
    return date.fromisoformat(s if len(s) > 7 else f"{s}-01")


def tax_free_from(bought: date) -> date:
    """Sprzedaż prywatnej rzeczy nie podlega PIT po upływie pół roku, licząc od końca miesiąca nabycia
    (art. 10 ust. 1 pkt 8 lit. d ustawy o PIT). Zwraca pierwszy dzień po tym terminie: zakup w marcu → 1 października."""
    y, m = divmod(bought.month - 1 + 7, 12)
    return date(bought.year + y, m + 1, 1)


# ---------------------------------------------------------------- zestawy

@dataclass
class LegoSet:
    number: str
    name: str = ""
    qty: int = 0
    cost_pln: float = 0.0                 # łącznie zapłacone za wszystkie sztuki
    retail_pln: float | None = None       # cena katalogowa (regularna) za sztukę
    expected_pln: float | None = None     # Twoja realna cena sprzedaży za sztukę (brutto, przed prowizją)
    bought: date | None = None            # data zakupu (przy kilku zakupach: ostatni – ważne dla podatku)
    eol: str = ""                         # koniec produkcji, np. „2025-12” albo „wycofany”
    note: str = ""

    # --- pochodne
    @property
    def avg_cost(self) -> float:
        return self.cost_pln / self.qty if self.qty else 0.0

    @property
    def discount(self) -> float | None:
        """O ile taniej od ceny katalogowej kupiłeś (jak kolumna „Promocja” w Excelu)."""
        return 1 - self.avg_cost / self.retail_pln if self.retail_pln and self.qty else None

    def breakeven(self, s: LegoSettings) -> float:
        """Cena za sztukę, przy której po prowizji i pakowaniu wychodzisz na zero."""
        return (self.avg_cost + s.packaging_pln) / (1 - s.fee_pct)

    def net(self, price: float | None, s: LegoSettings) -> float | None:
        """Ile zostanie na koncie po sprzedaży wszystkich sztuk po cenie `price`."""
        if price is None:
            return None
        return self.qty * (price * (1 - s.fee_pct) - s.packaging_pln)

    def profit(self, price: float | None, s: LegoSettings) -> float | None:
        n = self.net(price, s)
        return None if n is None else n - self.cost_pln

    def roi(self, price: float | None, s: LegoSettings) -> float | None:
        p = self.profit(price, s)
        return None if p is None or not self.cost_pln else p / self.cost_pln

    def annual(self, price: float | None, s: LegoSettings) -> float | None:
        """Roczna stopa zwrotu od daty zakupu do planowanej sprzedaży (tylko z datą zakupu)."""
        n = self.net(price, s)
        if n is None or self.bought is None or not self.cost_pln or n <= 0:
            return None
        years = (s.sell_target - self.bought).days / 365.25
        return (n / self.cost_pln) ** (1 / years) - 1 if years >= 0.25 else None

    def tax_ok(self, s: LegoSettings) -> bool | None:
        return None if self.bought is None else s.sell_target >= tax_free_from(self.bought)

    # --- linki do sprawdzenia cen (otwierasz je sam w przeglądarce)
    @property
    def allegro_url(self) -> str:
        return f"https://allegro.pl/listing?string={quote_plus(f'lego {self.number}')}"

    @property
    def brickset_url(self) -> str:
        return f"https://brickset.com/sets/{self.number}-1"

    @property
    def image_url(self) -> str:
        return f"https://images.brickset.com/sets/images/{self.number}-1.jpg"

    # --- zapis
    def to_dict(self) -> dict[str, Any]:
        return {"set": self.number, "name": self.name, "qty": self.qty, "cost_pln": round(self.cost_pln, 2),
                "retail_pln": self.retail_pln, "expected_pln": self.expected_pln,
                "bought": self.bought.isoformat() if self.bought else None, "eol": self.eol, "note": self.note}

    @classmethod
    def from_dict(cls, d: dict[str, Any]) -> LegoSet:
        def f(v):
            return None if v in (None, "") else float(v)

        return cls(number=str(d["set"]).strip(), name=str(d.get("name") or ""), qty=int(d.get("qty") or 0),
                   cost_pln=float(d.get("cost_pln") or 0.0), retail_pln=f(d.get("retail_pln")),
                   expected_pln=f(d.get("expected_pln")),
                   bought=date.fromisoformat(d["bought"]) if d.get("bought") else None,
                   eol=str(d.get("eol") or ""), note=str(d.get("note") or ""))


@dataclass
class LegoPortfolio:
    sets: list[LegoSet]
    settings: LegoSettings
    notes: list[str] = field(default_factory=list)

    @property
    def units(self) -> int:
        return sum(x.qty for x in self.sets)

    @property
    def cost(self) -> float:
        return sum(x.cost_pln for x in self.sets)

    @property
    def retail_value(self) -> float:
        return sum(x.qty * (x.retail_pln or 0.0) for x in self.sets)

    def total(self, which: str) -> tuple[float | None, float | None, bool]:
        """(na konto po sprzedaży, zysk, czy policzone dla wszystkich zestawów) dla which = 'retail' | 'expected'."""
        nets, costs, complete = [], [], True
        for x in self.sets:
            n = x.net(x.retail_pln if which == "retail" else x.expected_pln, self.settings)
            if n is None:
                complete = False
                continue
            nets.append(n)
            costs.append(x.cost_pln)
        if not nets:
            return None, None, False
        return sum(nets), sum(nets) - sum(costs), complete

    def days_left(self, today: date | None = None) -> int:
        return (self.settings.sell_target - (today or date.today())).days

    def checklist(self) -> list[str]:
        """Zasady i ryzyka na moment sprzedaży."""
        s, out = self.settings, []
        out.append(f"Masz {self.units} szt. Od {DAC7_SALES} transakcji w roku na jednej platformie (albo ponad "
                   f"{DAC7_EUR:.0f} EUR) Allegro / OLX / Vinted zgłaszają sprzedawcę do urzędu skarbowego (DAC7). "
                   "Samo zgłoszenie nie oznacza podatku, ale miej zakupy udokumentowane (ten Excel, faktury, "
                   "potwierdzenia zamówień).")
        bad = [x.number for x in self.sets if x.tax_ok(s) is False]
        no_date = [x.number for x in self.sets if x.bought is None]
        if bad:
            out.append("Przed upływem pół roku od końca miesiąca zakupu sprzedaż podlega PIT: "
                       + ", ".join(bad) + ". Przesuń sprzedaż tych zestawów albo licz się z podatkiem.")
        elif no_date:
            out.append("Wpisz daty zakupu (" + ", ".join(no_date) + "): sprzedaż prywatnej rzeczy po pół roku od końca "
                       "miesiąca zakupu nie podlega PIT, a agent sprawdzi to za Ciebie i policzy roczny zwrot.")
        else:
            out.append("Wszystkie zestawy będą w terminie sprzedaży trzymane ponad pół roku – sprzedaż prywatna bez PIT.")
        out.append("Wyjątek: gdy kupowanie w celu odsprzedaży jest zorganizowane i ciągłe, urząd może uznać je za "
                   "działalność gospodarczą (wtedy podatek od zysku). To nie jest porada podatkowa – przy dużej "
                   "skali zapytaj księgowego albo w Krajowej Informacji Skarbowej.")
        out.append("Listopad to dobry moment: przed świętami popyt na LEGO jest najwyższy. Wystawiaj zestawy partiami, "
                   "żeby nie zbijać sobie ceny kilkunastoma identycznymi ofertami naraz.")
        return out


def eol_summary(lp: LegoPortfolio, infos: dict[str, Any], today: date | None = None) -> str | None:
    """Ile miesięcy po wycofaniu wypada planowana sprzedaż (dane z Brickset)."""
    months = {x.number: m for x in lp.sets if (i := infos.get(x.number))
              and (m := i.months_retired_at(lp.settings.sell_target, today)) is not None}
    if not months:
        return None
    lo, hi = min(months.values()), max(months.values())
    span = f"{lo:.0f}" if round(lo) == round(hi) else f"{lo:.0f}–{hi:.0f}"
    text = (f"W {lp.settings.sell_target:%m.%Y} zestawy będą {span} mies. po wycofaniu ze sklepu LEGO. "
            "Po wycofaniu oferty w sklepach stopniowo znikają i ceny zwykle rosną przez kolejne lata – "
            "sprzedaż ok. roku po wycofaniu to raczej wczesny moment. Sprawdzaj na Promoklocki, kiedy znikają "
            "ostatnie oferty sklepowe, i porównuj z ceną na Allegro.")
    early = [n for n, m in months.items() if m < 6]
    if early:
        text += f" Krótko po wycofaniu (poniżej pół roku) będą: {', '.join(early)}."
    return text


def load_lego(portfolio: dict[str, Any], cfg: Config | None = None) -> LegoPortfolio | None:
    raw = (portfolio.get("lego") or {}).get("sets") or []
    if not raw:
        return None
    return LegoPortfolio([LegoSet.from_dict(d) for d in raw], LegoSettings.from_config(cfg))


def save_sets(portfolio: dict[str, Any], sets: list[LegoSet]) -> None:
    portfolio.setdefault("lego", {})["sets"] = [x.to_dict() for x in sets if x.number and x.qty > 0]


# ---------------------------------------------------------------- import z Excela

HEADERS = {
    "set": ("model", "zestaw", "numer", "set"),
    "retail": ("cena rynkowa", "cena katalogowa", "cena regularna", "rrp"),
    "unit": ("cena zakupu",),
    "qty": ("ilość", "ilosc", "sztuk", "szt"),
    "total": ("łączna kwota", "laczna kwota", "suma", "koszt"),
    "expected": ("sprzedaż", "sprzedaz", "cena sprzedaży"),
    "bought": ("data zakupu", "data"),
}


def parse_xlsx(path: str | Path | Any) -> tuple[list[LegoSet], list[str]]:
    """Czyta arkusz w układzie z Twojego Lego.xlsx: Model | Cena rynkowa | Cena zakupu | Ilość | Łączna kwota | Sprzedaż.

    Bierze wartości wyliczone przez Excela (formuły muszą być zapisane w Excelu – zwykłe „Zapisz” wystarcza).
    """
    import openpyxl

    ws = openpyxl.load_workbook(path, data_only=True).worksheets[0]
    rows = list(ws.iter_rows(values_only=True))
    if not rows:
        return [], ["Arkusz jest pusty."]
    head = [str(h or "").strip().lower() for h in rows[0]]
    col: dict[str, int] = {}
    for key, names in HEADERS.items():
        for i, h in enumerate(head):
            if key not in col and any(h == n or h.startswith(n) for n in names):
                col[key] = i
    notes: list[str] = []
    if "set" not in col or "qty" not in col or ("total" not in col and "unit" not in col):
        return [], ["Nie znalazłem kolumn Model / Ilość / Łączna kwota (albo Cena zakupu) w pierwszym wierszu."]

    def num(row, key):
        i = col.get(key)
        v = row[i] if i is not None and i < len(row) else None
        return float(v) if isinstance(v, (int, float)) else None

    out = []
    for r in rows[1:]:
        raw_set = r[col["set"]] if col["set"] < len(r) else None
        if raw_set in (None, "") or not str(raw_set).strip().split(".")[0].isdigit():
            continue  # pusty wiersz albo podsumowanie („Suma:”)
        number = str(raw_set).strip().split(".")[0]
        qty = num(r, "qty")
        total = num(r, "total")
        unit = num(r, "unit")
        if total is None and unit is not None and qty:
            total = unit * qty
        if not qty or total is None:
            notes.append(f"{number}: brak ilości albo kwoty – pominięty (otwórz plik w Excelu i zapisz, żeby "
                         "zapisały się wyniki formuł).")
            continue
        bought = None
        if "bought" in col and col["bought"] < len(r) and hasattr(r[col["bought"]], "year"):
            bought = r[col["bought"]].date() if hasattr(r[col["bought"]], "date") else r[col["bought"]]
        out.append(LegoSet(number=number, qty=int(round(qty)), cost_pln=round(total, 2), retail_pln=num(r, "retail"),
                           expected_pln=num(r, "expected"), bought=bought))
    return out, notes


def merge_import(current: list[LegoSet], imported: list[LegoSet]) -> tuple[list[LegoSet], list[str]]:
    """Z Excela bierze ilość, koszt, cenę katalogową (i cenę sprzedaży / datę, jeśli są w pliku).
    Nazwę, koniec produkcji, notatkę – a także Twoją cenę i datę, gdy Excel ich nie ma – zostawia z agenta."""
    by = {x.number: x for x in current}
    merged, changes = [], []
    for imp in imported:
        old = by.pop(imp.number, None)
        if old is None:
            merged.append(imp)
            changes.append(f"nowy zestaw {imp.number}: {imp.qty} szt. za {imp.cost_pln:.2f} zł")
            continue
        new = LegoSet(number=imp.number, name=old.name, qty=imp.qty, cost_pln=imp.cost_pln,
                      retail_pln=imp.retail_pln if imp.retail_pln is not None else old.retail_pln,
                      expected_pln=imp.expected_pln if imp.expected_pln is not None else old.expected_pln,
                      bought=imp.bought or old.bought, eol=old.eol, note=old.note)
        if (old.qty, round(old.cost_pln, 2)) != (new.qty, round(new.cost_pln, 2)):
            changes.append(f"{imp.number}: {old.qty} szt. / {old.cost_pln:.2f} zł → {new.qty} szt. / {new.cost_pln:.2f} zł")
        if old.retail_pln != new.retail_pln:
            changes.append(f"{imp.number}: cena katalogowa {old.retail_pln} → {new.retail_pln}")
        merged.append(new)
    for gone in by.values():
        changes.append(f"{gone.number}: nie ma go w pliku – zostaje bez zmian (usuń w tabeli, jeśli sprzedany)")
        merged.append(gone)
    return merged, changes
