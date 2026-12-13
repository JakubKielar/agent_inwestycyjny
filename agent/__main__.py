"""Wiersz poleceń agenta IKE.

Przykłady:
    python -m agent zakupy 2000            # co kupić za 2000 zł (zapisuje plan do zatwierdzenia)
    python -m agent zakupy                 # co kupić za same wolne środki (bez wpłaty)
    python -m agent pauza-wplat tak        # nie mam teraz pieniędzy na dopłaty (nie|tak)
    python -m agent zatwierdz              # po złożeniu zleceń w XTB: zapisz wpłatę i kupione jednostki
    python -m agent cofnij                 # cofnij ostatnią zmianę portfolio.json
    python -m agent raport --wplata 2000   # pełny raport w konsoli + HTML w folderze reports/
    python -m agent strach                 # barometr strachu: akcje + Bitcoin, ze statystykami
    python -m agent wyniki                 # zysk, XIRR, historia wartości
    python -m agent okazje                 # ranking okazji: ETF-y, spółki, krypto
    python -m agent krypto                 # portfel krypto (Bybit + wpisane ręcznie)
    python -m agent krypto-dodaj BTC 0.05  # moneta poza Bybit (np. portfel sprzętowy)
    python -m agent krypto-wplacone 5000   # ile PLN łącznie wpłaciłeś w krypto
    python -m agent stan                   # pokaż zapisany stan portfela
    python -m agent ustaw EUNL.DE 12.3456  # popraw liczbę jednostek ETF
    python -m agent gotowka 250.00         # popraw wolne środki
    python -m agent akcje MSFT 0.5         # ustaw liczbę akcji spółki
    python -m agent kup-akcje MSFT 0.5 900 # zapisz zakup spółki za 900 zł
    python -m agent wplata 1500 --data 2026-03-10 --tylko-historia   # dopisz dawną wpłatę
    python -m agent import-xtb wyciag.xlsx # wczytaj stan z wyciągu XTB
    python -m agent lego                   # zestawy LEGO: próg opłacalności i wynik na sprzedaż (11.2027)
    python -m agent import-lego Lego.xlsx  # wczytaj zestawy LEGO z Excela
"""

from __future__ import annotations

import argparse
import copy
import logging
import sys
import webbrowser
from datetime import date

from . import ledger
from . import performance as perf_mod
from . import report as rpt
from .config import load_config, load_portfolio, record_deposit, save_portfolio, undo_last_save
from .service import run

PLAN_MAX_AGE_DAYS = 3


def _setup_logging(verbose: bool) -> None:
    logging.basicConfig(level=logging.INFO if verbose else logging.ERROR, format="%(levelname)s %(name)s: %(message)s")
    if not verbose:  # yfinance bywa bardzo gadatliwy – błędy i tak trafiają do ostrzeżeń raportu
        logging.getLogger("yfinance").setLevel(logging.CRITICAL)


def _yes(prompt: str, default: bool = True) -> bool:
    raw = input(f"{prompt} [{'T/n' if default else 't/N'}]: ").strip().lower()
    return default if not raw else raw in ("t", "tak", "y", "yes")


def _ask_float(prompt: str, default: float) -> float:
    raw = input(f"{prompt} [Enter = {default}]: ").strip().replace(",", ".")
    return float(raw) if raw else default


def _save_plan(rep: rpt.Report) -> ledger.SavedPlan:
    saved = ledger.plan_from_report_plan(rep.plan)
    ledger.save_plan(saved)
    return saved


# ------------------------------------------------------------------ komendy

def cmd_raport(args: argparse.Namespace) -> int:
    cfg = load_config()
    portfolio = load_portfolio()
    rep = run(cfg, portfolio, args.wplata, offline=args.offline, with_news=not args.bez_newsow,
              with_screener=not args.bez_skanera, with_facts=not args.bez_faktow)
    rpt.print_console(rep)
    html_path, _ = rpt.save(rep, cfg.path("reports_dir"))
    if args.wplata > 0:
        _save_plan(rep)
        print("\nPlan zakupów zapisany. Po złożeniu zleceń w XTB uruchom: python -m agent zatwierdz")
    print(f"\nRaport HTML: {html_path}")
    if args.otworz:
        webbrowser.open(html_path.as_uri())
    return 0


def cmd_zakupy(args: argparse.Namespace) -> int:
    cfg = load_config()
    portfolio = load_portfolio()
    rep = run(cfg, portfolio, args.kwota, offline=args.offline, with_news=False, with_screener=False, with_facts=False,
              with_crypto=False)
    p = rep.plan
    if rep.ike.over_limit:
        print(f"UWAGA: przekroczysz limit IKE {rep.ike.year} o {rpt.zl(-rep.ike.remaining)}.")
    print(f"\nWpłata {rpt.zl(args.kwota)} + wolne środki {rpt.zl(p.cash_pln)}. W XTB: Zlecenie Market → „Wartość” (PLN):\n")
    for o in p.orders:
        print(f"  {o.xtb_name:<28} {o.ticker:<9} {rpt.zl(o.amount_pln, 0):>10}   (≈ {o.est_units:.4f} j.)")
    if not p.orders:
        print("  Brak zakupów.")
    for o in p.sell_orders:
        print(f"  [opcjonalnie] SPRZEDAJ {o.xtb_name} za ok. {rpt.zl(o.amount_pln, 0)}")
    print(f"\nZostanie na koncie: {rpt.zl(p.leftover_pln)}")
    for n in p.notes:
        print(f"• {n}")
    for r in rep.ike.reminders():
        print(f"• {r}")
    for w in rep.snapshot.warnings:
        print(f"⚠ {w}")
    _save_plan(rep)
    print("\nPlan zapisany. Po złożeniu zleceń w XTB uruchom: python -m agent zatwierdz")
    return 0


def cmd_zatwierdz(args: argparse.Namespace) -> int:
    """Human-in-the-loop: zapisuje wyłącznie to, co faktycznie zrobiłeś w XTB – według zapisanego planu."""
    portfolio = load_portfolio()
    plan = ledger.load_plan()
    if plan is None:
        raise RuntimeError("Brak zapisanego planu. Najpierw uruchom: python -m agent zakupy <kwota>")
    if ledger.is_confirmed(portfolio, plan.id):
        raise RuntimeError("Ostatni plan jest już zatwierdzony. Policz nowy (`zakupy`) albo cofnij zatwierdzenie (`cofnij`).")
    if args.kwota is not None and abs(args.kwota - plan.deposit_pln) > 0.005:
        raise RuntimeError(f"Zapisany plan zakłada wpłatę {rpt.zl(plan.deposit_pln)}, a podałeś {rpt.zl(args.kwota)}. "
                           f"Policz plan na nowo: python -m agent zakupy {args.kwota:g}")
    print(f"Plan z {plan.created_dt:%d.%m.%Y %H:%M} (wpłata {rpt.zl(plan.deposit_pln)}).")
    if plan.age_days() > PLAN_MAX_AGE_DAYS and not _yes(f"Plan ma ponad {PLAN_MAX_AGE_DAYS} dni. Mimo to zatwierdzić?", False):
        return 1

    deposit_made = plan.deposit_pln > 0 and _yes(f"Czy wpłata {rpt.zl(plan.deposit_pln)} dotarła na IKE?")
    print("Podaj, co FAKTYCZNIE kupiłeś (XTB → historia / otwarte pozycje).")
    executed: list[ledger.Execution] = []
    for o in plan.orders:
        if not _yes(f"Czy kupiłeś {o.xtb_name} za {rpt.zl(o.amount_pln, 0)}?"):
            continue
        units = _ask_float(f"  Kupione jednostki {o.ticker}", o.est_units)
        spent = _ask_float("  Wydana kwota w PLN", o.amount_pln)
        executed.append(ledger.Execution(o.ticker, units, spent))
    if not executed and not deposit_made:
        print("Nic do zapisania.")
        return 0
    expected = float(portfolio.get("cash_pln", 0.0)) + (plan.deposit_pln if deposit_made else 0.0) \
        - sum(e.amount_pln for e in executed)
    raw = input(f"Wolne środki w XTB teraz [Enter = {expected:.2f}]: ").strip().replace(",", ".")
    ledger.apply_confirmation(portfolio, plan, executed, deposit_made, float(raw) if raw else None)
    save_portfolio(portfolio)
    print("Zapisano portfolio.json. Jeśli coś się nie zgadza: python -m agent cofnij")
    return 0


def cmd_pauza(args: argparse.Namespace) -> int:
    portfolio = load_portfolio()
    portfolio["deposits_paused"] = args.stan == "tak"
    save_portfolio(portfolio)
    print("Wpłaty wstrzymane – agent nie będzie namawiał do dopłat." if args.stan == "tak"
          else "Wpłaty wznowione – agent znów przypomina o limicie IKE.")
    return 0


def cmd_cofnij(_: argparse.Namespace) -> int:
    restored = undo_last_save()
    p = load_portfolio()
    print(f"Przywrócono stan z kopii {restored.name}: wolne środki {rpt.zl(p.get('cash_pln'))}, "
          f"wpłat zapisanych: {len(p.get('deposits', []))}.")
    return 0


def cmd_stan(_: argparse.Namespace) -> int:
    portfolio = load_portfolio()
    print(f"Stan z {portfolio.get('updated')}: wolne środki {rpt.zl(portfolio.get('cash_pln'))}")
    for t, p in portfolio["positions"].items():
        print(f"  {t:<9} {p['units']:>12.4f} j.")
    for t, s in portfolio.get("stocks", {}).items():
        print(f"  {t:<9} {s['units']:>12.4f} szt. (spółka)")
    return 0


def cmd_ustaw(args: argparse.Namespace) -> int:
    portfolio = load_portfolio()
    portfolio["positions"].setdefault(args.ticker, {"units": 0.0})["units"] = args.jednostki
    save_portfolio(portfolio)
    print(f"{args.ticker}: {args.jednostki} j.")
    return 0


def cmd_gotowka(args: argparse.Namespace) -> int:
    portfolio = load_portfolio()
    portfolio["cash_pln"] = args.kwota
    save_portfolio(portfolio)
    print(f"Wolne środki: {rpt.zl(args.kwota)}")
    return 0


def cmd_akcje(args: argparse.Namespace) -> int:
    portfolio = load_portfolio()
    if args.jednostki <= 0:
        portfolio.get("stocks", {}).pop(args.ticker, None)
        print(f"Usunięto {args.ticker} z portfela.")
    else:
        st = portfolio.setdefault("stocks", {}).setdefault(args.ticker, {})
        st["units"] = args.jednostki
        if args.waluta:
            st["currency"] = args.waluta
        print(f"{args.ticker}: {args.jednostki} szt.")
    save_portfolio(portfolio)
    return 0


def cmd_kup_akcje(args: argparse.Namespace) -> int:
    portfolio = load_portfolio()
    ledger.record_stock_buy(portfolio, args.ticker, args.jednostki, args.kwota, args.waluta)
    save_portfolio(portfolio)
    print(f"Zapisano zakup {args.jednostki} szt. {args.ticker} za {rpt.zl(args.kwota)}. "
          f"Wolne środki: {rpt.zl(portfolio['cash_pln'])}.")
    return 0


def cmd_wplata(args: argparse.Namespace) -> int:
    portfolio = load_portfolio()
    when = date.fromisoformat(args.data) if args.data else date.today()
    cash_before = portfolio.get("cash_pln", 0.0)
    record_deposit(portfolio, args.kwota, args.opis or "wpłata dopisana ręcznie", when=when)
    if args.tylko_historia:
        portfolio["cash_pln"] = cash_before
    save_portfolio(portfolio)
    print(f"Dopisano wpłatę {rpt.zl(args.kwota)} z {when:%d.%m.%Y}"
          + (" (bez zmiany wolnych środków)." if args.tylko_historia else "."))
    return 0


def cmd_import_xtb(args: argparse.Namespace) -> int:
    from .xtb_import import apply_import, parse_xlsx

    cfg = load_config()
    res = parse_xlsx(args.plik)
    etfs, stocks = res.split(cfg)
    print(f"Arkusze: {', '.join(res.sheets)}")
    print("ETF-y:", etfs or "brak")
    print("Spółki:", stocks or "brak")
    print(f"Wpłaty: {len(res.deposits)} (suma {rpt.zl(sum(d['amount_pln'] for d in res.deposits))})")
    print(f"Wolne środki: {rpt.zl(res.free_cash)}")
    for n in res.notes:
        print(f"• {n}")
    portfolio = load_portfolio()
    preview = apply_import(copy.deepcopy(portfolio), cfg, res, deposits=args.wplaty)
    if not preview:
        print("Brak zmian względem portfolio.json.")
        return 0
    print("\nZmiany:\n  " + "\n  ".join(preview))
    if not _yes("Zapisać te zmiany?", False):
        return 1
    apply_import(portfolio, cfg, res, deposits=args.wplaty)
    save_portfolio(portfolio)
    print("Zapisano. Cofnięcie: python -m agent cofnij")
    return 0


def cmd_strach(args: argparse.Namespace) -> int:
    from rich.console import Console
    from rich.markup import escape

    from .facts import build_facts

    f = build_facts(load_config(), offline=args.offline)
    c = Console()
    for title, score, items in (("AKCJE", f.stock_fear, f.stocks), ("BITCOIN", f.btc_fear, f.btc)):
        c.rule(f"{title}: {rpt.fear_text(score)}")
        for i in items:
            c.print(f"[bold]{escape(i.name)}[/bold] = {escape(i.value_text)} "
                    f"(wyżej niż w {rpt.num(i.percentile, 0)}% historii od {i.since})")
            c.print(f"  {escape(i.verdict())}")
    for w in f.warnings:
        c.print(f"[yellow]⚠ {escape(w)}")
    c.print("[dim]Okna 12-miesięczne nakładają się – niezależnych epizodów jest mniej niż „n”. "
            "Statystyki opisują przeszłość, nie gwarantują przyszłości.")
    return 0


def cmd_okazje(args: argparse.Namespace) -> int:
    from rich.console import Console

    cfg = load_config()
    rep = run(cfg, load_portfolio(), 0.0, offline=args.offline, with_news=False, with_screener=True,
              with_facts=False, record=False)
    if rep.opportunities:
        rpt.print_opportunities(rep.opportunities, Console(), limit=args.ile)
    return 0


def cmd_krypto(args: argparse.Namespace) -> int:
    from rich.console import Console

    from .crypto import load_crypto
    from .market_data import MarketData

    cfg = load_config()
    portfolio = load_portfolio()
    market = MarketData(cfg, offline=args.offline)
    eurpln, _ = market.eurpln(portfolio.get("last_eurpln_mid"))
    cp = load_crypto(cfg, portfolio, market, eurpln, offline=args.offline)
    if cp is None:
        print("Brak portfela krypto. Dodaj klucze Bybit do .env (README: „Krypto z Bybit”) "
              "albo wpisz monety ręcznie: python -m agent krypto-dodaj BTC 0.05")
        return 0
    rpt.print_crypto(cp, Console())
    return 0


def cmd_krypto_dodaj(args: argparse.Namespace) -> int:
    portfolio = load_portfolio()
    manual = portfolio.setdefault("crypto", {}).setdefault("manual", {})
    coin = args.moneta.upper()
    if args.ilosc <= 0:
        manual.pop(coin, None)
        print(f"Usunięto {coin} z monet wpisanych ręcznie.")
    else:
        manual[coin] = args.ilosc
        print(f"{coin}: {args.ilosc} (poza Bybit, wpisane ręcznie).")
    save_portfolio(portfolio)
    return 0


def cmd_krypto_wplacone(args: argparse.Namespace) -> int:
    portfolio = load_portfolio()
    portfolio.setdefault("crypto", {})["invested_pln"] = args.kwota
    save_portfolio(portfolio)
    print(f"Zapisano: w krypto wpłaciłeś łącznie {rpt.zl(args.kwota)} (do liczenia wyniku).")
    return 0


def cmd_lego(_: argparse.Namespace) -> int:
    from .lego import load_lego

    lp = load_lego(load_portfolio(), load_config())
    if lp is None:
        print("Brak zestawów LEGO. Wczytaj Excela: python -m agent import-lego Lego.xlsx")
        return 0
    s = lp.settings
    print(f"LEGO: {lp.units} szt. za {rpt.zl(lp.cost)} · plan sprzedaży {s.sell_target:%m.%Y} "
          f"(za {lp.days_left()} dni) · prowizja {s.fee_pct:.0%}, pakowanie {rpt.zl(s.packaging_pln)}/szt.\n")
    print(f"  {'zestaw':<7} {'szt':>3} {'śr. zakup':>11} {'katalog.':>11} {'próg':>11} {'zysk po kat.':>13} "
          f"{'Twoja cena':>11} {'zysk':>11}")
    for x in lp.sets:
        print(f"  {x.number:<7} {x.qty:>3} {rpt.zl(x.avg_cost):>11} {rpt.zl(x.retail_pln):>11} "
              f"{rpt.zl(x.breakeven(s)):>11} {rpt.zl(x.profit(x.retail_pln, s), 0):>13} "
              f"{rpt.zl(x.expected_pln):>11} {rpt.zl(x.profit(x.expected_pln, s), 0):>11}  {x.name}")
    for label, which in (("po cenie katalogowej", "retail"), ("po Twoich cenach", "expected")):
        net, prof, full = lp.total(which)
        if prof is not None:
            print(f"\nZysk netto {label}: {rpt.zl(prof, 0)} ({rpt.spct(prof / lp.cost)})"
                  + ("" if full else " – tylko zestawy z wpisaną ceną"))
    from .brickset import fetch_sets
    from .lego import eol_summary

    infos, bnotes = fetch_sets(load_config(), [x.number for x in lp.sets])
    if infos:
        print("\nWycofanie ze sklepu LEGO (Brickset):")
        for x in lp.sets:
            if i := infos.get(x.number):
                print(f"  {x.number:<7} {i.status_text()}")
    print()
    for n in bnotes + ([s] if (s := eol_summary(lp, infos)) else []) + lp.checklist():
        print(f"• {n}")
    return 0


def cmd_import_lego(args: argparse.Namespace) -> int:
    from .lego import load_lego, merge_import, parse_xlsx, save_sets

    imported, notes = parse_xlsx(args.plik)
    for n in notes:
        print(f"• {n}")
    if not imported:
        return 1
    portfolio = load_portfolio()
    lp = load_lego(portfolio)
    merged, changes = merge_import(lp.sets if lp else [], imported)
    if not changes:
        print("Excel zgadza się z zapisanymi zestawami.")
        return 0
    print("Zmiany:\n  " + "\n  ".join(changes))
    if not _yes("Zapisać te zmiany?", False):
        return 1
    save_sets(portfolio, merged)
    save_portfolio(portfolio)
    print("Zapisano. Cofnięcie: python -m agent cofnij")
    return 0


def cmd_wyniki(args: argparse.Namespace) -> int:
    cfg = load_config()
    portfolio = load_portfolio()
    rep = run(cfg, portfolio, 0.0, offline=args.offline, with_news=False, with_screener=False, with_facts=False,
              with_crypto=False)
    p = rep.performance
    print(f"Wartość IKE: {rpt.zl(p.value_pln)} · wpłaty: {rpt.zl(p.deposits_pln)} · zysk: {rpt.zl(p.profit_pln)} "
          f"({rpt.spct(p.profit_pct)})")
    if p.xirr is not None:
        print(f"Roczna stopa zwrotu (XIRR): {rpt.spct(p.xirr)}")
    if p.xirr_note:
        print(p.xirr_note)
    hist = perf_mod.load_history()
    if hist:
        print("\nHistoria (ostatnie 12 zapisów):")
        for r in hist[-12:]:
            print(f"  {r['date']}  {rpt.zl(r['value_pln'], 0):>12}   wpłaty {rpt.zl(r['deposits_total_pln'], 0)}")
    return 0


def main(argv: list[str] | None = None) -> int:
    for stream in (sys.stdout, sys.stderr):  # konsola Windows (cp1250) nie zna np. „≈” – nie wywracaj się na nim
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except (AttributeError, ValueError):
            pass
    ap = argparse.ArgumentParser(prog="python -m agent", description="Agent IKE – wspomaganie decyzji (nie składa zleceń).")
    ap.add_argument("-v", "--verbose", action="store_true", help="pokaż logi diagnostyczne")
    sub = ap.add_subparsers(dest="cmd", required=True)

    r = sub.add_parser("raport", help="pełna analiza + raport HTML")
    r.add_argument("--wplata", type=float, default=0.0, help="ile teraz wpłacasz na IKE (PLN)")
    r.add_argument("--offline", action="store_true", help="bez internetu – ostatnie znane ceny")
    r.add_argument("--bez-newsow", action="store_true")
    r.add_argument("--bez-skanera", action="store_true")
    r.add_argument("--bez-faktow", action="store_true", help="pomiń barometr strachu")
    r.add_argument("--otworz", action="store_true", help="otwórz raport w przeglądarce")
    r.set_defaults(func=cmd_raport)

    z = sub.add_parser("zakupy", help="szybko: co kupić za daną kwotę (zapisuje plan)")
    z.add_argument("kwota", type=float, nargs="?", default=0.0, help="wpłata (domyślnie 0 = tylko wolne środki)")
    z.add_argument("--offline", action="store_true")
    z.set_defaults(func=cmd_zakupy)

    pw = sub.add_parser("pauza-wplat", help="wpłaty wstrzymane: tak/nie")
    pw.add_argument("stan", choices=["tak", "nie"])
    pw.set_defaults(func=cmd_pauza)

    zt = sub.add_parser("zatwierdz", help="zapisz wykonanie ostatniego planu")
    zt.add_argument("kwota", type=float, nargs="?", default=None, help="(opcjonalnie) kontrola kwoty wpłaty")
    zt.set_defaults(func=cmd_zatwierdz)

    sub.add_parser("cofnij", help="cofnij ostatnią zmianę portfolio.json").set_defaults(func=cmd_cofnij)
    sub.add_parser("stan", help="pokaż zapisany portfel").set_defaults(func=cmd_stan)

    u = sub.add_parser("ustaw", help="ustaw liczbę jednostek funduszu")
    u.add_argument("ticker")
    u.add_argument("jednostki", type=float)
    u.set_defaults(func=cmd_ustaw)

    g = sub.add_parser("gotowka", help="ustaw wolne środki")
    g.add_argument("kwota", type=float)
    g.set_defaults(func=cmd_gotowka)

    a = sub.add_parser("akcje", help="ustaw liczbę akcji spółki (0 = usuń)")
    a.add_argument("ticker", help="ticker w formacie Yahoo, np. MSFT, CDR.WA, ASML.AS")
    a.add_argument("jednostki", type=float)
    a.add_argument("--waluta", help="np. USD, EUR, PLN (domyślnie zgadywana z tickera)")
    a.set_defaults(func=cmd_akcje)

    k = sub.add_parser("kup-akcje", help="zapisz zakup spółki (zmniejsza wolne środki)")
    k.add_argument("ticker")
    k.add_argument("jednostki", type=float)
    k.add_argument("kwota", type=float, help="ile PLN zeszło z konta")
    k.add_argument("--waluta")
    k.set_defaults(func=cmd_kup_akcje)

    w = sub.add_parser("wplata", help="dopisz wpłatę (np. dawną, z datą)")
    w.add_argument("kwota", type=float)
    w.add_argument("--data", help="RRRR-MM-DD (domyślnie dziś)")
    w.add_argument("--opis")
    w.add_argument("--tylko-historia", action="store_true", help="nie zmieniaj wolnych środków (dawne wpłaty)")
    w.set_defaults(func=cmd_wplata)

    ix = sub.add_parser("import-xtb", help="wczytaj stan z wyciągu XTB (.xlsx)")
    ix.add_argument("plik")
    ix.add_argument("--wplaty", action="store_true", help="zastąp też listę wpłat wpłatami z wyciągu")
    ix.set_defaults(func=cmd_import_xtb)

    s = sub.add_parser("strach", help="barometr strachu: akcje i Bitcoin")
    s.add_argument("--offline", action="store_true")
    s.set_defaults(func=cmd_strach)

    ok = sub.add_parser("okazje", help="ranking okazji: ETF-y, spółki, krypto")
    ok.add_argument("--ile", type=int, default=8, help="ile pozycji pokazać w tabelach")
    ok.add_argument("--offline", action="store_true")
    ok.set_defaults(func=cmd_okazje)

    kr = sub.add_parser("krypto", help="portfel krypto (Bybit + wpisane ręcznie)")
    kr.add_argument("--offline", action="store_true")
    kr.set_defaults(func=cmd_krypto)

    kd = sub.add_parser("krypto-dodaj", help="wpisz monetę spoza Bybit (0 = usuń)")
    kd.add_argument("moneta")
    kd.add_argument("ilosc", type=float)
    kd.set_defaults(func=cmd_krypto_dodaj)

    kw = sub.add_parser("krypto-wplacone", help="ile PLN łącznie wpłaciłeś w krypto (do wyniku)")
    kw.add_argument("kwota", type=float)
    kw.set_defaults(func=cmd_krypto_wplacone)

    wy = sub.add_parser("wyniki", help="zysk, XIRR i historia wartości")
    wy.add_argument("--offline", action="store_true")
    wy.set_defaults(func=cmd_wyniki)

    sub.add_parser("lego", help="zestawy LEGO: koszt, próg opłacalności, wynik").set_defaults(func=cmd_lego)
    il = sub.add_parser("import-lego", help="wczytaj zestawy LEGO z Excela (układ jak Lego.xlsx)")
    il.add_argument("plik")
    il.set_defaults(func=cmd_import_lego)

    args = ap.parse_args(argv)
    _setup_logging(args.verbose)
    try:
        return args.func(args)
    except (ValueError, RuntimeError, FileNotFoundError) as exc:
        print(f"Błąd: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
