#!/usr/bin/env python3
"""
GARP Daily Screener (Growth at a Reasonable Price)
==================================================
Esegue uno screening quantitativo globale con i criteri:
  - Settori esclusi: Financial Services, Basic Materials, Energy, Utilities, Real Estate
  - Crescita ricavi ultimi 5 anni: > 10% annuo (CAGR, calcolato sugli anni disponibili, min 3)
  - Crescita ricavi trimestre su trimestre (YoY): > 5%
  - Crescita utili trimestre su trimestre (YoY): > 5%
  - ROE: > 15%
  - Debt/Equity: < 1
  - PEG: < 1
  - Free Cash Flow: > 0

Universo: S&P 500, NASDAQ-100, FTSE MIB, DAX, CAC 40, FTSE 100, AEX,
IBEX 35, SMI, Nikkei 225, Hang Seng (fonte: Wikipedia).

Output: results/YYYY-MM-DD.json, results/latest.json, results/latest.md
Pensato per girare su GitHub Actions ogni sera dopo la chiusura di Wall Street.
"""

import json
import logging
import math
import os
import random
import sys
import threading
import time
import traceback
from concurrent.futures import ThreadPoolExecutor, as_completed
from collections import Counter
from datetime import date, datetime, timezone
from types import SimpleNamespace

import pandas as pd
import requests
import yfinance as yf
from io import StringIO

# ----------------------------- Configurazione -----------------------------

EXCLUDED_SECTORS = {
    "Financial Services",
    "Basic Materials",
    "Energy",
    "Utilities",
    "Real Estate",
}

CRITERIA = {
    "sales_growth_5y_min": 0.10,   # CAGR annuo minimo ricavi (orizzonte pluriennale)
    "sales_qoq_min": 0.05,         # crescita ricavi trimestrale YoY
    "eps_qoq_min": 0.05,           # crescita utili trimestrale YoY
    "roe_min": 0.15,
    "debt_equity_max": 1.0,
    "peg_max": 2.0,                # allargato il 06/11/2026 (era 1.0): PEG 1-2 = fascia "allargata"
    "peg_classico_max": 1.0,
    # 07/11/2026, dal backtest mondiale EODHD (REPORT_screener_finale_2026-11-07)
    "peg_sospetto_sotto": 0.05,    # PEG sotto questa soglia = dato quasi sempre sbagliato: neutro nel punteggio
    "core_mcap_min": 2e9,          # core, top 30 e radar solo da 2 Mld$ in su
    "core_ricavi_trim_min": 0.20,  # core: ricavi del trimestre oltre +20% sull'anno prima
    "core_pct_max52_min": 0.80,    # core: prezzo almeno all'80% del massimo a 52 settimane
    "radar_a_ricavi_trim_min": 0.40,
    "radar_a_cagr_min": 0.15,
    "radar_a_azioni_max": 0.10,    # azioni in circolazione al massimo +10% in un anno       # sotto questa soglia la fascia e' "classica" (il GARP storico)
    "fcf_min": 0.0,
    "min_market_cap": 0,           # nessun filtro dimensionale: universo massimo
    # 08/11/2026, guardia minima di sicurezza (REPORT_punteggi_profili_2026-11-07):
    # fuori da passed, radar A e radar B chi ha azioni +25% in un anno o prezzo
    # sotto il 40% del massimo a 52 settimane (finiscono in esclusi_sicurezza)
    "sicurezza_diluizione_max": 0.25,
    "sicurezza_pct_max52_min": 0.40,
    # stime mancate: con almeno 3 delle ultime 4 trimestrali sotto le stime il
    # titolo resta in passed ma non entra in top 30 né in core
    "stime_mancate_min": 3,
}

MAX_WORKERS = 8
RESULTS_DIR = "results"
INFO_CACHE_PATH = "/tmp/yf_info_cache.json"

# Snapshot dei dati .info condiviso con il moonshot screener (evita di
# rifare ~7.000 chiamate a Yahoo nello stesso job)
INFO_CACHE = {}
CACHE_KEYS = [
    "sector", "industry", "country", "currency", "longName", "shortName",
    "marketCap", "currentPrice", "regularMarketPrice", "returnOnEquity",
    "debtToEquity", "freeCashflow", "revenueGrowth", "earningsQuarterlyGrowth",
    "trailingPegRatio", "trailingPE", "forwardPE", "earningsGrowth",
    "totalRevenue", "grossMargins", "fiftyTwoWeekHigh", "twoHundredDayAverage",
    "totalCash", "totalDebt", "currentRatio", "ebitda",
    # dal 10/10/2026, per la fotografia settimanale dell'universo (dati che
    # non si possono ricostruire a posteriori): sentiment e proprietà
    "sharesOutstanding", "shortPercentOfFloat", "heldPercentInsiders",
    "heldPercentInstitutions", "numberOfAnalystOpinions", "targetMeanPrice",
    "recommendationMean", "forwardEps", "trailingEps", "enterpriseValue",
    # dal 03/11/2026: distingue azioni da fondi/ETF nei controlli di qualità
    "quoteType",
    # dal 08/11/2026: valuta di bilancio. Ricavi, FCF, cassa e debito di Yahoo
    # sono in questa valuta, non in quella di quotazione (currency): serve al
    # Moonshot per convertire i ricavi in dollari (es. TROAX.ST: SEK / EUR)
    "financialCurrency",
]

# ----------------------------- Qualità dei dati -----------------------------
# Dal 03/11/2026 (piano di lavoro, fase 1) un titolo senza dati sufficienti è
# "non valutabile" (errore con tipo), non bocciato in silenzio.

ERROR_THRESHOLD = 0.15      # sopra questa quota di errori il report lo scrive in testa
RETRY_BASE_PAUSE = 15.0     # backoff esponenziale con jitter tra le passate
RETRY_MAX_PAUSE = 120.0


class DataError(Exception):
    """Errore di dati con tipo esplicito (info_vuoto, campi_mancanti)."""

    def __init__(self, tipo, msg):
        super().__init__(msg)
        self.tipo = tipo


def classify_error(err):
    """Tipo di errore da un'eccezione o da un messaggio: limite_frequenza,
    timeout, non_trovato, info_vuoto, campi_mancanti, rete, altro."""
    tipo = getattr(err, "tipo", None)
    if tipo:
        return tipo
    if isinstance(err, BaseException):
        m = f"{type(err).__name__}: {err}".lower()
    else:
        m = str(err).lower()
    if m.startswith(("info_vuoto", "info vuoto")):
        return "info_vuoto"
    if m.startswith(("campi_mancanti", "campi mancanti")):
        return "campi_mancanti"
    if any(k in m for k in ("404", "quote not found", "delisted", "no data found",
                            "no timezone found")):
        return "non_trovato"
    # 401 "Invalid Crumb" / "unable to access this feature": Yahoo blocca l'IP
    if any(k in m for k in ("429", "too many requests", "rate limit", "ratelimit",
                            "401", "unauthorized", "invalid crumb")):
        return "limite_frequenza"
    if any(k in m for k in ("timeout", "timed out", "curl: (28)")):
        return "timeout"
    if "not found" in m:
        return "non_trovato"
    if any(k in m for k in ("connection", "curl: (", "ssl", "resolve host", "network")):
        return "rete"
    if "irrecuperabile" in m:  # parziali scritti prima del 03/11/2026
        return "sconosciuto"
    return "altro"


class _YfErrorLog(logging.Handler):
    """yfinance non solleva gli errori HTTP di .info (429, 401, 404): li scrive
    nel suo logger e restituisce un dizionario quasi vuoto. Qui li teniamo,
    per thread, per risalire alla causa di un .info vuoto."""

    def __init__(self):
        super().__init__(level=logging.WARNING)
        self.local = threading.local()

    def emit(self, record):
        try:
            msgs = getattr(self.local, "msgs", None)
            if msgs is not None and len(msgs) < 20:
                msgs.append(record.getMessage()[:300])
        except Exception:
            pass

    def start(self):
        self.local.msgs = []

    def take(self):
        msgs, self.local.msgs = getattr(self.local, "msgs", None) or [], None
        return msgs


YF_LOG = _YfErrorLog()
logging.getLogger("yfinance").addHandler(YF_LOG)


def fetch_info(tk):
    """tk.info con la causa degli errori HTTP nascosti da yfinance.
    Ritorna (info, messaggi di errore di yfinance)."""
    YF_LOG.start()
    try:
        info = tk.info or {}
    finally:
        msgs = YF_LOG.take()
    return info, msgs


def check_info(info, yf_msgs=()):
    """Controllo di qualità di .info. Solleva DataError se:
      - .info è vuoto (tipo dalla causa HTTP in `yf_msgs`, se nota);
      - mancano campi chiave E yfinance ha avuto un errore transitorio
        (401/429/timeout): .info è parziale, non valutabile;
      - per un'azione manca il prezzo.
    Ritorna l'elenco dei campi chiave mancanti (sector, marketCap) senza
    errore transitorio: il chiamante li tratta come non valutabili solo se
    sono decisivi (vedi missing_is_decisive). Molti strumenti quotati
    (warrant, unit, obbligazioni, investment trust) non hanno settore o
    capitalizzazione per costruzione: restano bocciati come prima.
    Fondi ed ETF (quoteType non EQUITY) non sono mai errori di dati."""
    tipi = [classify_error(m) for m in yf_msgs]
    meaningful = [k for k, v in (info or {}).items()
                  if v is not None and k != "trailingPegRatio"]
    if len(meaningful) < 3:
        for tipo in ("non_trovato", "limite_frequenza", "timeout", "rete"):
            if tipo in tipi:
                raise DataError(tipo, f"{tipo}: .info vuoto; yfinance: "
                                      f"{yf_msgs[tipi.index(tipo)][:200]}")
        raise DataError("info_vuoto", "info_vuoto: .info vuoto (ticker inesistente, "
                                      "delistato o risposta vuota di Yahoo)")
    qt = info.get("quoteType")
    if qt and qt != "EQUITY":
        return []
    price = info.get("currentPrice") or info.get("regularMarketPrice")
    missing = [k for k in ("sector", "marketCap") if info.get(k) is None]
    if price is None:
        missing.append("price")
    if not missing:
        return []
    for tipo in ("limite_frequenza", "timeout", "rete"):
        if tipo in tipi:
            raise DataError(tipo, f"{tipo}: .info parziale (manca {', '.join(missing)}); "
                                  f"yfinance: {yf_msgs[tipi.index(tipo)][:200]}")
    if "price" in missing:
        raise DataError("campi_mancanti", f"campi_mancanti: {', '.join(missing)}")
    return missing


# controlli che dipendono da ciascun campo chiave
FIELD_CHECKS = {"sector": ("sector_ok",), "marketCap": ("mcap_ok",)}


def missing_is_decisive(missing, checks):
    """True se i campi mancanti possono cambiare il verdetto: tutti gli
    altri controlli sono superati. Allora il titolo è non valutabile."""
    if not missing:
        return False
    dep = {c for f in missing for c in FIELD_CHECKS.get(f, ())}
    return all(v for k, v in checks.items() if k not in dep)


def error_result(symbol, index_name, err, **extra):
    """Risultato di un titolo non valutabile, con la causa originale."""
    return {"ticker": symbol, "index": index_name,
            "error": str(err) or type(err).__name__,
            "error_type": classify_error(err), "passed": False, **extra}


def fetch_with_retry(getter, tries=3, base_delay=2.0):
    """Legge un dato Yahoo ripetendo (backoff con jitter) se vuoto o in errore.
    Ritorna (valore o None, ultima eccezione o None)."""
    last = None
    for i in range(tries):
        try:
            v = getter()
            if v is not None and not getattr(v, "empty", False):
                return v, None
        except Exception as e:
            last = e
        if i < tries - 1:
            time.sleep(base_delay * (2 ** i) + random.uniform(0, base_delay))
    return None, last


def _read_tickers(path):
    if not os.path.exists(path):
        return []
    with open(path) as f:
        return [l.split("#")[0].strip() for l in f if l.split("#")[0].strip()]


def watchlist_tickers():
    """Titoli seguiti da vicino: watchlist.txt più portafoglio.txt (opzionale,
    non versionato di default: le posizioni restano fuori dal repo pubblico)."""
    out = []
    for p in ("watchlist.txt", "portafoglio.txt"):
        for t in _read_tickers(p):
            if t not in out:
                out.append(t)
    return out


def previous_passed(results_dir):
    """Promossi dell'ultimo report (results*/latest.json) di quello screener."""
    try:
        with open(os.path.join(results_dir, "latest.json")) as f:
            return {p["ticker"] for p in json.load(f).get("passed", [])}
    except Exception:
        return set()


def priority_tickers(results_dir):
    """Watchlist, portafoglio e promossi di ieri: hanno un tentativo in più."""
    return set(watchlist_tickers()) | previous_passed(results_dir)


def _etype(r):
    return r.get("error_type") or classify_error(r.get("error", ""))


def quality_summary(results, prev_passed):
    """Campi aggiunti al report dal 03/11/2026 (vedi docs/CAMBI_FORMATO.md)."""
    err = {r["ticker"]: r for r in results if r.get("error")}
    per_tipo = Counter(_etype(r) for r in err.values())
    n = len(results)
    wl = [{"ticker": t, "tipo": _etype(err[t]), "errore": err[t].get("error")}
          for t in watchlist_tickers() if t in err]
    return {
        "errori_per_tipo": dict(sorted(per_tipo.items(), key=lambda kv: -kv[1])),
        "errori_pct": round(len(err) / n, 4) if n else 0.0,
        "sospesi_per_dati": sorted(t for t in prev_passed if t in err),
        "watchlist_non_valutabili": wl,
    }


def quality_md_lines(q, errors, analyzed):
    """Righe di testa del latest.md sul controllo di qualità dei dati."""
    lines = []
    if analyzed and errors / analyzed > ERROR_THRESHOLD:
        tipi = ", ".join(f"{k} {v}" for k, v in q["errori_per_tipo"].items())
        lines += [f"> ⚠️ **Qualità dati insufficiente:** {errors} titoli su {analyzed} "
                  f"non valutabili ({errors / analyzed * 100:.1f}%, soglia "
                  f"{ERROR_THRESHOLD * 100:.0f}%). Per tipo: {tipi}. "
                  "Promossi e usciti di oggi vanno letti con cautela.", ""]
    if q["watchlist_non_valutabili"]:
        det = "; ".join(f"{w['ticker']} ({w['tipo']})" for w in q["watchlist_non_valutabili"])
        lines += [f"> ⚠️ **Titoli in watchlist/portafoglio non valutabili oggi:** {det}", ""]
    if q["sospesi_per_dati"]:
        lines += ["Sospesi per dati (promossi ieri, oggi non valutabili: non è una "
                  "bocciatura): " + ", ".join(q["sospesi_per_dati"]), ""]
    return lines

WIKI = "https://en.wikipedia.org/wiki/"

# ----------------------------- Universo titoli -----------------------------


UA_HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                  "(KHTML, like Gecko) Chrome/126.0 Safari/537.36 GARP-screener/1.0",
    "Accept-Language": "en-US,en;q=0.9",
}


def _read_wiki_tables(page: str):
    """Wikipedia rifiuta lo user-agent di default di urllib: usiamo requests
    con intestazioni da browser e poi parsiamo l'HTML."""
    url = WIKI + page
    resp = requests.get(url, headers=UA_HEADERS, timeout=30)
    resp.raise_for_status()
    return pd.read_html(StringIO(resp.text))


def _first_col(df, candidates):
    for c in candidates:
        for col in df.columns:
            name = str(col[-1] if isinstance(col, tuple) else col).strip().lower()
            if name == c.lower():
                return df[col]
    return None


def _extract(page, candidates, suffix="", transform=None):
    """Estrae i ticker da una pagina Wikipedia, cercando la colonna giusta."""
    tickers = []
    try:
        for df in _read_wiki_tables(page):
            col = _first_col(df, candidates)
            if col is None or len(col) < 10:
                continue
            for raw in col.dropna().astype(str):
                t = raw.strip().split("[")[0].strip()
                if not t or t.lower() == "nan" or len(t) > 12:
                    continue
                if transform:
                    t = transform(t)
                if suffix and not t.endswith(suffix):
                    t = t + suffix
                tickers.append(t)
            if len(tickers) >= 10:
                break
    except Exception as e:
        print(f"[WARN] Universo {page}: {e}", file=sys.stderr)
    return tickers


def _us_full_listing():
    """Tutti i titoli quotati USA (NASDAQ + NYSE + AMEX) dal symbol directory
    ufficiale di Nasdaq Trader. Esclude ETF, test issue e strumenti derivati
    (warrant, preferred, unit)."""
    tickers = []
    sources = [
        # dal 03/12/2026 l'https risponde con una pagina anti-bot (Incapsula): si usa l'FTP ufficiale
        ("ftp://ftp.nasdaqtrader.com/SymbolDirectory/nasdaqlisted.txt", "Symbol", "ETF", "Test Issue"),
        ("ftp://ftp.nasdaqtrader.com/SymbolDirectory/otherlisted.txt", "ACT Symbol", "ETF", "Test Issue"),
    ]
    for url, sym_col, etf_col, test_col in sources:
        try:
            # 3 tentativi: il 03/12/2026 un solo errore di rete ha tolto ~6.400
            # titoli USA dall'universo (3.524 invece di ~9.970)
            resp = None
            for tentativo in range(3):
                try:
                    import urllib.request
                    with urllib.request.urlopen(url, timeout=60) as r:
                        testo = r.read().decode("latin-1")
                    if "|" not in testo.splitlines()[0]:
                        raise RuntimeError("risposta non in formato elenco")
                    resp = testo
                    break
                except Exception as e:
                    print(f"[WARN] US listing {url} tentativo {tentativo + 1}: {e}", file=sys.stderr)
                    resp = None
                    time.sleep(20 * (tentativo + 1))
            if resp is None:
                raise RuntimeError("nessun tentativo riuscito")
            lines = resp.splitlines()
            header = lines[0].split("|")
            idx_sym = header.index(sym_col)
            idx_etf = header.index(etf_col) if etf_col in header else None
            idx_test = header.index(test_col) if test_col in header else None
            for line in lines[1:]:
                parts = line.split("|")
                if len(parts) <= idx_sym or line.startswith("File Creation"):
                    continue
                if idx_etf is not None and len(parts) > idx_etf and parts[idx_etf] == "Y":
                    continue  # ETF
                if idx_test is not None and len(parts) > idx_test and parts[idx_test] == "Y":
                    continue  # test issue
                sym = parts[idx_sym].strip()
                # esclude preferred/warrant/unit e simboli anomali
                if not sym or len(sym) > 5 or any(c in sym for c in "$^~="):
                    continue
                tickers.append(sym.replace(".", "-"))
        except Exception as e:
            print(f"[WARN] US listing {url}: {e}", file=sys.stderr)
    if len(tickers) < 3000:
        riserva = _us_from_snapshot()
        if riserva:
            print(f"[WARN] US listing incompleto ({len(tickers)}): uso la fotografia "
                  f"settimanale ({len(riserva)} titoli)", file=sys.stderr)
            tickers = sorted(set(tickers) | set(riserva))
    return tickers


def _us_from_snapshot():
    """Riserva: i titoli 'USA (altre quotate)' dell'ultima fotografia settimanale."""
    import glob
    files = sorted(glob.glob(os.path.join("snapshots", "universo", "*.csv.gz")))
    if not files:
        return []
    try:
        df = pd.read_csv(files[-1], usecols=["ticker", "index"])
        return df.loc[df["index"] == "USA (altre quotate)", "ticker"].dropna().astype(str).tolist()
    except Exception as e:
        print(f"[WARN] fotografia universo illeggibile: {e}", file=sys.stderr)
        return []


EU_EXCHANGES = {  # regione Yahoo -> borsa principale
    "it": "MIL", "de": "GER", "fr": "PAR", "gb": "LSE", "nl": "AMS", "es": "MCE",
    "se": "STO", "no": "OSL", "dk": "CPH", "fi": "HEL", "ch": "EBS", "be": "BRU",
    "at": "VIE", "pt": "LIS",
}
EU_CURRENCIES = {"EUR", "GBP", "CHF", "SEK", "NOK", "DKK"}


def _europe_listing(min_mcap=150e6):
    """Medie e piccole aziende europee dallo screener di Yahoo (gli indici
    Wikipedia coprono solo le ~300 blue chip). Scarta le doppie quotazioni
    di società estere (prefissi 1xxx.MI / 0xxx.L, bilancio in valute non
    europee) e tiene, per ogni società, la quotazione più liquida."""
    from yfinance import EquityQuery as Q
    best = {}
    for reg, ex in EU_EXCHANGES.items():
        q = Q("and", [Q("eq", ["region", reg]), Q("is-in", ["exchange", ex]),
                      Q("gte", ["intradaymarketcap", min_mcap])])
        off = 0
        try:
            while True:
                r = yf.screen(q, size=250, offset=off, sortField="intradaymarketcap", sortAsc=False)
                quotes = r.get("quotes") or []
                for x in quotes:
                    sym = x.get("symbol") or ""
                    if x.get("quoteType") != "EQUITY" or x.get("financialCurrency") not in EU_CURRENCIES:
                        continue
                    if sym[:1].isdigit():  # mercati esteri di Milano/Londra
                        continue
                    name = (x.get("longName") or x.get("shortName") or sym).lower().strip()
                    px = (x.get("regularMarketPrice") or 0) / (100 if x.get("currency") == "GBp" else 1)
                    liq = px * (x.get("averageDailyVolume3Month") or 0)
                    if name not in best or liq > best[name][1]:
                        best[name] = (sym, liq)
                off += 250
                if not quotes or off >= (r.get("total") or 0):
                    break
        except Exception as e:
            print(f"[WARN] Europa {reg}: {e}", file=sys.stderr)
    return sorted(s for s, _ in best.values())


def build_universe():
    """Costruisce l'universo globale. Ogni indice è opzionale: se una fonte
    fallisce si prosegue con le altre."""
    u = {}

    u["S&P 500"] = _extract(
        "List_of_S%26P_500_companies", ["Symbol"],
        transform=lambda t: t.replace(".", "-"),  # BRK.B -> BRK-B
    )
    u["NASDAQ-100"] = _extract(
        "Nasdaq-100", ["Ticker", "Symbol"],
        transform=lambda t: t.replace(".", "-"),
    )
    u["FTSE MIB"] = _extract("FTSE_MIB", ["Ticker", "Symbol"], suffix=".MI",
                             transform=lambda t: t.replace("BIT:", "").strip())
    u["DAX"] = _extract("DAX", ["Ticker", "Symbol"], suffix=".DE")
    u["CAC 40"] = _extract("CAC_40", ["Ticker", "Symbol"], suffix=".PA")
    u["FTSE 100"] = _extract(
        "FTSE_100_Index", ["Ticker", "EPIC", "Symbol"], suffix=".L",
        transform=lambda t: t.replace(".", "-").rstrip("-"),
    )
    u["AEX"] = _extract("AEX_index", ["Ticker symbol", "Ticker", "Symbol"], suffix=".AS")
    u["IBEX 35"] = _extract("IBEX_35", ["Ticker", "Symbol"], suffix=".MC")
    u["SMI"] = _extract("Swiss_Market_Index", ["Ticker", "Symbol"], suffix=".SW")
    u["Nikkei 225"] = _extract(
        "Nikkei_225", ["Ticker symbol", "Ticker", "Symbol", "Code"], suffix=".T",
        transform=lambda t: t.replace("TYO:", "").strip(),
    )
    u["Hang Seng"] = _extract(
        "Hang_Seng_Index", ["Ticker", "Symbol", "Code"], suffix=".HK",
        transform=lambda t: t.replace("SEHK:", "").strip().zfill(4),
    )

    # Per ultimo, così i membri degli indici mantengono l'etichetta dell'indice
    u["Europa (mid/small)"] = _europe_listing()
    u["USA (altre quotate)"] = _us_full_listing()

    tickers = {}
    for index_name, lst in u.items():
        print(f"  {index_name}: {len(lst)} titoli")
        for t in lst:
            tickers.setdefault(t, index_name)
    return tickers  # {ticker: indice}


# ----------------------------- Screening -----------------------------


REVENUE_ROWS = ("Total Revenue", "Operating Revenue")


def revenue_row(inc):
    """Riga dei ricavi del bilancio: "Total Revenue", altrimenti "Operating Revenue".
    Dal 05-08/12/2026 Yahoo non restituisce più TotalRevenue (yfinance issue
    #3095); OperatingRevenue coincide per le non finanziarie, e il settore
    finanziario è già escluso. Ritorna la serie ordinata o None."""
    if inc is None or getattr(inc, "empty", True):
        return None
    for name in REVENUE_ROWS:
        if name in inc.index:
            row = inc.loc[name].dropna().sort_index()
            if len(row):
                return row
    return None


def sales_cagr_multi_year(tk: yf.Ticker):
    """CAGR dei ricavi sugli anni fiscali disponibili (yfinance ne espone ~4).
    Richiede almeno 3 anni di dati; ritorna None se non calcolabile."""
    try:
        rev = revenue_row(tk.income_stmt)
        if rev is None or len(rev) < 3:
            return None
        first, last = float(rev.iloc[0]), float(rev.iloc[-1])
        years = (rev.index[-1] - rev.index[0]).days / 365.25
        if first <= 0 or years < 1.5:
            return None
        return (last / first) ** (1.0 / years) - 1.0
    except Exception:
        return None


def compute_peg(info):
    peg = info.get("trailingPegRatio")
    if peg is not None and not (isinstance(peg, float) and math.isnan(peg)):
        return float(peg), "trailingPegRatio"
    # Fallback: PE / crescita utili attesa (in %)
    pe = info.get("trailingPE") or info.get("forwardPE")
    growth = info.get("earningsGrowth")
    if pe and growth and growth > 0:
        return float(pe) / (float(growth) * 100.0), "PE/earningsGrowth"
    return None, None


def shares_change_1y(tk):
    """Variazione delle azioni in circolazione tra gli ultimi due bilanci annuali."""
    try:
        bs = tk.balance_sheet
        for name in ("Ordinary Shares Number", "Share Issued"):
            if bs is not None and not bs.empty and name in bs.index:
                row = bs.loc[name].dropna().sort_index()
                if len(row) >= 2 and float(row.iloc[-2]) > 0:
                    return float(row.iloc[-1]) / float(row.iloc[-2]) - 1.0
                return None
    except Exception:
        pass
    return None


def missed_estimates(eh):
    """Trimestrali sotto le stime fra le ultime 4 (08/11/2026). Il segno è
    utile effettivo meno stima (se Yahoo li dà), altrimenti surprisePercent:
    così una perdita minore del previsto conta come stima battuta.
    Ritorna {stime_mancate_4t, sorprese_4t_n}, None se non c'è storico."""
    out = {"stime_mancate_4t": None, "sorprese_4t_n": None}
    try:
        if eh is None or getattr(eh, "empty", True):
            return out
        eh = eh.sort_index()
        if {"epsActual", "epsEstimate"} <= set(eh.columns):
            diff = (eh["epsActual"] - eh["epsEstimate"]).dropna()
        elif "surprisePercent" in eh.columns:
            diff = eh["surprisePercent"].dropna()
        else:
            return out
        last4 = diff.tail(4)
        if len(last4):
            out["stime_mancate_4t"] = int((last4 < 0).sum())
            out["sorprese_4t_n"] = int(len(last4))
    except Exception:
        pass
    return out


def _numero(x):
    """True se x è un numero vero (non None, non NaN, non booleano)."""
    return (isinstance(x, (int, float)) and not isinstance(x, bool)
            and not math.isnan(x))


def pct_max_52s_da_storico(tk):
    """Prezzo / massimo a 52 settimane ricalcolato dallo storico prezzi di un
    anno, rettificato per i frazionamenti (08/11/2026). Il fiftyTwoWeekHigh di
    Yahoo (.info) dopo un frazionamento resta per mesi sul prezzo vecchio:
    FCIT.L (4:1 l'11/05/2026) ha massimo .info 1351 contro 356 rettificato,
    quindi 0,24 invece di 0,92. Massimo = High più alto dell'anno, prezzo =
    ultima chiusura, dalla stessa serie (stessa unità, es. GBp). Prezzi non
    rettificati per i dividendi (auto_adjust=False), come il massimo di .info.
    None se lo storico non c'è."""
    try:
        h, _ = fetch_with_retry(lambda: tk.history(period="1y", auto_adjust=False))
        if h is None or "High" not in h or "Close" not in h:
            return None
        high = h["High"].dropna()
        close = h["Close"].dropna()
        if high.empty or close.empty:
            return None
        mx, last = float(high.max()), float(close.iloc[-1])
        if not (mx > 0 and last > 0):
            return None
        return last / mx
    except Exception:
        return None


def pct_max_52s_guardia(r):
    """Prezzo/massimo usato dalla guardia e dal core: il valore verificato sullo
    storico (`pct_max_52s_verificato`) se c'è, altrimenti `pct_max_52s`."""
    v = r.get("pct_max_52s_verificato")
    if _numero(v):
        return v
    v = r.get("pct_max_52s")
    return v if _numero(v) else None


def safety_reasons(r):
    """Guardia minima di sicurezza (08/11/2026): motivi di esclusione.
    - "diluizione": azioni in circolazione oltre +25% in un anno
      (`variazione_azioni_1a`);
    - "lontano_dal_massimo": prezzo sotto il 40% del massimo a 52 settimane
      (`pct_max_52s_verificato` se c'è, altrimenti `pct_max_52s`).
    Un dato mancante non esclude. Lista vuota = nessun motivo."""
    motivi = []
    dil = r.get("variazione_azioni_1a")
    if _numero(dil) and dil > CRITERIA["sicurezza_diluizione_max"]:
        motivi.append("diluizione")
    pm = pct_max_52s_guardia(r)
    if pm is not None and pm < CRITERIA["sicurezza_pct_max52_min"]:
        motivi.append("lontano_dal_massimo")
    return motivi


# nomi dei due dati della guardia, come compaiono in sicurezza_dati_mancanti
DATI_SICUREZZA = ("pct_max_52s", "variazione_azioni_1a")
DATI_SICUREZZA_IT = {"pct_max_52s": "prezzo/massimo a 52 settimane",
                     "variazione_azioni_1a": "variazione delle azioni in un anno"}


def safety_missing(r):
    """Dati della guardia che mancano (08/11/2026): sottoinsieme di
    ["pct_max_52s", "variazione_azioni_1a"]. Il prezzo/massimo conta come
    presente se c'è `pct_max_52s` o `pct_max_52s_verificato`."""
    out = []
    if pct_max_52s_guardia(r) is None:
        out.append("pct_max_52s")
    if not _numero(r.get("variazione_azioni_1a")):
        out.append("variazione_azioni_1a")
    return out


def safety_missing_text(mancanti):
    """'manca la variazione delle azioni in un anno' e simili, in italiano."""
    nomi = [DATI_SICUREZZA_IT.get(k, k) for k in mancanti]
    if not nomi:
        return ""
    if len(nomi) == 1:
        return f"manca {nomi[0]}"
    return "mancano " + " e ".join(nomi)


def safety_flag(r, motivi):
    """False se c'è un motivo di esclusione, True se almeno uno dei due dati
    c'è e va bene, None se mancano entrambi (non verificabile). Se ne manca
    uno solo lo dice `sicurezza_dati_mancanti`."""
    if motivi:
        return False
    return None if len(safety_missing(r)) == len(DATI_SICUREZZA) else True


def safety_note(r, motivi):
    """Spiegazione in italiano dei motivi di esclusione."""
    parti = []
    if "diluizione" in motivi:
        parti.append(f"azioni in circolazione +{r['variazione_azioni_1a'] * 100:.0f}% in un anno "
                     f"(soglia +{CRITERIA['sicurezza_diluizione_max'] * 100:.0f}%)")
    if "lontano_dal_massimo" in motivi:
        testo = (f"prezzo al {pct_max_52s_guardia(r) * 100:.0f}% del massimo a 52 settimane "
                 f"(soglia {CRITERIA['sicurezza_pct_max52_min'] * 100:.0f}%")
        if _numero(r.get("pct_max_52s_verificato")):
            testo += ", verificato sullo storico prezzi)"
        elif "pct_max_52s_verificato" in r:
            testo += "; massimo di Yahoo, storico prezzi non disponibile per la verifica)"
        else:
            testo += ")"
        parti.append(testo)
    return "; ".join(parti)


def safety_fields(r):
    """I campi della guardia per un titolo: sicurezza_ok, sicurezza_motivi,
    sicurezza_nota, sicurezza_dati_mancanti."""
    motivi = safety_reasons(r)
    return {"sicurezza_ok": safety_flag(r, motivi), "sicurezza_motivi": motivi,
            "sicurezza_nota": safety_note(r, motivi),
            "sicurezza_dati_mancanti": safety_missing(r)}


def apply_safety(rows, lista):
    """Divide `rows` in (ammessi, esclusi) secondo la guardia di sicurezza.
    Su ogni titolo scrive sicurezza_ok (True, False, oppure None se mancano sia
    prezzo/massimo sia diluizione), sicurezza_motivi e sicurezza_dati_mancanti
    (dati della guardia che mancano, anche uno solo); sugli esclusi anche
    esclusa_sicurezza, sicurezza_nota e lista_origine."""
    ammessi, esclusi = [], []
    for r in rows:
        motivi = safety_reasons(r)
        r["sicurezza_ok"] = safety_flag(r, motivi)
        r["sicurezza_motivi"] = motivi
        r["sicurezza_dati_mancanti"] = safety_missing(r)
        if motivi:
            r["esclusa_sicurezza"] = True
            r["sicurezza_nota"] = safety_note(r, motivi)
            r["lista_origine"] = lista
            esclusi.append(r)
        else:
            ammessi.append(r)
    return ammessi, esclusi


def estimate_metrics(tk, info):
    """Dalle stime degli analisti (eps_trend): crescita EPS attesa anno
    prossimo / anno corrente, PEG prospettico = P/E forward / crescita attesa
    in %, revisione a 90 giorni della stima dell'anno prossimo. Aggiunti il
    10/10/2026: il PEG trailing dello screener può essere falsato da poste
    una tantum (caso COCO) e le revisioni sono il segnale più predittivo."""
    out = {"crescita_eps_attesa": None, "peg_prospettico": None, "revisione_stime_90g": None,
           "sorpresa_utili_ultimo": None, "sorpresa_utili_media4": None,
           "stime_mancate_4t": None, "sorprese_4t_n": None}
    try:
        # sorprese sugli utili (Yahoo ne conserva solo 4 trimestri: vanno salvate ora)
        eh = tk.earnings_history
        if eh is not None and not eh.empty and "surprisePercent" in eh.columns:
            sp = eh["surprisePercent"].dropna()
            if len(sp):
                out["sorpresa_utili_ultimo"] = float(sp.iloc[-1])
                out["sorpresa_utili_media4"] = float(sp.tail(4).mean())
        out.update(missed_estimates(eh))
    except Exception:
        pass
    try:
        tr = tk.eps_trend
        if tr is None or tr.empty or "+1y" not in tr.index:
            return out
        nxt = tr.loc["+1y"]
        cur0 = tr.loc["0y"].get("current") if "0y" in tr.index else None
        cur1, ago90 = nxt.get("current"), nxt.get("90daysAgo")
        if cur0 and cur1 and cur0 > 0:
            g = float(cur1) / float(cur0) - 1.0
            out["crescita_eps_attesa"] = g
            fpe = info.get("forwardPE")
            if fpe and fpe > 0 and g > 0:
                out["peg_prospettico"] = float(fpe) / (g * 100.0)
        if cur1 is not None and ago90 and ago90 > 0:
            out["revisione_stime_90g"] = float(cur1) / float(ago90) - 1.0
    except Exception:
        pass
    return out


def write_snapshot(screener, rows):
    """Fotografia giornaliera dei promossi (e near miss) con le metriche
    prospettiche: fra 6-12 mesi permette un backtest senza senno di poi."""
    import csv
    folder = os.path.join("snapshots", screener)
    os.makedirs(folder, exist_ok=True)
    today = date.today().isoformat()
    fields = ["date", "stato", "ticker", "price", "market_cap", "peg", "peg_prospettico",
              "crescita_eps_attesa", "revisione_stime_90g", "sorpresa_utili_ultimo",
              "sorpresa_utili_media4", "fcf_yield", "score",
              "revenue_growth_qoq_yoy", "pct_of_52w_high", "criteri_nuovi",
              "fascia_peg", "punteggio_garp", "top30", "core", "peg_sospetto", "pct_max_52s",
              # 08/11/2026: guardia di sicurezza e stime mancate (vuote nel Moonshot)
              "sicurezza_ok", "stime_mancate", "stime_mancate_4t", "variazione_azioni_1a",
              # 08/11/2026: prezzo/massimo ricalcolato sullo storico (frazionamenti)
              "pct_max_52s_verificato"]
    with open(os.path.join(folder, f"{today}.csv"), "w", newline="") as f:
        w = csv.DictWriter(f, fieldnames=fields, extrasaction="ignore")
        w.writeheader()
        for r in rows:
            w.writerow({**r, "date": today, "criteri_nuovi": ",".join(r.get("criteri_nuovi") or [])})


SCORES_FIELDS = ["date", "ticker", "stato", "punteggio_garp", "core", "top30", "radar_a", "radar_b",
                 "fascia_peg", "peg_sospetto", "stime_mancate", "stime_mancate_4t", "sorprese_4t_n",
                 "riacquisti_netti", "sicurezza_ok", "sicurezza_motivi", "pct_max_52s",
                 "variazione_azioni_1a", "n_check_falliti", "check_falliti",
                 "pct_max_52s_verificato", "sicurezza_dati_mancanti"]


def write_scores_snapshot(results, folder=os.path.join("snapshots", "punteggi")):
    """Fotografia di ogni sera (dal 08/11/2026) dei valori DERIVATI per tutti i
    titoli analizzati dal GARP senza errore: punteggio, liste (core, top 30,
    radar), avvisi, guardia di sicurezza, prezzo/massimo e diluizione. Non
    contiene dati grezzi: serve a verificare in futuro punteggio e guardia
    sui dati di allora. File: snapshots/punteggi/<data>.csv.gz."""
    import csv
    import gzip
    import io
    today = date.today().isoformat()

    def cell(v):
        if v is None or (isinstance(v, float) and math.isnan(v)):
            return ""
        if isinstance(v, float):
            return round(v, 4)
        return v

    buf = io.StringIO()
    w = csv.DictWriter(buf, fieldnames=SCORES_FIELDS, lineterminator="\n")
    w.writeheader()
    n = 0
    for r in sorted((r for r in results if not r.get("error") and r.get("ticker")),
                    key=lambda r: str(r["ticker"])):
        falliti = [k for k, v in (r.get("checks") or {}).items() if not v]
        if r.get("passed"):
            stato = "passed"
        elif r.get("esclusa_sicurezza") and r.get("lista_origine") == "garp":
            stato = "esclusa_sicurezza"
        elif len(falliti) == 1:
            stato = "near_miss"
        else:
            stato = "bocciato"
        motivi = r.get("sicurezza_motivi")
        if motivi is None:
            motivi = safety_reasons(r)
        sic = safety_flag(r, motivi)
        w.writerow({k: cell(r.get(k)) for k in SCORES_FIELDS} | {
            "date": today, "ticker": r["ticker"], "stato": stato,
            "radar_a": bool(r.get("radar_a")), "radar_b": bool(r.get("radar_b")),
            "sicurezza_ok": "" if sic is None else sic,
            "sicurezza_motivi": ",".join(motivi),
            "sicurezza_dati_mancanti": ",".join(safety_missing(r)),
            "n_check_falliti": len(falliti) if r.get("checks") else "",
            "check_falliti": ",".join(falliti),
        })
        n += 1
    os.makedirs(folder, exist_ok=True)
    path = os.path.join(folder, f"{today}.csv.gz")
    with open(path, "wb") as f:
        f.write(gzip.compress(buf.getvalue().encode("utf-8"), mtime=0))
    print(f"Fotografia punteggi: {n} titoli -> {path}")
    return path


def fcf_yield(fcf, mcap):
    """Flusso di cassa libero / capitalizzazione (Yartseva 2025: tra i
    predittori dei multibagger). Solo tracciato, non entra nei filtri."""
    return fcf / mcap if fcf is not None and mcap else None


def write_watchlist_snapshot():
    """Ogni sera: metriche prospettiche dei titoli in watchlist.txt (portafoglio
    e candidati discussi), che spesso non sono fra i promossi."""
    if not os.path.exists("watchlist.txt"):
        return
    with open("watchlist.txt") as f:
        tickers = [l.split("#")[0].strip() for l in f if l.split("#")[0].strip()]
    rows = []
    for t in tickers:
        try:
            tk = yf.Ticker(t)
            info = tk.info or {}
            price = info.get("currentPrice") or info.get("regularMarketPrice")
            high = info.get("fiftyTwoWeekHigh")
            rows.append({"ticker": t, "price": price, "market_cap": info.get("marketCap"),
                         "pct_of_52w_high": price / high if price and high else None,
                         "revenue_growth_qoq_yoy": info.get("revenueGrowth"),
                         "fcf_yield": fcf_yield(info.get("freeCashflow"), info.get("marketCap")),
                         **estimate_metrics(tk, info)})
        except Exception as e:
            print(f"[WARN] watchlist {t}: {e}", file=sys.stderr)
        time.sleep(1)
    write_snapshot("watchlist", [dict(r, stato="watchlist") for r in rows])
    print(f"Fotografia watchlist: {len(rows)} titoli")


def write_universe_snapshot(results):
    """Fotografia SETTIMANALE (venerdì, o se non ne esiste ancora una) dei
    dati .info di tutto l'universo, dai parziali degli shard: base per
    testare in futuro qualsiasi filtro sui dati come erano allora."""
    import glob
    folder = os.path.join("snapshots", "universo")
    if date.today().weekday() != 4 and glob.glob(os.path.join(folder, "*.csv.gz")):
        return
    pdir = os.environ.get("PARTIALS_DIR", "partials")
    info = {}
    for fp in glob.glob(os.path.join(pdir, "info-*.json")):
        with open(fp) as f:
            info.update(json.load(f))
    if not info:
        print("[WARN] fotografia universo: nessun file info-*.json", file=sys.stderr)
        return
    idx = {r.get("ticker"): r.get("index") for r in results}
    df = pd.DataFrame.from_dict(info, orient="index")
    df.insert(0, "index", [idx.get(t) for t in df.index])
    df.insert(0, "date", date.today().isoformat())
    os.makedirs(folder, exist_ok=True)
    path = os.path.join(folder, f"{date.today().isoformat()}.csv.gz")
    df.to_csv(path, index_label="ticker", compression="gzip")
    print(f"Fotografia universo: {len(df)} ticker -> {path}")


def radar_b_candidate(checks, peg, mcap):
    """Candidato al radar B: fermato SOLO dal PEG (PEG positivo), da 2 Mld$ in su.
    Stessa regola che make_report applica ai near_miss."""
    fails = [k for k, v in checks.items() if not v]
    return (fails == ["peg_ok"] and peg is not None and peg > 0
            and mcap is not None and mcap >= CRITERIA["core_mcap_min"])


def screen_ticker(symbol, index_name):
    """Stage 1: filtri da .info. Ritorna dict con esito e metriche."""
    try:
        tk = yf.Ticker(symbol)
        info, yf_msgs = fetch_info(tk)
        if info.get("marketCap") is not None or info.get("regularMarketPrice") is not None:
            INFO_CACHE[symbol] = {k: info.get(k) for k in CACHE_KEYS}
        missing = check_info(info, yf_msgs)  # .info vuoto o parziale: non valutabile

        sector = info.get("sector")
        mcap = info.get("marketCap")
        roe = info.get("returnOnEquity")
        de = info.get("debtToEquity")  # in percento (es. 45.3)
        fcf = info.get("freeCashflow")
        rev_g = info.get("revenueGrowth")           # trimestrale YoY (frazione)
        eps_g = info.get("earningsQuarterlyGrowth")  # trimestrale YoY (frazione)
        peg, peg_src = compute_peg(info)

        checks = {}
        checks["sector_ok"] = sector is not None and sector not in EXCLUDED_SECTORS
        checks["mcap_ok"] = mcap is not None and mcap >= CRITERIA["min_market_cap"]
        checks["roe_ok"] = roe is not None and roe > CRITERIA["roe_min"]
        checks["de_ok"] = de is not None and (de / 100.0) < CRITERIA["debt_equity_max"]
        checks["fcf_ok"] = fcf is not None and fcf > CRITERIA["fcf_min"]
        checks["rev_qoq_ok"] = rev_g is not None and rev_g > CRITERIA["sales_qoq_min"]
        checks["eps_qoq_ok"] = eps_g is not None and eps_g > CRITERIA["eps_qoq_min"]
        checks["peg_ok"] = peg is not None and 0 < peg < CRITERIA["peg_max"]

        if missing_is_decisive(missing, checks):
            # passerebbe lo stadio 1 se ci fossero i campi mancanti
            raise DataError("campi_mancanti", f"campi_mancanti: {', '.join(missing)}")
        stage1_pass = all(checks.values())

        result = {
            "ticker": symbol,
            "name": info.get("longName") or info.get("shortName"),
            "index": index_name,
            "sector": sector,
            "industry": info.get("industry"),
            "country": info.get("country"),
            "currency": info.get("currency"),
            "market_cap": mcap,
            "price": info.get("currentPrice") or info.get("regularMarketPrice"),
            "roe": roe,
            "debt_to_equity": (de / 100.0) if de is not None else None,
            "free_cash_flow": fcf,
            "fcf_yield": fcf_yield(fcf, mcap),
            "revenue_growth_qoq_yoy": rev_g,
            "eps_growth_qoq_yoy": eps_g,
            "peg": peg,
            "peg_source": peg_src,
            "checks": checks,
            "stage1_pass": stage1_pass,
        }

        # Stage 2 (solo per chi passa lo stage 1): CAGR pluriennale dei ricavi
        if stage1_pass:
            inc, inc_err = fetch_with_retry(lambda: tk.income_stmt)
            if inc is None:
                # senza bilancio annuale il titolo non è valutabile, non bocciato
                return error_result(symbol, index_name, inc_err or DataError(
                    "campi_mancanti", "campi_mancanti: bilancio annuale (income_stmt)"),
                    name=result["name"], stage1_pass=True)
            cagr = sales_cagr_multi_year(SimpleNamespace(income_stmt=inc))
            result["sales_cagr_multi_year"] = cagr
            result["checks"]["sales_5y_ok"] = (
                cagr is not None and cagr > CRITERIA["sales_growth_5y_min"]
            )
            result["passed"] = result["checks"]["sales_5y_ok"]
            if result["passed"]:
                result.update(estimate_metrics(tk, info))
                # backtest 27/10/2026: GARP + azioni in calo (riacquisti netti)
                # e' la variante piu' solida; per ora solo segnalata
                result["variazione_azioni_1a"] = shares_change_1y(tk)
                result["riacquisti_netti"] = (result["variazione_azioni_1a"] is not None
                                              and result["variazione_azioni_1a"] < 0)
        else:
            result["passed"] = False
            # Radar A (iper-crescita): servono CAGR e azioni anche per chi non passa
            if (checks["sector_ok"] and mcap is not None and mcap >= CRITERIA["core_mcap_min"]
                    and rev_g is not None and rev_g > CRITERIA["radar_a_ricavi_trim_min"]):
                try:
                    inc, _ = fetch_with_retry(lambda: tk.income_stmt)
                    if inc is not None:
                        cagr = sales_cagr_multi_year(SimpleNamespace(income_stmt=inc))
                        result["sales_cagr_multi_year"] = cagr
                        dil = shares_change_1y(tk)
                        result["variazione_azioni_1a"] = dil
                        result["radar_a"] = (cagr is not None and cagr > CRITERIA["radar_a_cagr_min"]
                                             and dil is not None and dil < CRITERIA["radar_a_azioni_max"])
                except Exception:
                    pass
            # Radar B (fermati solo dal PEG): dal 08/11/2026 serve la variazione
            # delle azioni per la guardia di sicurezza (un bilancio in più, pochi titoli)
            if (radar_b_candidate(checks, peg, mcap)
                    and result.get("variazione_azioni_1a") is None):
                try:
                    result["variazione_azioni_1a"] = shares_change_1y(tk)
                except Exception:
                    pass

        high = info.get("fiftyTwoWeekHigh")
        price = result.get("price")
        result["pct_max_52s"] = (float(price) / float(high)) if (price and high and high > 0) else None
        # 08/11/2026: prima di escludere per la guardia un candidato (promosso,
        # radar A o radar B) sotto il 40% del massimo, si ricalcola il massimo
        # dallo storico prezzi rettificato per i frazionamenti (una chiamata in
        # più, solo per questi pochi titoli). pct_max_52s resta il valore di .info.
        result["pct_max_52s_verificato"] = None
        pm = result["pct_max_52s"]
        if (pm is not None and pm < CRITERIA["sicurezza_pct_max52_min"]
                and (result.get("passed") or result.get("radar_a")
                     or radar_b_candidate(checks, peg, mcap))):
            result["pct_max_52s_verificato"] = pct_max_52s_da_storico(tk)
        return result
    except Exception as e:
        return error_result(symbol, index_name, e)


# ----------------------------- Esecuzione con retry -----------------------------


def run_screen(universe, fn, workers=MAX_WORKERS, retries=2, pause=RETRY_BASE_PAUSE,
               priority=None):
    """Esegue fn(ticker, indice) su tutto l'universo con retry sugli errori:
    Yahoo limita le richieste massive, quindi i ticker falliti vengono
    ritentati (fino a `retries` volte) a concorrenza ridotta, con pausa a
    backoff esponenziale e jitter. I ticker in `priority` (portafoglio,
    watchlist, promossi di ieri) hanno un tentativo in più. Un titolo che
    resta in errore conserva la causa originale (`error`, `error_type`)."""
    results = {}
    pending = dict(universe)
    priority = set(priority or ())
    last_err = {}
    attempt = 0
    while pending:
        errored = {}
        w = workers if attempt == 0 else (4 if attempt <= retries else 2)
        with ThreadPoolExecutor(max_workers=w) as ex:
            futures = {ex.submit(fn, t, i): t for t, i in pending.items()}
            done = 0
            for fut in as_completed(futures):
                t = futures[fut]
                try:
                    r = fut.result()
                except Exception as e:  # fn non dovrebbe sollevare, per sicurezza
                    r = error_result(t, pending.get(t), e)
                done += 1
                if done % 500 == 0:
                    print(f"  passata {attempt+1}: {done}/{len(pending)}…")
                if r.get("error"):
                    r.setdefault("error_type", classify_error(r["error"]))
                    r["tentativi"] = attempt + 1
                    no_retry = r.pop("_no_retry", False)
                    prev = last_err.get(t)
                    if prev and prev["error_type"] == "non_trovato" and r["error_type"] in (
                            "limite_frequenza", "info_vuoto"):
                        # il 404 "quote not found" è la prova più forte: non la
                        # copre un 401/429 di una passata successiva
                        r.update(error=prev["error"], error_type="non_trovato")
                    last_err[t] = r
                    # ticker inesistente: si ritenta solo se prioritario
                    if r["error_type"] == "non_trovato" and t not in priority:
                        no_retry = True
                    if not no_retry:
                        errored[t] = pending.get(t)
                else:
                    results[t] = r
                    last_err.pop(t, None)
        if errored:
            tipi = dict(Counter(last_err[t]["error_type"] for t in errored))
            print(f"  {len(errored)} ticker in errore alla passata {attempt+1}: {tipi}")
        attempt += 1
        if attempt <= retries:
            pending = errored
        elif attempt == retries + 1:
            pending = {t: i for t, i in errored.items() if t in priority}
            if pending:
                print(f"  tentativo extra per {len(pending)} titoli prioritari")
        else:
            pending = {}
        if pending:
            delay = min(RETRY_MAX_PAUSE, pause * (2 ** (attempt - 1)))
            delay += random.uniform(0, pause)
            print(f"  nuovo tentativo tra {delay:.0f}s a concorrenza ridotta…")
            time.sleep(delay)
    for t, r in last_err.items():
        if t not in results:
            results[t] = r
    return list(results.values())


# ----------------------------- Main -----------------------------


def load_universe_checked():
    # Su GitHub l'universo è costruito una volta sola dal job "universe": se ogni
    # shard lo ricostruisse, la ricerca Yahoo (Europa) può dare liste diverse e
    # lo spartizione salta (10/10/2026: titoli doppi e altri mai analizzati)
    path = os.environ.get("UNIVERSE_FILE", "").strip()
    if path and os.path.exists(path):
        with open(path) as f:
            universe = json.load(f)
        print(f"Universo da {path}: {len(universe)} ticker")
        return universe
    print("Costruzione universo…")
    universe = build_universe()
    print(f"Universo totale: {len(universe)} ticker unici")
    n_usa = sum(1 for v in universe.values() if v == "USA (altre quotate)")
    if n_usa < 3000:
        print(f"ERRORE: titoli USA mancanti ({n_usa}): universo parziale. Interrompo "
              "senza sovrascrivere i risultati.", file=sys.stderr)
        sys.exit(1)
    if len(universe) < 200:
        print(f"ERRORE: universo troppo piccolo ({len(universe)} ticker): "
              "le fonti degli indici non sono raggiungibili. Interrompo senza "
              "sovrascrivere i risultati.", file=sys.stderr)
        sys.exit(1)
    return universe


def shard_of(universe, shard, shards):
    """Sottoinsieme deterministico dell'universo per il job parallelo N di M."""
    items = sorted(universe.items())
    return {t: i for k, (t, i) in enumerate(items) if k % shards == shard}


def save_cache():
    try:
        with open(INFO_CACHE_PATH, "w") as f:
            json.dump(INFO_CACHE, f)
        print(f"Cache dati salvata: {len(INFO_CACHE)} ticker")
    except Exception as e:
        print(f"[WARN] cache non salvata: {e}", file=sys.stderr)


def load_partials(prefix):
    """Carica i risultati parziali prodotti dai job paralleli."""
    import glob
    pdir = os.environ.get("PARTIALS_DIR", "partials")
    files = sorted(glob.glob(os.path.join(pdir, f"{prefix}-*.json")))
    if not files:
        print(f"ERRORE: nessun file parziale {prefix}-*.json in {pdir}", file=sys.stderr)
        sys.exit(1)
    by_ticker, usize = {}, 0
    for fp in files:
        with open(fp) as f:
            d = json.load(f)
        for r in d["results"]:
            t = r.get("ticker")
            # un ticker per volta: preferisci il risultato senza errore
            if t not in by_ticker or (by_ticker[t].get("error") and not r.get("error")):
                by_ticker[t] = r
        usize = max(usize, int(d.get("universe_size", 0)))
    all_results = list(by_ticker.values())
    print(f"Uniti {len(files)} parziali {prefix}: {len(all_results)} risultati")
    return all_results, usize


def _rank_pct(values, higher_is_better=True):
    """Percentile 0-1 di ciascun valore (None -> 0.5, neutro)."""
    known = sorted(v for v in values if v is not None)
    out = []
    for v in values:
        if v is None or not known:
            out.append(0.5)
            continue
        below = sum(1 for k in known if k < v)
        equal = sum(1 for k in known if k == v)
        p = (below + 0.5 * equal) / len(known)
        out.append(p if higher_is_better else 1.0 - p)
    return out


# Pesi del punteggio GARP (06/11/2026, dal backtest REPORT_garp_peg2_2026-11-06):
# solo le variabili dei filtri; la misura di redditivita' (ROE, margine EBITDA,
# EBITDA/EV) non cambia il risultato in modo robusto, si tiene il ROE. Somma = 100.
PESI_PUNTEGGIO = {
    "peg": 30,                     # PEG trailing dello screener; piu' basso = meglio
    "revenue_growth_qoq_yoy": 12,
    "eps_growth_qoq_yoy": 12,
    "sales_cagr_multi_year": 12,
    "roe": 12,
    "fcf_yield": 11,
    "debt_to_equity": 11,          # piu' basso = meglio
}
MENO_E_MEGLIO = {"peg", "debt_to_equity"}
TOP_N = 30   # nel backtest il portafoglio dei primi 30 per punteggio batte la lista intera


def add_score(passed):
    """Aggiunge a ogni promosso: fascia_peg, punteggio_garp (0-100), top30,
    core, stime_mancate. Dal 08/11/2026 "stime_mancate" è solo un'etichetta: nel
    backtest sul periodo pulito 2018-2026 togliere questi titoli da top 30 e core
    peggiorava i risultati (core -3,3 punti l'anno), quindi non esclude nulla."""
    for r in passed:
        peg = r.get("peg")
        r["fascia_peg"] = ("classica" if peg is not None and peg < CRITERIA["peg_classico_max"]
                           else "allargata")
        r["peg_sospetto"] = peg is not None and peg < CRITERIA["peg_sospetto_sotto"]
        n_mancate = r.get("stime_mancate_4t")
        r["stime_mancate"] = n_mancate is not None and n_mancate >= CRITERIA["stime_mancate_min"]
    if not passed:
        return

    def val(r, k):
        if k == "peg" and r.get("peg_sospetto"):
            return None   # PEG quasi zero: quasi sempre un errore di dati, conta come mediano
        return r.get(k)
    cols = {k: _rank_pct([val(r, k) for r in passed], higher_is_better=k not in MENO_E_MEGLIO)
            for k in PESI_PUNTEGGIO}
    for i, r in enumerate(passed):
        r["punteggio_garp"] = round(sum(PESI_PUNTEGGIO[k] * cols[k][i] for k in PESI_PUNTEGGIO), 1)
    grandi = [r for r in passed if (r.get("market_cap") or 0) >= CRITERIA["core_mcap_min"]]
    for r in passed:
        r["top30"] = False
    for pos, r in enumerate(sorted(grandi, key=lambda r: -r["punteggio_garp"])):
        r["top30"] = pos < TOP_N
    for r in passed:
        # dal 08/11/2026 il valore verificato sullo storico, se c'è (frazionamenti)
        pm = pct_max_52s_guardia(r)
        rg = r.get("revenue_growth_qoq_yoy")
        r["core"] = bool((r.get("market_cap") or 0) >= CRITERIA["core_mcap_min"]
                         and rg is not None and rg > CRITERIA["core_ricavi_trim_min"]
                         and pm is not None and pm >= CRITERIA["core_pct_max52_min"])


def merge_excluded(gruppi):
    """Unisce gli esclusi per sicurezza delle tre liste in UNA riga per titolo
    (08/11/2026): un titolo in radar A e in radar B compariva due volte.
    `gruppi` = [(lista, esclusi), ...] in ordine; `lista_origine` resta la
    prima lista, `liste_origine` le elenca tutte (es. ["radar_a", "radar_b"])."""
    out, per_ticker = [], {}
    for lista, esclusi in gruppi:
        for r in esclusi:
            t = r.get("ticker")
            if t in per_ticker:
                prima = per_ticker[t]
                if lista not in prima["liste_origine"]:
                    prima["liste_origine"].append(lista)
                continue
            r["lista_origine"] = lista
            r["liste_origine"] = [lista]
            per_ticker[t] = r
            out.append(r)
    return out


def make_report(results, universe_size, started):
    errors = sum(1 for r in results if r.get("error"))

    # Guardia di sicurezza (08/11/2026): chi la viola esce da passed e finisce
    # in esclusi_sicurezza, con il motivo
    passed, esclusi_garp = apply_safety([r for r in results if r.get("passed")], "garp")
    for r in esclusi_garp:
        r["passed"] = False
    add_score(passed)
    passed.sort(key=lambda r: -r["punteggio_garp"])
    # "Quasi": passano tutto tranne UN criterio (utile come watchlist)
    near_miss = []
    for r in results:
        ch = r.get("checks")
        if ch and not r.get("passed"):
            fails = [k for k, v in ch.items() if not v]
            if len(fails) == 1:
                r["failed_check"] = fails[0]
                near_miss.append(r)
    near_miss = sorted(near_miss, key=lambda r: r.get("failed_check") or "")

    core = [r for r in passed if r.get("core")]
    passed_set = {r["ticker"] for r in passed}
    radar_a = sorted([r for r in results if r.get("radar_a") and r["ticker"] not in passed_set],
                     key=lambda r: -(r.get("revenue_growth_qoq_yoy") or 0))
    radar_b = sorted([r for r in near_miss if r.get("failed_check") == "peg_ok"
                      and r.get("peg") is not None and r["peg"] > 0
                      and (r.get("market_cap") or 0) >= CRITERIA["core_mcap_min"]],
                     key=lambda r: r["peg"])
    # stessa guardia di sicurezza sui due radar
    radar_a, esclusi_a = apply_safety(radar_a, "radar_a")
    for r in esclusi_a:
        r["radar_a"] = False
    radar_b, esclusi_b = apply_safety(radar_b, "radar_b")
    for r in radar_b:
        r["radar_b"] = True
    esclusi_sicurezza = merge_excluded((("garp", esclusi_garp), ("radar_a", esclusi_a),
                                        ("radar_b", esclusi_b)))
    stime_mancate = [r for r in passed if r.get("stime_mancate")]
    # guardia non verificabile del tutto o in parte (dato mancante): restano in
    # lista, ma va detto. Una riga per titolo, con le liste in cui compare.
    non_verificabili = {}
    for nome, gruppo in (("garp", passed), ("radar_a", radar_a), ("radar_b", radar_b)):
        for r in gruppo:
            if r.get("sicurezza_dati_mancanti"):
                non_verificabili.setdefault(r["ticker"], (r, []))[1].append(nome)

    today = date.today().isoformat()

    # Confronto con il run precedente per individuare i NUOVI ingressi
    latest_path = os.path.join(RESULTS_DIR, "latest.json")
    prev_tickers = previous_passed(RESULTS_DIR)
    quality = quality_summary(results, prev_tickers)
    new_today = [r for r in passed if r["ticker"] not in prev_tickers]
    dropped = sorted(prev_tickers - {r["ticker"] for r in passed})

    report = {
        "date": today,
        "generated_at_utc": started.isoformat(),
        "duration_seconds": round((datetime.now(timezone.utc) - started).total_seconds()),
        "criteria": CRITERIA,
        "excluded_sectors": sorted(EXCLUDED_SECTORS),
        "universe_size": universe_size,
        "analyzed": len(results),
        "errors": errors,
        "passed_count": len(passed),
        "passed_con_riacquisti": sum(1 for r in passed if r.get("riacquisti_netti")),
        "passed_fascia_classica": sum(1 for r in passed if r.get("fascia_peg") == "classica"),
        "passed_fascia_allargata": sum(1 for r in passed if r.get("fascia_peg") == "allargata"),
        "ordinamento_passed": "punteggio_garp decrescente (prima del 06/11/2026: peg crescente)",
        "pesi_punteggio": PESI_PUNTEGGIO,
        "top_n": TOP_N,
        "top30_mcap_min": CRITERIA["core_mcap_min"],
        "core_count": len(core),
        "core": [r["ticker"] for r in core],
        "radar_a_count": len(radar_a),
        "radar_a": radar_a[:60],
        "radar_b_count": len(radar_b),
        "radar_b": radar_b[:60],
        "nota_radar": "Radar A (iper-crescita) e Radar B (esclusi solo dal PEG): liste da radiografare, non da comprare.",
        # 08/11/2026: guardia di sicurezza e stime mancate
        "regola_sicurezza": (f"Escluso da passed, radar A e radar B chi ha azioni in circolazione "
                             f"oltre +{CRITERIA['sicurezza_diluizione_max'] * 100:.0f}% in un anno o "
                             f"prezzo sotto il {CRITERIA['sicurezza_pct_max52_min'] * 100:.0f}% del "
                             "massimo a 52 settimane (sotto soglia il massimo viene ricalcolato "
                             "sullo storico prezzi, per i frazionamenti). Un dato mancante non "
                             "esclude: lo dice sicurezza_dati_mancanti."),
        "esclusi_sicurezza_count": len(esclusi_sicurezza),
        "esclusi_sicurezza": esclusi_sicurezza,
        "regola_stime_mancate": (f"Con almeno {CRITERIA['stime_mancate_min']} delle ultime 4 "
                                 "trimestrali sotto le stime il titolo riceve l'etichetta "
                                 "stime_mancate: è solo un avviso, non esclude da top 30 né da core "
                                 "(backtest 2018-2026: escluderli peggiorava i risultati)."),
        "con_stime_mancate_count": len(stime_mancate),
        "con_stime_mancate": [r["ticker"] for r in stime_mancate],
        "sicurezza_non_verificabile_count": len(non_verificabili),
        "sicurezza_non_verificabile": list(non_verificabili),
        "new_today": [r["ticker"] for r in new_today],
        "dropped_since_yesterday": dropped,
        "passed": passed,
        "near_miss_count": len(near_miss),
        "near_miss": near_miss[:60],
        **quality,
    }

    os.makedirs(RESULTS_DIR, exist_ok=True)
    with open(os.path.join(RESULTS_DIR, f"{today}.json"), "w") as f:
        json.dump(report, f, indent=1, default=str)
    with open(latest_path, "w") as f:
        json.dump(report, f, indent=1, default=str)
    write_snapshot("garp", [dict(r, stato="passed") for r in passed]
                   + [dict(r, stato="near_miss") for r in near_miss]
                   + [dict(r, stato="esclusa_sicurezza") for r in esclusi_garp])
    try:
        write_scores_snapshot(results)
    except Exception as e:  # la fotografia non deve mai bloccare il report
        print(f"[WARN] fotografia punteggi non scritta: {e}", file=sys.stderr)

    # Riepilogo leggibile in Markdown
    def fmt_pct(x):
        return f"{x*100:.1f}%" if isinstance(x, (int, float)) else "n/d"

    lines = [
        f"# Screening GARP — {today}",
        "",
        *quality_md_lines(quality, errors, len(results)),
        f"Universo: {universe_size} titoli | Superano tutti i filtri: **{len(passed)}**"
        f" | Nuovi oggi: **{len(new_today)}** | Usciti: {len(dropped)}"
        f" | Non valutabili: {errors}",
        f"PEG < {CRITERIA['peg_classico_max']:g} (fascia classica): {report['passed_fascia_classica']}"
        f" | PEG {CRITERIA['peg_classico_max']:g}-{CRITERIA['peg_max']:g} (fascia allargata):"
        f" {report['passed_fascia_allargata']} | Ordinati per punteggio (0-100)",
        "",
        "| Ticker | Nome | Indice | Settore | Punteggio | Top 30 | PEG | Fascia | ROE | D/E | Ricavi q/q | EPS q/q | CAGR ricavi | Nuovo |",
        "|---|---|---|---|---|---|---|---|---|---|---|---|---|---|",
    ]
    for r in passed:
        lines.append(
            "| {t} | {n} | {i} | {s} | {sc} | {top} | {peg:.2f} | {fa} | {roe} | {de:.2f} | {rg} | {eg} | {cagr} | {new} |".format(
                t=r["ticker"], n=(r.get("name") or "")[:34], i=r["index"],
                sc=r.get("punteggio_garp"), top="✅" if r.get("top30") else "", fa=r.get("fascia_peg") or "",
                s=r.get("sector") or "", peg=r.get("peg") or 0,
                roe=fmt_pct(r.get("roe")), de=r.get("debt_to_equity") or 0,
                rg=fmt_pct(r.get("revenue_growth_qoq_yoy")),
                eg=fmt_pct(r.get("eps_growth_qoq_yoy")),
                cagr=fmt_pct(r.get("sales_cagr_multi_year")),
                new="🆕" if r["ticker"] in report["new_today"] else "",
            )
        )
    if dropped:
        lines += ["", f"Usciti dalla lista rispetto al run precedente: {', '.join(dropped)}"]

    def short(r):
        return "{t} ({n}; ricavi q/q {rg}; PEG {p})".format(
            t=r["ticker"], n=(r.get("name") or "")[:28], rg=fmt_pct(r.get("revenue_growth_qoq_yoy")),
            p=f"{r['peg']:.2f}" if isinstance(r.get("peg"), (int, float)) else "n/d")
    lines += ["", f"## Core GARP ({len(core)}): ricavi del trimestre > +20%, prezzo >= 80% del massimo"
              f" a 52 settimane, capitalizzazione >= 2 Mld$", ""]
    lines += [f"- {short(r)} | punteggio {r.get('punteggio_garp')}" for r in core] or ["- nessuno"]
    lines += ["", f"## Radar A, iper-crescita ({len(radar_a)}): da radiografare, non da comprare", ""]
    lines += [f"- {short(r)}" for r in radar_a[:40]] or ["- nessuno"]
    lines += ["", f"## Radar B, esclusi solo dal PEG ({len(radar_b)}): da radiografare, non da comprare", ""]
    lines += [f"- {short(r)}" for r in radar_b[:40]] or ["- nessuno"]
    nomi_lista = {"garp": "GARP", "radar_a": "Radar A", "radar_b": "Radar B"}

    def da(liste):
        return " e ".join(nomi_lista.get(x, "?") for x in liste) or "?"
    lines += ["", f"## Esclusi per sicurezza ({len(esclusi_sicurezza)}): azioni oltre +"
              f"{CRITERIA['sicurezza_diluizione_max'] * 100:.0f}% in un anno o prezzo sotto il "
              f"{CRITERIA['sicurezza_pct_max52_min'] * 100:.0f}% del massimo a 52 settimane", ""]
    lines += [f"- {r['ticker']} ({(r.get('name') or '')[:28]}; da "
              f"{da(r.get('liste_origine') or [r.get('lista_origine')])}): {r.get('sicurezza_nota')}"
              for r in esclusi_sicurezza] or ["- nessuno"]
    lines += ["", f"## Sicurezza non verificabile ({len(non_verificabili)}): manca un dato della "
              "guardia; il titolo resta in lista, da controllare a mano", ""]
    lines += [f"- {t} ({(r.get('name') or '')[:28]}; {da(liste)}): "
              f"{safety_missing_text(r.get('sicurezza_dati_mancanti'))}"
              for t, (r, liste) in non_verificabili.items()] or ["- nessuno"]
    lines += ["", f"## Stime mancate ({len(stime_mancate)}): almeno {CRITERIA['stime_mancate_min']} delle"
              " ultime 4 trimestrali sotto le stime; solo un avviso, restano in top 30 e core se ci rientrano", ""]
    lines += [f"- {r['ticker']} ({(r.get('name') or '')[:28]}; {r.get('stime_mancate_4t')} su "
              f"{r.get('sorprese_4t_n')}) | punteggio {r.get('punteggio_garp')}"
              for r in stime_mancate] or ["- nessuno"]
    with open(os.path.join(RESULTS_DIR, "latest.md"), "w") as f:
        f.write("\n".join(lines) + "\n")

    print(f"\nCompletato: {len(passed)} titoli passano tutti i filtri "
          f"({len(new_today)} nuovi). Errori dati: {errors}.")


def main():
    """Tre modalità:
    - SHARD/SHARDS impostate (job parallelo su GitHub Actions): analizza solo
      la propria fetta di universo e salva i risultati parziali in partials/
    - MODE=merge: unisce i parziali di tutti i job e genera il report finale
    - nessuna variabile: run completo locale (universo intero in un processo)
    """
    started = datetime.now(timezone.utc)
    mode = os.environ.get("MODE", "").strip().lower()
    shard_env = os.environ.get("SHARD", "").strip()

    if mode == "merge":
        results, usize = load_partials("garp")
        make_report(results, usize, started)
        write_universe_snapshot(results)
        write_watchlist_snapshot()
        return

    if shard_env != "":
        shard = int(shard_env)
        shards = int(os.environ.get("SHARDS", "8"))
        universe = load_universe_checked()
        sub = shard_of(universe, shard, shards)
        print(f"Job parallelo {shard+1}/{shards}: {len(sub)} ticker")
        results = run_screen(sub, screen_ticker, priority=priority_tickers(RESULTS_DIR))
        save_cache()  # per il moonshot screener nello stesso job
        os.makedirs("partials", exist_ok=True)
        with open(os.path.join("partials", f"info-{shard}.json"), "w") as f:
            json.dump({t: INFO_CACHE[t] for t in sub if t in INFO_CACHE}, f, default=str)
        with open(os.path.join("partials", f"garp-{shard}.json"), "w") as f:
            json.dump({"universe_size": len(universe), "results": results},
                      f, default=str)
        errors = sum(1 for r in results if r.get("error"))
        tipi = dict(Counter(r.get("error_type") for r in results if r.get("error")))
        print(f"Shard completato: {len(results)} risultati, {errors} errori {tipi}")
        return

    universe = load_universe_checked()
    results = run_screen(universe, screen_ticker, priority=priority_tickers(RESULTS_DIR))
    save_cache()
    make_report(results, len(universe), started)


if __name__ == "__main__":
    try:
        main()
    except Exception:
        traceback.print_exc()
        sys.exit(1)
