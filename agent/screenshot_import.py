"""Odczyt stanu konta ze screenów: XTB (IKE) i Bybit (krypto).

Wrzucasz zrzuty ekranu z aplikacji, model językowy z obsługą obrazów (darmowy Gemini albo Claude)
odczytuje z nich liczby i zwraca JSON. Agent:
- dopasowuje nazwy z XTB do tickerów z config.json (np. „Core MSCI World” → EUNL.DE),
- pokazuje wynik do sprawdzenia i poprawienia, a zapisuje dopiero po Twoim kliknięciu,
- przy XTB zmienia tylko pozycje widoczne na screenach (reszta zostaje bez zmian, chyba że każesz wyzerować).

Odczyt z obrazu może się pomylić (np. przecinek/kropka, ucięta liczba) – zawsze porównaj podgląd z aplikacją.
"""

from __future__ import annotations

import base64
import io
import logging
import re
import time
from dataclasses import dataclass, field
from datetime import date
from typing import Any

import requests

from .config import Config
from .llm import _extract_json
from .xtb_import import xtb_to_yahoo

log = logging.getLogger(__name__)

MAX_IMAGE_BYTES = 3_500_000      # Claude przyjmuje do 5 MB na obraz; Gemini więcej – zmniejszamy duże zrzuty
MAX_IMAGE_SIDE = 2400

SYSTEM_PROMPT = """Odczytujesz dane finansowe ze zrzutów ekranu aplikacji inwestycyjnych.
Zasady:
- Przepisuj WYŁĄCZNIE liczby widoczne na obrazach. Niczego nie zgaduj i nie licz od siebie.
- Liczby zwracaj jako liczby JSON z kropką dziesiętną (12,3456 → 12.3456; 1 234,56 → 1234.56).
- Kilka zrzutów może pokazywać te same pozycje (przewijanie listy) – każdą pozycję policz tylko raz.
- Jeśli czegoś nie widać albo nie da się odczytać, wpisz null i dodaj krótką uwagę w "notes".
- Uwagi pisz po polsku.
Odpowiadaj WYŁĄCZNIE poprawnym JSON-em, bez komentarzy i bez bloków kodu."""

XTB_PROMPT = """To zrzuty ekranu z XTB (aplikacja mobilna lub xStation), rachunek IKE.
Odczytaj otwarte pozycje i wolne środki.

W aplikacji pozycja wygląda zwykle tak: nazwa instrumentu, pod nią „12.3456 @ 101.234”
(liczba jednostek @ średnia cena otwarcia). Jeśli ta sama pozycja jest rozbita na kilka zleceń,
a widać sumę – podaj sumę; jeśli widać tylko pojedyncze zlecenia – podaj każde osobno.

Znane fundusze z planu (nazwa w XTB → ticker):
{known}

Dla każdej pozycji:
- "ticker": ticker z listy powyżej, jeśli to ten fundusz; w przeciwnym razie symbol widoczny w XTB
  (np. "MSFT.US", "CDR.PL") albo null,
- "name": nazwa dokładnie tak, jak na ekranie,
- "units": liczba jednostek/sztuk (NIE wartość w zł i NIE cena).

Zwróć JSON:
{{
  "positions": [{{"ticker": "...", "name": "...", "units": 0.0}}],
  "free_cash_pln": liczba albo null (pole „Wolne środki” / „Free margin”),
  "account_value_pln": liczba albo null (wartość rachunku / „Equity” / „Saldo”, jeśli widać),
  "notes": ["..."]
}}"""

BYBIT_PROMPT = """To zrzuty ekranu z Bybit (aplikacja lub strona): lista aktywów / portfel.
Odczytaj ILOŚCI monet (nie wartości w USD). Zsumuj tę samą monetę z różnych kont Bybit
(Unified/Funding/Earn), jeśli zrzuty pokazują je osobno – ale nie licz dwa razy tej samej liczby,
jeśli to ten sam widok przewinięty.

Zwróć JSON:
{{
  "coins": [{{"coin": "BTC", "amount": 0.0, "usd_value": liczba albo null}}],
  "total_usd": liczba albo null (łączna wartość portfela, jeśli widać),
  "notes": ["..."]
}}
"coin" to symbol monety wielkimi literami (BTC, ETH, SOL, USDT, USDC…)."""


# ---------------------------------------------------------------- wyniki

@dataclass
class XtbRow:
    ticker: str          # ticker Yahoo (EUNL.DE, MSFT, CDR.WA) albo "" gdy nieznany
    name: str            # nazwa ze screena
    units: float
    is_plan_etf: bool


@dataclass
class XtbScreen:
    rows: list[XtbRow] = field(default_factory=list)
    free_cash: float | None = None
    account_value: float | None = None
    notes: list[str] = field(default_factory=list)
    model: str = ""


@dataclass
class BybitScreen:
    coins: dict[str, float] = field(default_factory=dict)
    usd_values: dict[str, float] = field(default_factory=dict)
    total_usd: float | None = None
    notes: list[str] = field(default_factory=list)
    model: str = ""


class VisionUnavailable(RuntimeError):
    pass


# ---------------------------------------------------------------- obrazy

def prepare_image(data: bytes, mime: str) -> tuple[bytes, str]:
    """Zmniejsza bardzo duże zrzuty (zachowując czytelność liczb). Bez Pillow zwraca oryginał."""
    try:
        from PIL import Image
    except ImportError:  # pragma: no cover
        return data, mime
    try:
        img = Image.open(io.BytesIO(data))
        if len(data) <= MAX_IMAGE_BYTES and max(img.size) <= MAX_IMAGE_SIDE * 2:
            return data, mime
        img.thumbnail((MAX_IMAGE_SIDE, MAX_IMAGE_SIDE * 2))
        if img.mode not in ("RGB", "L"):
            img = img.convert("RGB")
        out = io.BytesIO()
        img.save(out, format="JPEG", quality=90)
        return out.getvalue(), "image/jpeg"
    except Exception as exc:  # noqa: BLE001
        log.warning("Nie zmniejszono obrazu: %s", exc)
        return data, mime


# ---------------------------------------------------------------- model

class VisionReader:
    """Wysyła obrazy + polecenie do Claude (jeśli jest ANTHROPIC_API_KEY) albo do darmowego Gemini."""

    def __init__(self, cfg: Config):
        llm_cfg = cfg.raw.get("llm", {})
        self.claude_model = llm_cfg.get("model", "claude-haiku-5-5")
        first = llm_cfg.get("gemini_model", "gemini-flash-latest")
        self.gemini_models = [first] + [m for m in llm_cfg.get("gemini_fallback_models", []) if m != first]
        self.akey = cfg.api_key("anthropic")
        self.gkey = cfg.api_key("gemini")
        wanted = llm_cfg.get("provider", "auto")
        self.provider = ("anthropic" if self.akey and wanted in ("auto", "anthropic")
                         else "gemini" if self.gkey and wanted in ("auto", "gemini") else None)
        self.model_used = ""

    @property
    def available(self) -> bool:
        return self.provider is not None

    def ask(self, prompt: str, images: list[tuple[bytes, str]]) -> dict[str, Any]:
        if not images:
            raise ValueError("Nie wybrano żadnego zrzutu ekranu.")
        if not self.available:
            raise VisionUnavailable(
                "Brak klucza modelu językowego. Dodaj darmowy GEMINI_API_KEY do .env (instrukcja w README).")
        images = [prepare_image(d, m) for d, m in images]
        return self._ask_claude(prompt, images) if self.provider == "anthropic" else self._ask_gemini(prompt, images)

    def _ask_claude(self, prompt: str, images: list[tuple[bytes, str]]) -> dict[str, Any]:
        import anthropic

        content: list[dict[str, Any]] = [
            {"type": "image", "source": {"type": "base64", "media_type": m, "data": base64.b64encode(d).decode()}}
            for d, m in images
        ]
        content.append({"type": "text", "text": prompt})
        resp = anthropic.Anthropic(api_key=self.akey).messages.create(
            model=self.claude_model, max_tokens=2000, system=SYSTEM_PROMPT,
            messages=[{"role": "user", "content": content}],
        )
        self.model_used = self.claude_model
        return _extract_json("".join(b.text for b in resp.content if getattr(b, "type", "") == "text"))

    def _ask_gemini(self, prompt: str, images: list[tuple[bytes, str]]) -> dict[str, Any]:
        parts: list[dict[str, Any]] = [
            {"inline_data": {"mime_type": m, "data": base64.b64encode(d).decode()}} for d, m in images
        ]
        parts.append({"text": prompt})
        body = {
            "systemInstruction": {"parts": [{"text": SYSTEM_PROMPT}]},
            "contents": [{"role": "user", "parts": parts}],
            "generationConfig": {"responseMimeType": "application/json", "temperature": 0},
        }
        last: Exception | None = None
        for model in self.gemini_models:
            for wait in (0, 3, 8):
                if wait:
                    time.sleep(wait)
                try:
                    r = requests.post(
                        f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent",
                        headers={"x-goog-api-key": self.gkey, "Content-Type": "application/json"},
                        json=body, timeout=120,
                    )
                    r.raise_for_status()
                    out = r.json()["candidates"][0]["content"]["parts"]
                    self.model_used = model
                    return _extract_json("".join(p.get("text", "") for p in out))
                except requests.HTTPError as exc:
                    last = exc
                    if exc.response is None or exc.response.status_code not in (429, 500, 503):
                        break
                except (requests.RequestException, ValueError, KeyError, IndexError) as exc:
                    last = exc
                    break
        raise RuntimeError(f"Gemini nie odczytał zrzutów: {last}")


# ---------------------------------------------------------------- interpretacja

def _num(v: Any) -> float | None:
    if v is None or v == "":
        return None
    if isinstance(v, (int, float)):
        return float(v)
    s = re.sub(r"[^\d,.\-]", "", str(v))
    if "," in s and "." in s:
        s = s.replace(",", "") if s.rfind(".") > s.rfind(",") else s.replace(".", "").replace(",", ".")
    else:
        s = s.replace(",", ".")
    try:
        return float(s)
    except ValueError:
        return None


def _simplify(s: str) -> str:
    return re.sub(r"[^a-z0-9]", "", s.lower().replace("ucits", "").replace("etf", "").replace("acc", ""))


def match_ticker(cfg: Config, ticker: str | None, name: str) -> tuple[str, bool]:
    """(ticker Yahoo, czy to fundusz z planu). Najpierw ticker od modelu, potem nazwa z XTB."""
    plan = {e.ticker.upper(): e.ticker for e in cfg.etfs}
    t = (ticker or "").strip().upper()
    if t in plan:
        return plan[t], True
    base = t.split(".")[0]
    for up, real in plan.items():         # np. "EUNL" albo "EUNL.DE" z innym sufiksem
        if base and up.split(".")[0] == base:
            return real, True
    sn = _simplify(name)
    if sn:
        for e in cfg.etfs:
            for label in (e.xtb_name, e.name):
                sl = _simplify(label)
                if sl and (sl == sn or sl in sn or sn in sl):
                    return e.ticker, True
    if t and re.fullmatch(r"[A-Z0-9\-]+(\.[A-Z]{2})?", t):
        return xtb_to_yahoo(t), False
    return "", False


def parse_xtb_response(cfg: Config, data: dict[str, Any]) -> XtbScreen:
    res = XtbScreen(free_cash=_num(data.get("free_cash_pln")), account_value=_num(data.get("account_value_pln")),
                    notes=[str(n) for n in (data.get("notes") or []) if str(n).strip()])
    merged: dict[str, XtbRow] = {}
    for p in data.get("positions") or []:
        if not isinstance(p, dict):
            continue
        units = _num(p.get("units"))
        name = str(p.get("name") or "").strip()
        if units is None or units <= 0:
            if name:
                res.notes.append(f"„{name}”: nie odczytano liczby jednostek – pominięto.")
            continue
        ticker, is_plan = match_ticker(cfg, p.get("ticker"), name)
        key = ticker or f"?{name}"
        if key in merged:            # kilka zleceń tego samego instrumentu → suma
            merged[key].units = round(merged[key].units + units, 6)
        else:
            merged[key] = XtbRow(ticker, name, round(units, 6), is_plan)
    res.rows = list(merged.values())
    if not res.rows:
        res.notes.append("Nie znalazłem pozycji. Wrzuć zrzut zakładki z otwartymi pozycjami (Portfel → Otwarte).")
    if res.free_cash is None:
        res.notes.append("Nie widać wolnych środków – zostaną bez zmian (albo wpisz je w podglądzie).")
    return res


def parse_bybit_response(data: dict[str, Any]) -> BybitScreen:
    res = BybitScreen(total_usd=_num(data.get("total_usd")),
                      notes=[str(n) for n in (data.get("notes") or []) if str(n).strip()])
    for c in data.get("coins") or []:
        if not isinstance(c, dict):
            continue
        coin = re.sub(r"[^A-Z0-9]", "", str(c.get("coin") or "").upper())
        amt = _num(c.get("amount"))
        if not coin or amt is None or amt <= 0:
            continue
        res.coins[coin] = round(res.coins.get(coin, 0.0) + amt, 10)
        usd = _num(c.get("usd_value"))
        if usd is not None:
            res.usd_values[coin] = res.usd_values.get(coin, 0.0) + usd
    if not res.coins:
        res.notes.append("Nie znalazłem żadnych monet. Wrzuć zrzut listy aktywów (Aktywa → lista monet z ilościami).")
    return res


def read_xtb(cfg: Config, images: list[tuple[bytes, str]], reader: VisionReader | None = None) -> XtbScreen:
    reader = reader or VisionReader(cfg)
    known = "\n".join(f"- {e.xtb_name} ({e.name}) → {e.ticker}" for e in cfg.etfs)
    res = parse_xtb_response(cfg, reader.ask(XTB_PROMPT.format(known=known), images))
    res.model = reader.model_used
    return res


def read_bybit(cfg: Config, images: list[tuple[bytes, str]], reader: VisionReader | None = None) -> BybitScreen:
    reader = reader or VisionReader(cfg)
    res = parse_bybit_response(reader.ask(BYBIT_PROMPT, images))
    res.model = reader.model_used
    return res


# ---------------------------------------------------------------- zapis

def apply_xtb(portfolio: dict[str, Any], cfg: Config, rows: list[XtbRow], free_cash: float | None,
              zero_missing: bool = False) -> list[str]:
    """Nadpisuje jednostki pozycji widocznych na screenach (i wolne środki). Zwraca listę zmian.

    zero_missing=True: fundusze z planu i spółki, których nie ma na screenach, dostają 0 (sprzedane).
    """
    changes: list[str] = []
    positions = portfolio.setdefault("positions", {})
    stocks = portfolio.setdefault("stocks", {})
    seen: set[str] = set()
    for r in rows:
        if not r.ticker or r.units is None or r.units < 0:
            continue
        seen.add(r.ticker)
        target = positions if r.is_plan_etf else stocks
        old = float(target.get(r.ticker, {}).get("units", 0.0))
        if abs(old - r.units) > 1e-6:
            what = "" if r.is_plan_etf else "spółka "
            changes.append(f"{what}{r.ticker}: {old:g} → {r.units:g} " + ("j." if r.is_plan_etf else "szt."))
        target.setdefault(r.ticker, {})["units"] = round(float(r.units), 6)
    if zero_missing:
        for e in cfg.etfs:
            if e.ticker not in seen and float(positions.get(e.ticker, {}).get("units", 0)) > 0:
                changes.append(f"{e.ticker}: {positions[e.ticker]['units']:g} → 0 j. (brak na screenach)")
                positions[e.ticker]["units"] = 0.0
        for t in [t for t in stocks if t not in seen]:
            changes.append(f"spółka {t}: usunięta (brak na screenach)")
            del stocks[t]
    for t, s in list(stocks.items()):
        if float(s.get("units", 0)) <= 0:
            del stocks[t]
    if free_cash is not None and abs(float(portfolio.get("cash_pln", 0.0)) - free_cash) > 0.005:
        changes.append(f"wolne środki: {portfolio.get('cash_pln', 0)} → {free_cash:.2f} zł")
        portfolio["cash_pln"] = round(float(free_cash), 2)
    return changes


def apply_bybit(portfolio: dict[str, Any], coins: dict[str, float], today: date | None = None) -> list[str]:
    """Zapisuje salda Bybit odczytane ze screenów (zastępują poprzedni odczyt ze screenów)."""
    crypto = portfolio.setdefault("crypto", {})
    old = (crypto.get("bybit_screenshot") or {}).get("coins", {})
    new = {c.upper(): round(float(a), 10) for c, a in coins.items() if float(a or 0) > 0}
    changes = [f"{c}: {old.get(c, 0):g} → {new.get(c, 0):g}" for c in sorted(set(old) | set(new))
               if abs(float(old.get(c, 0)) - float(new.get(c, 0))) > 1e-12]
    crypto["bybit_screenshot"] = {"date": (today or date.today()).isoformat(), "coins": new}
    return changes
