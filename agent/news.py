"""Pobieranie newsów: kanały RSS (bez klucza), Yahoo Finance i opcjonalnie Finnhub."""

from __future__ import annotations

import hashlib
import logging
import re
import time
from dataclasses import asdict, dataclass
from datetime import datetime, timedelta, timezone
from typing import Any

import requests

from .config import Config
from .market_data import Cache

log = logging.getLogger(__name__)


@dataclass
class Headline:
    title: str
    source: str
    url: str
    published: str  # ISO
    group: str

    @property
    def key(self) -> str:
        return hashlib.sha1(self.title.lower().strip().encode()).hexdigest()[:12]


def _parse_time(entry: Any) -> datetime | None:
    for attr in ("published_parsed", "updated_parsed"):
        st = getattr(entry, attr, None) or (entry.get(attr) if isinstance(entry, dict) else None)
        if st:
            return datetime.fromtimestamp(time.mktime(st), tz=timezone.utc)
    return None


class NewsFetcher:
    def __init__(self, cfg: Config, offline: bool = False):
        self.cfg = cfg
        self.offline = offline
        self.cache = Cache(cfg.path("cache_dir"), int(cfg.raw["output"].get("cache_minutes", 30)))
        self.max_age = timedelta(days=int(cfg.raw["news"].get("max_age_days", 7)))
        # Decyzje banków centralnych zapadają co 6–8 tygodni – dla makro dłuższe okno.
        self.macro_max_age = timedelta(days=int(cfg.raw["news"].get("macro_max_age_days", 60)))

    def _rss(self, url: str, group: str) -> list[Headline]:
        import feedparser

        out: list[Headline] = []
        # requests (z certyfikatami certifi) zamiast wbudowanego pobierania feedparsera – część
        # serwerów (np. EBC) inaczej odrzuca połączenie przez brak certyfikatu w Windows.
        resp = requests.get(url, timeout=15, headers={"User-Agent": "Mozilla/5.0 (ike-agent)"})
        resp.raise_for_status()
        feed = feedparser.parse(resp.content)
        now = datetime.now(timezone.utc)
        max_age = self.macro_max_age if group == "macro" else self.max_age
        for e in feed.entries[:40]:
            ts = _parse_time(e)
            if ts and now - ts > max_age:
                continue
            src = getattr(e, "source", {}) or {}
            out.append(Headline(
                title=e.get("title", "").strip(),
                source=(src.get("title") if isinstance(src, dict) else None) or feed.feed.get("title", "RSS"),
                url=e.get("link", ""),
                published=(ts or now).isoformat(),
                group=group,
            ))
        return out

    def _yahoo(self, ticker: str, group: str) -> list[Headline]:
        import yfinance as yf

        out: list[Headline] = []
        for item in (yf.Ticker(ticker).news or [])[:15]:
            c = item.get("content", item)
            title = c.get("title")
            if not title:
                continue
            url = (c.get("canonicalUrl") or {}).get("url") or c.get("link", "")
            pub = c.get("pubDate") or c.get("providerPublishTime") or ""
            if isinstance(pub, (int, float)):
                pub = datetime.fromtimestamp(pub, tz=timezone.utc).isoformat()
            prov = (c.get("provider") or {}).get("displayName") or c.get("publisher", "Yahoo")
            out.append(Headline(title, prov, url, str(pub), group))
        return out

    def _finnhub_general(self) -> list[Headline]:
        key = self.cfg.api_key("finnhub")
        if not key:
            return []
        r = requests.get("https://finnhub.io/api/v1/news", params={"category": "general", "token": key}, timeout=15)
        r.raise_for_status()
        now = datetime.now(timezone.utc)
        out = []
        for n in r.json()[:40]:
            ts = datetime.fromtimestamp(n.get("datetime", 0), tz=timezone.utc)
            if now - ts <= self.max_age:
                out.append(Headline(n.get("headline", ""), n.get("source", "Finnhub"), n.get("url", ""), ts.isoformat(), "macro"))
        return out

    def finnhub_company(self, symbol: str) -> list[Headline]:
        key = self.cfg.api_key("finnhub")
        if not key or self.offline:
            return []
        today = datetime.now().date()
        try:
            r = requests.get(
                "https://finnhub.io/api/v1/company-news",
                params={"symbol": symbol, "from": str(today - self.max_age), "to": str(today), "token": key},
                timeout=15,
            )
            r.raise_for_status()
            return [
                Headline(n.get("headline", ""), n.get("source", "Finnhub"), n.get("url", ""),
                         datetime.fromtimestamp(n.get("datetime", 0), tz=timezone.utc).isoformat(), symbol)
                for n in r.json()[:15]
            ]
        except Exception as exc:  # noqa: BLE001
            log.warning("Finnhub %s: %s", symbol, exc)
            return []

    def company(self, ticker: str) -> list[Headline]:
        if self.offline:
            return []
        items: list[Headline] = []
        try:
            items += self._yahoo(ticker, ticker)
        except Exception as exc:  # noqa: BLE001
            log.warning("Yahoo news %s: %s", ticker, exc)
        if "." not in ticker:
            items += self.finnhub_company(ticker)
        return _dedupe(items)[:15]

    def fetch_all(self) -> dict[str, list[Headline]]:
        cached = self.cache.get_json("news_all")
        if cached:
            return {g: [Headline(**h) for h in hs] for g, hs in cached.items()}
        if self.offline:
            stale = self.cache.get_json("news_all", allow_stale=True) or {}
            return {g: [Headline(**h) for h in hs] for g, hs in stale.items()}

        result: dict[str, list[Headline]] = {}
        for group, urls in self.cfg.raw["news"]["rss_feeds"].items():
            if group.startswith("_") or not isinstance(urls, list):   # klucze opisowe w config.json
                continue
            items: list[Headline] = []
            for url in urls:
                try:
                    items += self._rss(url, group)
                except Exception as exc:  # noqa: BLE001
                    log.warning("RSS %s: %s", url, exc)
            if group == "macro":
                items = [h for h in items if is_official_decision(h.title)]
            result[group] = items
        for etf in self.cfg.etfs:
            try:
                result.setdefault(etf.group, []).extend(self._yahoo(etf.ticker, etf.group))
            except Exception as exc:  # noqa: BLE001
                log.warning("Yahoo news %s: %s", etf.ticker, exc)
        try:
            result.setdefault("macro", []).extend(self._finnhub_general())
        except Exception as exc:  # noqa: BLE001
            log.warning("Finnhub general: %s", exc)

        result = {g: sorted(_dedupe(v), key=lambda h: h.published, reverse=True) for g, v in result.items()}
        self.cache.put_json("news_all", {g: [asdict(h) for h in v] for g, v in result.items()})
        return result


# Wywiady i przemówienia („Imię Nazwisko: tytuł”) to opinie pojedynczych osób, a nie decyzje.
_SPEECH = re.compile(r"^[^:]{3,45}:\s")
_OPINION_WORDS = ("interview", "wywiad", "podcast", "blog", "op-ed")


def is_official_decision(title: str) -> bool:
    t = title.lower()
    return not _SPEECH.match(title) and not any(w in t for w in _OPINION_WORDS)


def _dedupe(items: list[Headline]) -> list[Headline]:
    seen: set[str] = set()
    out = []
    for h in items:
        if h.title and h.key not in seen:
            seen.add(h.key)
            out.append(h)
    return out
