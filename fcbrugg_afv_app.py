# fcbrugg_afv_app.py
# -*- coding: utf-8 -*-
"""
FC Brugg – AFV Matchcenter Scraper & Viewer (Selenium-Fallback)

Zeigt alle Ergebnisse und Torschützen von:
  • 1. Mannschaft (3. Liga)
  • Junioren B1 (1. Stärkeklasse)

Quellen: matchcenter.afv.ch (AFV) / matchcenter.football.ch / club.football.ch

Installation (Windows / macOS / Linux):
    pip install -U streamlit requests beautifulsoup4 lxml pandas python-dateutil selenium undetected-chromedriver

Start:
    streamlit run fcbrugg_afv_app.py

Hinweise:
- Nutzt Requests (mit realen Browser-Headern). Wenn 403 (Forbidden), fällt automatisch auf Selenium
  mit undetected-chromedriver zurück (echter Browser → wird praktisch nie geblockt).
- Auto-Refresh optional.
- CSV-Export je Team.
- Schonend zum Server (Caching + Pausen).
"""

from __future__ import annotations
import re
import time
import math
import sys
import urllib.parse
from typing import Optional, List, Dict

import pandas as pd
import requests
from bs4 import BeautifulSoup
from urllib.parse import urljoin
from datetime import datetime
from dateutil import tz
import streamlit as st

# -----------------------------
# Konfiguration
# -----------------------------
BASE_DOMAINS = [
    "https://matchcenter.afv.ch",
    "https://matchcenter.football.ch",
    "https://club.football.ch",
]
BASE_PATH = "/default.aspx"
ASSOCIATION_OID = 5  # AFV
CLUB_V = 242          # FC Brugg Verein-Parameter in AFV/football.ch Matchcenter
TEAM_IDS = {
    "1. Mannschaft (3. Liga)": 29915,
    "Junioren B1 (1. Stärkeklasse)": 29921,
}

# Requests-Session mit realistischen Headern
HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/127.0 Safari/537.36"
    ),
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,image/avif,image/webp,*/*;q=0.8",
    "Accept-Language": "de-CH,de;q=0.9,en;q=0.8",
    "DNT": "1",
    "Upgrade-Insecure-Requests": "1",
}
SESSION = requests.Session()
SESSION.headers.update(HEADERS)

REQUEST_TIMEOUT = 20
REQUEST_SLEEP = 1.2  # Sekunden zwischen Requests

LOCAL_TZ = tz.gettz("Europe/Zurich")

# Regexe
TOR_WORDS = ("Tor", "Eigentor")
SCORER_RE = re.compile(r"Torschütze\s+(.+?)\s*$")
SCORE_RE = re.compile(r"(\d+)\s*:\s*(\d+)")
DATETIME_RE = re.compile(r"(\d{2}\.\d{2}\.\d{4})\s+(\d{2}:\d{2})")
SPIELNUMMER_RE = re.compile(r"Spielnummer\s*:?\s*(\d+)")

# -----------------------------
# Selenium (on-demand)
# -----------------------------

@st.cache_resource(show_spinner=False)
def get_driver(headless: bool = True):
    """Initialisiert einen Chrome über undetected-chromedriver.
    Wird nur erstellt, wenn wirklich gebraucht (Requests blockiert)."""
    try:
        import undetected_chromedriver as uc
        from selenium.webdriver.common.by import By
        from selenium.webdriver.support.ui import WebDriverWait
        from selenium.webdriver.support import expected_conditions as EC
    except Exception as e:
        # Wird später eleganter gehandhabt, wenn import scheitert.
        raise

    options = uc.ChromeOptions()
    if headless:
        options.add_argument("--headless=new")
    options.add_argument("--disable-gpu")
    options.add_argument("--no-sandbox")
    options.add_argument("--window-size=1300,900")
    options.add_argument("--lang=de-CH")
    options.add_argument("--disable-blink-features=AutomationControlled")
    options.add_argument("--user-agent=" + HEADERS["User-Agent"])

    driver = uc.Chrome(options=options)
    driver.set_page_load_timeout(40)
    return driver


def selenium_get_soup(url: str, headless: bool = True) -> BeautifulSoup:
    from selenium.webdriver.common.by import By
    from selenium.webdriver.support.ui import WebDriverWait
    from selenium.webdriver.support import expected_conditions as EC

    driver = get_driver(headless)
    driver.get(url)

    # Warte bis das DOM fertig ist
    WebDriverWait(driver, 30).until(lambda d: d.execute_script("return document.readyState") == "complete")

    # Cookie-Banner? Wenn vorhanden, versuchen etwas wie "Akzeptieren" zu klicken (best effort, non-fatal)
    try:
        # Häufige Bezeichner
        for selector in [
            "button[aria-label*='Akzept']", "button:contains('Akzeptieren')",
            "button[mode='primary']", "#onetrust-accept-btn-handler"
        ]:
            # Selenium unterstützt :contains nicht nativ – wir versuchen JS
            if "contains(" in selector:
                el = driver.execute_script(
                    "return Array.from(document.querySelectorAll('button'))"
                    ".find(b => /Akzeptieren|Accept/i.test(b.textContent))")
            else:
                el = driver.find_element(By.CSS_SELECTOR, selector)
            if el:
                try:
                    el.click()
                    break
                except Exception:
                    pass
    except Exception:
        pass

    html = driver.page_source
    return BeautifulSoup(html, "lxml")

# -----------------------------
# Helper
# -----------------------------

def build_team_trr_url(domain: str, team_id: int) -> str:
    return f"{domain}{BASE_PATH}?a=trr&lng=1&oid={ASSOCIATION_OID}&t={team_id}&v={CLUB_V}"


def http_get_with_fallback(url: str, referer: Optional[str] = None) -> BeautifulSoup:
    """Versucht zuerst Requests; bei 403/Block fällt auf Selenium zurück."""
    if referer:
        SESSION.headers["Referer"] = referer
    else:
        SESSION.headers.pop("Referer", None)

    try:
        resp = SESSION.get(url, timeout=REQUEST_TIMEOUT, allow_redirects=True)
        if resp.status_code == 403:
            # Domain-Fallback mit Requests probieren
            parsed = urllib.parse.urlparse(url)
            path_qs = parsed.path + ("?" + parsed.query if parsed.query else "")
            for dom in BASE_DOMAINS:
                alt = urllib.parse.urljoin(dom, path_qs)
                ref = f"{dom}{BASE_PATH}?lng=1&v={CLUB_V}"
                r2 = SESSION.get(alt, timeout=REQUEST_TIMEOUT, headers={**HEADERS, "Referer": ref})
                if r2.ok:
                    return BeautifulSoup(r2.text, "lxml")
            # Alles geblockt → Selenium
            return selenium_get_soup(url)
        resp.raise_for_status()
        return BeautifulSoup(resp.text, "lxml")
    except Exception:
        # jeglicher andere Fehler → Selenium
        return selenium_get_soup(url)


def is_brugg_team(name: str) -> bool:
    name = (name or "").lower()
    return name.startswith("fc brugg")


def collect_team_match_links(team_id: int) -> List[Dict]:
    last_err = None
    for dom in BASE_DOMAINS:
        try:
            url = build_team_trr_url(dom, team_id)
            soup = http_get_with_fallback(url, referer=f"{dom}{BASE_PATH}?lng=1&v={CLUB_V}")

            links = []
            for a in soup.find_all("a", href=True):
                href = a["href"]
                if "tg=" in href:
                    text = a.get_text(" ", strip=True)
                    if "Brugg" in text:
                        full = urllib.parse.urljoin(f"{dom}{BASE_PATH}", href)
                        links.append({"url": full, "text": text})
            uniq = {it["url"]: it for it in links}
            if uniq:
                return list(uniq.values())
        except Exception as e:
            last_err = e
            continue
    if last_err:
        raise requests.HTTPError(f"Keine Quelle erreichbar: {last_err}")
    return []


def parse_match_page(url: str) -> dict:
    soup = http_get_with_fallback(url)

    # Headertext (für Wettbewerb, Datum/Zeit, Spielnummer, Ort)
    header_text = soup.get_text(" \n", strip=True)
    comp = None
    spielnummer = None
    date_dt = None
    stadium = None

    for line in header_text.split("\n"):
        if line.startswith("Meisterschaft") or "Cup" in line or "Turnier" in line:
            comp = line
            m_dt = DATETIME_RE.search(line)
            if m_dt:
                d, t = m_dt.groups()
                try:
                    date_dt = datetime.strptime(f"{d} {t}", "%d.%m.%Y %H:%M").replace(tzinfo=tz.gettz("Europe/Zurich"))
                except Exception:
                    date_dt = None
            m_sn = SPIELNUMMER_RE.search(line)
            if m_sn:
                spielnummer = m_sn.group(1)
            parts = [p.strip() for p in line.split("-")]
            if len(parts) >= 2:
                stadium = parts[-1]
            break

    # Teamnamen (über <img alt="FC ..."> heuristisch)
    imgs = soup.find_all("img")
    team_names = [img.get("alt", "").strip() for img in imgs if img.get("alt")]
    team_names = [t for t in team_names if len(t) >= 2 and not t.lower().startswith("image:")]
    home, away = (team_names + [None, None])[:2]

    # Ergebnis (erstes plausibles X:Y)
    score = None
    for m in SCORE_RE.finditer(header_text):
        a, b = m.groups()
        if 0 <= int(a) <= 30 and 0 <= int(b) <= 30:
            score = f"{a}:{b}"
            break

    # Ereignis-Log: Torschützen
    goals = []
    for block in soup.find_all(True):
        txt = block.get_text(" ", strip=True)
        if "Torschütze" in txt and any(w in txt for w in TOR_WORDS):
            m_min = re.search(r"(\d{1,2}(?:\'+\d+)?')", txt)
            minute = m_min.group(1) if m_min else ""
            m_team = re.search(r"Tor\s+([^-\n]+?)\s+Torschütze", txt)
            team = (m_team.group(1).strip() if m_team else "").replace("-", "").strip()
            m_scorer = SCORER_RE.search(txt)
            scorer = m_scorer.group(1).strip() if m_scorer else ""
            if scorer:
                goals.append({
                    "minute": minute,
                    "team": team,
                    "scorer": scorer,
                })

    brugg_goals = [g for g in goals if is_brugg_team(g.get("team", ""))]

    return {
        "url": url,
        "competition": comp,
        "datetime": date_dt,
        "spielnummer": spielnummer,
        "stadium": stadium,
        "home": home,
        "away": away,
        "score": score,
        "goals": goals,
        "brugg_goals": brugg_goals,
    }


@st.cache_data(ttl=300, show_spinner=False)
def fetch_team_data(team_id: int) -> List[dict]:
    links = collect_team_match_links(team_id)
    data = []
    for lk in links:
        try:
            data.append(parse_match_page(lk["url"]))
            time.sleep(REQUEST_SLEEP)
        except Exception as e:
            data.append({"url": lk["url"], "error": str(e)})
            time.sleep(REQUEST_SLEEP)
    return data


def rows_from_matches(matches: List[dict], team_label: str) -> pd.DataFrame:
    rows = []
    for m in matches:
        if m.get("error"):
            rows.append({
                "Datum/Zeit": None,
                "Wettbewerb": None,
                "Heim": None,
                "Gast": None,
                "Ergebnis": None,
                "Torschützen FC Brugg": f"Fehler: {m['error']}",
                "Spielnr.": None,
                "Stadion": None,
                "Details": m.get("url"),
            })
            continue

        dt = m.get("datetime")
        dt_str = dt.strftime("%a %d.%m.%Y %H:%M") if isinstance(dt, datetime) else "—"
        comp = (m.get("competition") or "—").split(" - Spielnummer")[0]
        score = m.get("score") or "—"

        brugg_goals = m.get("brugg_goals", [])
        if brugg_goals:
            scorers = ", ".join([
                (f"{g['minute']} {g['scorer']}".strip() if g.get("minute") else g.get("scorer", ""))
                for g in brugg_goals
            ])
        else:
            scorers = ""

        rows.append({
            "Datum/Zeit": dt_str,
            "Wettbewerb": comp,
            "Heim": m.get("home"),
            "Gast": m.get("away"),
            "Ergebnis": score,
            "Torschützen FC Brugg": scorers,
            "Spielnr.": m.get("spielnummer"),
            "Stadion": m.get("stadium"),
            "Details": m.get("url"),
        })

    df = pd.DataFrame(rows)

    def parse_dt(s: str):
        try:
            return datetime.strptime(s, "%a %d.%m.%Y %H:%M")
        except Exception:
            return datetime.min

    if not df.empty:
        df["_sort"] = df["Datum/Zeit"].apply(parse_dt)
        df = df.sort_values("_sort", ascending=False).drop(columns=["_sort"])
    return df

# -----------------------------
# UI (Streamlit)
# -----------------------------

st.set_page_config(page_title="FC Brugg – AFV Sync", page_icon="⚽", layout="wide")

st.title("FC Brugg – Eigene Ergebnisse & Torschützen (AFV)")
st.caption("1. Mannschaft (3. Liga) & Junioren B1 – live aus dem AFV Matchcenter")

with st.sidebar:
    st.subheader("Optionen")
    headless = st.toggle("Headless Browser (Selenium)", value=True, help="Bei 403/Block wird Selenium genutzt. Headless = unsichtbarer Browser.")
    auto = st.toggle("Auto-Refresh alle 2 min", value=False)
    if st.button("🧹 Cache leeren"):
        fetch_team_data.clear()
        st.rerun()

if auto:
    st.experimental_set_query_params(_=int(time.time()))
    st.runtime.legacy_caching.caching._mem_caches.clear()
    st.autorefresh = st.runtime.scriptrunner.add_script_run_ctx # no-op, nur Trigger

team_tabs = st.tabs(list(TEAM_IDS.keys()))
export_frames = {}

for tab, (label, team_id) in zip(team_tabs, TEAM_IDS.items()):
    with tab:
        with st.spinner(f"Lade Spiele für {label}..."):
            # headless-Option wird implizit via get_driver() genutzt, sobald Selenium gebraucht wird
            matches = fetch_team_data(team_id)
            df = rows_from_matches(matches, label)
        st.dataframe(
            df,
            use_container_width=True,
            hide_index=True,
            column_config={
                "Details": st.column_config.LinkColumn("Details", help="Offizielle Match-Seite öffnen"),
            },
        )
        export_frames[label] = df
        st.download_button(
            label=f"📥 Tabelle exportieren – {label} (CSV)",
            data=df.to_csv(index=False).encode("utf-8"),
            file_name=f"fcbrugg_{'1mannschaft' if '3. Liga' in label else 'b1'}_ergebnisse.csv",
            mime="text/csv",
            use_container_width=True,
        )

st.divider()
st.markdown(
    """
**Tipps**
- Falls Torschützen bei sehr frischen Spielen fehlen, probier es nach einigen Minuten erneut – Ereignisse werden oft kurz nach Spielende ergänzt.
- Wenn dein System keine GUI hat oder Chrome fehlt, lasse **Headless** aktiv (Standard). `undetected-chromedriver` lädt eine kompatible Binary nach.
- Bei dauerhaften 403/Blocks kannst du `REQUEST_SLEEP` erhöhen (z. B. 2.0 Sekunden).

**Technik**
- Teamseite `a=trr` → findet alle `tg=`-Matchlinks → pro Match werden Ergebnis & Ereignisse geparst.
- Requests mit echten Browser-Headern. Bei Block (403) → automatischer Selenium-Fallback.
- Cache (5 Min.) + Pausen zwischen Requests.
"""
)
