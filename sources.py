# -*- coding: utf-8 -*-
"""
Data collection (runs on GitHub Actions; needs internet access).

Sources, all free and public:
  * index membership   Wikipedia (S&P 500), built-in lists for the Nasdaq-100 and the Dow
  * company financials SEC EDGAR "company facts" and filing lists
  * prices, quotes, analyst estimates   Yahoo Finance through the yfinance package

Every function returns (data, status); `status` is a small dict that ends up on the
"data status" page.  Nothing in here raises for a single bad company or request.
"""

import datetime as dt
import io
import os
import re
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed

import fundamentals as F
import normalize as N

REPO = os.environ.get("GITHUB_REPOSITORY", "local/test")
SEC_UA = (os.environ.get("SEC_USER_AGENT") or "").encode("ascii", "ignore").decode().strip()
GENERIC_UA = "stock-picker-data/1.0 (+https://github.com/%s)" % REPO

BENCHMARKS = ["SPY", "QQQ", "DIA", "XLK", "XLF", "XLV", "XLY", "XLP", "XLE", "XLI", "XLB", "XLU", "XLRE",
              "XLC", "^VIX", "^TNX"]

# Nasdaq-100 members from Nasdaq's own weighting sheet dated 2026-11-02.  Used when no
# machine-readable list can be downloaded; edit config.json ("universe") to change it.
NDX_AS_OF = "2026-11-02"
NDX_LIST = ("ADBE AMD ABNB ALNY GOOGL GOOG AMZN AEP AMGN ADI AAPL AMAT APP ARM ASML ALAB ADSK ADP AXON BKR "
            "BKNG AVGO CDNS CTAS CSCO CCEP CMCSA CEG CPRT CRWV COST CRWD CSX DDOG DXCM FANG DASH EXC FAST FER "
            "FTNT GEHC GILD HONA HON IDXX INTC INTU ISRG KDP KLAC LRCX LIN LITE MAR MRVL MELI META MCHP MU MSFT "
            "MRNA MDLZ MPWR MNST NBIS NFLX NVDA NXPI ORLY ODFL PCAR PLTR PANW PAYX PYPL PDD PEP QCOM REGN RKLB "
            "ROP ROST SNDK STX SHOP SPCX SBUX MSTR SNPS TMUS TTWO TER TSLA TXN TRI VRTX WMT WDC WDAY XEL").split()
DOW_LIST = ("AAPL AMGN AMZN AXP BA CAT CRM CSCO CVX DIS GS HD HON IBM JNJ JPM KO MCD MMM MRK MSFT NKE NVDA "
            "PG SHW TRV UNH V VZ WMT").split()
# companies that moved to a new SEC registrant number: the history sits under the old one
PREDECESSOR_CIK = {"XOM": 34088, "SYY": 96021}

# periodic reports, plus the registration documents through which new listings and
# successor companies first publish their statements; proxy statements are left out
# on purpose (they repeat a few figures, sometimes in another scale)
FINANCIAL_FORMS = ("10-K", "10-K/A", "10-KT", "10-KT/A", "10-Q", "10-Q/A", "10-QT", "20-F", "20-F/A",
                   "40-F", "40-F/A", "6-K", "6-K/A", "8-K", "8-K/A", "8-K12B", "8-K12B/A",
                   "S-1", "S-1/A", "S-4", "S-4/A", "424B3", "424B4", "10-12B", "10-12B/A", "F-1", "F-1/A")
EVENT_FORMS = {"10-K", "10-K/A", "10-Q", "10-Q/A", "8-K", "8-K/A", "20-F", "20-F/A", "40-F", "6-K",
               "NT 10-K", "NT 10-Q", "DEF 14A"}
QUARTERLY_FORMS = ("10-Q", "10-Q/A", "10-QT")
KEEP_TAGS = F.engine_tags()


# --------------------------------------------------------------------------
# HTTP
# --------------------------------------------------------------------------
_tls = threading.local()


def session():
    import requests
    s = getattr(_tls, "s", None)
    if s is None:
        s = requests.Session()
        _tls.s = s
    return s


def http_get(url, headers=None, timeout=25, tries=3, pause=3.0):
    """GET with a few polite retries.  Raises RuntimeError when it gives up."""
    last = "no attempt"
    for i in range(tries):
        try:
            r = session().get(url, headers=headers or {"User-Agent": GENERIC_UA}, timeout=timeout)
            if r.status_code == 200:
                return r
            last = "HTTP %s" % r.status_code
            if r.status_code in (401, 404):
                break
        except Exception as exc:
            last = "%s: %s" % (type(exc).__name__, str(exc)[:200])
        if i < tries - 1:
            time.sleep(pause * (i + 1))
    raise RuntimeError("GET %s -> %s" % (url, last))


class RateLimiter(object):
    """At most `per_second` calls per second across all threads."""

    def __init__(self, per_second):
        self.gap = 1.0 / float(per_second)
        self.lock = threading.Lock()
        self.next_at = 0.0

    def wait(self):
        with self.lock:
            now = time.monotonic()
            at = max(now, self.next_at)
            self.next_at = at + self.gap
        if at > now:
            time.sleep(at - now)


SEC_LIMIT = RateLimiter(6)        # the SEC allows 10 requests per second; stay well below


def sec_get(url, tries=4):
    headers = {"User-Agent": SEC_UA, "Accept-Encoding": "gzip, deflate"}
    last = "no attempt"
    for i in range(tries):
        SEC_LIMIT.wait()
        try:
            r = session().get(url, headers=headers, timeout=45)
            if r.status_code == 200:
                return r
            last = "HTTP %s" % r.status_code
            if r.status_code == 404:
                break
            if r.status_code in (403, 429):       # asked to slow down
                time.sleep(12 * (i + 1))
        except Exception as exc:
            last = "%s: %s" % (type(exc).__name__, str(exc)[:200])
            time.sleep(3 * (i + 1))
    raise RuntimeError("SEC GET %s -> %s" % (url, last))


# --------------------------------------------------------------------------
# Index membership
# --------------------------------------------------------------------------
SYMBOL_HEADS = {"symbol", "ticker", "ticker symbol"}
NAME_HEADS = {"security", "company", "name", "company name"}
SYMBOL_RE = re.compile(r"^[A-Z]{1,5}([.\-][A-Z]{1,2})?$")


def norm(text):
    return re.sub(r"[^a-z0-9]+", " ", str(text).lower()).strip()


def flatten_columns(df):
    cols = []
    for c in df.columns.tolist():
        if isinstance(c, tuple):
            parts = []
            for x in c:
                x = str(x)
                if x.startswith("Unnamed") or (parts and parts[-1] == x):
                    continue
                parts.append(x)
            cols.append(" ".join(parts).strip())
        else:
            cols.append(str(c))
    cols = [re.sub(r"\[.*?\]", "", c).strip() for c in cols]
    out = df.copy()
    out.columns = cols
    return out


def clean_symbol(value):
    s = re.sub(r"\[.*?\]", "", str(value)).strip().upper()
    s = s.replace("\u00a0", "").replace(" ", "")
    if ":" in s:                                  # e.g. "NYSE:MMM"
        s = s.split(":")[-1]
    return s


def pick_column(cols, test):
    for c in cols:
        if test(norm(c).split()):
            return c
    return None


def parse_constituents(tables, lo, hi):
    """Find the constituents table among all tables of a page -> list of dicts or None."""
    for raw in tables:
        df = flatten_columns(raw)
        if not (lo <= len(df) <= hi):
            continue
        cols = list(df.columns)
        sym_col = next((c for c in cols if norm(c) in SYMBOL_HEADS), None)
        if sym_col is None:
            continue
        name_col = next((c for c in cols if norm(c) in NAME_HEADS), None)
        sector_col = (pick_column(cols, lambda t: "sector" in t and "sub" not in t)
                      or pick_column(cols, lambda t: "industry" in t and "sub" not in t))
        sub_col = pick_column(cols, lambda t: "subsector" in t or "subindustry" in t
                              or ("sub" in t and ("industry" in t or "sector" in t)))
        cik_col = next((c for c in cols if norm(c) == "cik"), None)
        rows = []
        for _, r in df.iterrows():
            sym = clean_symbol(r[sym_col])
            if not SYMBOL_RE.match(sym):
                continue
            item = {"symbol": sym}
            if name_col is not None:
                item["name"] = str(r[name_col]).strip()
            if sector_col is not None:
                item["sector"] = str(r[sector_col]).strip()
            if sub_col is not None:
                item["sub"] = str(r[sub_col]).strip()
            if cik_col is not None:
                try:
                    item["cik"] = int(float(r[cik_col]))
                except Exception:
                    pass
            rows.append(item)
        if lo <= len(rows) <= hi:
            return rows
    return None


def wiki_list(url, lo, hi):
    import pandas as pd
    html = http_get(url, headers={"User-Agent": GENERIC_UA}).text
    return parse_constituents(pd.read_html(io.StringIO(html)), lo, hi)


def get_universe(overrides=None, log=print):
    """S&P 500 + Nasdaq-100 + Dow members -> ([{"symbol", "yahoo", "name", "sector", "sub", "in"}], status)."""
    import pandas as pd
    overrides = overrides or {}
    lists, status = {}, {}
    try:
        rows = wiki_list("https://en.wikipedia.org/wiki/List_of_S%26P_500_companies", 480, 520)
        if rows:
            lists["sp500"] = rows
            status["sp500"] = "Wikipedia，%d 只" % len(rows)
    except Exception as exc:
        status["sp500_error"] = str(exc)[:200]
    if "sp500" not in lists:                      # fallback: a public dataset on GitHub
        try:
            url = "https://raw.githubusercontent.com/datasets/s-and-p-500-companies/main/data/constituents.csv"
            df = pd.read_csv(io.StringIO(http_get(url).text))
            rows = []
            for _, r in df.iterrows():
                item = {"symbol": clean_symbol(r.get("Symbol")), "name": str(r.get("Security")),
                        "sector": str(r.get("GICS Sector")), "sub": str(r.get("GICS Sub-Industry"))}
                try:
                    item["cik"] = int(float(r.get("CIK")))
                except Exception:
                    pass
                if SYMBOL_RE.match(item["symbol"]):
                    rows.append(item)
            if len(rows) > 400:
                lists["sp500"] = rows
                status["sp500"] = "GitHub 公开数据集（备用源），%d 只" % len(rows)
        except Exception as exc:
            status["sp500_fallback_error"] = str(exc)[:200]

    if overrides.get("ndx"):
        lists["ndx"] = [{"symbol": clean_symbol(s)} for s in overrides["ndx"]]
        status["ndx"] = "config.json 指定，%d 只" % len(lists["ndx"])
    else:
        try:
            rows = wiki_list("https://en.wikipedia.org/wiki/Nasdaq-100", 95, 110)
            if rows:
                lists["ndx"] = rows
                status["ndx"] = "Wikipedia，%d 只" % len(rows)
        except Exception as exc:
            status["ndx_error"] = str(exc)[:200]
        if "ndx" not in lists:
            lists["ndx"] = [{"symbol": s} for s in NDX_LIST]
            status["ndx"] = "内置名单（纳斯达克官方权重表 %s），%d 只" % (NDX_AS_OF, len(NDX_LIST))
    if overrides.get("dow"):
        lists["dow"] = [{"symbol": clean_symbol(s)} for s in overrides["dow"]]
        status["dow"] = "config.json 指定，%d 只" % len(lists["dow"])
    else:
        try:
            rows = wiki_list("https://en.wikipedia.org/wiki/Dow_Jones_Industrial_Average", 30, 30)
            if rows:
                lists["dow"] = rows
                status["dow"] = "Wikipedia，%d 只" % len(rows)
        except Exception as exc:
            status["dow_error"] = str(exc)[:200]
        if "dow" not in lists:
            lists["dow"] = [{"symbol": s} for s in DOW_LIST]
            status["dow"] = "内置名单，%d 只" % len(DOW_LIST)
    for s in overrides.get("add") or []:
        lists.setdefault("extra", []).append({"symbol": clean_symbol(s)})

    members = {}
    for key in ("sp500", "ndx", "dow", "extra"):
        for item in lists.get(key, []):
            m = members.setdefault(item["symbol"], {"symbol": item["symbol"], "in": []})
            if key not in m["in"]:
                m["in"].append(key)
            for f in ("name", "sector", "sub", "cik"):
                if f in item and f not in m and str(item[f]) not in ("", "nan"):
                    m[f] = item[f]
    for s in overrides.get("remove") or []:
        members.pop(clean_symbol(s), None)
    out = []
    for sym in sorted(members):
        m = members[sym]
        m["yahoo"] = sym.replace(".", "-")
        out.append(m)
    status["total"] = len(out)
    status["ok"] = "sp500" in lists
    log("universe: %d tickers (%s)" % (len(out), ", ".join("%s %d" % (k, len(v)) for k, v in lists.items())))
    return out, status


# --------------------------------------------------------------------------
# SEC EDGAR
# --------------------------------------------------------------------------
def day_count(start, end):
    try:
        return (dt.date.fromisoformat(end) - dt.date.fromisoformat(start)).days
    except Exception:
        return None


def compact_facts(company_facts, annual_from, recent_from):
    """Shrink one SEC companyfacts document to the tags the engine reads.

    Returns {"taxonomy:Tag": {unit: [[start|None, end, value, form, last_filed, first_filed], ...]}}.
    Only financial reports count (proxy statements repeat some figures in other scales).
    For every period the most recently filed value is kept, with the first filing date -
    except that for a full-year period the figure of an annual report (or of any document
    other than a quarterly report) is never replaced by one from a later quarterly report:
    quarterly reports have been seen to repeat a quarter's figure under the dates of the year.
    """
    kept = {}
    for taxonomy, tags in (company_facts.get("facts") or {}).items():
        for tag, body in (tags or {}).items():
            name = "%s:%s" % (taxonomy, tag)
            if name not in KEEP_TAGS:
                continue
            units_out = {}
            for unit, facts in ((body or {}).get("units") or {}).items():
                best = {}
                for f in facts:
                    if f.get("form") not in FINANCIAL_FORMS:
                        continue
                    end, start = f.get("end") or "", f.get("start")
                    strong = True
                    if start:
                        days = day_count(start, end)
                        if days is None:
                            continue
                        if end < (annual_from if 330 <= days <= 400 else recent_from):
                            continue
                        strong = not (330 <= days <= 400 and f.get("form") in QUARTERLY_FORMS)
                    elif end < annual_from:
                        continue
                    key = (start or "", end)
                    filed = f.get("filed") or ""
                    cur = best.get(key)
                    if cur is None:
                        best[key] = [f.get("val"), f.get("form"), filed, filed, strong]
                    else:
                        if (strong, filed) >= (cur[4], cur[2]):
                            cur[0], cur[1], cur[2], cur[4] = f.get("val"), f.get("form"), filed, strong
                        if filed and (not cur[3] or filed < cur[3]):
                            cur[3] = filed
                if best:
                    units_out[unit] = [[k[0] or None, k[1], v[0], v[1], v[2], v[3]]
                                       for k, v in sorted(best.items(), key=lambda kv: (kv[0][1], kv[0][0]))]
            if units_out:
                kept[name] = units_out
    return kept


def merge_facts(new, old):
    """Facts of a predecessor registrant under the facts of the current one (current wins)."""
    out = {k: {u: list(rows) for u, rows in units.items()} for k, units in (new or {}).items()}
    for tag, units in (old or {}).items():
        for unit, rows in units.items():
            have = {(r[0], r[1]) for r in out.get(tag, {}).get(unit, [])}
            extra = [r for r in rows if (r[0], r[1]) not in have]
            if extra:
                merged = out.setdefault(tag, {}).setdefault(unit, [])
                merged.extend(extra)
                merged.sort(key=lambda r: (r[1], r[0] or ""))
    return out


def alnum4(name):
    """First four letters or digits of a company name, upper case (a loose identity check)."""
    return re.sub(r"[^A-Z0-9]", "", str(name or "").upper())[:4]


def compact_submissions(sub):
    """Company profile fields and the recent important filings."""
    out = {}
    for k in ("name", "sic", "sicDescription", "category", "fiscalYearEnd", "entityType"):
        if k in sub:
            out[k] = sub.get(k)
    recent = ((sub.get("filings") or {}).get("recent") or {})
    forms = recent.get("form") or []
    n = len(forms)

    def col(name):
        v = recent.get(name) or []
        return v if len(v) == n else [None] * n

    dates, reports, items = col("filingDate"), col("reportDate"), col("items")
    filings = []
    for i in range(n):
        if forms[i] in EVENT_FORMS and len(filings) < 120:
            filings.append([forms[i], dates[i], reports[i], items[i]])
    out["filings"] = filings          # [form, filed, period, 8-K items]
    return out


def fetch_company(cik, annual_from, recent_from, want_sub=True):
    res = {"cik": cik}
    try:
        doc = sec_get("https://data.sec.gov/api/xbrl/companyfacts/CIK%010d.json" % cik).json()
        res["name"] = doc.get("entityName")
        res["facts"] = compact_facts(doc, annual_from, recent_from)
        del doc
    except Exception as exc:
        res["facts_error"] = str(exc)[:200]
    if want_sub:
        try:
            res["sub"] = compact_submissions(sec_get("https://data.sec.gov/submissions/CIK%010d.json" % cik).json())
        except Exception as exc:
            res["sub_error"] = str(exc)[:200]
    return res


def get_edgar(universe, today, budget_s=900, log=print):
    """Company facts and filing lists for every member.

    Sets m["cik"] and m["dup_of"] (second share class of the same company) on the members.
    Returns ((facts_by_symbol, subs_by_symbol), status).
    """
    status = {"ok": False}
    if not SEC_UA:
        status["error"] = "未设置 SEC_USER_AGENT（仓库 Settings → Secrets and variables → Actions）"
        log("EDGAR skipped: SEC_USER_AGENT is not set")
        return ({}, {}), status
    t0 = time.time()
    annual_from = (today - dt.timedelta(days=int(365.25 * 13.5))).isoformat()
    recent_from = (today - dt.timedelta(days=int(365.25 * 11.5))).isoformat()
    ticker_map, rank, title = {}, {}, {}
    try:
        data = sec_get("https://www.sec.gov/files/company_tickers.json").json()
        for i, row in enumerate(data.values() if isinstance(data, dict) else data):
            t = str(row.get("ticker", "")).upper()
            ticker_map[t] = int(row.get("cik_str"))
            rank[t] = i
            title[t] = row.get("title")
    except Exception as exc:
        status["ticker_map_error"] = str(exc)[:200]
        log("SEC ticker map failed: %s" % str(exc)[:200])

    by_cik, unmapped, old_cik = {}, [], {}
    for m in universe:
        y = m["yahoo"].upper()
        cik = ticker_map.get(y) or ticker_map.get(m["symbol"].upper()) or m.get("cik")
        if not cik:
            unmapped.append(m["symbol"])
            continue
        listed = m.get("cik")
        m["cik"] = int(cik)
        if not m.get("name") and title.get(y):
            m["name"] = title[y]
        by_cik.setdefault(int(cik), []).append(m)
        prev = PREDECESSOR_CIK.get(m["symbol"]) or (int(listed) if listed and int(listed) != int(cik) else None)
        if prev and prev != int(cik):
            old_cik[int(cik)] = prev
    for cik, group in by_cik.items():             # several share classes: analyse the main one only
        if len(group) > 1:
            group.sort(key=lambda m: rank.get(m["yahoo"].upper(), 10 ** 9))
            for m in group[1:]:
                m["dup_of"] = group[0]["symbol"]
    log("EDGAR: %d companies, %d tickers without a CIK, %d with an earlier registrant" % (
        len(by_cik), len(unmapped), len(old_cik)))

    facts, subs, names, failed, stopped = {}, {}, {}, [], None
    pool = ThreadPoolExecutor(max_workers=5)
    try:
        futures = {pool.submit(fetch_company, cik, annual_from, recent_from): cik for cik in sorted(by_cik)}
        done = 0
        for fut in as_completed(futures):
            done += 1
            res = fut.result()
            if "facts" in res:
                facts[res["cik"]] = res["facts"]
                names[res["cik"]] = res.get("name") or ""
            else:
                failed.append("%s: %s" % (",".join(m["symbol"] for m in by_cik[res["cik"]]), res.get("facts_error")))
            if "sub" in res:
                subs[res["cik"]] = res["sub"]
            if done % 100 == 0:
                log("EDGAR progress: %d/%d (failed %d)" % (done, len(futures), len(failed)))
            if len(failed) >= 25 and len(facts) < len(failed):
                stopped = "失败过多，可能被限流"
            elif time.time() - t0 > budget_s:
                stopped = "超出时间预算"
            if stopped:
                for f in futures:
                    f.cancel()
                break
    finally:
        pool.shutdown(wait=True, cancel_futures=True)
    merged = 0
    for cik, prev in old_cik.items():             # history filed under the earlier registrant
        if cik not in facts or time.time() - t0 > budget_s + 120:
            continue
        res = fetch_company(prev, annual_from, recent_from, want_sub=False)
        listed = any(PREDECESSOR_CIK.get(m["symbol"]) == prev for m in by_cik[cik])
        same = alnum4(res.get("name")) == alnum4(names.get(cik)) != ""
        if "facts" in res and (listed or same):    # an unlisted pair must at least share its name
            facts[cik] = merge_facts(facts[cik], res["facts"])
            merged += 1
    facts_by, subs_by = {}, {}
    for cik, group in by_cik.items():
        for m in group:
            if cik in facts:
                facts_by[m["symbol"]] = facts[cik]
            if cik in subs:
                subs_by[m["symbol"]] = subs[cik]
    status.update({"ok": len(facts) > 0.9 * max(1, len(by_cik)), "companies": len(by_cik), "facts": len(facts),
                   "filing_lists": len(subs), "failed": failed[:30], "unmapped": unmapped[:30],
                   "merged_predecessors": merged, "stopped_early": stopped, "seconds": round(time.time() - t0)})
    log("EDGAR done: %d/%d companies in %.0fs, %d failed" % (len(facts), len(by_cik), time.time() - t0, len(failed)))
    return (facts_by, subs_by), status


# --------------------------------------------------------------------------
# Yahoo Finance: prices
# --------------------------------------------------------------------------
PRICE_FIELDS = ["Open", "High", "Low", "Close", "Adj Close", "Volume", "Stock Splits"]


def split_download(df, wanted):
    """A yfinance download table -> {symbol: tidy frame with date, open ... volume, stocksplits}."""
    import pandas as pd
    out = {}
    if df is None or len(df) == 0:
        return out
    if not isinstance(df.columns, pd.MultiIndex):
        if len(wanted) == 1 and "Close" in df.columns:
            df = pd.concat({wanted[0]: df}, axis=1)
        else:
            return out
    level0 = set(str(x) for x in df.columns.get_level_values(0))
    if level0 & set(PRICE_FIELDS):                # (field, ticker) -> (ticker, field)
        df = df.swaplevel(0, 1, axis=1)
    for sym in sorted(set(df.columns.get_level_values(0))):
        sub = df[sym]
        if "Close" not in sub.columns:
            continue
        sub = sub[sub["Close"].notna()]
        if len(sub) == 0:
            continue
        tidy = pd.DataFrame({"date": [str(i)[:10] for i in sub.index]})
        for field in PRICE_FIELDS:
            col = field.lower().replace(" ", "")
            if field not in sub.columns:
                tidy[col] = None
            elif field == "Volume":
                tidy[col] = pd.to_numeric(sub[field], errors="coerce").fillna(0).round().astype("int64").values
            else:
                tidy[col] = pd.to_numeric(sub[field], errors="coerce").round(4).values
        tidy = tidy.drop_duplicates(subset="date", keep="last").reset_index(drop=True)
        out[str(sym)] = tidy
    return out


def get_prices(symbols, period="10y", budget_s=600, log=print):
    """Daily bars with split events -> ({symbol: frame}, status)."""
    import yfinance as yf
    t0 = time.time()
    frames, errors = {}, []
    size = 50

    def pull(chunk, threads=True, per=period):
        df = yf.download(chunk, period=per, interval="1d", auto_adjust=False, actions=True,
                         group_by="ticker", threads=threads, progress=False, timeout=30)
        return split_download(df, chunk)

    for start in range(0, len(symbols), size):
        if time.time() - t0 > budget_s:
            errors.append("超出时间预算，后面的代码未下载")
            break
        chunk = symbols[start:start + size]
        t = time.time()
        try:
            got = pull(chunk)
        except Exception as exc:
            got = {}
            errors.append("%s: %s" % (type(exc).__name__, str(exc)[:160]))
        frames.update(got)
        log("prices chunk %d: %d/%d in %.1fs" % (start // size, len(got), len(chunk), time.time() - t))
        time.sleep(3)
    missing = [s for s in symbols if s not in frames]
    if missing and time.time() - t0 < budget_s:
        log("prices: retrying %d missing symbols" % len(missing))
        time.sleep(15)
        for start in range(0, min(len(missing), 150), 25):
            try:
                frames.update(pull(missing[start:start + 25], threads=False, per="2y"))
            except Exception as exc:
                errors.append("retry %s: %s" % (type(exc).__name__, str(exc)[:120]))
            time.sleep(4)
    missing = [s for s in symbols if s not in frames]
    last = sorted(str(f["date"].iloc[-1]) for f in frames.values()) if frames else []
    status = {"ok": len(frames) > 0.9 * len(symbols), "asked": len(symbols), "got": len(frames),
              "missing": missing[:40], "errors": errors[:8], "seconds": round(time.time() - t0),
              "last_bar": last[len(last) // 2] if last else None}
    log("prices: %d of %d symbols in %.0fs" % (len(frames), len(symbols), time.time() - t0))
    return frames, status


def get_recent_bars(symbols, days=12, budget_s=240, log=print):
    """The last few daily bars again, this time asked for by explicit dates.

    The long download asks for a range ("10y"), and that answer has been seen to end one
    session early when the market is closed.  A request by dates is how the source's own
    pages ask for prices.  Returns ({symbol: frame}, status)."""
    import yfinance as yf
    t0 = time.time()
    start = (dt.datetime.now(dt.timezone.utc).date() - dt.timedelta(days=days)).isoformat()
    frames, errors, size = {}, [], 50
    for at in range(0, len(symbols), size):
        if time.time() - t0 > budget_s:
            errors.append("超出时间预算，后面的代码未下载")
            break
        chunk = symbols[at:at + size]
        try:
            df = yf.download(chunk, start=start, interval="1d", auto_adjust=False, actions=True,
                             group_by="ticker", threads=True, progress=False, timeout=30)
            frames.update(split_download(df, chunk))
        except Exception as exc:
            errors.append("%s: %s" % (type(exc).__name__, str(exc)[:160]))
        time.sleep(2)
    last = sorted(str(f["date"].iloc[-1]) for f in frames.values()) if frames else []
    status = {"ok": len(frames) > 0.9 * len(symbols), "asked": len(symbols), "got": len(frames),
              "errors": errors[:5], "seconds": round(time.time() - t0),
              "last_bar": last[len(last) // 2] if last else None}
    log("recent bars: %d of %d symbols in %.0fs, latest %s %s" % (
        len(frames), len(symbols), time.time() - t0, status["last_bar"], errors[:1] or ""))
    return frames, status


def merge_bars(frame, recent):
    """Add the rows of `recent` that are newer than the last row of `frame` -> (frame, rows added)."""
    import pandas as pd
    if frame is None or len(frame) == 0 or recent is None or len(recent) == 0:
        return frame, 0
    last = str(frame["date"].iloc[-1])[:10]
    new = recent[(recent["date"].astype(str).str[:10] > last) & recent["close"].notna()]
    if len(new) == 0:
        return frame, 0
    first = str(new["date"].iloc[0])[:10]
    if (dt.date.fromisoformat(first) - dt.date.fromisoformat(last)).days > 7:
        return frame, 0                           # a gap that large is a data problem, not missing days
    new = new.reindex(columns=list(frame.columns))
    return pd.concat([frame, new], ignore_index=True), len(new)


def drop_from(frame, day):
    """A frame without the bars dated `day` (ISO) or later -> (frame, rows dropped)."""
    if frame is None or len(frame) == 0:
        return frame, 0
    keep = frame["date"].astype(str).str[:10] < day
    n = int(len(frame) - keep.sum())
    return (frame[keep].reset_index(drop=True), n) if n else (frame, 0)


def splits_of(frame):
    """[(date, ratio)] from the split column of a tidy frame."""
    if "stocksplits" not in frame.columns:
        return []
    out = []
    for d, r in zip(frame["date"].values, frame["stocksplits"].values):
        try:
            r = float(r)
        except (TypeError, ValueError):
            continue
        if r == r and r not in (0.0, 1.0) and r > 0:
            out.append((dt.date.fromisoformat(str(d)[:10]), r))
    return out


def patch_last_bar(frame, quote):
    """Add (or complete) the latest session from the quote when the daily history lacks it."""
    import pandas as pd
    d, price = quote.get("date"), quote.get("price")
    if not d or not price or frame is None or len(frame) == 0:
        return frame, False
    last = str(frame["date"].iloc[-1])[:10]
    if d <= last:
        return frame, False
    if (dt.date.fromisoformat(d) - dt.date.fromisoformat(last)).days > 7:
        return frame, False                       # a gap that large is a data problem, not a missing day
    row = {"date": d, "open": quote.get("open") or price, "high": max(quote.get("high") or price, price),
           "low": min(quote.get("low") or price, price), "close": price, "adjclose": price,
           "volume": int(quote.get("volume") or 0), "stocksplits": 0.0}
    add = pd.DataFrame([{c: row.get(c) for c in frame.columns}])
    return pd.concat([frame, add], ignore_index=True), True


# --------------------------------------------------------------------------
# Yahoo Finance: quotes and per-ticker data
# --------------------------------------------------------------------------
def get_quotes(symbols, waits=(0, 20, 45), log=print):
    """Batch quotes -> ({symbol: raw quote dict}, status).  One request per 100 symbols.

    The request needs a session token of the source that is sometimes refused for a few
    minutes; symbols that got no answer are asked again after a pause (two more times)."""
    t0 = time.time()
    out, errors, tries = {}, [], 0
    try:
        from yfinance.const import _QUERY1_URL_
        from yfinance.data import YfData
        data = YfData(session=None)
        for wait in waits:
            todo = [x for x in symbols if x not in out]
            if not todo or (tries and len(out) > 0.9 * len(symbols)):
                break                             # a few symbols the source does not know stay missing
            if wait:
                log("batch quotes: %d of %d so far, trying again in %ds" % (len(out), len(symbols), wait))
                time.sleep(wait)
            tries += 1
            for start in range(0, len(todo), 100):
                chunk = todo[start:start + 100]
                try:
                    res = data.get_raw_json(_QUERY1_URL_ + "/v7/finance/quote?",
                                            params={"symbols": ",".join(chunk), "formatted": "false",
                                                    "lang": "en-US", "region": "US"}, timeout=30)
                    for q in ((res or {}).get("quoteResponse") or {}).get("result") or []:
                        if q.get("symbol"):
                            out[str(q["symbol"])] = q
                except Exception as exc:
                    errors.append("%s: %s" % (type(exc).__name__, str(exc)[:160]))
                time.sleep(1.0)
    except Exception as exc:
        errors.append("%s: %s" % (type(exc).__name__, str(exc)[:160]))
    status = {"ok": len(out) > 0.9 * len(symbols), "asked": len(symbols), "got": len(out), "tries": tries,
              "errors": errors[:5], "seconds": round(time.time() - t0)}
    log("batch quotes: %d of %d in %.1fs %s" % (len(out), len(symbols), time.time() - t0, errors[:1] or ""))
    return out, status


def chart_json(symbol, span="5d"):
    """Raw chart data of one symbol (daily bars of the last days plus the latest quote).
    This request works without the session token that quotes and estimates need."""
    from yfinance.const import _BASE_URL_
    from yfinance.data import YfData
    return YfData(session=None).get_raw_json(
        _BASE_URL_ + "/v8/finance/chart/" + symbol,
        params={"range": span, "interval": "1d", "includePrePost": "false", "events": "div,splits"}, timeout=20)


def chart_quote(doc):
    """Chart data -> the latest regular session as a small quote:
    {"price", "date", "open", "high", "low", "volume", "time", "session_start", "session_end"}.
    Times are seconds since 1970 (UTC); the date is the exchange's calendar date."""
    res = (((doc or {}).get("chart") or {}).get("result") or [None])[0] or {}
    meta = res.get("meta") or {}
    price, when = N.num(meta.get("regularMarketPrice")), N.num(meta.get("regularMarketTime"))
    if not price or not when:
        return {}
    offset = N.num(meta.get("gmtoffset"))
    if offset is None:
        offset = -5 * 3600.0
    local = lambda t: (dt.datetime(1970, 1, 1) + dt.timedelta(seconds=float(t) + offset)).date().isoformat()   # noqa: E731
    q = {"price": price, "date": local(when), "time": when, "high": N.num(meta.get("regularMarketDayHigh")),
         "low": N.num(meta.get("regularMarketDayLow")), "volume": N.num(meta.get("regularMarketVolume"))}
    stamps = res.get("timestamp") or []
    bars = (((res.get("indicators") or {}).get("quote") or [None])[0]) or {}
    for i in range(len(stamps) - 1, -1, -1):         # the bar of that session, when the data has it
        if stamps[i] is not None and local(stamps[i]) == q["date"]:
            for field in ("open", "high", "low", "volume"):
                col = bars.get(field) or []
                v = N.num(col[i]) if i < len(col) else None
                if v is not None and (field == "open" or q.get(field) is None):
                    q[field] = v
            break
    regular = ((meta.get("currentTradingPeriod") or {}).get("regular") or {})
    q["session_start"], q["session_end"] = N.num(regular.get("start")), N.num(regular.get("end"))
    return {k: v for k, v in q.items() if v is not None}


def get_chart_quotes(symbols, budget_s=150, pause=0.15, log=print):
    """Latest regular session of each symbol from its chart data -> ({symbol: quote}, status).
    The fall-back for symbols whose quote could not be had any other way."""
    t0 = time.time()
    out, failed, streak = {}, [], 0
    for sym in symbols:
        if time.time() - t0 > budget_s or streak >= 10:
            break
        try:
            q = chart_quote(chart_json(sym))
        except Exception:
            q = {}
        if q:
            out[sym] = q
            streak = 0
        else:
            failed.append(sym)
            streak += 1
        time.sleep(pause)
    status = {"ok": len(out) >= 0.8 * max(1, len(symbols)), "asked": len(symbols), "got": len(out),
              "failed": failed[:30], "seconds": round(time.time() - t0)}
    log("chart quotes: %d of %d in %.0fs" % (len(out), len(symbols), time.time() - t0))
    return out, status


def new_york(now):
    """A UTC time as New York wall-clock time (falls back to UTC-5 without time zone data)."""
    try:
        from zoneinfo import ZoneInfo
        return now.astimezone(ZoneInfo("America/New_York"))
    except Exception:
        return now.astimezone(dt.timezone(dt.timedelta(hours=-5)))


def market_state(now=None, log=print):
    """Is the US stock market in its regular session at this moment?

    Returns {"open": bool, "today": New York calendar date, "session": date of the latest
    session in the data or None, "source": "chart" | "clock", "last_close_day": the latest
    weekday whose closing time has passed}.

    Taken from the trading hours in the chart data of SPY, which know holidays and half days;
    when that request fails, from the clock in New York (Monday to Friday, 9:30 to 16:00).
    A session counts as open until 20 minutes after its close, because closing prices settle
    a little after the bell.  While the session is open, today's bar is still moving and
    must not be used as a daily close."""
    now = now or dt.datetime.now(dt.timezone.utc)
    ny = new_york(now)
    done = ny.date() if ny.time() >= dt.time(16, 20) else ny.date() - dt.timedelta(days=1)
    while done.weekday() >= 5:                       # the latest weekday whose close has passed
        done -= dt.timedelta(days=1)                 # (a holiday is not known here)
    out = {"open": False, "today": ny.date().isoformat(), "session": None, "source": "clock",
           "last_close_day": done.isoformat(), "checked_utc": now.strftime("%Y-%m-%d %H:%M")}
    try:
        q = chart_quote(chart_json("SPY"))
        if q.get("session_start") and q.get("session_end"):
            out.update({"open": q["session_start"] <= now.timestamp() < q["session_end"] + 20 * 60,
                        "session": q.get("date"), "source": "chart"})
            log("market: %s (latest session %s, from the chart data)" % ("OPEN" if out["open"] else "closed", out["session"]))
            return out
    except Exception as exc:
        out["error"] = "%s: %s" % (type(exc).__name__, str(exc)[:120])
    out["open"] = ny.weekday() < 5 and dt.time(9, 30) <= ny.time() < dt.time(16, 20)
    log("market: %s (by the New York clock; chart data not available)" % ("OPEN" if out["open"] else "closed"))
    return out


def strip_live(quote, day):
    """A quote without the fields of a session that is still running (dated `day` or later).
    Returns True when something was removed."""
    if not quote or not quote.get("date") or quote["date"] < day:
        return False
    for k in ("price", "date", "open", "high", "low", "volume", "prev_close", "time"):
        quote.pop(k, None)
    return True


BASIC_SETS = ("eps_trend", "eps_revisions", "earnings_estimate", "revenue_estimate")
DEEP_SETS = ("earnings_history", "calendar", "upgrades_downgrades", "insider_transactions")
STATEMENT_SETS = ("quarterly_income_stmt", "quarterly_cashflow", "quarterly_balance_sheet", "income_stmt", "cashflow",
                  "ttm_income_stmt", "ttm_cashflow")
# enough to check a company's capital spending against the quote source's cash flow statement
CASHFLOW_SETS = ("quarterly_cashflow", "cashflow", "ttm_cashflow")


def get_ticker_data(symbols, sets, with_info=True, budget_s=420, pause=0.25, log=print, label="tickers"):
    """Per-ticker datasets in the given order until the time budget or a failure streak ends it.

    Symbols that failed are tried once more at the end: a refusal that lasts a few minutes
    (seen at the start of a run) otherwise costs exactly the symbols that matter most, since
    the list is in order of priority.

    Returns ({symbol: {"info": {...}, "<dataset>": plain object, ...}}, status).
    """
    import yfinance as yf
    t0 = time.time()

    def fetch(sym):
        doc, good = {}, False
        try:
            ticker = yf.Ticker(sym)
            if with_info:
                info = ticker.get_info() or {}
                if len(info) > 10:
                    doc["info"] = {k: N.to_plain(v) for k, v in info.items() if isinstance(v, (int, float, str, bool))}
                    good = True
            for name in sets:
                try:
                    val = getattr(ticker, name)
                    if val is not None and (not hasattr(val, "__len__") or len(val) > 0):
                        doc[name] = N.to_plain(val, 140)
                        good = True
                except Exception as exc:
                    doc.setdefault("_errors", {})[name] = "%s: %s" % (type(exc).__name__, str(exc)[:100])
        except Exception as exc:
            doc.setdefault("_errors", {})["ticker"] = "%s: %s" % (type(exc).__name__, str(exc)[:100])
        return doc, good

    def sweep(todo, max_waits):
        failed, streak, waits, stopped = [], 0, 0, None
        for i, sym in enumerate(todo):
            if time.time() - t0 > budget_s:
                stopped = "超出时间预算"
                failed.extend(todo[i:])
                break
            if streak >= 8:
                if waits >= max_waits:
                    stopped = "连续失败，停止（可能被限流）"
                    failed.extend(todo[i:])
                    break
                waits += 1
                log("%s: %d failures in a row, pausing 60s" % (label, streak))
                time.sleep(60)
                streak = 0
            doc, good = fetch(sym)
            if good:
                out[sym] = doc
                streak = 0
            else:
                failed.append(sym)
                streak += 1
            time.sleep(pause)
        return failed, stopped

    out = {}
    failed, stopped = sweep(list(symbols), 2)
    retried = 0
    if failed and not stopped and time.time() - t0 < budget_s:
        retried = len(failed)
        log("%s: trying %d failed symbols once more" % (label, retried))
        time.sleep(10)
        failed, stopped = sweep(failed, 1)
    status = {"ok": len(out) >= 0.8 * max(1, len(symbols)), "asked": len(symbols), "got": len(out),
              "failed": failed[:30], "failed_count": len(failed), "retried": retried,
              "stopped_early": stopped, "seconds": round(time.time() - t0)}
    log("%s: %d of %d in %.0fs%s" % (label, len(out), len(symbols), time.time() - t0, " (%s)" % stopped if stopped else ""))
    return out, status
