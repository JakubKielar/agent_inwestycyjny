"""Zapis planu zakupów i jego zatwierdzanie (human-in-the-loop).

Przepływ:
1. `zakupy` (albo przycisk w aplikacji) liczy plan i zapisuje go w data/ostatni_plan.json.
2. Składasz zlecenia w XTB.
3. `zatwierdz` potwierdza DOKŁADNIE ten zapisany plan (te same kwoty, które widziałeś),
   a nie liczy go od nowa po nowszych cenach.
4. Każdy plan ma identyfikator. Raz zatwierdzonego planu nie da się zatwierdzić drugi raz,
   więc wpłata nie zostanie policzona podwójnie w limicie IKE.
5. Każdy zapis portfolio.json zostawia kopię w data/backups, a `cofnij` przywraca poprzedni stan.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from datetime import date, datetime
from pathlib import Path
from typing import Any

from .config import ROOT, record_deposit

PLAN_PATH = ROOT / "data" / "ostatni_plan.json"


@dataclass
class SavedOrder:
    ticker: str
    xtb_name: str
    amount_pln: float
    est_units: float
    price_eur: float


@dataclass
class SavedPlan:
    id: str
    created: str
    deposit_pln: float
    eurpln_mid: float
    leftover_pln: float
    orders: list[SavedOrder] = field(default_factory=list)
    sell_orders: list[SavedOrder] = field(default_factory=list)

    @property
    def created_dt(self) -> datetime:
        return datetime.fromisoformat(self.created)

    def age_days(self, now: datetime | None = None) -> float:
        return ((now or datetime.now()) - self.created_dt).total_seconds() / 86400


@dataclass
class Execution:
    ticker: str
    units: float
    amount_pln: float


def plan_from_report_plan(plan: Any, now: datetime | None = None) -> SavedPlan:
    now = now or datetime.now()
    conv = lambda o: SavedOrder(o.ticker, o.xtb_name, float(o.amount_pln), float(o.est_units), float(o.price_eur))  # noqa: E731
    return SavedPlan(
        id=now.strftime("%Y%m%d-%H%M%S-%f"),
        created=now.isoformat(timespec="seconds"),
        deposit_pln=float(plan.deposit_pln),
        eurpln_mid=float(plan.eurpln_mid),
        leftover_pln=float(plan.leftover_pln),
        orders=[conv(o) for o in plan.orders],
        sell_orders=[conv(o) for o in plan.sell_orders],
    )


def save_plan(saved: SavedPlan, path: Path = PLAN_PATH) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    data = {
        "id": saved.id, "created": saved.created, "deposit_pln": saved.deposit_pln,
        "eurpln_mid": saved.eurpln_mid, "leftover_pln": saved.leftover_pln,
        "orders": [o.__dict__ for o in saved.orders],
        "sell_orders": [o.__dict__ for o in saved.sell_orders],
    }
    path.write_text(json.dumps(data, indent=2, ensure_ascii=False), encoding="utf-8")


def load_plan(path: Path = PLAN_PATH) -> SavedPlan | None:
    if not path.exists():
        return None
    d = json.loads(path.read_text(encoding="utf-8"))
    return SavedPlan(
        id=d["id"], created=d["created"], deposit_pln=float(d["deposit_pln"]),
        eurpln_mid=float(d["eurpln_mid"]), leftover_pln=float(d["leftover_pln"]),
        orders=[SavedOrder(**o) for o in d.get("orders", [])],
        sell_orders=[SavedOrder(**o) for o in d.get("sell_orders", [])],
    )


def is_confirmed(portfolio: dict[str, Any], plan_id: str) -> bool:
    return plan_id in portfolio.get("confirmed_plans", [])


def apply_confirmation(
    portfolio: dict[str, Any],
    plan: SavedPlan,
    executed: list[Execution],
    deposit_made: bool,
    real_cash_pln: float | None = None,
    today: date | None = None,
) -> dict[str, Any]:
    """Zapisuje w portfelu wpłatę i faktycznie kupione jednostki. Zmienia `portfolio` w miejscu.

    - deposit_made: czy wpłata z planu faktycznie trafiła na IKE (liczy się do limitu),
    - real_cash_pln: wolne środki odczytane z XTB po zakupach (jeśli podane, nadpisują wyliczenie).
    """
    if is_confirmed(portfolio, plan.id):
        raise ValueError(
            "Ten plan został już zatwierdzony. Jeśli zrobiłeś kolejne zakupy, policz nowy plan "
            "(`zakupy`). Jeśli zatwierdzenie było błędne, użyj `cofnij`."
        )
    today = today or date.today()
    prices = {o.ticker: o.price_eur for o in plan.orders}
    spent = 0.0
    done = []
    for ex in executed:
        if ex.units <= 0 and ex.amount_pln <= 0:
            continue
        pos = portfolio.setdefault("positions", {}).setdefault(ex.ticker, {"units": 0.0})
        pos["units"] = round(float(pos.get("units", 0.0)) + float(ex.units), 6)
        if ex.ticker in prices:
            pos["last_price_eur"] = prices[ex.ticker]
        spent += float(ex.amount_pln)
        done.append({"ticker": ex.ticker, "units": round(float(ex.units), 6), "amount_pln": round(float(ex.amount_pln), 2)})

    if deposit_made and plan.deposit_pln > 0:
        record_deposit(portfolio, plan.deposit_pln, f"wpłata (plan {plan.id})", when=today)
    portfolio["cash_pln"] = round(float(portfolio.get("cash_pln", 0.0)) - spent, 2)
    if real_cash_pln is not None:
        portfolio["cash_pln"] = round(float(real_cash_pln), 2)
    portfolio["last_eurpln_mid"] = plan.eurpln_mid
    if done:
        portfolio.setdefault("executed_orders", []).append({"date": today.isoformat(), "plan_id": plan.id, "orders": done})
    portfolio.setdefault("confirmed_plans", []).append(plan.id)
    return portfolio


def record_stock_buy(portfolio: dict[str, Any], ticker: str, units: float, amount_pln: float,
                     currency: str | None = None, today: date | None = None) -> dict[str, Any]:
    """Zakup spółki (satelity): dopisuje sztuki i zmniejsza wolne środki."""
    st = portfolio.setdefault("stocks", {}).setdefault(ticker, {"units": 0.0})
    st["units"] = round(float(st.get("units", 0.0)) + float(units), 6)
    if currency:
        st["currency"] = currency.upper()
    portfolio["cash_pln"] = round(float(portfolio.get("cash_pln", 0.0)) - float(amount_pln), 2)
    portfolio.setdefault("executed_orders", []).append({
        "date": (today or date.today()).isoformat(),
        "orders": [{"ticker": ticker, "units": float(units), "amount_pln": round(float(amount_pln), 2), "type": "akcje"}],
    })
    return portfolio
