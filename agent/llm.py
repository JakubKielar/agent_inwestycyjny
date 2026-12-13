"""Analiza newsów przez LLM (Claude albo darmowy Gemini). Bez klucza: same nagłówki, bez oceny.

LLM dostaje wyłącznie nagłówki i zwraca ocenę w JSON:
- czy news realnie wpływa na daną grupę aktywów, czy to szum medialny,
- sentyment od -2 do +2,
- czy jest ryzyko strukturalne (do ręcznego sprawdzenia).
Wynik trafia do raportu jako kontekst i ostrzeżenia. Nie zmienia kwot zakupów.

Bez LLM agent NIE udaje oceny sentymentu (wcześniejszy słownik słów typu „crash”/„rally”
dawał przypadkowe wyniki). Fakty o nastrojach rynku liczy moduł facts.py z danych rynkowych.
"""

from __future__ import annotations

import json
import logging
import re
import time

import requests
from dataclasses import dataclass, field
from typing import Any

from .config import Config
from .market_data import Cache
from .news import Headline

log = logging.getLogger(__name__)

GROUP_LABELS = {
    "macro": "Makro (stopy, inflacja, banki centralne)",
    "global": "Akcje globalne – rynki rozwinięte (MSCI World)",
    "us_tech": "Duże spółki technologiczne USA (NASDAQ 100)",
    "us_small_value": "Małe spółki wartościowe USA",
    "emerging": "Rynki wschodzące",
    "eu_small_value": "Małe spółki wartościowe Europa",
    "us_large": "Duże spółki USA (S&P 500)",
}

SYSTEM_PROMPT = """Jesteś trzeźwym analitykiem rynku dla długoterminowego inwestora pasywnego
(horyzont 20+ lat, regularne wpłaty do ETF-ów, polskie konto IKE).
Twoje zadanie: odsiać szum informacyjny od rzeczy, które realnie zmieniają długoterminowy obraz.
Zasady:
- Większość newsów dziennych to szum. Oceniaj surowo.
- Nie przewiduj cen i nie dawaj sygnałów kupna/sprzedaży.
- "structural_risk" ustaw na true tylko przy zmianach trwałych (np. likwidacja funduszu,
  zmiana indeksu, sankcje odcinające rynek, zmiana prawa IKE), nie przy zwykłych spadkach.
- Media sprzedają emocje. Oddzielaj fakty (decyzje, dane, liczby) od opinii i prognoz komentatorów.
- Pisz po polsku, krótko i konkretnie.
Odpowiadaj WYŁĄCZNIE poprawnym JSON-em, bez komentarzy i bez bloków kodu."""

USER_TEMPLATE = """Grupa aktywów: {label}
Nagłówki z ostatnich dni:
{headlines}

Zwróć JSON o strukturze:
{{
  "summary": "2-3 zdania: co się dzieje i co z tego ma znaczenie dla długoterminowego inwestora",
  "sentiment": -2..2 (liczba całkowita),
  "noise_share": 0..1 (jaka część nagłówków to szum/panika medialna),
  "key_items": [{{"title": "...", "why_it_matters": "...", "impact": "realny|szum"}}],
  "structural_risk": true/false,
  "structural_risk_note": "pusty string albo krótkie wyjaśnienie"
}}"""


@dataclass
class GroupAssessment:
    group: str
    label: str
    summary: str
    sentiment: int
    noise_share: float | None
    key_items: list[dict[str, Any]] = field(default_factory=list)
    structural_risk: bool = False
    structural_risk_note: str = ""
    method: str = "llm"
    headlines: list[Headline] = field(default_factory=list)

    @property
    def rated(self) -> bool:
        """Czy sentyment ocenił model językowy (bez LLM nagłówki są tylko listą)."""
        return self.method.startswith("LLM")


def _unrated(group: str, items: list[Headline]) -> GroupAssessment:
    return GroupAssessment(
        group=group,
        label=GROUP_LABELS.get(group, group),
        summary=(f"{len(items)} nagłówków bez oceny (brak klucza LLM). Ocenę nastrojów opieraj na barometrze strachu."
                 if items else "Brak świeżych nagłówków."),
        sentiment=0,
        noise_share=None,
        method="bez oceny",
        headlines=items,
    )


def _extract_json(text: str) -> dict[str, Any]:
    text = text.strip()
    text = re.sub(r"^```(?:json)?|```$", "", text, flags=re.MULTILINE).strip()
    start, end = text.find("{"), text.rfind("}")
    return json.loads(text[start:end + 1])


class NewsAnalyst:
    def __init__(self, cfg: Config, offline: bool = False):
        self.cfg = cfg
        llm_cfg = cfg.raw.get("llm", {})
        self.model = llm_cfg.get("model", "claude-haiku-5-5")
        self.gemini_model = llm_cfg.get("gemini_model", "gemini-flash-latest")
        self.gemini_models = [self.gemini_model] + [
            m for m in llm_cfg.get("gemini_fallback_models", ["gemini-flash-lite-latest", "gemini-2.5-flash"])
            if m != self.gemini_model
        ]
        self.model_used = ""
        self.provider: str | None = None
        self.gemini_key = ""
        self.max_items = int(llm_cfg.get("max_headlines_per_group", 12))
        self.cache = Cache(cfg.path("cache_dir"), int(cfg.raw["output"].get("cache_minutes", 30)) * 4)
        self.client = None
        wanted = llm_cfg.get("provider", "auto")
        if not llm_cfg.get("enabled", True) or offline:
            return
        akey, gkey = cfg.api_key("anthropic"), cfg.api_key("gemini")
        if akey and wanted in ("auto", "anthropic"):
            try:
                import anthropic

                self.client = anthropic.Anthropic(api_key=akey)
                self.provider = "anthropic"
                return
            except Exception as exc:  # noqa: BLE001
                log.warning("Nie udało się uruchomić klienta Anthropic: %s", exc)
        if gkey and wanted in ("auto", "gemini"):
            self.gemini_key = gkey
            self.provider = "gemini"

    @property
    def uses_llm(self) -> bool:
        return self.provider is not None

    @property
    def model_name(self) -> str:
        return self.gemini_model if self.provider == "gemini" else self.model

    def _gemini_once(self, model: str, prompt: str) -> dict[str, Any]:
        r = requests.post(
            f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent",
            headers={"x-goog-api-key": self.gemini_key, "Content-Type": "application/json"},
            json={
                "systemInstruction": {"parts": [{"text": SYSTEM_PROMPT}]},
                "contents": [{"role": "user", "parts": [{"text": prompt}]}],
                "generationConfig": {"responseMimeType": "application/json", "temperature": 0.2},
            },
            timeout=60,
        )
        r.raise_for_status()
        parts = r.json()["candidates"][0]["content"]["parts"]
        return _extract_json("".join(p.get("text", "") for p in parts))

    def _ask_gemini(self, prompt: str) -> dict[str, Any]:
        """Darmowe modele bywają chwilowo przeciążone (503) albo limitowane (429):
        ponawia z przerwą, a potem próbuje modeli zapasowych."""
        last: Exception | None = None
        for model in self.gemini_models:
            for wait in (0, 3, 8):
                if wait:
                    time.sleep(wait)
                try:
                    data = self._gemini_once(model, prompt)
                    self.model_used = model
                    return data
                except requests.HTTPError as exc:
                    last = exc
                    if exc.response is None or exc.response.status_code not in (429, 500, 503):
                        break          # np. zły model – od razu następny
                except (requests.RequestException, ValueError, KeyError) as exc:
                    last = exc
                    break
        raise RuntimeError(f"Gemini niedostępny: {last}")

    def _ask(self, prompt: str) -> dict[str, Any]:
        if self.provider == "gemini":
            return self._ask_gemini(prompt)
        resp = self.client.messages.create(  # type: ignore[union-attr]
            model=self.model,
            max_tokens=1200,
            system=SYSTEM_PROMPT,
            messages=[{"role": "user", "content": prompt}],
        )
        text = "".join(b.text for b in resp.content if getattr(b, "type", "") == "text")
        return _extract_json(text)

    def assess_group(self, group: str, items: list[Headline], label: str | None = None) -> GroupAssessment:
        items = items[: self.max_items]
        label = label or GROUP_LABELS.get(group, group)
        if not self.uses_llm or not items:
            return _unrated(group, items)
        cache_key = "llm_" + group + "_" + "".join(h.key for h in items)[:60]
        data = self.cache.get_json(cache_key)
        if data is None:
            listing = "\n".join(f"- [{h.source}] {h.title}" for h in items)
            try:
                data = self._ask(USER_TEMPLATE.format(label=label, headlines=listing))
                self.cache.put_json(cache_key, data)
            except Exception as exc:  # noqa: BLE001
                log.warning("LLM nie odpowiedział dla %s: %s", group, exc)
                return _unrated(group, items)
        return GroupAssessment(
            group=group,
            label=label,
            summary=str(data.get("summary", "")),
            sentiment=int(max(-2, min(2, int(data.get("sentiment", 0))))),
            noise_share=float(data["noise_share"]) if data.get("noise_share") is not None else None,
            key_items=list(data.get("key_items", []))[:5],
            structural_risk=bool(data.get("structural_risk", False)),
            structural_risk_note=str(data.get("structural_risk_note", "")),
            method=f"LLM ({self.model_used or self.model_name})",
            headlines=items,
        )

    def assess_all(self, news: dict[str, list[Headline]]) -> dict[str, GroupAssessment]:
        return {g: self.assess_group(g, items) for g, items in news.items()}

    def stock_thesis(self, ticker: str, metrics: dict[str, Any], items: list[Headline]) -> dict[str, Any] | None:
        if not self.uses_llm:
            return None
        prompt = (
            f"Spółka: {ticker}\nMetryki: {json.dumps(metrics, ensure_ascii=False, default=str)}\n"
            "Nagłówki:\n" + "\n".join(f"- {h.title}" for h in items[:10]) +
            '\n\nZwróć JSON: {"thesis": "teza inwestycyjna w 2 zdaniach", '
            '"risks": ["ryzyko 1", "ryzyko 2", "ryzyko 3"], '
            '"invalidation": "jaki fakt fundamentalny unieważniłby tezę", '
            '"news_flag": "pusty string albo istotna negatywna informacja"}'
        )
        key = f"thesis_{ticker}_" + "".join(h.key for h in items[:5])[:40]
        cached = self.cache.get_json(key)
        if cached is not None:
            return cached
        try:
            data = self._ask(prompt)
            self.cache.put_json(key, data)
            return data
        except Exception as exc:  # noqa: BLE001
            log.warning("LLM teza %s: %s", ticker, exc)
            return None


def news_flags_by_group(assessments: dict[str, GroupAssessment]) -> dict[str, list[str]]:
    flags: dict[str, list[str]] = {}
    for g, a in assessments.items():
        if a.structural_risk:
            flags.setdefault(g, []).append(
                "⚠️ Możliwa zmiana strukturalna (sprawdź ręcznie, agent nie zmienia przez to planu): "
                + (a.structural_risk_note or a.summary)
            )
    return flags
