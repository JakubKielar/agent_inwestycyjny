"""Testy danych z Brickset: status wycofania (na prawdziwych odpowiedziach API z 13.12.2026) i cache."""

import json
from datetime import date

from agent.brickset import RETIRED, RETIRING, SetInfo, fetch_sets
from agent.config import Config
from agent.lego import LegoPortfolio, LegoSet, LegoSettings, eol_summary

TODAY = date(2026, 12, 13)


def api_set(number, exit_, **regions):
    return {"number": number, "name": f"Set {number}", "exitDate": f"{exit_}T00:00:00Z",
            "bricksetURL": f"https://brickset.com/sets/{number}-1",
            "LEGOCom": {r: {"retailPrice": 29.99, **({"dateLastAvailable": f"{d}T00:00:00Z"} if d else {})}
                        for r, d in regions.items()}}


S75372 = api_set("75372", "2026-12-31", US="2026-09-29", UK="2026-12-08", CA="2026-09-29", DE=None)
S75405 = api_set("75405", "2026-07-31", US="2026-07-15", UK="2026-09-04", DE="2026-09-04")
S_NEW = api_set("99999", "2027-12-31", US=None, DE=None)


def test_status_from_real_shapes():
    a, b, c = SetInfo.from_api(S75372), SetInfo.from_api(S75405), SetInfo.from_api(S_NEW)
    assert a.status(TODAY) == RETIRING and "Niemczech jeszcze jest" in a.status_text(TODAY)
    assert "USA 29.09" in a.status_text(TODAY) and "31.12.2026" in a.status_text(TODAY)
    assert b.status(TODAY) == RETIRED and b.retired_on(TODAY) == date(2026, 9, 4)
    assert c.status(TODAY) == "w sprzedaży" and c.retired_on(TODAY) is None
    # sprzedaż 1.11.2027: od wycofania (DE) albo od planowanego końca
    assert round(b.months_retired_at(date(2027, 11, 1), TODAY)) == 14
    assert round(a.months_retired_at(date(2027, 11, 1), TODAY)) == 10


def test_eol_summary():
    lp = LegoPortfolio([LegoSet("75372", qty=1, cost_pln=1), LegoSet("75405", qty=1, cost_pln=1)],
                       LegoSettings(sell_target=date(2027, 11, 1)))
    infos = {"75372": SetInfo.from_api(S75372), "75405": SetInfo.from_api(S75405)}
    text = eol_summary(lp, infos, TODAY)
    assert "10–14 mies. po wycofaniu" in text and "poniżej pół roku" not in text
    assert eol_summary(lp, {}, TODAY) is None


class FakeSession:
    def __init__(self, sets):
        self.sets, self.calls = sets, []

    def get(self, url, params=None, timeout=None):
        self.calls.append(json.loads(params["params"])["setNumber"])
        outer = self

        class R:
            def json(self):
                return {"status": "success", "matches": len(outer.sets), "sets": outer.sets}

        return R()


def test_fetch_uses_one_request_then_cache(tmp_path, monkeypatch):
    monkeypatch.setenv("BRICKSET_API_KEY", "test")
    cfg = Config(raw={"output": {"cache_dir": str(tmp_path)}})
    fake = FakeSession([S75372, S75405])
    infos, notes = fetch_sets(cfg, ["75405", "75372", "75372"], session=fake)
    assert set(infos) == {"75372", "75405"} and notes == []
    assert fake.calls == ["75372-1,75405-1"]
    infos2, _ = fetch_sets(cfg, ["75372", "75405"], session=fake)     # z cache – bez kolejnego zapytania
    assert len(fake.calls) == 1 and infos2["75405"].retired_on(TODAY) == date(2026, 9, 4)


def test_fetch_without_key(tmp_path, monkeypatch):
    monkeypatch.setenv("BRICKSET_API_KEY", "")
    cfg = Config(raw={"output": {"cache_dir": str(tmp_path)}})
    infos, notes = fetch_sets(cfg, ["75372"])
    assert infos == {} and "BRICKSET_API_KEY" in notes[0]
