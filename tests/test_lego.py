"""Testy inwestycji LEGO: import z Excela w układzie Lego.xlsx, obliczenia, termin podatkowy, łączenie importu."""

from datetime import date

import openpyxl
import pytest

from agent.lego import LegoPortfolio, LegoSet, LegoSettings, load_lego, merge_import, parse_xlsx, save_sets, tax_free_from

S = LegoSettings(sell_target=date(2027, 11, 1), fee_pct=0.10, packaging_pln=3.0)


def make_xlsx(path, rows):
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.append(["Model", "Cena rynkowa", "Cena zakupu", "Ilość", "Łączna kwota", "Sprzedaż", "Zysk", "Promocja"])
    for r in rows:
        ws.append(r)
    ws.append([None, None, None, "Suma:", 999])
    wb.save(path)
    return path


def test_parse_xlsx_like_users_file(tmp_path):
    p = make_xlsx(tmp_path / "Lego.xlsx", [
        [75372, 124.99, 65.0, 10, 650.0],
        [75400, 61.99, 38.0, 5, 190.0],
        [75405, 299.99, 180.0, 3, None],       # brak łącznej kwoty → cena × ilość
    ])
    sets, notes = parse_xlsx(p)
    assert notes == []
    assert [(x.number, x.qty, x.cost_pln, x.retail_pln) for x in sets] == [
        ("75372", 10, 650.0, 124.99), ("75400", 5, 190.0, 61.99), ("75405", 3, 540.0, 299.99)]


def test_parse_xlsx_missing_columns(tmp_path):
    wb = openpyxl.Workbook()
    wb.active.append(["Coś", "Innego"])
    wb.save(tmp_path / "x.xlsx")
    sets, notes = parse_xlsx(tmp_path / "x.xlsx")
    assert sets == [] and "Nie znalazłem" in notes[0]


def test_calculations():
    x = LegoSet("75400", qty=5, cost_pln=190.0, retail_pln=61.99)
    assert x.avg_cost == pytest.approx(38.0)
    assert x.discount == pytest.approx(1 - 38.0 / 61.99)
    assert x.breakeven(S) == pytest.approx((38.0 + 3) / 0.9)
    assert x.profit(x.breakeven(S), S) == pytest.approx(0, abs=1e-9)   # próg opłacalności = zero zysku
    assert x.net(61.99, S) == pytest.approx(5 * (61.99 * 0.9 - 3))
    assert x.profit(None, S) is None
    x.bought = date(2025, 11, 1)
    ann = x.annual(61.99, S)
    assert ann == pytest.approx((x.net(61.99, S) / 190.0) ** (1 / ((S.sell_target - x.bought).days / 365.25)) - 1)


def test_tax_free_from_half_year_after_end_of_month():
    assert tax_free_from(date(2026, 3, 10)) == date(2026, 10, 1)
    assert tax_free_from(date(2026, 8, 31)) == date(2027, 3, 1)
    assert tax_free_from(date(2027, 4, 2)) == date(2027, 11, 1)
    assert LegoSet("1", qty=1, cost_pln=1, bought=date(2027, 4, 30)).tax_ok(S) is True
    assert LegoSet("1", qty=1, cost_pln=1, bought=date(2027, 5, 1)).tax_ok(S) is False
    assert LegoSet("1", qty=1, cost_pln=1).tax_ok(S) is None


def test_totals_and_checklist():
    lp = LegoPortfolio([LegoSet("A", qty=20, cost_pln=1200.0, retail_pln=124.99, expected_pln=80.0),
                        LegoSet("B", qty=15, cost_pln=800.0, retail_pln=70.0)], S)
    net, prof, full = lp.total("expected")
    assert full is False and prof == pytest.approx(20 * (80 * 0.9 - 3) - 1200.0)
    assert lp.total("retail")[2] is True
    text = " ".join(lp.checklist())
    assert "35 szt." in text and "DAC7" in text and "Wpisz daty zakupu" in text


def test_merge_keeps_user_fields_and_roundtrip():
    cur = [LegoSet("75372", name="Clone Trooper", qty=10, cost_pln=650.0, retail_pln=124.99, expected_pln=85.0,
                   bought=date(2025, 10, 1), note="karton ok"),
           LegoSet("10001", name="Sprzedany?", qty=1, cost_pln=10)]
    imp = [LegoSet("75372", qty=12, cost_pln=780.0, retail_pln=124.99), LegoSet("75999", qty=2, cost_pln=100.0)]
    merged, changes = merge_import(cur, imp)
    m = {x.number: x for x in merged}
    assert m["75372"].qty == 12 and m["75372"].name == "Clone Trooper" and m["75372"].expected_pln == 85.0
    assert m["75372"].bought == date(2025, 10, 1) and m["75372"].note == "karton ok"
    assert "75999" in m and "10001" in m
    assert any("nowy zestaw 75999" in c for c in changes) and any("10001" in c for c in changes)

    portfolio = {}
    save_sets(portfolio, merged + [LegoSet("0", qty=0, cost_pln=0)])   # zero sztuk nie jest zapisywane
    back = load_lego(portfolio)
    assert [x.to_dict() for x in back.sets] == [x.to_dict() for x in merged]
    assert load_lego({}) is None
