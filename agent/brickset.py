"""Dane zestawów z Brickset API v3 (darmowy klucz BRICKSET_API_KEY): nazwa, seria, ceny katalogowe
i – najważniejsze dla inwestowania – kiedy zestaw znika ze sklepu LEGO (wycofanie, „EOL”).

Brickset nie podaje cen odsprzedaży. Limit klucza: 100 zapytań getSets dziennie, dlatego odpowiedzi trzymamy
w data/cache/ przez kilka dni, a cały portfel pobieramy jednym zapytaniem.
"""

from __future__ import annotations

import json
import logging
from dataclasses import dataclass, field
from datetime import date
from typing import Any

import requests

from .config import Config
from .market_data import Cache

log = logging.getLogger(__name__)

API = "https://brickset.com/api/v3.asmx/getSets"
CACHE_DAYS = 3
REGION = "DE"            # LEGO.com DE – najbliżej polskiego rynku (te same terminy wycofań w UE)
REGION_NAMES = {"DE": "Niemcy", "UK": "Wielka Brytania", "US": "USA", "CA": "Kanada"}

AVAILABLE, RETIRING, RETIRED = "w sprzedaży", "wycofywany", "wycofany"


def _d(s: str | None) -> date | None:
    return date.fromisoformat(s[:10]) if s else None


@dataclass
class SetInfo:
    number: str
    name: str = ""
    theme: str = ""
    subtheme: str = ""
    year: int | None = None
    pieces: int | None = None
    minifigs: int | None = None
    launch: date | None = None
    exit: date | None = None                       # planowany / faktyczny koniec produkcji wg Brickset
    last_available: dict[str, date] = field(default_factory=dict)   # kiedy zniknął z LEGO.com w danym kraju
    retail: dict[str, float] = field(default_factory=dict)          # cena katalogowa w walucie kraju
    url: str = ""

    @classmethod
    def from_api(cls, s: dict[str, Any]) -> SetInfo:
        lego = s.get("LEGOCom") or {}
        return cls(
            number=str(s.get("number", "")), name=s.get("name") or "", theme=s.get("theme") or "",
            subtheme=s.get("subtheme") or "", year=s.get("year"), pieces=s.get("pieces"), minifigs=s.get("minifigs"),
            launch=_d(s.get("launchDate")), exit=_d(s.get("exitDate")),
            last_available={r: _d(v["dateLastAvailable"]) for r, v in lego.items() if v.get("dateLastAvailable")},
            retail={r: float(v["retailPrice"]) for r, v in lego.items() if v.get("retailPrice")},
            url=s.get("bricksetURL") or f"https://brickset.com/sets/{s.get('number')}-1")

    def retired_on(self, today: date | None = None) -> date | None:
        """Data wycofania, jeśli już nastąpiło: zniknięcie z LEGO.com DE, a bez danych DE – exitDate."""
        today = today or date.today()
        de = self.last_available.get(REGION)
        if de and de <= today:
            return de
        if REGION not in self.last_available and self.exit and self.exit <= today and not self._still_sold_in_de():
            return self.exit
        return None

    def _still_sold_in_de(self) -> bool:
        return REGION in self.retail and REGION not in self.last_available

    def status(self, today: date | None = None) -> str:
        today = today or date.today()
        if self.retired_on(today):
            return RETIRED
        if any(d <= today for d in self.last_available.values()):
            return RETIRING
        return AVAILABLE

    def status_text(self, today: date | None = None) -> str:
        today = today or date.today()
        st = self.status(today)
        if st == RETIRED:
            return f"wycofany {self.retired_on(today):%d.%m.%Y} (zniknął z LEGO.com {REGION_NAMES[REGION]})"
        gone = [f"{REGION_NAMES.get(r, r)} {d:%d.%m}" for r, d in sorted(self.last_available.items(), key=lambda x: x[1])
                if d <= today]
        plan = f"planowany koniec {self.exit:%d.%m.%Y}" if self.exit else "termin wycofania nieznany"
        if st == RETIRING:
            return f"wycofywany – zniknął z LEGO.com: {', '.join(gone)}; w Niemczech jeszcze jest; {plan}"
        return f"w sprzedaży – {plan}"

    def status_short(self, today: date | None = None) -> str:
        today = today or date.today()
        st = self.status(today)
        if st == RETIRED:
            return f"wycofany {self.retired_on(today):%d.%m.%Y}"
        end = f", koniec {self.exit:%d.%m.%Y}" if self.exit else ""
        if st == RETIRING:
            return f"wycofywany (w UE jeszcze w sklepie LEGO{end})"
        return f"w sprzedaży{end}"

    def months_retired_at(self, when: date, today: date | None = None) -> float | None:
        """Ile miesięcy po wycofaniu wypada `when` (przy niewycofanych liczone od planowanego końca)."""
        start = self.retired_on(today) or self.exit
        return None if start is None else (when - start).days / 30.44


def fetch_sets(cfg: Config, numbers: list[str], offline: bool = False,
               session: requests.Session | None = None) -> tuple[dict[str, SetInfo], list[str]]:
    """Dane z Brickset dla podanych numerów zestawów. Zwraca ({numer: SetInfo}, uwagi)."""
    numbers = sorted({str(n).strip() for n in numbers if str(n).strip()})
    cache = Cache(cfg.path("cache_dir"), CACHE_DAYS * 24 * 60)
    out: dict[str, SetInfo] = {}
    notes: list[str] = []
    missing = []
    for n in numbers:
        raw = cache.get_json(f"brickset_{n}")
        if raw is not None:
            out[n] = SetInfo.from_api(raw)
        else:
            missing.append(n)
    key = cfg.api_key("brickset")
    if missing and key and not offline:
        try:
            r = (session or requests).get(API, timeout=20, params={
                "apiKey": key, "userHash": "", "params": json.dumps({"setNumber": ",".join(f"{n}-1" for n in missing),
                                                                     "pageSize": 500})})
            j = r.json()
            if j.get("status") != "success":
                raise RuntimeError(j.get("message") or "nieznany błąd")
            for s in j.get("sets") or []:
                cache.put_json(f"brickset_{s['number']}", s)
                out[str(s["number"])] = SetInfo.from_api(s)
        except Exception as exc:  # noqa: BLE001
            log.warning("Brickset: %s", exc)
            notes.append(f"Brickset nie odpowiada ({exc}) – pokazuję ostatnie zapisane dane.")
    elif missing and not key:
        notes.append("Brak BRICKSET_API_KEY w .env – bez dat wycofania z Brickset.")
    for n in missing:
        if n not in out:
            raw = cache.get_json(f"brickset_{n}", allow_stale=True)
            if raw is not None:
                out[n] = SetInfo.from_api(raw)
            elif key and not offline:
                notes.append(f"Brickset nie zna zestawu {n} – sprawdź numer.")
    return out, notes
