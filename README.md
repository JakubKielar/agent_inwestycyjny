# Agent inwestycyjny – IKE, krypto i LEGO

Osobisty system wspomagania decyzji inwestycyjnych, który napisałem do zarządzania własnym kontem IKE (ETF-y w XTB), portfelem krypto i kolekcją zestawów LEGO kupionych do odsprzedaży. Aplikacja webowa w Streamlit (działa też na telefonie w sieci domowej) oraz wiersz poleceń.

Agent **nie składa zleceń**. Liczy, ile złotych przeznaczyć na który fundusz, sprawdza nastroje rynkowe na danych historycznych i pilnuje limitów, a decyzję i zakup zostawia użytkownikowi.

> Repozytorium zawiera wyłącznie fikcyjne dane demonstracyjne (`portfolio.example.json`).

| Plan zakupów | Zestawy LEGO |
|---|---|
| ![Plan zakupów ETF](docs/zakupy.png) | ![Zakładka LEGO](docs/lego.png) |

## Co potrafi

- **Plan zakupów ETF:** wpisujesz kwotę wpłaty i dostajesz kwoty w PLN do wpisania w zleceniu w XTB. Silnik rebalansu kieruje pieniądze do funduszy najbardziej odstających od wag docelowych, z zaokrągleniem do 5 zł, minimalnym zleceniem i marżą walutową.
- **Zatwierdzanie po fakcie:** zapisany plan potwierdzasz dopiero po faktycznym zakupie i tylko w zakresie, który się wykonał. Ten sam plan nie zostanie zatwierdzony dwa razy, więc wpłata nie policzy się podwójnie w limicie IKE.
- **Barometr strachu** dla akcji i Bitcoina: VIX, spadek od szczytu, spread kredytowy (FRED), MVRV (CoinMetrics), Crypto Fear & Greed. Dla każdego wskaźnika agent dzieli całą historię na przedziały i pokazuje, co działo się z rynkiem w kolejnych 12 miesiącach: odsetek dodatnich wyników, medianę i najgorszy wynik.
- **Ranking okazji:** ETF-y, spółki i krypto oceniane na tle własnej historii (głębokość przeceny, wyniki po podobnych przecenach, trend, jakość).
- **Wyniki:** zysk względem wpłat, XIRR i historia wartości portfela.
- **Import danych:** z wyciągu XTB (.xlsx) albo **ze zrzutów ekranu** odczytywanych przez model multimodalny (Gemini lub Claude). Zrzuty można wkleić prosto ze schowka (Ctrl+V), bez zapisywania na dysku. Odczytane liczby zawsze trafiają do tabeli do sprawdzenia przed zapisem.
- **Krypto:** salda z Bybit przez API tylko do odczytu (zapytania podpisywane HMAC-SHA256, obsługa bybit.com i bybit.eu) oraz monety wpisane ręcznie.
- **LEGO:** koszt zakupu, próg opłacalności po prowizji platformy, wynik przy cenie katalogowej i przy cenie wpisanej przez użytkownika, roczna stopa zwrotu. Do tego daty wycofania zestawów ze sklepu LEGO z **Brickset API** oraz kontrola terminu podatkowego (sprzedaż po pół roku) i progu raportowania DAC7.
- **Telefon:** kod QR z adresem aplikacji w sieci lokalnej. Otwarta zakładka jest zapisana w adresie strony, więc zostaje po przeładowaniu.

## Architektura

```
app.py                  aplikacja Streamlit (10 zakładek) + komponent JS do wklejania obrazów ze schowka
agent/
├── service.py          spina cały przebieg: dane → analiza → plan → raport
├── market_data.py      notowania (Yahoo Finance), kurs EUR/PLN (NBP), makro (FRED), cache na dysku
├── indicators.py       SMA, RSI, ATR, odległość od szczytu, zmienność
├── rebalance.py        silnik rebalansu: kategorie decyzji i kwoty zakupów (deterministyczny)
├── ledger.py           zapis planu i idempotentne zatwierdzanie wykonania
├── facts.py            barometr strachu: statystyki 12-miesięcznych zwrotów w przedziałach wskaźników
├── opportunities.py    ranking okazji na tle historii instrumentu
├── screener.py         ocena spółek 0–100, wielkość pozycji ze stopu opartego o ATR
├── performance.py      XIRR i historia wartości
├── news.py, llm.py     komunikaty Fed/EBC, nagłówki; LLM tylko streszcza (nie wpływa na kwoty)
├── xtb_import.py       parser wyciągu XTB (.xlsx)
├── screenshot_import.py odczyt stanu ze zrzutów ekranu przez model multimodalny
├── crypto.py           klient Bybit API v5 (tylko odczyt)
├── lego.py, brickset.py inwestycje w LEGO + Brickset API
├── report.py           raport w konsoli, HTML i JSON
└── __main__.py         wiersz poleceń (python -m agent …)
tests/                  58 testów pytest, w pełni offline (fałszywe serwery API, dane demonstracyjne)
```

## Decyzje projektowe

- **Pieniędzmi zarządza matematyka, nie model językowy.** Kwoty liczy deterministyczny silnik z jasnymi regułami. LLM jedynie streszcza newsy i odczytuje liczby ze zrzutów ekranu, a każdy odczyt użytkownik sprawdza przed zapisem.
- **Człowiek zatwierdza każdą zmianę stanu** (human-in-the-loop). Przed każdym zapisem portfela powstaje kopia zapasowa, a każdą zmianę można cofnąć.
- **Uczciwość statystyczna:** mediany zamiast średnich (odporne na skrajne lata), jawna informacja o nakładających się oknach 12-miesięcznych i o małej liczbie niezależnych epizodów. Barometr pokazuje, co mówią dane, także gdy przeczy to intuicji.
- **Odporność:** działa bez internetu (ostatnie zapisane ceny są wyraźnie oznaczone) i bez kluczy API (funkcje wymagające klucza się wyłączają). Odpowiedzi zewnętrznych API trafiają do cache, z poszanowaniem limitów (np. Brickset: 100 zapytań dziennie).
- **Bezpieczeństwo:** klucze tylko w `.env` (poza repozytorium), a klucz giełdowy wyłącznie z uprawnieniem do odczytu.

## Technologie

Python 3.13 · Streamlit (w tym własny komponent v2 w JavaScripcie) · pandas · NumPy · yfinance · requests · openpyxl · Pillow · segno (QR) · pytest · REST API: NBP, FRED, CoinMetrics, Bybit v5, Brickset v3, Gemini / Claude.

## Uruchomienie

```bash
python -m venv .venv
.venv\Scripts\activate            # macOS/Linux: source .venv/bin/activate
pip install -r requirements.txt
python -m pytest -q               # 58 testów, bez internetu
streamlit run app.py
```

Przy pierwszym uruchomieniu agent tworzy `portfolio.json` z danych demonstracyjnych. Klucze API są opcjonalne – wzór w `.env.example`.

Przykłady z wiersza poleceń:

```bash
python -m agent zakupy 2000     # co kupić za 2000 zł
python -m agent strach          # barometr strachu: akcje + Bitcoin
python -m agent wyniki          # zysk, XIRR, historia
python -m agent lego            # zestawy LEGO: próg opłacalności, wynik, daty wycofania
```

---

Projekt edukacyjny i osobisty. Nie stanowi porady inwestycyjnej ani podatkowej.
