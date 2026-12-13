"""Silnik rebalansowania: kategorie ETF-ów i dokładne kwoty zakupów w PLN.

Zasady:
1. Cel każdego funduszu = waga docelowa x (wartość portfela + wolne środki + nowa wpłata).
2. Pieniądze idą tylko do funduszy poniżej celu, proporcjonalnie do braków
   (opcjonalnie lekko przechylone w stronę funduszy po większej przecenie).
3. Fundusz nigdy nie dostaje więcej, niż mu brakuje (chyba że wpłata pokrywa wszystkie braki).
4. Za małe zlecenia są pomijane, kwoty zaokrąglane do pełnych 5 zł.
5. Sprzedaż jest proponowana wyłącznie, gdy przeważenie jest duże i same wpłaty
   nie naprawią go w rozsądnym czasie. W IKE sprzedaż nie rodzi podatku, ale
   kosztuje ok. 2 x 0,5% marży walutowej.
Liczby są deterministyczne – LLM nie ma wpływu na kwoty.
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field
from typing import Any

from .config import Config, EtfSpec
from .indicators import Technicals
from .market_data import MarketSnapshot

MUST_BUY = "MUSZĘ KUPIĆ TERAZ"
WORTH_BUY = "WARTO DOKUPIĆ"
HOLD = "NA RAZIE NIE DOKUPOWAĆ"
SELL = "SPRZEDAJ / ZREDUKUJ"

def _pl(v: float, dec: int = 1, sign: bool = False) -> str:
    """Liczba w polskim formacie (przecinek dziesiętny, spacja tysięcy)."""
    s = f"{v:+,.{dec}f}" if sign else f"{v:,.{dec}f}"
    return s.replace(",", " ").replace(".", ",").replace("-", "−")


CATEGORY_ICON = {MUST_BUY: "🔴", WORTH_BUY: "🟢", HOLD: "🟡", SELL: "🔵"}
CATEGORY_ORDER = {MUST_BUY: 0, WORTH_BUY: 1, HOLD: 2, SELL: 3}


@dataclass
class PositionView:
    etf: EtfSpec
    units: float
    price_eur: float
    value_pln: float
    weight_now: float
    weight_after_deposit: float
    target_value_pln: float
    gap_pln: float
    dev_pp: float
    dev_rel: float | None
    technicals: Technicals
    category: str = HOLD
    reasons: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    months_to_fix: int | None = None
    buy_pln: float = 0.0
    weight_after_buy: float = 0.0
    priority: int | None = None   # 1 = najpilniejszy do dokupienia

    @property
    def icon(self) -> str:
        return CATEGORY_ICON[self.category]


@dataclass
class Order:
    ticker: str
    xtb_name: str
    side: str            # "KUP" / "SPRZEDAJ"
    amount_pln: float
    est_units: float
    price_eur: float
    fx_rate: float


@dataclass
class Plan:
    positions: list[PositionView]
    orders: list[Order]
    sell_orders: list[Order]
    invested_pln: float
    cash_pln: float
    deposit_pln: float
    total_after_pln: float
    budget_pln: float
    leftover_pln: float
    eurpln_mid: float
    eurpln_buy: float
    fx_cost_pln: float
    notes: list[str] = field(default_factory=list)
    stocks_value_pln: float = 0.0

    @property
    def portfolio_total_pln(self) -> float:
        """Cały IKE po wpłacie: ETF-y + spółki + gotówka."""
        return self.total_after_pln + self.stocks_value_pln

    def to_dict(self) -> dict[str, Any]:
        return {
            "invested_pln": round(self.invested_pln, 2),
            "cash_pln": round(self.cash_pln, 2),
            "deposit_pln": round(self.deposit_pln, 2),
            "total_after_pln": round(self.total_after_pln, 2),
            "stocks_value_pln": round(self.stocks_value_pln, 2),
            "leftover_pln": round(self.leftover_pln, 2),
            "eurpln_mid": self.eurpln_mid,
            "orders": [o.__dict__ for o in self.orders],
            "sell_orders": [o.__dict__ for o in self.sell_orders],
            "positions": [
                {
                    "ticker": p.etf.ticker, "category": p.category, "value_pln": round(p.value_pln, 2),
                    "weight_now": round(p.weight_now, 4), "target": p.etf.target,
                    "buy_pln": p.buy_pln, "priority": p.priority, "reasons": p.reasons, "warnings": p.warnings,
                }
                for p in self.positions
            ],
            "notes": self.notes,
        }


# ------------------------------------------------------------------ alokacja

def _capped_proportional(weights: dict[str, float], caps: dict[str, float], budget: float) -> dict[str, float]:
    """Dzieli budżet proporcjonalnie do wag, nie przekraczając limitów (caps)."""
    alloc = {k: 0.0 for k in weights}
    active = {k for k, w in weights.items() if w > 0 and caps.get(k, 0) > 0}
    remaining = budget
    while active and remaining > 1e-9:
        total_w = sum(weights[k] for k in active)
        capped = {k for k in active if remaining * weights[k] / total_w >= caps[k] - alloc[k] - 1e-9}
        if not capped:
            for k in active:
                alloc[k] += remaining * weights[k] / total_w
            remaining = 0.0
            break
        for k in capped:
            remaining -= caps[k] - alloc[k]
            alloc[k] = caps[k]
        active -= capped
    return alloc


def _equalize(values: dict[str, float], targets: dict[str, float], budget: float) -> dict[str, float]:
    """Domyka najpierw największe (względnie) braki: wyrównuje poziom wartość/cel od dołu."""
    keys = [k for k in values if targets[k] > 0]
    if not keys:
        return {}

    def need(r: float) -> float:
        return sum(max(0.0, r * targets[k] - values[k]) for k in keys)

    lo, hi = 0.0, 1.0
    while need(hi) < budget and hi < 1e6:
        hi *= 2
    for _ in range(100):
        mid = (lo + hi) / 2
        if need(mid) > budget:
            hi = mid
        else:
            lo = mid
    return {k: max(0.0, lo * targets[k] - values[k]) for k in keys}


def _round_largest_remainder(alloc: dict[str, float], step: float, budget: float) -> dict[str, float]:
    floored = {k: math.floor(v / step) * step for k, v in alloc.items()}
    spare_steps = int((budget - sum(floored.values()) + 1e-9) // step)
    order = sorted(alloc, key=lambda k: alloc[k] - floored[k], reverse=True)
    for k in order[:max(0, spare_steps)]:
        if alloc[k] > 0:
            floored[k] += step
    return {k: v for k, v in floored.items() if v > 0}


def allocate(
    values: dict[str, float],
    targets_value: dict[str, float],
    budget: float,
    tilts: dict[str, float] | None = None,
    mode: str = "proportional",
    min_order: float = 25.0,
    step: float = 5.0,
    plan_weights: dict[str, float] | None = None,
) -> dict[str, float]:
    """Zwraca kwoty zakupu w PLN dla każdego tickera (tylko > 0)."""
    tilts = tilts or {}
    eligible = {k for k in targets_value if targets_value[k] > 0}
    if budget < min_order or not eligible:
        return {}

    while True:
        gaps = {k: max(0.0, targets_value[k] - values[k]) for k in eligible}
        total_gap = sum(gaps.values())
        if total_gap <= 1e-9 or budget >= total_gap:
            alloc = dict(gaps)
            extra = budget - total_gap
            pw = {k: (plan_weights or targets_value)[k] for k in eligible}
            s = sum(pw.values())
            for k in eligible:
                alloc[k] = alloc.get(k, 0.0) + extra * pw[k] / s
        elif mode == "equalize":
            alloc = _equalize({k: values[k] for k in eligible}, {k: targets_value[k] for k in eligible}, budget)
        else:
            weights = {k: gaps[k] * (1.0 + tilts.get(k, 0.0)) for k in eligible}
            alloc = _capped_proportional(weights, gaps, budget)

        small = [k for k, v in alloc.items() if 0 < v < min_order]
        if not small:
            break
        eligible.discard(min(small, key=lambda k: alloc[k]))
        if not eligible:
            return {}
    return _round_largest_remainder({k: v for k, v in alloc.items() if v > 0}, step, budget)


# ----------------------------------------------------------------- kategorie

def _months_to_fix(value: float, target: float, tol: float, total: float, monthly: float) -> int | None:
    if target <= 0 or monthly <= 0:
        return None
    needed_total = value / (target + tol)
    return max(0, math.ceil((needed_total - total) / monthly))


def _categorize(p: PositionView, cfg: Config, paused: bool = False) -> None:
    r = cfg.rebalance
    tol_pp = float(r["tolerance_pp"])
    t = p.technicals
    target = p.etf.target

    if p.etf.hold_only or target == 0:
        p.category = HOLD
        p.reasons.append("Poza planem (waga docelowa 0%) – trzymasz, nie dokupujesz. Jego udział sam się rozcieńcza.")
        return

    if p.dev_pp > tol_pp:
        big = p.dev_pp >= float(r["sell_overweight_pp"]) and (p.dev_rel or 0) >= float(r["sell_overweight_rel"])
        if big and (p.months_to_fix or 0) > int(r["sell_only_if_months_to_fix_gt"]):
            p.category = SELL
            p.reasons.append(
                f"Przeważony o {_pl(p.dev_pp, sign=True)} pp, a same wpłaty naprawiłyby to dopiero za ok. {p.months_to_fix} mies."
            )
            p.reasons.append("W IKE sprzedaż jest bez podatku, ale kosztuje ok. 2 x 0,5% marży walutowej.")
        else:
            p.category = HOLD
            when = f" za ok. {p.months_to_fix} mies." if p.months_to_fix else ""
            if paused:
                p.reasons.append(
                    f"Przeważony o {_pl(p.dev_pp, sign=True)} pp – nie dokupuj. Wpłaty są wstrzymane, więc przeważenie "
                    f"samo się nie zmniejszy; po ich wznowieniu wyrównają go{when}".rstrip(".") + ".")
            else:
                p.reasons.append(f"Przeważony o {_pl(p.dev_pp, sign=True)} pp – nie dokupuj, wpłaty do innych funduszy wyrównają go{when}".rstrip(".") + ".")
        return

    drawdown = t.drawdown_pct or 0.0
    must = (
        p.dev_pp <= -float(r["priority_underweight_pp"])
        or (p.dev_rel is not None and p.dev_rel <= -float(r["priority_underweight_rel"]))
        or (p.dev_pp < -tol_pp and drawdown >= float(r["priority_drawdown_pct"]))
    )
    if must:
        p.category = MUST_BUY
        p.reasons.append(f"Teraz ma {_pl(p.weight_now * 100)}% wobec celu {target:.0%} ({_pl(p.dev_pp, sign=True)} pp, "
                         f"{_pl((p.dev_rel or 0) * 100, 0, sign=True)}% względem celu).")
        if drawdown >= float(r["priority_drawdown_pct"]):
            p.reasons.append(f"Dodatkowo {_pl(drawdown)}% poniżej szczytu z 52 tyg. – zakup po przecenie.")
        return

    if p.dev_pp < -tol_pp:
        if t.rsi14 is not None and t.rsi14 >= float(r["overbought_rsi"]):
            p.category = HOLD
            p.reasons.append(
                f"Lekko niedoważony ({_pl(p.dev_pp, sign=True)} pp), ale RSI {t.rsi14:.0f} = krótkoterminowo wykupiony. "
                "Dostaje mniejszą część wpłaty."
            )
        else:
            p.category = WORTH_BUY
            p.reasons.append(f"Lekko niedoważony ({_pl(p.dev_pp, sign=True)} pp).")
        return

    p.category = HOLD
    p.reasons.append(f"Na wadze docelowej (odchylenie {_pl(p.dev_pp, sign=True)} pp mieści się w tolerancji ±{_pl(tol_pp)} pp).")


def _tech_comment(t: Technicals) -> str | None:
    bits = []
    if t.trend != "brak danych":
        bits.append(f"trend {t.trend}")
    if t.drawdown_pct is not None:
        bits.append(f"{_pl(t.drawdown_pct)}% od szczytu 52 tyg.")
    if t.rsi14 is not None:
        bits.append(f"RSI {t.rsi14:.0f}")
    return ", ".join(bits) if bits else None


# ----------------------------------------------------------------- główna funkcja

def build_plan(
    cfg: Config,
    portfolio: dict[str, Any],
    snap: MarketSnapshot,
    deposit_pln: float = 0.0,
    news_flags: dict[str, list[str]] | None = None,
) -> Plan:
    r = cfg.rebalance
    margin = cfg.fx_margin
    mid = snap.eurpln_mid
    paused = bool(portfolio.get("deposits_paused", False))
    buy_rate = snap.eurpln_buy(margin)
    cash = float(portfolio.get("cash_pln", 0.0))
    positions_raw = portfolio.get("positions", {})

    stocks_value = snap.stocks_value_pln
    values: dict[str, float] = {}
    for etf in cfg.etfs:
        units = float(positions_raw.get(etf.ticker, {}).get("units", 0.0))
        values[etf.ticker] = units * snap.technicals[etf.ticker].price * mid

    invested = sum(values.values())
    total_before = invested + cash
    total_after = total_before + deposit_pln
    tol = float(r["tolerance_pp"]) / 100
    monthly = float(r.get("expected_monthly_deposit_pln", 0))

    views: list[PositionView] = []
    for etf in cfg.etfs:
        v = values[etf.ticker]
        tv = etf.target * total_after
        w_after = v / total_after if total_after else 0.0
        w_now = v / total_before if total_before else 0.0
        # Kategoria zależy od OBECNEGO stanu (z gotówką), a nie od wielkości planowanej wpłaty.
        dev_pp = (w_now - etf.target) * 100
        p = PositionView(
            etf=etf,
            units=float(positions_raw.get(etf.ticker, {}).get("units", 0.0)),
            price_eur=snap.technicals[etf.ticker].price,
            value_pln=v,
            weight_now=w_now,
            weight_after_deposit=w_after,
            target_value_pln=tv,
            gap_pln=tv - v,
            dev_pp=dev_pp,
            dev_rel=(w_now - etf.target) / etf.target if etf.target > 0 else None,
            technicals=snap.technicals[etf.ticker],
            months_to_fix=_months_to_fix(v, etf.target, tol, total_after, monthly) if dev_pp > 0 else None,
        )
        _categorize(p, cfg, paused)
        tc = _tech_comment(p.technicals)
        if tc:
            p.reasons.append("Rynek: " + tc + ".")
        for flag in (news_flags or {}).get(etf.group, []):
            p.warnings.append(flag)
        views.append(p)

    # ---- pilność: im większy względny brak, tym wyższy priorytet
    under = [p for p in views if p.category in (MUST_BUY, WORTH_BUY) and p.dev_rel is not None]
    for i, p in enumerate(sorted(under, key=lambda p: (CATEGORY_ORDER[p.category], p.dev_rel)), start=1):
        p.priority = i

    # ---- zakupy
    budget = max(0.0, cash + deposit_pln - float(r["keep_cash_pln"]))
    strength = float(r.get("dip_tilt_strength", 0.0))
    tilts = {p.etf.ticker: strength * p.technicals.dip_score() for p in views}
    buyable_targets = {p.etf.ticker: p.target_value_pln for p in views if p.category != SELL and p.etf.target > 0}
    plan_weights = {p.etf.ticker: p.etf.target for p in views if p.etf.target > 0}
    buys = allocate(
        values={k: values[k] for k in buyable_targets},
        targets_value=buyable_targets,
        budget=budget,
        tilts=tilts,
        mode=r.get("mode", "proportional"),
        min_order=float(r["min_order_pln"]),
        step=float(r["round_step_pln"]),
        plan_weights=plan_weights,
    )

    orders: list[Order] = []
    for p in views:
        amt = float(buys.get(p.etf.ticker, 0.0))
        p.buy_pln = amt
        p.weight_after_buy = (p.value_pln + amt) / total_after if total_after else 0.0
        if amt > 0:
            orders.append(Order(p.etf.ticker, p.etf.xtb_name, "KUP", amt,
                                round(amt / (buy_rate * p.price_eur), 4), p.price_eur, round(buy_rate, 4)))
    orders.sort(key=lambda o: -o.amount_pln)

    # ---- ewentualna sprzedaż (tylko propozycja)
    sell_orders: list[Order] = []
    for p in views:
        if p.category == SELL:
            excess = p.value_pln - (p.etf.target + tol) * total_after
            if excess >= float(r["min_order_pln"]):
                amt = math.floor(excess / float(r["round_step_pln"])) * float(r["round_step_pln"])
                sell_rate = mid * (1 - margin)
                sell_orders.append(Order(p.etf.ticker, p.etf.xtb_name, "SPRZEDAJ", amt,
                                         round(amt / (sell_rate * p.price_eur), 4), p.price_eur, round(sell_rate, 4)))

    spent = sum(o.amount_pln for o in orders)
    notes: list[str] = []
    if paused and deposit_pln <= 0:
        notes.append("Wpłaty wstrzymane – plan rozdziela tylko wolne środki, które już masz na IKE.")
        for p in views:
            if p.category == HOLD and p.etf.target > 0 and p.dev_pp > float(r["tolerance_pp"]):
                excess = p.value_pln - (p.etf.target + tol) * total_after
                if excess >= float(r["min_order_pln"]):
                    notes.append(
                        f"Informacyjnie: bez wpłat {p.etf.xtb_name} zostanie przeważony ({_pl(p.dev_pp, sign=True)} pp). "
                        f"Wyrównanie przez sprzedaż ok. {_pl(excess, 0)} zł i dokupienie niedoważonych funduszy "
                        f"kosztowałoby ok. {_pl(excess * 2 * margin, 0)} zł (2 × {_pl(margin * 100)}% przewalutowania). "
                        "To decyzja o ryzyku, nie konieczność – możesz też poczekać na wznowienie wpłat.")
    if deposit_pln > 0:
        notes.append(f"Najpierw wpłać {_pl(deposit_pln, 2)} zł na IKE, potem składaj zlecenia.")
    if sell_orders:
        notes.append("Propozycja sprzedaży jest opcjonalna. Uzyskane z niej środki podziel ponownie, uruchamiając agenta z wpłatą 0 zł.")
    if not orders and budget < float(r["min_order_pln"]):
        notes.append("Za mało gotówki na sensowne zlecenie – poczekaj do następnej wpłaty.")

    plan = Plan(
        positions=sorted(views, key=lambda p: (CATEGORY_ORDER[p.category], p.priority or 99, -p.buy_pln)),
        orders=orders,
        sell_orders=sell_orders,
        invested_pln=invested,
        cash_pln=cash,
        deposit_pln=deposit_pln,
        total_after_pln=total_after,
        budget_pln=budget,
        leftover_pln=cash + deposit_pln - spent,
        eurpln_mid=mid,
        eurpln_buy=buy_rate,
        fx_cost_pln=spent * margin / (1 + margin),
        notes=notes,
        stocks_value_pln=stocks_value,
    )
    return plan
