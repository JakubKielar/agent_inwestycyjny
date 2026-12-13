"""Raport: konsola (rich) oraz samodzielny plik HTML, czytelny też na telefonie."""

from __future__ import annotations

import html
import json
from dataclasses import dataclass, field
from datetime import date, datetime
from pathlib import Path
from typing import Any

from .crypto import CryptoPortfolio
from .facts import FactsReport, Indicator, fear_label
from .llm import GroupAssessment
from .market_data import MarketSnapshot
from .opportunities import CONSIDER, STRONG, Opportunity, OpportunityReport
from .performance import Performance
from .rebalance import CATEGORY_ICON, HOLD, MUST_BUY, SELL, WORTH_BUY, Plan
from .screener import OPPORTUNITY, StockIdea

DISCLAIMER = (
    "To narzędzie wspomaga decyzje, ale nie jest licencjonowanym doradztwem inwestycyjnym. "
    "Agent nie składa zleceń – każde zatwierdzasz ręcznie w aplikacji XTB. "
    "Statystyki historyczne opisują przeszłość i nie gwarantują przyszłych wyników."
)


@dataclass
class IkeStatus:
    year: int
    limit: float | None
    deposited: float
    planned_deposit: float
    today: date = field(default_factory=date.today)
    deposits_paused: bool = False

    @property
    def remaining(self) -> float | None:
        return None if self.limit is None else self.limit - self.deposited - self.planned_deposit

    @property
    def over_limit(self) -> bool:
        return self.remaining is not None and self.remaining < -0.005

    @property
    def days_left(self) -> int:
        return (date(self.year, 12, 31) - self.today).days

    def reminders(self) -> list[str]:
        rem = self.remaining
        if rem is None or rem < 1:
            return []
        if self.deposits_paused:
            if self.today.month != 12:
                return []
            return [
                f"Wpłaty wstrzymane: z limitu IKE {self.year} zostanie niewykorzystane {zl(rem, 0)}. Nie tracisz przez to "
                "pieniędzy – tylko możliwość wpłaty tej kwoty za ten rok na konto, na którym zyski są zwolnione z podatku Belki. Nie wpłacaj kosztem poduszki finansowej."
            ]
        if self.today.month == 12:
            return [
                f"Do końca roku zostało {self.days_left} dni, a w limicie IKE {self.year} zostało {zl(rem, 0)}. "
                "Niewykorzystany limit przepada (nie przechodzi na następny rok). Liczy się data wpływu na rachunek "
                "IKE, więc przelew zrób z kilkudniowym zapasem. Wpłacaj tylko pieniądze ponad poduszkę finansową."
            ]
        months_left = 12 - self.today.month + 1
        return [f"Aby wykorzystać cały limit IKE {self.year}, wpłacaj ok. {zl(rem / months_left, 0)} miesięcznie "
                f"(zostało {zl(rem, 0)} na {months_left} mies.)."]


@dataclass
class Report:
    plan: Plan
    snapshot: MarketSnapshot
    assessments: dict[str, GroupAssessment]
    ideas: list[StockIdea]
    ike: IkeStatus
    generated: datetime = field(default_factory=datetime.now)
    llm_used: bool = False
    facts: FactsReport | None = None
    performance: Performance | None = None
    crypto: CryptoPortfolio | None = None
    opportunities: OpportunityReport | None = None


def zl(v: float | None, dec: int = 2) -> str:
    if v is None:
        return "–"
    s = f"{v:,.{dec}f}".replace(",", " ").replace(".", ",")
    return f"{s} zł"


def pct(v: float | None, dec: int = 1) -> str:
    return "–" if v is None else f"{v * 100:.{dec}f}%".replace(".", ",")


def spct(v: float | None, dec: int = 1) -> str:
    return "–" if v is None else f"{v * 100:+.{dec}f}%".replace(".", ",")


def num(v: float | None, dec: int = 2) -> str:
    return "–" if v is None else f"{v:,.{dec}f}".replace(",", " ").replace(".", ",")


SENT = {-2: "bardzo negatywny", -1: "negatywny", 0: "neutralny", 1: "pozytywny", 2: "bardzo pozytywny"}


def fear_text(score: float | None) -> str:
    return "brak danych" if score is None else f"{score:.0f}/100 – {fear_label(score)}"


# ------------------------------------------------------------------ konsola

def print_console(rep: Report) -> None:
    from rich.console import Console
    from rich.markup import escape
    from rich.panel import Panel
    from rich.table import Table

    c = Console()
    p = rep.plan
    c.rule(f"[bold]Agent IKE – {rep.generated:%d.%m.%Y %H:%M}")

    if rep.ike.over_limit:
        c.print(Panel(f"Ta wpłata przekracza roczny limit IKE ({zl(rep.ike.limit)}). Zmniejsz ją o "
                      f"{zl(-rep.ike.remaining)}.", style="bold red"))
    for r in rep.ike.reminders():
        c.print(Panel(escape(r), style="yellow", title="Limit IKE"))

    t = Table(title="CO KUPIĆ W XTB (Zlecenie Market, pole „Wartość” w PLN)", header_style="bold")
    t.add_column("Fundusz w XTB")
    t.add_column("Ticker")
    t.add_column("Wpisz kwotę", justify="right")
    t.add_column("≈ jednostek", justify="right")
    for o in p.orders:
        t.add_row(o.xtb_name, o.ticker, zl(o.amount_pln, 0), num(o.est_units, 4))
    if not p.orders:
        t.add_row("—", "", "brak zakupów", "")
    c.print(t)
    for o in p.sell_orders:
        c.print(f"[blue]🔵 Opcjonalnie sprzedaj {o.xtb_name} za ok. {zl(o.amount_pln, 0)} (≈ {num(o.est_units, 4)} j.)")
    c.print(f"Zostanie na koncie: {zl(p.leftover_pln)}. Kurs EUR/PLN: {num(p.eurpln_mid, 4)} "
            f"(zakup z marżą ≈ {num(p.eurpln_buy, 4)}). Koszt przewalutowania ≈ {zl(p.fx_cost_pln)}.")
    for n in p.notes:
        c.print(f"• {escape(n)}")

    t2 = Table(title="Stan portfela vs plan", header_style="bold")
    for col in ("", "#", "Fundusz", "Wartość", "Teraz", "Cel", "Po zakupie", "Decyzja"):
        t2.add_column(col)
    for v in p.positions:
        t2.add_row(v.icon, str(v.priority or ""), v.etf.xtb_name, zl(v.value_pln, 0), pct(v.weight_now),
                   pct(v.etf.target, 0), pct(v.weight_after_buy), v.category)
    c.print(t2)
    c.print("[dim]# = kolejność pilności dokupienia (1 = najbardziej odstaje od planu względem swojej wagi).")
    for v in p.positions:
        c.print(f"{v.icon} [bold]{escape(v.etf.xtb_name)}[/bold]: " + escape(" ".join(v.reasons)))
        for w in v.warnings:
            c.print(f"   [yellow]{escape(w)}")
    if rep.snapshot.stocks:
        c.print("[bold]Spółki w IKE:[/bold] " + ", ".join(
            f"{s.ticker} {num(s.units, 4)} szt. ≈ {zl(s.value_pln, 0)}" for s in rep.snapshot.stocks.values()))

    perf = rep.performance
    if perf:
        c.rule("Wyniki")
        c.print(f"Wartość IKE: [bold]{zl(perf.value_pln, 0)}[/bold] · wpłaty: {zl(perf.deposits_pln, 0)} · "
                f"zysk: [bold]{zl(perf.profit_pln, 0)}[/bold] ({spct(perf.profit_pct)})"
                + (f" · roczna stopa zwrotu (XIRR): [bold]{spct(perf.xirr)}[/bold]" if perf.xirr is not None else ""))
        if perf.xirr_note:
            c.print(f"[dim]{escape(perf.xirr_note)}")

    f = rep.facts
    if f:
        c.rule("Barometr strachu (fakty i statystyki historyczne)")
        for title, score, items in (("AKCJE", f.stock_fear, f.stocks), ("BITCOIN", f.btc_fear, f.btc)):
            if not items:
                continue
            c.print(f"[bold]{title}: {fear_text(score)}[/bold]")
            for i in items:
                c.print(f" • [bold]{escape(i.name)}[/bold] = {escape(i.value_text)} "
                        f"(wyżej niż w {num(i.percentile, 0)}% historii od {i.since}). {escape(i.verdict())}")
        for w in f.warnings:
            c.print(f"[yellow]⚠ {escape(w)}")

    if rep.opportunities:
        print_opportunities(rep.opportunities, c)
    if rep.crypto:
        print_crypto(rep.crypto, c, rep.performance.value_pln if rep.performance else None)

    if rep.snapshot.macro:
        c.rule("Otoczenie rynkowe")
        for m in rep.snapshot.macro.values():
            extra = f" ({m['regime']})" if "regime" in m else ""
            c.print(f"• {m['label']}: {m['value']}{extra}")
    for a in rep.assessments.values():
        if a.rated:
            c.print(f"[bold]{escape(a.label)}[/bold] – sentyment {SENT.get(a.sentiment, a.sentiment)} "
                    f"({escape(a.method)}): {escape(a.summary)}")
        elif a.group == "macro" and a.headlines:
            c.print("[bold]Oficjalne komunikaty Fed/EBC:[/bold]")
            for h in a.headlines[:5]:
                c.print(f"  – {escape(h.title)} [dim]({escape(h.source)})")
    if rep.assessments and not rep.llm_used:
        c.print("[dim]Newsy z grup ETF są tylko listą nagłówków (bez klucza LLM nie są oceniane) – w raporcie HTML.")

    if rep.ideas:
        c.rule("Skaner spółek")
        for i in rep.ideas:
            line = f"{i.ticker} ({i.name}) – {i.score}/100 – {i.verdict}"
            if i.verdict == OPPORTUNITY and i.position_pln:
                line += f" | pozycja max {zl(i.position_pln, 0)} ({pct(i.position_pct)}) | stop {num(i.stop_price)} {i.currency}"
            c.print(escape(line))

    lim = rep.ike
    if lim.limit:
        c.print(f"\nLimit IKE {lim.year}: wpłacono {zl(lim.deposited)} + ta wpłata {zl(lim.planned_deposit)}, "
                f"pozostało {zl(lim.remaining)} z {zl(lim.limit)}.")
    for w in rep.snapshot.warnings:
        c.print(f"[yellow]⚠ {escape(w)}")
    c.print(f"[dim]{DISCLAIMER}")


OPP_STYLE = {STRONG: "bold green", CONSIDER: "yellow"}


def print_opportunities(opps: OpportunityReport, c: Any, limit: int = 6) -> None:
    from rich.markup import escape
    from rich.table import Table

    c.rule("Okazje (ranking na tle własnej historii – sito, nie prognoza)")
    for title, items in (("IKE (XTB)", opps.ike), ("Krypto (Bybit, poza IKE)", opps.crypto)):
        if not items:
            continue
        t = Table(title=title, header_style="bold")
        for col in ("Wynik", "Ocena", "Instrument", "Rodzaj", "Pod szczytem", "Trend"):
            t.add_column(col)
        for o in items[:limit]:
            style = OPP_STYLE.get(o.verdict, "dim")
            t.add_row(str(o.score), f"[{style}]{o.verdict}", f"{o.ticker} {o.name if o.name != o.ticker else ''}",
                      o.kind, f"{o.drawdown_pct:.1f}%".replace(".", ","), o.trend)
        c.print(t)
    for o in opps.top[:4]:
        c.print(f"[bold]{escape(o.ticker)}[/bold] ({escape(o.verdict.lower())}): " + escape(" ".join(o.reasons)))
        for r in o.risks:
            c.print(f"   [yellow]⚠ {escape(r)}")
    if not opps.top:
        c.print("Dziś nic nie wyróżnia się statystycznie – trzymaj się planu (rebalans).")
    c.print("[dim]Kolejność działań: 1) plan IKE (rebalans), 2) satelity spoza planu maks. 5% portfela, "
            "3) krypto tylko z pieniędzy, które możesz stracić.")


def print_crypto(cp: CryptoPortfolio, c: Any, ike_value: float | None = None) -> None:
    from rich.markup import escape
    from rich.table import Table

    c.rule(f"Portfel krypto ({escape(cp.source)})")
    t = Table(header_style="bold")
    for col in ("Moneta", "Ilość", "Wartość", "Udział", "Pod szczytem", "Mayer", "30 dni"):
        t.add_column(col, justify="right")
    for h in cp.holdings:
        t.add_row(h.coin, num(h.amount, 6), zl(cp.value_pln(h), 0), pct(cp.share(h)),
                  "–" if h.drawdown_pct is None else f"{h.drawdown_pct:.0f}%",
                  num(h.mayer), "–" if h.ret_30d_pct is None else f"{h.ret_30d_pct:+.0f}%")
    c.print(t)
    line = f"Razem: [bold]{zl(cp.total_pln, 0)}[/bold] (≈ {num(cp.total_usd, 0)} USD)"
    if cp.profit_pln is not None:
        line += f" · wpłacone {zl(cp.invested_pln, 0)} · wynik {zl(cp.profit_pln, 0)}"
    if ike_value and cp.total_pln:
        line += f" · krypto to {pct(cp.total_pln / (cp.total_pln + ike_value))} Twojego majątku (IKE + krypto)"
    c.print(line)
    for n in cp.notes:
        c.print(f"[yellow]⚠ {escape(n)}")


# ---------------------------------------------------------------------- HTML

CSS = """
:root{--bg:#f6f5f1;--card:#fff;--ink:#1c1c1a;--mute:#6b6a64;--line:#e4e2da;--accent:#2f6b4f;
--red:#c2412d;--green:#2f8a4f;--yellow:#b8860b;--blue:#2c5d9e;--bar:#d9d6cb;--hl:#fbf3d9}
@media (prefers-color-scheme:dark){:root{--bg:#141413;--card:#1e1e1c;--ink:#ecebe6;--mute:#9a988f;
--line:#33322f;--accent:#7cc39b;--bar:#3a3935;--hl:#3a3420}}
*{box-sizing:border-box}body{margin:0;background:var(--bg);color:var(--ink);
font:15px/1.5 -apple-system,BlinkMacSystemFont,"Segoe UI",Inter,Roboto,sans-serif}
main{max-width:920px;margin:0 auto;padding:24px 16px 60px}
h1{font-size:26px;margin:0 0 4px}h2{font-size:18px;margin:32px 0 10px}h3{font-size:15px;margin:14px 0 4px}
.sub{color:var(--mute);font-size:13px}
.card{background:var(--card);border:1px solid var(--line);border-radius:14px;padding:16px;margin:12px 0}
.hero{border:2px solid var(--accent)}
table{width:100%;border-collapse:collapse;font-variant-numeric:tabular-nums}
th,td{text-align:left;padding:8px 6px;border-bottom:1px solid var(--line);vertical-align:top}
th{font-size:12px;color:var(--mute);font-weight:600;text-transform:uppercase;letter-spacing:.03em}
td.r,th.r{text-align:right;white-space:nowrap}.big{font-size:20px;font-weight:700}
tr.hl td{background:var(--hl);font-weight:600}
.pill{display:inline-block;padding:2px 8px;border-radius:99px;font-size:12px;font-weight:600;color:#fff}
.c0{background:var(--red)}.c1{background:var(--green)}.c2{background:var(--yellow)}.c3{background:var(--blue)}
.bar{position:relative;height:10px;background:var(--bar);border-radius:6px;margin-top:6px}
.bar i{position:absolute;left:0;top:0;bottom:0;background:var(--accent);border-radius:6px}
.bar b{position:absolute;top:-4px;bottom:-4px;width:2px;background:var(--ink)}
.grid{display:grid;grid-template-columns:repeat(auto-fit,minmax(200px,1fr));gap:10px}
.kpi{font-size:22px;font-weight:700}.mute{color:var(--mute)}.warn{color:var(--yellow)}
ul{margin:6px 0;padding-left:18px}.scroll{overflow-x:auto}
footer{margin-top:40px;color:var(--mute);font-size:12px}
"""

CAT_CLASS = {MUST_BUY: "c0", WORTH_BUY: "c1", HOLD: "c2", SELL: "c3"}


def _e(s: Any) -> str:
    return html.escape(str(s))


def _indicator_html(i: Indicator) -> str:
    rows = "".join(
        f"<tr class='{'hl' if b.current else ''}'><td>{_e(b.label)}{' ← teraz' if b.current else ''}</td>"
        f"<td class='r'>{b.n}</td><td class='r'>{pct(b.pct_positive, 0)}</td><td class='r'>{spct(b.median)}</td>"
        f"<td class='r'>{spct(b.worst)}</td></tr>"
        for b in i.buckets
    )
    if i.baseline:
        b = i.baseline
        rows += (f"<tr><td class='mute'>wszystkie okresy</td><td class='r mute'>{b.n}</td>"
                 f"<td class='r mute'>{pct(b.pct_positive, 0)}</td><td class='r mute'>{spct(b.median)}</td>"
                 f"<td class='r mute'>{spct(b.worst)}</td></tr>")
    return (
        f"<h3>{_e(i.name)}: {_e(i.value_text)} <span class='mute'>· wyżej niż w {num(i.percentile, 0)}% "
        f"historii od {_e(i.since)}</span></h3><div class='mute' style='font-size:13px'>{_e(i.explanation)} "
        f"Źródło: {_e(i.source)}.</div><p>{_e(i.verdict())}</p>"
        f"<details><summary class='mute'>Tabela: {_e(i.asset)} po {_e(i.horizon)} wg poziomu wskaźnika</summary>"
        f"<div class='scroll'><table><tr><th>Poziom</th><th class='r'>n ({_e(i.sample)})</th><th class='r'>na plusie</th>"
        f"<th class='r'>mediana</th><th class='r'>najgorzej</th></tr>{rows}</table></div></details>"
    )


OPP_CLASS = {STRONG: "c1", CONSIDER: "c2"}


def _opp_card(o: Opportunity) -> str:
    pill = f"<span class='pill {OPP_CLASS.get(o.verdict, 'c3')}'>{_e(o.verdict)}</span>"
    parts = ", ".join(f"{k} {v}" for k, v in o.parts.items())
    return (f"<div class='card'><div style='display:flex;justify-content:space-between;gap:8px;flex-wrap:wrap'>"
            f"<div><b>{_e(o.ticker)}</b> {_e(o.name if o.name != o.ticker else '')} <span class='mute'>· {_e(o.kind)} · "
            f"{_e(o.venue)}</span></div>{pill}</div>"
            f"<div class='mute'>Wynik <b>{o.score}/100</b> ({_e(parts)}) · {num(o.drawdown_pct, 1)}% pod szczytem · "
            f"trend {_e(o.trend)}</div><ul>" + "".join(f"<li>{_e(r)}</li>" for r in o.reasons) +
            "".join(f"<li class='warn'>{_e(r)}</li>" for r in o.risks) + "</ul></div>")


def _opportunities_html(opps: OpportunityReport) -> str:
    out = ["<h2>Okazje – ranking na tle własnej historii</h2><p class='mute'>Wynik 0–100: przecena (35) + co "
           "historycznie działo się po podobnej przecenie (30) + trend (15) + jakość/dywersyfikacja (20). To sito do "
           "dalszej analizy, nie prognoza. Kolejność: najpierw plan IKE, potem satelity (maks. 5%), krypto tylko z "
           "pieniędzy, które możesz stracić.</p>"]
    if not opps.top:
        out.append("<div class='card'>Dziś nic nie wyróżnia się statystycznie – trzymaj się planu.</div>")
    out += [_opp_card(o) for o in opps.top]
    rest = [o for o in opps.ike + opps.crypto if o.verdict not in (STRONG, CONSIDER)]
    if rest:
        out.append("<details><summary class='mute'>Pozostałe instrumenty (brak przewagi)</summary><div class='scroll'>"
                   "<table><tr><th>Instrument</th><th>Rodzaj</th><th class='r'>Wynik</th><th class='r'>Pod szczytem</th>"
                   "<th>Trend</th></tr>" + "".join(
                       f"<tr><td>{_e(o.ticker)} <span class='mute'>{_e(o.name if o.name != o.ticker else '')}</span></td>"
                       f"<td>{_e(o.kind)}</td><td class='r'>{o.score}</td><td class='r'>{num(o.drawdown_pct, 1)}%</td>"
                       f"<td>{_e(o.trend)}</td></tr>" for o in rest) + "</table></div></details>")
    return "".join(out)


def _crypto_html(cp: CryptoPortfolio, ike_value: float | None) -> str:
    rows = "".join(
        f"<tr><td><b>{_e(h.coin)}</b></td><td class='r'>{num(h.amount, 6)}</td><td class='r'>{zl(cp.value_pln(h), 0)}</td>"
        f"<td class='r'>{pct(cp.share(h))}</td><td class='r'>{'–' if h.drawdown_pct is None else f'{h.drawdown_pct:.0f}%'}</td>"
        f"<td class='r'>{num(h.mayer)}</td></tr>" for h in cp.holdings)
    extra = ""
    if cp.profit_pln is not None:
        extra += f" · wpłacone {zl(cp.invested_pln, 0)} · wynik <b>{zl(cp.profit_pln, 0)}</b>"
    if ike_value and cp.total_pln:
        extra += f" · {pct(cp.total_pln / (cp.total_pln + ike_value))} majątku (IKE + krypto)"
    notes = "".join(f"<p class='warn'>⚠ {_e(n)}</p>" for n in cp.notes)
    return (f"<h2>Portfel krypto <span class='mute' style='font-size:13px'>({_e(cp.source)}, poza IKE)</span></h2>"
            f"<div class='card'><div class='kpi'>{zl(cp.total_pln, 0)}</div><div class='mute'>≈ {num(cp.total_usd, 0)} USD"
            f"{extra}</div><div class='scroll'><table><tr><th>Moneta</th><th class='r'>Ilość</th><th class='r'>Wartość</th>"
            f"<th class='r'>Udział</th><th class='r'>Pod szczytem</th><th class='r'>Mayer</th></tr>{rows}</table></div>"
            f"{notes}</div>")


def render_html(rep: Report) -> str:
    p = rep.plan
    parts: list[str] = []
    a = parts.append
    a(f"<!doctype html><html lang='pl'><head><meta charset='utf-8'>"
      f"<meta name='viewport' content='width=device-width,initial-scale=1'>"
      f"<title>Raport IKE {rep.generated:%d.%m.%Y}</title><style>{CSS}</style></head><body><main>")
    a(f"<h1>Raport IKE</h1><div class='sub'>{rep.generated:%d.%m.%Y, %H:%M} · kurs EUR/PLN "
      f"{num(p.eurpln_mid, 4)} ({_e(rep.snapshot.eurpln_source)})</div>")

    if rep.ike.over_limit:
        a(f"<div class='card' style='border-color:var(--red)'><b>Uwaga:</b> ta wpłata przekracza limit IKE na "
          f"{rep.ike.year} r. o {zl(-rep.ike.remaining)}.</div>")
    for r in rep.ike.reminders():
        a(f"<div class='card' style='border-color:var(--yellow)'><b>Limit IKE:</b> {_e(r)}</div>")

    # --- co zrobić
    a("<div class='card hero'><h2 style='margin-top:0'>Co zrobić teraz w XTB</h2>")
    if p.deposit_pln:
        a(f"<p>1. Wpłać <b>{zl(p.deposit_pln)}</b> na IKE.</p>")
    a("<p>Dla każdego funduszu: wyszukaj go → <b>Zlecenie Market</b> → pole <b>„Wartość”</b> → wpisz kwotę w PLN → "
      "<b>Buy</b>.</p><div class='scroll'><table><tr><th>Fundusz w XTB</th><th>Ticker</th>"
      "<th class='r'>Wpisz</th><th class='r'>≈ jednostek</th></tr>")
    for o in p.orders:
        a(f"<tr><td>{_e(o.xtb_name)}</td><td class='mute'>{_e(o.ticker)}</td>"
          f"<td class='r big'>{zl(o.amount_pln, 0)}</td><td class='r'>{num(o.est_units, 4)}</td></tr>")
    if not p.orders:
        a("<tr><td colspan='4'>Brak zakupów w tym momencie.</td></tr>")
    a("</table></div>")
    for o in p.sell_orders:
        a(f"<p><span class='pill c3'>opcjonalnie</span> Sprzedaj <b>{_e(o.xtb_name)}</b> za ok. "
          f"<b>{zl(o.amount_pln, 0)}</b> (≈ {num(o.est_units, 4)} j.).</p>")
    a(f"<p class='mute'>Na koncie zostanie {zl(p.leftover_pln)}. Koszt przewalutowania tej transzy ≈ "
      f"{zl(p.fx_cost_pln)}.</p>")
    for n in p.notes:
        a(f"<p>• {_e(n)}</p>")
    a("</div>")

    # --- KPI
    perf = rep.performance
    a("<div class='grid'>")
    a(f"<div class='card'><div class='mute'>IKE po wpłacie</div><div class='kpi'>{zl(p.portfolio_total_pln, 0)}</div>"
      + (f"<div class='mute'>w tym spółki {zl(p.stocks_value_pln, 0)}</div>" if p.stocks_value_pln else "") + "</div>")
    if perf:
        a(f"<div class='card'><div class='mute'>Zysk vs wpłaty</div><div class='kpi'>{zl(perf.profit_pln, 0)}</div>"
          f"<div class='mute'>{spct(perf.profit_pct)}"
          + (f" · XIRR {spct(perf.xirr)}/rok" if perf.xirr is not None else "") + "</div></div>")
    if rep.ike.limit:
        a(f"<div class='card'><div class='mute'>Limit IKE {rep.ike.year} – zostało</div>"
          f"<div class='kpi'>{zl(rep.ike.remaining, 0)}</div><div class='mute'>z {zl(rep.ike.limit, 0)}</div></div>")
    if rep.facts:
        a(f"<div class='card'><div class='mute'>Barometr strachu – akcje</div><div class='kpi'>"
          f"{num(rep.facts.stock_fear, 0)}/100</div><div class='mute'>{_e(fear_label(rep.facts.stock_fear))}</div></div>")
    a("</div>")
    if perf and perf.xirr_note:
        a(f"<p class='mute'>{_e(perf.xirr_note)}</p>")

    # --- pozycje
    a("<h2>Twoje fundusze vs plan</h2>")
    for v in p.positions:
        t = v.technicals
        scale = max(v.etf.target, v.weight_now, v.weight_after_buy, 0.01)
        a("<div class='card'>")
        prio = f" <span class='mute'>· priorytet #{v.priority}</span>" if v.priority else ""
        a(f"<div style='display:flex;justify-content:space-between;gap:8px;flex-wrap:wrap'>"
          f"<div><b>{_e(v.etf.xtb_name)}</b> <span class='mute'>{_e(v.etf.ticker)}</span>{prio}</div>"
          f"<span class='pill {CAT_CLASS[v.category]}'>{CATEGORY_ICON[v.category]} {_e(v.category)}</span></div>")
        a(f"<div class='mute'>Wartość {zl(v.value_pln, 0)} · teraz {pct(v.weight_now)} · cel {pct(v.etf.target, 0)} "
          f"· po zakupie {pct(v.weight_after_buy)}" + (f" · <b>kup za {zl(v.buy_pln, 0)}</b>" if v.buy_pln else "") + "</div>")
        a(f"<div class='bar'><i style='width:{v.weight_after_buy / scale * 100:.1f}%'></i>"
          f"<b style='left:{v.etf.target / scale * 100:.1f}%'></b></div>")
        a("<ul>" + "".join(f"<li>{_e(r)}</li>" for r in v.reasons) +
          "".join(f"<li class='warn'>{_e(w)}</li>" for w in v.warnings) + "</ul>")
        if t.sma200 or t.rsi14:
            a(f"<div class='mute' style='font-size:13px'>Cena {num(t.price, 3)} € · SMA50 {num(t.sma50)} · "
              f"SMA200 {num(t.sma200)} · RSI {num(t.rsi14, 0)} · 12 mies. {num(t.ret_12m_pct, 1)}% · "
              f"zmienność {num(t.vol_annual_pct, 1)}%</div>")
        a("</div>")
    if rep.snapshot.stocks:
        a("<div class='card'><b>Spółki w IKE (satelity)</b><table>" + "".join(
            f"<tr><td>{_e(s.ticker)}</td><td class='r'>{num(s.units, 4)} szt.</td>"
            f"<td class='r'>{num(s.price)} {_e(s.currency)}</td><td class='r'><b>{zl(s.value_pln, 0)}</b></td></tr>"
            for s in rep.snapshot.stocks.values()) + "</table></div>")

    # --- barometr
    f = rep.facts
    if f:
        a("<h2>Barometr strachu – fakty, nie opinie</h2>")
        a("<p class='mute'>Dla każdego wskaźnika: jak często i o ile rynek rósł w kolejnych 12 miesiącach, gdy wskaźnik "
          "był na takim poziomie jak dziś. Okna 12-miesięczne nakładają się, więc niezależnych epizodów skrajnego "
          "strachu jest mniej niż „n”.</p>")
        for title, score, items in (("Akcje", f.stock_fear, f.stocks), ("Bitcoin", f.btc_fear, f.btc)):
            if items:
                a(f"<div class='card'><h2 style='margin-top:0'>{title}: {_e(fear_text(score))}</h2>")
                a("".join(_indicator_html(i) for i in items))
                a("</div>")
        if f.warnings:
            a("<div class='card'>" + "".join(f"<p class='warn'>⚠ {_e(w)}</p>" for w in f.warnings) + "</div>")

    # --- okazje
    if rep.opportunities:
        a(_opportunities_html(rep.opportunities))
    if rep.crypto:
        a(_crypto_html(rep.crypto, rep.performance.value_pln if rep.performance else None))

    # --- otoczenie
    a("<h2>Otoczenie rynkowe</h2>")
    if rep.snapshot.macro:
        a("<div class='card'><table>")
        for m in rep.snapshot.macro.values():
            ch = f" ({'+' if (m.get('change_1m') or 0) >= 0 else ''}{m['change_1m']} m/m)" if m.get("change_1m") is not None else ""
            reg = f" – {_e(m['regime'])}" if m.get("regime") else ""
            a(f"<tr><td>{_e(m['label'])}</td><td class='r'><b>{_e(m['value'])}</b>{ch}{reg}</td></tr>")
        a("</table></div>")
    for g in rep.assessments.values():
        head = (f" <span class='mute'>· sentyment {SENT.get(g.sentiment, g.sentiment)}"
                + (f" · szum {g.noise_share:.0%}" if g.noise_share is not None else "") + f" · {_e(g.method)}</span>"
                if g.rated else " <span class='mute'>· nagłówki bez oceny</span>")
        a(f"<div class='card'><b>{_e(g.label)}</b>{head}")
        if g.rated:
            a(f"<p>{_e(g.summary)}</p>")
        if g.key_items:
            a("<ul>" + "".join(
                f"<li><b>{_e(k.get('impact', ''))}</b>: {_e(k.get('title', ''))} – {_e(k.get('why_it_matters', ''))}</li>"
                for k in g.key_items) + "</ul>")
        if g.structural_risk:
            a(f"<p class='warn'>⚠️ {_e(g.structural_risk_note)}</p>")
        if g.headlines:
            a("<details><summary class='mute'>Nagłówki</summary><ul>" + "".join(
                f"<li><a href='{_e(h.url)}' target='_blank' rel='noopener'>{_e(h.title)}</a> "
                f"<span class='mute'>{_e(h.source)}</span></li>" for h in g.headlines[:10]) + "</ul></details>")
        a("</div>")

    # --- screener
    if rep.ideas:
        a("<h2>Skaner spółek (satelity, max 5% portfela)</h2>")
        for i in rep.ideas:
            a("<div class='card'>")
            a(f"<b>{_e(i.ticker)}</b> {_e(i.name)} <span class='mute'>· {i.score}/100 "
              f"({', '.join(f'{k} {v}' for k, v in i.breakdown.items())})</span> · <b>{_e(i.verdict)}</b>")
            if i.pros:
                a("<div>➕ " + "; ".join(_e(x) for x in i.pros) + "</div>")
            if i.cons:
                a("<div>➖ " + "; ".join(_e(x) for x in i.cons) + "</div>")
            if i.verdict == OPPORTUNITY and i.position_pln:
                a(f"<p><b>Maksymalna pozycja:</b> {zl(i.position_pln, 0)} ({pct(i.position_pct)} portfela)"
                  + (f", ≈ {num(i.est_units, 4)} szt." if i.est_units else "") +
                  f"<br><b>Stop / unieważnienie cenowe:</b> {num(i.stop_price)} {_e(i.currency)} "
                  f"(−{num(i.stop_dist_pct, 1)}%)" +
                  (f"<br><b>Próg alarmowy:</b> zamknięcie poniżej SMA200 ({num(i.alarm_price)} {_e(i.currency)})" if i.alarm_price else "") +
                  f"<br><b>Teza:</b> {_e(i.thesis)}<br><b>Unieważnienie fundamentalne:</b> {_e(i.invalidation)}</p>")
                if i.risks:
                    a("<div><b>Ryzyka:</b><ul>" + "".join(f"<li>{_e(r)}</li>" for r in i.risks) + "</ul></div>")
            a("</div>")

    if rep.snapshot.warnings:
        a("<div class='card'>" + "".join(f"<p class='warn'>⚠ {_e(w)}</p>" for w in rep.snapshot.warnings) + "</div>")
    a(f"<footer>{_e(DISCLAIMER)}</footer></main></body></html>")
    return "".join(parts)


def save(rep: Report, directory: Path) -> tuple[Path, Path]:
    stamp = rep.generated.strftime("%Y-%m-%d_%H%M")
    page = render_html(rep)
    html_path = directory / f"raport_{stamp}.html"
    html_path.write_text(page, encoding="utf-8")
    json_path = directory / f"raport_{stamp}.json"
    perf = rep.performance
    payload: dict[str, Any] = {
        "generated": rep.generated.isoformat(),
        "plan": rep.plan.to_dict(),
        "ike": {"year": rep.ike.year, "limit": rep.ike.limit, "deposited": rep.ike.deposited,
                "remaining": rep.ike.remaining},
        "performance": None if perf is None else {
            "value_pln": perf.value_pln, "deposits_pln": perf.deposits_pln, "profit_pln": perf.profit_pln,
            "xirr": perf.xirr},
        "facts": rep.facts.to_dict() if rep.facts else None,
        "opportunities": None if rep.opportunities is None else [
            {"ticker": o.ticker, "kind": o.kind, "score": o.score, "verdict": o.verdict, "parts": o.parts,
             "drawdown_pct": o.drawdown_pct} for o in rep.opportunities.ike + rep.opportunities.crypto],
        "crypto": None if rep.crypto is None else {
            "total_pln": rep.crypto.total_pln, "total_usd": rep.crypto.total_usd,
            "holdings": [{"coin": h.coin, "amount": h.amount, "price_usd": h.price_usd} for h in rep.crypto.holdings]},
        "macro": rep.snapshot.macro,
        "news": {g: {"summary": a.summary, "sentiment": a.sentiment if a.rated else None, "method": a.method,
                     "structural_risk": a.structural_risk} for g, a in rep.assessments.items()},
        "screener": [{"ticker": i.ticker, "score": i.score, "verdict": i.verdict,
                      "position_pln": i.position_pln, "stop": i.stop_price} for i in rep.ideas],
    }
    json_path.write_text(json.dumps(payload, indent=2, ensure_ascii=False, default=str), encoding="utf-8")
    (directory / "ostatni_raport.html").write_text(page, encoding="utf-8")
    return html_path, json_path
