"""Spina wszystkie moduły w jeden przebieg analizy."""

from __future__ import annotations

import logging
from datetime import date
from typing import Any

from . import performance
from .config import Config, deposits_in_year, total_deposits
from .crypto import CryptoPrices, load_crypto
from .facts import build_facts, fear_label
from .llm import NewsAnalyst, news_flags_by_group
from .market_data import MarketData
from .news import NewsFetcher
from .opportunities import find_opportunities
from .rebalance import build_plan
from .report import IkeStatus, Report
from .screener import Screener

log = logging.getLogger(__name__)

FEAR_NOTE_THRESHOLD = 60


def run(
    cfg: Config,
    portfolio: dict[str, Any],
    deposit_pln: float = 0.0,
    offline: bool = False,
    with_news: bool = True,
    with_screener: bool = True,
    with_facts: bool = True,
    record: bool = True,
    today: date | None = None,
    with_crypto: bool = True,
    with_opportunities: bool | None = None,
) -> Report:
    today = today or date.today()
    market = MarketData(cfg, offline=offline)
    snap = market.snapshot(portfolio)

    assessments = {}
    analyst = NewsAnalyst(cfg, offline=offline)
    fetcher = NewsFetcher(cfg, offline=offline)
    if with_news:
        try:
            assessments = analyst.assess_all(fetcher.fetch_all())
        except Exception as exc:  # noqa: BLE001
            snap.warnings.append(f"Nie udało się pobrać newsów: {exc}")

    plan = build_plan(cfg, portfolio, snap, deposit_pln, news_flags_by_group(assessments))

    ideas = []
    if with_screener:
        try:
            held = {t: h.value_pln or 0.0 for t, h in snap.stocks.items()}
            ideas = Screener(cfg, market, fetcher, analyst).run(
                plan.portfolio_total_pln, snap.eurpln_mid, snap.stocks_value_pln, held
            )
        except Exception as exc:  # noqa: BLE001
            snap.warnings.append(f"Skaner spółek nie zadziałał: {exc}")

    facts = None
    if with_facts:
        try:
            facts = build_facts(cfg, offline=offline)
        except Exception as exc:  # noqa: BLE001
            snap.warnings.append(f"Barometr strachu nie zadziałał: {exc}")

    crypto = None
    if with_crypto:
        try:
            crypto = load_crypto(cfg, portfolio, market, snap.eurpln_mid, offline=offline)
        except Exception as exc:  # noqa: BLE001
            snap.warnings.append(f"Portfel krypto nie zadziałał: {exc}")

    opps = None
    if with_screener if with_opportunities is None else with_opportunities:
        try:
            opps = find_opportunities(
                cfg, offline=offline, plan=plan, ideas=ideas,
                crypto_coins=[h.coin for h in crypto.holdings] if crypto else None,
                crypto_prices=CryptoPrices(cfg, market, offline),
            )
        except Exception as exc:  # noqa: BLE001
            snap.warnings.append(f"Ranking okazji nie zadziałał: {exc}")

    year = today.year
    paused = bool(portfolio.get("deposits_paused", False))
    ike = IkeStatus(year, cfg.ike_limit(year), deposits_in_year(portfolio, year), deposit_pln, today, paused)
    if ike.over_limit:
        plan.notes.insert(0, "Wpłata przekracza roczny limit IKE – zmniejsz ją, zanim przelejesz pieniądze.")
    if facts and facts.stock_fear is not None and facts.stock_fear >= FEAR_NOTE_THRESHOLD \
            and (ike.remaining or 0) > 0 and not paused:
        plan.notes.append(
            f"Barometr strachu dla akcji: {facts.stock_fear:.0f}/100 ({fear_label(facts.stock_fear)}). Szczegóły i "
            "statystyki historyczne w sekcji „Barometr strachu”. Jeśli masz pieniądze ponad poduszkę finansową, "
            f"możesz wykorzystać więcej z limitu IKE (zostało {ike.remaining:,.0f} zł).".replace(",", " ")
        )

    # Wartość IKE przed wpłatą: ETF-y + spółki + gotówka.
    value_now = plan.invested_pln + snap.stocks_value_pln + plan.cash_pln
    perf = performance.compute(portfolio, value_now, today)
    if record and snap.live:
        try:
            performance.record_history({
                "date": today.isoformat(), "value_pln": value_now, "etf_pln": plan.invested_pln,
                "stocks_pln": snap.stocks_value_pln, "cash_pln": plan.cash_pln,
                "deposits_total_pln": total_deposits(portfolio),
            })
        except Exception as exc:  # noqa: BLE001
            log.warning("Nie zapisano historii: %s", exc)
    return Report(plan, snap, assessments, ideas, ike, llm_used=analyst.uses_llm, facts=facts, performance=perf,
                  crypto=crypto, opportunities=opps)
