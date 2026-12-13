"""Aplikacja webowa agenta IKE (Streamlit).

Uruchom:  streamlit run app.py
Na telefonie w tej samej sieci Wi-Fi otwórz adres "Network URL", który pokaże Streamlit.
"""

from __future__ import annotations

import base64
import binascii
import copy
import hashlib
import io
from datetime import date

import pandas as pd
import streamlit as st

from agent import ledger
from agent import performance as perf_mod
from agent import report as rpt
from agent.config import deposits_in_year, list_backups, load_config, load_portfolio, save_portfolio, undo_last_save
from agent.facts import build_facts, fear_label
from agent.rebalance import CATEGORY_ICON
from agent.screener import OPPORTUNITY
from agent.service import run

st.set_page_config(page_title="Agent IKE", page_icon="📈", layout="centered")

cfg = load_config()
portfolio = load_portfolio()
names = {e.ticker: e.xtb_name for e in cfg.etfs}


SHOT_TYPES = ["png", "jpg", "jpeg", "webp"]


def shot_images(files) -> list[tuple[bytes, str]]:
    """Pliki z st.file_uploader → (bajty, typ MIME) dla modelu odczytującego zrzuty."""
    return [(f.getvalue(), f.type or "image/png") for f in files or []]


# --------------------------------------------- wklejanie zrzutów ze schowka (Ctrl+V)
# st.file_uploader nie przyjmuje wklejania, więc obok niego jest mała strefa, która łapie obraz ze schowka.
# Obrazy trzymane są tylko w pamięci sesji (st.session_state), nic nie trafia na dysk.
PASTE_MIME = ("image/png", "image/jpeg", "image/webp")

_PASTE_HTML = """
<div class="zone" tabindex="0" role="button" aria-label="Wklej zrzut ekranu ze schowka">
  <div class="icon">📋</div>
  <div class="text">
    <span class="title">Wklej zrzut ze schowka</span>
    <span class="hint">Zrób zrzut (Win+Shift+S), potem kliknij tutaj albo naciśnij Ctrl+V. Nic nie zapisuje się na dysku.</span>
  </div>
  <span class="status" aria-live="polite"></span>
</div>
"""

_PASTE_CSS = """
.zone {
  display: flex; align-items: center; gap: 0.75rem;
  padding: 0.8rem 1rem;
  border: 1px dashed var(--st-border-color, rgba(128, 128, 128, 0.45));
  border-radius: var(--st-base-radius, 0.5rem);
  background: var(--st-secondary-background-color, rgba(128, 128, 128, 0.08));
  cursor: pointer; user-select: none; outline: none;
  transition: border-color 0.15s;
}
.zone:hover, .zone:focus-visible { border-color: var(--st-primary-color, #ff4b4b); }
.zone.touch { cursor: default; }
.icon { font-size: 1.4rem; line-height: 1; }
.text { display: flex; flex-direction: column; gap: 0.15rem; flex: 1; min-width: 0; }
.title { font-weight: 600; }
.hint { font-size: 0.8rem; opacity: 0.7; }
.status { font-size: 0.8rem; font-weight: 600; color: var(--st-primary-color, #ff4b4b); text-align: right; }
"""

_PASTE_JS = """
const ACCEPT = ["image/png", "image/jpeg", "image/webp"];
const MAX_BYTES = 25 * 1024 * 1024;

export default function (component) {
  const { parentElement, setTriggerValue } = component;
  const host = parentElement.host || parentElement;
  const zone = parentElement.querySelector(".zone");
  const hint = parentElement.querySelector(".hint");
  const status = parentElement.querySelector(".status");
  let timer;

  const say = (msg) => {
    status.textContent = msg;
    clearTimeout(timer);
    timer = setTimeout(() => (status.textContent = ""), 5000);
  };

  // Tylko strefa w otwartej zakładce reaguje na Ctrl+V (zakładki są w tym samym dokumencie).
  const visible = () =>
    host.isConnected && (host.checkVisibility ? host.checkVisibility() : host.getClientRects().length > 0);

  const toPayload = (blob) =>
    new Promise((resolve, reject) => {
      const reader = new FileReader();
      reader.onload = () => resolve({ type: blob.type, data: String(reader.result).split(",")[1] });
      reader.onerror = () => reject(reader.error);
      reader.readAsDataURL(blob);
    });

  const send = async (blobs) => {
    const ok = blobs.filter((b) => b && b.size <= MAX_BYTES);
    if (!ok.length) {
      say(blobs.length ? "Obraz jest za duży." : "W schowku nie ma obrazu.");
      return;
    }
    say("Wklejam…");
    try {
      setTriggerValue("pasted", await Promise.all(ok.map(toPayload)));
      say(ok.length > 1 ? `Wklejono ${ok.length} ✓` : "Wklejono ✓");
    } catch (err) {
      say("Nie udało się odczytać obrazu.");
    }
  };

  const onPaste = (e) => {
    if (!visible() || !e.clipboardData) return;
    const blobs = [...e.clipboardData.items]
      .filter((it) => it.kind === "file" && ACCEPT.includes(it.type))
      .map((it) => it.getAsFile());
    if (!blobs.length) return; // zwykły tekst (np. wklejany do pola) zostawiamy w spokoju
    e.preventDefault();
    send(blobs);
  };

  const readClipboard = async () => {
    if (!(window.isSecureContext && navigator.clipboard && navigator.clipboard.read)) {
      zone.focus();
      say("Naciśnij Ctrl+V.");
      return;
    }
    try {
      const blobs = [];
      for (const item of await navigator.clipboard.read()) {
        const type = item.types.find((t) => ACCEPT.includes(t));
        if (type) blobs.push(await item.getType(type));
      }
      send(blobs);
    } catch (err) {
      zone.focus();
      say("Brak dostępu do schowka – naciśnij Ctrl+V.");
    }
  };

  const touchOnly = window.matchMedia("(hover: none) and (pointer: coarse)").matches;
  if (touchOnly) {
    zone.classList.add("touch");
    hint.textContent = "Na telefonie dodaj zrzut z galerii w polu wyżej.";
  } else {
    zone.onclick = readClipboard;
    zone.onkeydown = (e) => {
      if (e.key === "Enter" || e.key === " ") {
        e.preventDefault();
        readClipboard();
      }
    };
  }

  if (host.__ikePaste) document.removeEventListener("paste", host.__ikePaste);
  host.__ikePaste = onPaste;
  document.addEventListener("paste", onPaste);
  return () => {
    clearTimeout(timer);
    document.removeEventListener("paste", onPaste);
    if (host.__ikePaste === onPaste) delete host.__ikePaste;
  };
}
"""

_paste_zone = st.components.v2.component("ike_wklej_zrzut", html=_PASTE_HTML, css=_PASTE_CSS, js=_PASTE_JS)


def pasted_shots(key: str) -> list[tuple[bytes, str]]:
    """Strefa „wklej ze schowka” z miniaturami. Zwraca wklejone zrzuty jako (bajty, typ MIME)."""
    store: list[dict] = st.session_state.setdefault(f"{key}_store", [])
    res = _paste_zone(key=key, on_pasted_change=lambda: None)
    for item in res.get("pasted") or []:
        try:
            data = base64.b64decode(item["data"], validate=True)
        except (KeyError, TypeError, ValueError, binascii.Error):
            continue
        digest = hashlib.sha1(data).hexdigest()
        if data and all(s["id"] != digest for s in store):  # ten sam zrzut wklejony drugi raz
            store.append({"id": digest, "data": data,
                          "type": item.get("type") if item.get("type") in PASTE_MIME else "image/png"})
    if store:
        st.caption(f"Wklejone zrzuty: {len(store)}")
        cols = st.columns(4)
        for i, s in enumerate(list(store)):
            with cols[i % 4]:
                st.image(s["data"], width="stretch")
                if st.button("✕ Usuń", key=f"{key}_del_{s['id']}", width="stretch"):
                    store.remove(s)
                    st.rerun()
    return [(s["data"], s["type"]) for s in store]


def clear_pasted(key: str) -> None:
    st.session_state.pop(f"{key}_store", None)


# --------------------------------------------------- kod QR do otwarcia na telefonie
def phone_url() -> str | None:
    """Adres aplikacji w sieci lokalnej – ten sam co „Network URL” w terminalu."""
    from streamlit import net_util

    ip = net_util.get_internal_ip()
    if not ip:
        return None
    base = (st.get_option("server.baseUrlPath") or "").strip("/")
    return f"http://{ip}:{st.get_option('server.port')}/" + (f"{base}/" if base else "")


def opened_on_this_computer() -> bool:
    """True, gdy strona jest otwarta na laptopie (localhost). Na telefonie kod QR nie jest potrzebny."""
    host = (st.context.headers.get("Host") or "").rsplit(":", 1)[0].strip("[]").lower()
    return host in ("", "localhost", "127.0.0.1", "::1")


@st.cache_data(show_spinner=False)
def qr_png(text: str) -> bytes:
    import segno

    buf = io.BytesIO()
    segno.make(text, error="m").save(buf, kind="png", scale=8, border=2)
    return buf.getvalue()


def flash(msg: str) -> None:
    """Komunikat, który przetrwa przeładowanie strony po zapisie."""
    st.session_state["flash"] = msg
    st.rerun()


# Komunikat jako wyskakujące powiadomienie, nie st.success nad zakładkami: element, który raz jest, a raz go nie ma
# nad st.tabs, przesuwa zakładki i Streamlit rysuje je od nowa – wracały wtedy na „Zakupy” i na górę strony.
if st.session_state.get("flash"):
    st.toast(st.session_state.pop("flash"), icon="✅", duration="long")

head, qr_col = st.columns([4, 1], vertical_alignment="center")
head.title("📈 Agent IKE")
if opened_on_this_computer() and (url := phone_url()):
    with qr_col.popover("📱 Telefon", width="stretch", help="Kod QR do otwarcia aplikacji na telefonie"):
        st.image(qr_png(url), width=230)
        st.markdown(f"**{url}**")
        st.caption("Zeskanuj aparatem telefonu. Telefon musi być w tej samej sieci Wi-Fi, a aplikacja musi być "
                   "uruchomiona na laptopie.")
st.caption("Liczy, co kupić w XTB. Niczego nie kupuje sam – zlecenia składasz ręcznie.")

# Wybrana zakładka jest zapisana w adresie strony (?zakladka=…), więc zostaje po każdym przeładowaniu – także gdy
# telefon przeładuje kartę po wyborze zdjęcia z galerii.
tab_buy, tab_opp, tab_port, tab_crypto, tab_lego, tab_perf, tab_fear, tab_market, tab_stocks, tab_hist = st.tabs(
    ["💸 Zakupy", "💡 Okazje", "📂 Portfel", "🪙 Krypto", "🧱 LEGO", "📊 Wyniki", "😨 Strach i fakty", "🌍 Rynek",
     "🔎 Spółki", "🗓 Wpłaty i limit"],
    key="zakladka", bind="query-params",
)

# ------------------------------------------------------------------ zakupy
with tab_buy:
    paused = st.toggle("Wpłaty wstrzymane (nie mam teraz pieniędzy na dopłaty)",
                       value=bool(portfolio.get("deposits_paused", False)),
                       help="Agent nie będzie namawiał do dopłat i pokaże, co zrobić z samymi wolnymi środkami.")
    if paused != bool(portfolio.get("deposits_paused", False)):
        portfolio["deposits_paused"] = paused
        save_portfolio(portfolio)
        st.session_state.pop("quick", None)
        flash("Zapisano: wpłaty " + ("wstrzymane." if paused else "wznowione."))
    col1, col2 = st.columns([2, 1])
    deposit = col1.number_input("Ile teraz wpłacasz na IKE? (PLN)", min_value=0.0, step=100.0, value=0.0,
                                help="Wpisz 0, jeśli pieniądze już są w wolnych środkach w XTB.")
    offline = col2.toggle("Tryb offline", value=False, help="Bez internetu – ostatnie zapisane ceny.")
    st.caption(f"Wolne środki zapisane w portfelu: {rpt.zl(portfolio.get('cash_pln', 0))} "
               f"(aktualizacja: {portfolio.get('updated')}). Popraw je w zakładce „Portfel”.")

    if st.button("Policz, co kupić", type="primary", width="stretch"):
        with st.spinner("Pobieram ceny i liczę…"):
            rep = run(cfg, portfolio, deposit, offline=offline, with_news=False, with_screener=False, with_facts=False,
                      with_crypto=False)
            saved = ledger.plan_from_report_plan(rep.plan)
            ledger.save_plan(saved)
            st.session_state["quick"] = rep
            st.session_state["plan"] = saved

    rep = st.session_state.get("quick")
    saved: ledger.SavedPlan | None = st.session_state.get("plan")
    if rep and saved:
        p = rep.plan
        if rep.ike.over_limit:
            st.error(f"Ta wpłata przekracza limit IKE {rep.ike.year} o {rpt.zl(-rep.ike.remaining)}.")
        for r in rep.ike.reminders():
            st.warning(r)
        st.subheader("Wpisz w XTB (Zlecenie Market → „Wartość” w PLN)")
        if not p.orders:
            st.info("Brak zakupów – za mało gotówki albo wszystko na wadze.")
        for o in p.orders:
            with st.container(border=True):
                a, b = st.columns([3, 2])
                a.markdown(f"**{o.xtb_name}**  \n`{o.ticker}` · ≈ {o.est_units:.4f} j.")
                b.markdown(f"### {o.amount_pln:,.0f} zł".replace(",", " "))
        for o in p.sell_orders:
            st.warning(f"🔵 Opcjonalnie: sprzedaj {o.xtb_name} za ok. {rpt.zl(o.amount_pln, 0)}.")
        st.caption(f"Zostanie na koncie {rpt.zl(p.leftover_pln)} · EUR/PLN {p.eurpln_mid:.4f} "
                   f"(z marżą {p.eurpln_buy:.4f}) · koszt przewalutowania ≈ {rpt.zl(p.fx_cost_pln)}")
        for n in p.notes:
            st.write("• " + n)
        for w in rep.snapshot.warnings:
            st.warning(w)

        st.subheader("Decyzje dla funduszy")
        st.dataframe(pd.DataFrame([{
            "": CATEGORY_ICON[v.category], "#": str(v.priority) if v.priority else "–", "Fundusz": v.etf.xtb_name, "Decyzja": v.category,
            "Teraz": f"{v.weight_now:.1%}", "Cel": f"{v.etf.target:.0%}", "Po zakupie": f"{v.weight_after_buy:.1%}",
            "Kup (zł)": f"{v.buy_pln:,.0f}".replace(",", " ") if v.buy_pln else "–", "Dlaczego": " ".join(v.reasons),
        } for v in p.positions]), hide_index=True, width="stretch")
        st.caption("Kolumna # to kolejność pilności dokupienia (1 = najbardziej odstaje od planu).")

        st.subheader("✅ Zatwierdź po złożeniu zleceń w XTB")
        if ledger.is_confirmed(portfolio, saved.id):
            st.success("Ten plan jest już zatwierdzony. Kolejne zakupy = policz nowy plan.")
        else:
            with st.form("confirm"):
                st.caption("Zaznacz tylko to, co faktycznie się wykonało, i popraw liczby według XTB.")
                dep_ok = st.checkbox(f"Wpłata {rpt.zl(saved.deposit_pln)} dotarła na IKE",
                                     value=saved.deposit_pln > 0, disabled=saved.deposit_pln <= 0)
                actual = {}
                for o in saved.orders:
                    c0, c1, c2 = st.columns([1, 2, 2])
                    actual[o.ticker] = (
                        c0.checkbox("Kupione", value=True, key=f"x_{saved.id}_{o.ticker}"),
                        c1.number_input(f"{o.xtb_name} – jednostki", value=float(o.est_units), format="%.4f",
                                        min_value=0.0, key=f"u_{saved.id}_{o.ticker}"),
                        c2.number_input("wydane PLN", value=float(o.amount_pln), min_value=0.0,
                                        key=f"a_{saved.id}_{o.ticker}"),
                    )
                real_cash = st.number_input(
                    "Wolne środki w XTB po zakupach (opcjonalnie)", value=None, min_value=0.0,
                    placeholder="puste = policzę z zaznaczonych zleceń",
                    help="Wpisz kwotę z XTB, jeśli chcesz mieć 100% zgodności (np. przez różnice kursowe).")
                if st.form_submit_button("Zapisz w portfelu", type="primary"):
                    executed = [ledger.Execution(t, u, a) for t, (ok, u, a) in actual.items() if ok]
                    try:
                        ledger.apply_confirmation(portfolio, saved, executed, bool(dep_ok and saved.deposit_pln > 0),
                                                  real_cash)
                        save_portfolio(portfolio)
                        st.session_state.pop("quick", None)
                        flash("Zapisano. Portfel zaktualizowany. Pomyłka? Zakładka „Portfel” → „Cofnij ostatnią zmianę”.")
                    except ValueError as exc:
                        st.error(str(exc))

# ------------------------------------------------------------------ okazje
with tab_opp:
    st.caption("Ranking na tle WŁASNEJ historii każdego instrumentu: przecena (35 pkt) + co działo się po podobnych "
               "przecenach (30) + trend (15) + jakość/dywersyfikacja (20). To sito do analizy, nie prognoza.")
    st.info("Kolejność: 1) plan IKE (zakładka „Zakupy”), 2) satelity spoza planu – łącznie maks. 5% portfela, "
            "3) krypto tylko z pieniędzy, które możesz stracić.")
    if st.button("Znajdź okazje", type="primary", width="stretch"):
        with st.spinner("Analizuję ok. 30 instrumentów (pierwszy raz do 2 min)…"):
            r = run(cfg, portfolio, 0.0, with_news=False, with_screener=True, with_facts=False, record=False)
            st.session_state["opps"] = r.opportunities
    opps = st.session_state.get("opps")
    if opps:
        if not opps.top:
            st.success("Dziś nic nie wyróżnia się statystycznie – trzymaj się planu.")
        for o in opps.top:
            with st.container(border=True):
                icon = "🟢" if o.verdict == "MOCNA OKAZJA" else "🟡"
                st.markdown(f"{icon} **{o.ticker}** {o.name if o.name != o.ticker else ''} · **{o.score}/100** · "
                            f"{o.verdict}  \n{o.kind} · {o.venue} · {o.drawdown_pct:.1f}% pod szczytem · trend {o.trend}")
                for r_ in o.reasons:
                    st.write("✔ " + r_)
                for r_ in o.risks:
                    st.write("⚠ " + r_)
        with st.expander("Pełny ranking"):
            st.dataframe(pd.DataFrame([{
                "Instrument": o.ticker, "Nazwa": o.name, "Rodzaj": o.kind, "Gdzie": o.venue, "Wynik": o.score,
                "Ocena": o.verdict, "Pod szczytem": f"{o.drawdown_pct:.1f}%", "Trend": o.trend,
                **{k.capitalize(): v for k, v in o.parts.items()},
            } for o in opps.ike + opps.crypto]), hide_index=True, width="stretch")
        for n in opps.notes:
            st.caption("• " + n)
        st.caption("Listę ETF-ów i monet zmienisz w config.json → opportunities. Spółki: screener.watchlist.")

# ----------------------------------------------------------------- portfel
with tab_port:
    st.markdown("**Fundusze (ETF)** – przepisz liczby jednostek z XTB (np. „12.3456 @ 101.234” → 12.3456).")
    df = pd.DataFrame([{"Ticker": t, "Fundusz": names.get(t, t), "Jednostki": float(p["units"])}
                       for t, p in portfolio["positions"].items()])
    edited = st.data_editor(df, hide_index=True, disabled=["Ticker", "Fundusz"], width="stretch", key="ed_etf")

    st.markdown("**Spółki (satelity)** – ticker w formacie Yahoo: `MSFT`, `CDR.WA`, `ASML.AS`. Dodaj wiersz, aby dopisać.")
    sdf = pd.DataFrame([{"Ticker": t, "Sztuk": float(s.get("units", 0)), "Waluta": s.get("currency", "")}
                        for t, s in portfolio.get("stocks", {}).items()], columns=["Ticker", "Sztuk", "Waluta"])
    sedited = st.data_editor(sdf, hide_index=True, num_rows="dynamic", width="stretch", key="ed_stocks")

    cash = st.number_input("Wolne środki (PLN)", value=float(portfolio.get("cash_pln", 0.0)), step=1.0)
    if st.button("Zapisz portfel", type="primary"):
        for _, row in edited.iterrows():
            portfolio["positions"][row["Ticker"]]["units"] = float(row["Jednostki"])
        stocks = {}
        for _, row in sedited.iterrows():
            t = str(row.get("Ticker") or "").strip().upper()
            if t and float(row.get("Sztuk") or 0) > 0:
                stocks[t] = {"units": float(row["Sztuk"])}
                if str(row.get("Waluta") or "").strip():
                    stocks[t]["currency"] = str(row["Waluta"]).strip()
        portfolio["stocks"] = stocks
        portfolio["cash_pln"] = cash
        save_portfolio(portfolio)
        flash("Zapisano portfolio.json")

    st.divider()
    st.markdown("**📸 Aktualizuj ze screenów XTB** – zrzuty z aplikacji: Portfel → rachunek IKE → Otwarte pozycje "
                "(przewiń i zrób kilka, jeśli lista jest długa) + ekran z wolnymi środkami.")
    xshots = st.file_uploader("Zrzuty ekranu XTB", type=SHOT_TYPES, accept_multiple_files=True, key="up_xtb_shots")
    xpasted = pasted_shots("paste_xtb")
    if (xshots or xpasted) and st.button("Odczytaj ze screenów XTB", type="primary"):
        from agent.screenshot_import import read_xtb

        with st.spinner("Odczytuję zrzuty (ok. 10–30 s)…"):
            try:
                st.session_state["xtb_shot"] = read_xtb(cfg, shot_images(xshots) + xpasted)
            except Exception as exc:  # noqa: BLE001
                st.error(f"Nie udało się odczytać zrzutów: {exc}")
    xres = st.session_state.get("xtb_shot")
    if xres is not None:
        from agent.screenshot_import import XtbRow, apply_xtb

        st.caption(f"Odczytał model {xres.model}. Sprawdź liczby z aplikacją i popraw, jeśli trzeba. "
                   "Pusty ticker = wiersz zostanie pominięty.")
        for n in xres.notes:
            st.info(n)
        plan_tickers = {e.ticker for e in cfg.etfs}
        xdf = pd.DataFrame([{"Ticker": r.ticker, "Na screenie": r.name, "Jednostki": r.units,
                             "Obecnie": float((portfolio["positions"] if r.is_plan_etf else portfolio["stocks"])
                                              .get(r.ticker, {}).get("units", 0.0))}
                            for r in xres.rows], columns=["Ticker", "Na screenie", "Jednostki", "Obecnie"])
        xedit = st.data_editor(xdf, hide_index=True, num_rows="dynamic", width="stretch", key="ed_xtb_shot",
                               disabled=["Obecnie"], column_config={
                                   "Jednostki": st.column_config.NumberColumn(format="%.4f"),
                                   "Obecnie": st.column_config.NumberColumn(format="%.4f")})
        xcash = st.number_input("Wolne środki (PLN)", value=xres.free_cash, min_value=0.0, placeholder="bez zmian",
                                key="xtb_shot_cash")
        if xres.account_value is not None:
            st.caption(f"Wartość rachunku na screenie: {rpt.zl(xres.account_value)} – porównaj z zakładką „Wyniki”.")
        plan_upper = {t.upper(): t for t in plan_tickers}
        rows = []
        for _, r in xedit.iterrows():
            t = str(r.get("Ticker") or "").strip().upper()
            if t and not pd.isna(r.get("Jednostki")):
                rows.append(XtbRow(plan_upper.get(t, t), str(r.get("Na screenie") or ""), float(r["Jednostki"]),
                                   t in plan_upper))
        missing = [e.ticker for e in cfg.etfs if e.ticker not in {r.ticker for r in rows}
                   and float(portfolio["positions"].get(e.ticker, {}).get("units", 0)) > 0]
        zero = False
        if missing:
            st.warning("Nie widać na screenach: " + ", ".join(missing) + ". Domyślnie zostaną bez zmian.")
            zero = st.checkbox("Wyzeruj je (sprzedałem je)", value=False, key="xtb_shot_zero")
        preview = apply_xtb(copy.deepcopy(portfolio), cfg, rows, xcash, zero_missing=zero)
        if preview:
            st.write("Zmiany:")
            for c in preview:
                st.write("• " + c)
            if st.button("Zapisz stan ze screenów", key="save_xtb_shot"):
                apply_xtb(portfolio, cfg, rows, xcash, zero_missing=zero)
                save_portfolio(portfolio)
                st.session_state.pop("xtb_shot", None)
                st.session_state.pop("quick", None)
                clear_pasted("paste_xtb")
                flash("Zapisano stan IKE ze screenów. Pomyłka? „Cofnij ostatnią zmianę” niżej.")
        else:
            st.success("Screeny zgadzają się z portfelem.")

    st.divider()
    st.markdown("**Import z XTB** – xStation → Historia konta → rachunek IKE → zakres od początku → Eksport → Excel.")
    up = st.file_uploader("Wyciąg XTB (.xlsx)", type=["xlsx"])
    if up is not None:
        from agent.xtb_import import apply_import, parse_xlsx

        try:
            res = parse_xlsx(up)
        except Exception as exc:  # noqa: BLE001
            st.error(f"Nie udało się odczytać pliku: {exc}")
            res = None
        if res:
            for n in res.notes:
                st.info(n)
            with_dep = st.checkbox("Zastąp też listę wpłat wpłatami z wyciągu (z prawdziwymi datami – dokładniejszy "
                                   "XIRR i limit IKE)", value=bool(res.deposits))
            preview = apply_import(copy.deepcopy(portfolio), cfg, res, deposits=with_dep)
            if preview:
                st.write("Zmiany:")
                for c in preview:
                    st.write("• " + c)
                if st.button("Zapisz import"):
                    apply_import(portfolio, cfg, res, deposits=with_dep)
                    save_portfolio(portfolio)
                    flash("Zaimportowano dane z XTB.")
            else:
                st.success("Dane z XTB zgadzają się z portfelem.")

    st.divider()
    n_backups = len(list_backups())
    if st.button(f"↩ Cofnij ostatnią zmianę portfela ({n_backups} kopii)", disabled=n_backups == 0):
        restored = undo_last_save()
        st.session_state.pop("quick", None)
        flash(f"Przywrócono stan z kopii {restored.name}.")

    st.markdown("**Wagi docelowe** (zmienisz je w `config.json`):")
    st.dataframe(pd.DataFrame([{"Fundusz": e.xtb_name, "Ticker": e.ticker, "Cel": f"{e.target:.0%}",
                                "Uwagi": "tylko trzymasz" if e.hold_only else ""} for e in cfg.etfs]),
                 hide_index=True, width="stretch")

# ------------------------------------------------------------------- krypto
with tab_crypto:
    st.caption("Krypto jest poza IKE – nie wlicza się do limitu ani wag ETF-ów. Salda z Bybit pobierane są kluczem "
               "tylko do odczytu (instrukcja w README).")
    has_bybit = bool(cfg.api_key("bybit") and cfg.api_key("bybit_secret"))
    st.write("Bybit: " + ("✅ klucz ustawiony" if has_bybit else "❌ brak klucza – dodaj BYBIT_API_KEY i "
                                                                   "BYBIT_API_SECRET do .env"))
    if st.button("Odśwież portfel krypto", type="primary", width="stretch"):
        from agent.crypto import load_crypto
        from agent.market_data import MarketData

        with st.spinner("Pobieram salda i ceny…"):
            mk = MarketData(cfg)
            eurpln, _ = mk.eurpln(portfolio.get("last_eurpln_mid"))
            st.session_state["crypto"] = load_crypto(cfg, portfolio, mk, eurpln)
    cp = st.session_state.get("crypto")
    if cp:
        c1, c2, c3 = st.columns(3)
        c1.metric("Wartość", rpt.zl(cp.total_pln, 0), f"≈ {cp.total_usd:,.0f} USD".replace(",", " "), delta_color="off")
        c2.metric("Wynik", rpt.zl(cp.profit_pln, 0) if cp.profit_pln is not None else "–",
                  "wpisz kwotę wpłaconą poniżej" if cp.invested_pln is None else None, delta_color="off")
        c3.metric("Stablecoiny", rpt.pct(cp.stable_share, 0))
        st.dataframe(pd.DataFrame([{
            "Moneta": h.coin, "Ilość": h.amount, "Wartość PLN": round(cp.value_pln(h) or 0), "Udział": rpt.pct(cp.share(h)),
            "Pod szczytem": None if h.drawdown_pct is None else f"{h.drawdown_pct:.0f}%",
            "Mayer": None if h.mayer is None else round(h.mayer, 2),
            "30 dni": None if h.ret_30d_pct is None else f"{h.ret_30d_pct:+.0f}%", "Źródło": h.source,
        } for h in cp.holdings]), hide_index=True, width="stretch")
        for n in cp.notes:
            st.warning(n)
    elif "crypto" in st.session_state:
        st.info("Brak portfela krypto – dodaj klucze Bybit albo wpisz monety ręcznie poniżej.")

    st.markdown("**📸 Salda Bybit ze screenów** – zrzuty z aplikacji Bybit: Aktywa → lista monet z ilościami. "
                "Używane, gdy nie ma klucza API albo API nie odpowiada (odczyt na żywo z API ma pierwszeństwo).")
    shot = (portfolio.get("crypto") or {}).get("bybit_screenshot")
    if shot:
        st.caption(f"Ostatni odczyt ze screenów: {shot.get('date')} · "
                   + ", ".join(f"{c} {a:g}" for c, a in shot.get("coins", {}).items()))
    bshots = st.file_uploader("Zrzuty ekranu Bybit", type=SHOT_TYPES, accept_multiple_files=True, key="up_bybit_shots")
    bpasted = pasted_shots("paste_bybit")
    if (bshots or bpasted) and st.button("Odczytaj ze screenów Bybit", type="primary"):
        from agent.screenshot_import import read_bybit

        with st.spinner("Odczytuję zrzuty (ok. 10–30 s)…"):
            try:
                st.session_state["bybit_shot"] = read_bybit(cfg, shot_images(bshots) + bpasted)
            except Exception as exc:  # noqa: BLE001
                st.error(f"Nie udało się odczytać zrzutów: {exc}")
    bres = st.session_state.get("bybit_shot")
    if bres is not None:
        from agent.screenshot_import import apply_bybit

        st.caption(f"Odczytał model {bres.model}. Sprawdź ilości z aplikacją i popraw, jeśli trzeba.")
        for n in bres.notes:
            st.info(n)
        bdf = pd.DataFrame([{"Moneta": c, "Ilość": a, "USD na screenie": bres.usd_values.get(c)}
                            for c, a in bres.coins.items()], columns=["Moneta", "Ilość", "USD na screenie"])
        bedit = st.data_editor(bdf, hide_index=True, num_rows="dynamic", width="stretch", key="ed_bybit_shot",
                               disabled=["USD na screenie"],
                               column_config={"Ilość": st.column_config.NumberColumn(format="%.8f")})
        if bres.total_usd is not None:
            st.caption(f"Łączna wartość na screenie: ≈ {bres.total_usd:,.0f} USD".replace(",", " "))
        coins = {str(r["Moneta"]).strip().upper(): float(r["Ilość"]) for _, r in bedit.iterrows()
                 if str(r.get("Moneta") or "").strip() and not pd.isna(r.get("Ilość")) and float(r["Ilość"]) > 0}
        if st.button("Zapisz salda Bybit", key="save_bybit_shot"):
            changes = apply_bybit(portfolio, coins)
            save_portfolio(portfolio)
            st.session_state.pop("bybit_shot", None)
            st.session_state.pop("crypto", None)
            clear_pasted("paste_bybit")
            flash("Zapisano salda Bybit ze screenów" + (f" ({len(changes)} zmian)." if changes else "."))
    if has_bybit and shot:
        st.caption("Masz też klucz API Bybit – jeśli działa, ma pierwszeństwo przed screenami.")

    st.markdown("**Monety poza Bybit** (np. portfel sprzętowy, inna giełda):")
    cr = portfolio.get("crypto", {})
    mdf = pd.DataFrame([{"Moneta": k, "Ilość": float(v)} for k, v in (cr.get("manual") or {}).items()],
                       columns=["Moneta", "Ilość"])
    medit = st.data_editor(mdf, hide_index=True, num_rows="dynamic", width="stretch", key="ed_crypto")
    inv = st.number_input("Ile PLN łącznie wpłaciłeś w krypto? (do liczenia wyniku, opcjonalnie)",
                          value=float(cr["invested_pln"]) if cr.get("invested_pln") not in (None, "") else None,
                          min_value=0.0, placeholder="np. 5000")
    if st.button("Zapisz krypto"):
        manual = {str(r["Moneta"]).strip().upper(): float(r["Ilość"]) for _, r in medit.iterrows()
                  if str(r.get("Moneta") or "").strip() and float(r.get("Ilość") or 0) > 0}
        portfolio.setdefault("crypto", {})["manual"] = manual
        portfolio["crypto"]["invested_pln"] = inv
        save_portfolio(portfolio)
        st.session_state.pop("crypto", None)
        flash("Zapisano krypto.")

# -------------------------------------------------------------------- LEGO
with tab_lego:
    from agent import lego as lg

    st.caption("Zestawy kupione do odsprzedaży – poza IKE. Wycenę wpisujesz sam: „wartość rynkowa” ze stron typu "
               "BrickEconomy jest liczona z rynku USA/UE i w Polsce zwykle nie da się za tyle sprzedać. Sprawdzaj "
               "realne ceny na Allegro (zakończone oferty), Promoklocki i fanklocki.pl.")
    lset = lg.LegoSettings.from_config(cfg)
    with st.expander(f"Koszty sprzedaży: prowizja {lset.fee_pct:.0%}, pakowanie {rpt.zl(lset.packaging_pln)}/szt."):
        c1, c2 = st.columns(2)
        lset.fee_pct = c1.number_input("Prowizja platformy (%)", 0.0, 30.0, lset.fee_pct * 100, 0.5,
                                       help="Allegro w kategorii klocków orientacyjnie ok. 10% (sprawdź cennik). "
                                            "OLX / Vinted: 0 dla sprzedającego.") / 100
        lset.packaging_pln = c2.number_input("Pakowanie na sztukę (PLN)", 0.0, 50.0, lset.packaging_pln, 0.5)
        st.caption("Zmiana tutaj działa do zamknięcia karty. Na stałe: config.json → lego.")
    lp = lg.load_lego(portfolio, cfg)
    if lp:
        lp.settings = lset
        days = lp.days_left()
        net_e, prof_e, full_e = lp.total("expected")
        net_r, prof_r, _ = lp.total("retail")
        c1, c2, c3 = st.columns(3)
        c1.metric("Zapłacone", rpt.zl(lp.cost, 0), f"{lp.units} szt. · {len(lp.sets)} zestawy", delta_color="off")
        c2.metric("Po cenie katalogowej", rpt.zl(prof_r, 0) if prof_r is not None else "–",
                  f"zysk netto · {rpt.spct(prof_r / lp.cost if prof_r is not None else None)}", delta_color="off",
                  help="Gdybyś sprzedał wszystko po regularnej cenie LEGO, po prowizji i pakowaniu.")
        c3.metric("Po Twoich cenach", rpt.zl(prof_e, 0) if prof_e is not None else "–",
                  ("zysk netto" + ("" if full_e else " · nie dla wszystkich")) if prof_e is not None
                  else "wpisz ceny w tabeli niżej", delta_color="off")
        st.caption(f"Plan sprzedaży: {lset.sell_target:%m.%Y}"
                   + (f" – za {days} dni (ok. {days / 30.4:.0f} mies.)." if days > 0 else " – czas sprzedawać."))
        from agent.brickset import RETIRED, RETIRING, fetch_sets

        infos, bnotes = fetch_sets(cfg, [x.number for x in lp.sets])
        for n in bnotes:
            st.caption("⚠ " + n)
        if summary := lg.eol_summary(lp, infos):
            st.info(summary)
        status_icon = {RETIRED: "✅", RETIRING: "⏳"}

        for x in lp.sets:
            info = infos.get(x.number)
            with st.container(border=True):
                a, b, c = st.columns([1, 3, 2], vertical_alignment="center")
                a.image(x.image_url, width="stretch")
                eol_line = ""
                if info:
                    eol_line = f"  \n{status_icon.get(info.status(), '📦')} {info.status_short()}"
                    if (m := info.months_retired_at(lset.sell_target)) is not None and m > 0:
                        eol_line += f" · przy sprzedaży ok. {m:.0f} mies. po wycofaniu"
                elif x.eol:
                    eol_line = f"  \nKoniec produkcji: {x.eol}"
                b.markdown(f"**{x.number}** {x.name or (info.name if info else '')}  \n{x.qty} szt. · kupione po "
                           f"{rpt.zl(x.avg_cost)}"
                           + (f" (−{x.discount:.0%} od katalogowej {rpt.zl(x.retail_pln)})" if x.discount is not None
                              else "")
                           + eol_line
                           + f"  \n[Allegro]({x.allegro_url}) · [Brickset]({x.brickset_url})")
                be = x.breakeven(lset)
                lines = [f"Próg opłacalności: **{rpt.zl(be)}**/szt."]
                if x.retail_pln:
                    lines.append(f"Po katalogowej: **{rpt.zl(x.profit(x.retail_pln, lset), 0)}**")
                if x.expected_pln:
                    lines.append(f"Po {rpt.zl(x.expected_pln, 0)}: **{rpt.zl(x.profit(x.expected_pln, lset), 0)}** "
                                 f"({rpt.spct(x.roi(x.expected_pln, lset), 0)})")
                    if (ann := x.annual(x.expected_pln, lset)) is not None:
                        lines.append(f"Rocznie: {rpt.spct(ann)}")
                c.markdown("  \n".join(lines))
                if x.tax_ok(lset) is False:
                    st.warning(f"Sprzedaż w {lset.sell_target:%m.%Y} wypada przed "
                               f"{lg.tax_free_from(x.bought):%d.%m.%Y} – od zysku byłby PIT.")

        with st.expander("Przed sprzedażą – podatek, DAC7, strategia"):
            for n in lp.checklist():
                st.write("• " + n)
    else:
        st.info("Brak zestawów. Wczytaj Lego.xlsx niżej albo dodaj wiersze w tabeli.")

    st.markdown("**Twoje zestawy** – popraw liczby, wpisz realną cenę sprzedaży za sztukę i datę zakupu. "
                "Dodaj wiersz, aby dopisać zestaw; usuń wiersz po sprzedaży.")
    cur = lp.sets if lp else []
    ldf = pd.DataFrame([{
        "Zestaw": x.number, "Nazwa": x.name, "Sztuk": x.qty, "Zapłacono łącznie": x.cost_pln,
        "Cena katalogowa": x.retail_pln, "Twoja cena sprzedaży": x.expected_pln, "Data zakupu": x.bought,
        "Koniec produkcji": x.eol, "Notatka": x.note,
    } for x in cur], columns=["Zestaw", "Twoja cena sprzedaży", "Data zakupu", "Sztuk", "Zapłacono łącznie",
                              "Cena katalogowa", "Nazwa", "Koniec produkcji", "Notatka"])
    ledit = st.data_editor(ldf, hide_index=True, num_rows="dynamic", width="stretch", key="ed_lego", column_config={
        "Zestaw": st.column_config.TextColumn(help="Numer zestawu, np. 75372", required=True, width="small"),
        "Nazwa": st.column_config.TextColumn(width="medium"),
        "Sztuk": st.column_config.NumberColumn(min_value=0, step=1, format="%d"),
        "Zapłacono łącznie": st.column_config.NumberColumn(format="%.2f zł", min_value=0.0,
                                                           help="Suma za wszystkie sztuki tego zestawu"),
        "Cena katalogowa": st.column_config.NumberColumn(format="%.2f zł", min_value=0.0),
        "Twoja cena sprzedaży": st.column_config.NumberColumn(
            format="%.2f zł", min_value=0.0, help="Realna cena za sztukę, za jaką sprzedasz w Polsce (przed prowizją)"),
        "Data zakupu": st.column_config.DateColumn(format="DD.MM.YYYY",
                                                   help="Przy kilku zakupach wpisz ostatni – od niego liczy się pół roku"),
        "Koniec produkcji": st.column_config.TextColumn(help="np. 2025-12 albo „wycofany”"),
    })
    if st.button("Zapisz zestawy LEGO", type="primary"):
        new_sets, bad = [], []
        for _, r in ledit.iterrows():
            num = str(r.get("Zestaw") or "").strip()
            if not num:
                continue
            try:
                d = r.get("Data zakupu")
                new_sets.append(lg.LegoSet(
                    number=num, name=str(r.get("Nazwa") or "").strip(),
                    qty=int(r.get("Sztuk") or 0), cost_pln=float(r.get("Zapłacono łącznie") or 0),
                    retail_pln=None if pd.isna(r.get("Cena katalogowa")) else float(r["Cena katalogowa"]),
                    expected_pln=None if pd.isna(r.get("Twoja cena sprzedaży")) else float(r["Twoja cena sprzedaży"]),
                    bought=None if d is None or pd.isna(d) else pd.Timestamp(d).date(),
                    eol=str(r.get("Koniec produkcji") or "").strip(), note=str(r.get("Notatka") or "").strip()))
            except (TypeError, ValueError):
                bad.append(num)
        if bad:
            st.error("Popraw liczby w wierszach: " + ", ".join(bad))
        else:
            lg.save_sets(portfolio, new_sets)
            save_portfolio(portfolio)
            flash("Zapisano zestawy LEGO. Pomyłka? Zakładka „Portfel” → „Cofnij ostatnią zmianę”.")

    st.markdown("**Wczytaj z Excela** – układ jak w Lego.xlsx: Model | Cena rynkowa | Cena zakupu | Ilość | "
                "Łączna kwota (opcjonalnie Sprzedaż, Data zakupu). Nazwy, notatki i Twoje ceny zostają.")
    lup = st.file_uploader("Lego.xlsx", type=["xlsx"], key="up_lego")
    if lup is not None:
        try:
            imported, lnotes = lg.parse_xlsx(lup)
        except Exception as exc:  # noqa: BLE001
            st.error(f"Nie udało się odczytać pliku: {exc}")
            imported, lnotes = [], []
        for n in lnotes:
            st.info(n)
        if imported:
            merged, lchanges = lg.merge_import(cur, imported)
            if lchanges:
                for ch in lchanges:
                    st.write("• " + ch)
                if st.button("Zapisz import LEGO"):
                    lg.save_sets(portfolio, merged)
                    save_portfolio(portfolio)
                    flash("Wczytano zestawy z Excela.")
            else:
                st.success("Excel zgadza się z zapisanymi zestawami.")

# ------------------------------------------------------------------ wyniki
with tab_perf:
    if st.button("Policz wyniki", width="stretch"):
        with st.spinner("Wyceniam portfel…"):
            st.session_state["perf"] = run(cfg, portfolio, 0.0, with_news=False, with_screener=False,
                                           with_facts=False, with_crypto=False).performance
    perf = st.session_state.get("perf")
    if perf:
        c1, c2, c3 = st.columns(3)
        c1.metric("Wartość IKE", rpt.zl(perf.value_pln, 0))
        c2.metric("Zysk vs wpłaty", rpt.zl(perf.profit_pln, 0), rpt.spct(perf.profit_pct))
        c3.metric("XIRR (rocznie)", rpt.spct(perf.xirr) if perf.xirr is not None else "–")
        if perf.xirr_note:
            st.caption(perf.xirr_note)
    hist = perf_mod.load_history()
    if len(hist) >= 2:
        h = pd.DataFrame(hist).set_index("date")[["value_pln", "deposits_total_pln"]]
        h.columns = ["Wartość", "Suma wpłat"]
        st.line_chart(h)
    else:
        st.caption("Wykres pojawi się po kilku dniach – agent zapisuje wartość portfela przy każdym uruchomieniu.")

# -------------------------------------------------------------- barometr
with tab_fear:
    st.caption("Zamiast opinii z mediów: jak zachowywał się rynek w kolejnych 12 miesiącach, gdy wskaźnik był na "
               "takim poziomie jak dziś. Dane: Yahoo, FRED, alternative.me, CoinMetrics.")
    if st.button("Policz barometr strachu", width="stretch"):
        with st.spinner("Pobieram długie historie (pierwszy raz do ~1 min)…"):
            st.session_state["facts"] = build_facts(cfg)
    f = st.session_state.get("facts")
    if f:
        c1, c2 = st.columns(2)
        c1.metric("Akcje", f"{f.stock_fear:.0f}/100" if f.stock_fear is not None else "–", fear_label(f.stock_fear),
                  delta_color="off")
        c2.metric("Bitcoin", f"{f.btc_fear:.0f}/100" if f.btc_fear is not None else "–", fear_label(f.btc_fear),
                  delta_color="off")
        st.caption("0 = euforia, 100 = największy strach w historii (średnia percentyli wskaźników).")
        for title, items in (("Akcje", f.stocks), ("Bitcoin", f.btc)):
            if not items:
                continue
            st.subheader(title)
            for i in items:
                with st.container(border=True):
                    st.markdown(f"**{i.name}: {i.value_text}** · wyżej niż w {i.percentile:.0f}% historii od {i.since}")
                    st.write(i.verdict())
                    with st.expander("Tabela i wyjaśnienie"):
                        st.caption(f"{i.explanation} Źródło: {i.source}.")
                        rows = [{"Poziom": ("➡ " if b.current else "") + b.label, f"n ({i.sample})": b.n,
                                 "Na plusie": rpt.pct(b.pct_positive, 0), "Mediana": rpt.spct(b.median),
                                 "Najgorzej": rpt.spct(b.worst)} for b in i.buckets + ([i.baseline] if i.baseline else [])]
                        st.dataframe(pd.DataFrame(rows), hide_index=True, width="stretch")
        for w in f.warnings:
            st.warning(w)
        st.caption("Okna 12-miesięczne nakładają się – niezależnych epizodów jest mniej niż „n”. Statystyki opisują "
                   "przeszłość i nie gwarantują przyszłości.")

# ------------------------------------------------------------------ rynek
with tab_market:
    st.caption("Pełna analiza: notowania, makro, komunikaty Fed/EBC, newsy, skaner i barometr. Trwa ok. 0,5–2 min.")
    dep2 = st.number_input("Wpłata do uwzględnienia (PLN)", min_value=0.0, step=100.0, value=0.0, key="dep_full")
    if st.button("Uruchom pełną analizę", width="stretch"):
        with st.spinner("Pobieram dane i newsy…"):
            full = run(cfg, portfolio, dep2, with_news=True, with_screener=True, with_facts=True)
            st.session_state["full"] = full
            st.session_state["facts"] = full.facts
            html_path, _ = rpt.save(full, cfg.path("reports_dir"))
            st.session_state["html"] = html_path
    full = st.session_state.get("full")
    if full:
        if not full.llm_used:
            st.info("Nagłówki nie są oceniane (brak klucza LLM). Darmowy klucz Gemini – instrukcja w README.")
        macro = full.snapshot.macro
        if macro:
            cols = st.columns(min(4, len(macro)))
            for c, m in zip(cols, macro.values()):
                c.metric(m["label"], m["value"], m.get("change_1m"))
        for g in full.assessments.values():
            title = f"{g.label} – sentyment {rpt.SENT.get(g.sentiment, g.sentiment)}" if g.rated else g.label
            with st.expander(title):
                if g.rated:
                    st.write(g.summary)
                for k in g.key_items:
                    st.write(f"• **{k.get('impact', '')}**: {k.get('title', '')} – {k.get('why_it_matters', '')}")
                if g.structural_risk:
                    st.warning(g.structural_risk_note)
                for h in g.headlines[:8]:
                    st.markdown(f"- [{h.title}]({h.url}) · {h.source}")
        if st.session_state.get("html"):
            path = st.session_state["html"]
            st.download_button("Pobierz raport HTML", path.read_bytes(), file_name=path.name, mime="text/html")

# ----------------------------------------------------------------- spółki
with tab_stocks:
    full = st.session_state.get("full")
    st.caption("Lista spółek w config.json → screener.watchlist. To sito do dalszej analizy, nie prognoza. "
               "Zakup zapisz w zakładce „Portfel” (tabela spółek) i popraw wolne środki.")
    if not full:
        st.info("Uruchom pełną analizę w zakładce „Rynek”.")
    else:
        for i in full.ideas:
            with st.container(border=True):
                st.markdown(f"**{i.ticker}** {i.name} · **{i.score}/100** · {i.verdict}")
                if i.pros:
                    st.write("➕ " + "; ".join(i.pros))
                if i.cons:
                    st.write("➖ " + "; ".join(i.cons))
                if i.verdict == OPPORTUNITY and i.position_pln:
                    st.markdown(
                        f"Max pozycja **{rpt.zl(i.position_pln, 0)}** ({i.position_pct:.1%}) · "
                        f"stop **{i.stop_price} {i.currency}** (−{i.stop_dist_pct}%)  \n"
                        f"**Teza:** {i.thesis}  \n**Unieważnienie:** {i.invalidation}"
                    )
                    for r in i.risks:
                        st.write("⚠ " + r)

# ---------------------------------------------------------------- historia
with tab_hist:
    year = date.today().year
    limit = cfg.ike_limit(year)
    dep = deposits_in_year(portfolio, year)
    if limit:
        st.metric(f"Limit IKE {year} – pozostało", rpt.zl(limit - dep, 0), f"wpłacono {rpt.zl(dep, 0)}", delta_color="off")
        st.progress(min(1.0, dep / limit))
        for r in rpt.IkeStatus(year, limit, dep, 0.0).reminders():
            st.warning(r)
    st.markdown("**Wpłaty** – popraw daty i kwoty (np. rozbij sumę sprzed uruchomienia agenta na prawdziwe wpłaty). "
                "Zmiana listy nie zmienia wolnych środków.")
    ddf = pd.DataFrame(portfolio.get("deposits", []), columns=["date", "amount_pln", "note"])
    ddf.columns = ["Data (RRRR-MM-DD)", "Kwota PLN", "Opis"]
    dedit = st.data_editor(ddf, hide_index=True, num_rows="dynamic", width="stretch", key="ed_dep")
    if st.button("Zapisz wpłaty"):
        new, bad = [], []
        for _, row in dedit.iterrows():
            d, amt = str(row.iloc[0] or "").strip()[:10], row.iloc[1]
            if not d and pd.isna(amt):
                continue
            try:
                date.fromisoformat(d)
                new.append({"date": d, "amount_pln": round(float(amt), 2), "note": str(row.iloc[2] or "")})
            except (ValueError, TypeError):
                bad.append(d or "(pusta data)")
        if bad:
            st.error("Popraw daty w formacie RRRR-MM-DD: " + ", ".join(bad))
        else:
            portfolio["deposits"] = sorted(new, key=lambda x: x["date"])
            save_portfolio(portfolio)
            flash("Zapisano wpłaty.")
    st.markdown("**Ostatnie zatwierdzone zakupy**")
    for e in reversed(portfolio.get("executed_orders", [])[-10:]):
        st.write(f"**{e['date']}**: " + ", ".join(f"{o['ticker']} {o['amount_pln']} zł" for o in e["orders"]))

st.divider()
st.caption(rpt.DISCLAIMER)
