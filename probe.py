#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Stock picker - data probe
=========================
Runs on a free GitHub Actions runner and answers one question:

    Which free, public data sources can be reached from here,
    and what does the data actually look like?

It saves real samples into ./probe_output so that the full screening
pipeline can be built and tested against real data.

Sources tried (no API key is needed for any of them):
  1. Index constituents ...... Wikipedia (fallbacks: GitHub dataset, Nasdaq list)
  2. Company financials ...... SEC EDGAR official JSON APIs
  3. Daily prices ............ Yahoo Finance via the yfinance package
  4. Estimates / events ...... Yahoo Finance via the yfinance package
  5. Macro series ............ FRED csv downloads
  6. Backup sources .......... Nasdaq.com JSON, Stooq csv

SEC EDGAR asks every automated client to declare a contact in the
User-Agent header.  Put "Your Name your@email" in a repository secret
named SEC_USER_AGENT; without it the EDGAR stage is skipped.

Only public market data is read.  Nothing personal is written.
"""

import datetime as dt
import gzip
import io
import json
import logging
import os
import platform
import re
import shutil
import sys
import threading
import time
import traceback
from concurrent.futures import ThreadPoolExecutor, as_completed

import requests

# --------------------------------------------------------------------------
# Settings
# --------------------------------------------------------------------------
OUT = os.environ.get("PROBE_OUT", "probe_output")
REPO = os.environ.get("GITHUB_REPOSITORY", "local/test")
SEC_UA = (os.environ.get("SEC_USER_AGENT") or "").encode("ascii", "ignore").decode().strip()
GENERIC_UA = "stock-picker-data-probe/0.1 (+https://github.com/%s)" % REPO
BROWSER_UA = ("Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
              "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36")

T0 = time.time()
TOTAL_BUDGET_S = 36 * 60          # hard stop for the whole script
EDGAR_BUDGET_S = 17 * 60
PRICES_BUDGET_S = 9 * 60
SAMPLES_BUDGET_S = 6 * 60
RATE_BUDGET_S = 3 * 60

ANNUAL_FROM = "2013-06-30"        # keep annual facts and balances from here
RECENT_FROM = "2019-06-30"        # keep quarterly / year-to-date facts from here
SHARD_SIZE = 80                   # companies per EDGAR output file

BENCHMARKS = ["SPY", "QQQ", "DIA", "XLK", "XLF", "XLV", "XLY", "XLP", "XLE",
              "XLI", "XLB", "XLU", "XLRE", "XLC", "^GSPC", "^NDX", "^VIX", "^TNX"]

YAHOO_SAMPLE = ["AAPL", "MSFT", "NVDA", "JPM", "BRK-B", "XOM", "UNH", "O",
                "NEE", "COST", "ASML", "PDD"]

YAHOO_PROPS = [
    "info", "fast_info", "calendar", "earnings_dates",
    "earnings_estimate", "revenue_estimate", "earnings_history",
    "eps_trend", "eps_revisions", "growth_estimates", "analyst_price_targets",
    "recommendations", "recommendations_summary", "upgrades_downgrades",
    "insider_transactions", "insider_purchases", "major_holders",
    "institutional_holders",
    "income_stmt", "quarterly_income_stmt", "ttm_income_stmt",
    "balance_sheet", "quarterly_balance_sheet",
    "cashflow", "quarterly_cashflow", "ttm_cashflow",
    "valuation", "sec_filings", "news",
]

INFO_KEYS = [
    "shortName", "sector", "industry", "marketCap", "enterpriseValue",
    "sharesOutstanding", "currentPrice", "regularMarketPrice", "regularMarketTime",
    "trailingEps", "forwardEps", "trailingPE", "forwardPE", "pegRatio",
    "priceToBook", "enterpriseToEbitda", "enterpriseToRevenue",
    "targetMeanPrice", "targetMedianPrice", "numberOfAnalystOpinions",
    "recommendationKey", "recommendationMean", "earningsTimestamp",
    "earningsTimestampStart", "earningsTimestampEnd", "dividendYield",
    "payoutRatio", "beta", "shortPercentOfFloat", "shortRatio",
    "heldPercentInsiders", "heldPercentInstitutions", "totalDebt", "totalCash",
    "freeCashflow", "operatingCashflow", "returnOnEquity", "profitMargins",
    "grossMargins", "operatingMargins", "revenueGrowth", "earningsGrowth",
    "fiftyTwoWeekHigh", "fiftyTwoWeekLow", "fiftyDayAverage",
    "twoHundredDayAverage", "financialCurrency", "quoteType",
]

DOW_FALLBACK = ["AAPL", "AMGN", "AMZN", "AXP", "BA", "CAT", "CRM", "CSCO",
                "CVX", "DIS", "GS", "HD", "HON", "IBM", "JNJ", "JPM", "KO",
                "MCD", "MMM", "MRK", "MSFT", "NKE", "NVDA", "PG", "SHW", "TRV",
                "UNH", "V", "VZ", "WMT"]

MINI_FALLBACK = ["AAPL", "MSFT", "NVDA", "AMZN", "GOOGL", "META", "AVGO",
                 "JPM", "XOM", "UNH", "COST", "HD", "PG", "JNJ", "V", "MA",
                 "KO", "PEP", "MRK", "ABBV", "CRM", "ORCL", "CSCO", "ADBE",
                 "WMT", "DIS", "MCD", "NKE", "CAT", "HON"]

# --------------------------------------------------------------------------
# Which XBRL tags to keep from SEC company facts
# --------------------------------------------------------------------------
KEEP_PATTERNS = [
    # revenue
    r"^Revenue", r"^SalesRevenue", r"Revenues?(Net)?$", r"^PremiumsEarnedNet$",
    r"^PremiumsWrittenNet$", r"^NetInvestmentIncome$",
    r"^InterestAndDividendIncomeOperating$", r"^InterestAndFeeIncomeLoansAndLeases$",
    r"^Noninterest(Income|Expense)$", r"^OperatingLeasesIncomeStatementLeaseRevenue$",
    r"^OperatingLeaseLeaseIncome$",
    # costs and profit lines
    r"^CostOf", r"^CostsAndExpenses$", r"^GrossProfit$", r"^OperatingExpenses$",
    r"^OperatingIncomeLoss$", r"^NonoperatingIncomeExpense$",
    r"^OtherNonoperatingIncomeExpense$",
    r"^(SellingGeneralAndAdministrative|SellingAndMarketing|GeneralAndAdministrative|"
    r"ResearchAndDevelopment|Marketing|LaborAndRelated)Expense",
    r"^Depreciation", r"^AmortizationOfIntangibleAssets$",
    r"^InterestExpense", r"^InterestPaid", r"^InterestIncomeExpense",
    r"^InvestmentIncomeInterest$",
    r"^IncomeLossFromContinuingOperations", r"^IncomeTaxExpenseBenefit$",
    r"^IncomeTaxesPaid", r"^EffectiveIncomeTaxRateContinuingOperations$",
    r"^NetIncomeLoss", r"^ProfitLoss$", r"^ComprehensiveIncomeNetOfTax$",
    r"^EarningsPerShare(Basic|Diluted)$",
    r"^PolicyholderBenefitsAndClaimsIncurredNet$", r"^BenefitsLossesAndExpenses$",
    r"^ProvisionFor(LoanLeaseAndOtherLosses|LoanAndLeaseLosses|CreditLosses|"
    r"LoanLossesExpensed|OtherCreditLosses)$",
    # shares and stock compensation
    r"^WeightedAverageNumberOf(Diluted)?SharesOutstanding(Basic)?$",
    r"^CommonStockShares(Outstanding|Issued)$",
    r"^TreasuryStock(Shares|Value|CommonShares|CommonValue)$",
    r"^ShareBasedCompensation$", r"^AllocatedShareBasedCompensationExpense$",
    r"^CommonStockDividendsPerShare", r"^Dividends(CommonStock)?(Cash)?$",
    r"^StockRepurchased(AndRetired)?DuringPeriod(Value|Shares)$",
    # impairments and restructuring
    r"^GoodwillImpairmentLoss$", r"^AssetImpairmentCharges$",
    r"^ImpairmentOf(IntangibleAssetsExcludingGoodwill|LongLivedAssetsHeldForUse)$",
    r"^Restructuring(Charges|CostsAndAssetImpairmentCharges)$",
    # assets
    r"^CashAndCashEquivalents", r"^CashCashEquivalents",
    r"^(ShortTermInvestments|LongTermInvestments|OtherShortTermInvestments|"
    r"MarketableSecurities(Current|Noncurrent)?|"
    r"AvailableForSaleSecuritiesDebtSecurities(Current|Noncurrent)?)$",
    r"^(AccountsReceivableNetCurrent|AccountsNotesAndLoansReceivableNetCurrent|"
    r"ReceivablesNetCurrent|InventoryNet)$",
    r"^(Assets|AssetsCurrent|AssetsNoncurrent)$",
    r"^PropertyPlantAndEquipment(Net|Gross)$",
    r"^PropertyPlantAndEquipmentAndFinanceLeaseRightOfUseAsset",
    r"^RealEstateInvestmentProperty", r"^OperatingLeaseRightOfUseAsset$",
    r"^(Goodwill|IntangibleAssetsNetExcludingGoodwill|FiniteLivedIntangibleAssetsNet|"
    r"IndefiniteLivedIntangibleAssetsExcludingGoodwill)$",
    r"^(LoansAndLeasesReceivable|FinancingReceivable)(NetReportedAmount|"
    r"ExcludingAccruedInterestAfterAllowanceForCreditLoss|"
    r"ExcludingAccruedInterestBeforeAllowanceForCreditLoss|"
    r"AllowanceForCreditLosses?)$",
    # liabilities
    r"^(Liabilities|LiabilitiesCurrent|LiabilitiesNoncurrent|"
    r"LiabilitiesAndStockholdersEquity)$",
    r"^(AccountsPayableCurrent|AccountsPayableAndAccruedLiabilitiesCurrent|"
    r"AccruedLiabilitiesCurrent)$",
    r"^LongTermDebt", r"^DebtCurrent$", r"^ShortTermBorrowings$", r"^CommercialPaper$",
    r"^(LongTerm)?NotesPayable", r"^SeniorNotes$", r"^ConvertibleNotesPayable",
    r"^(Unsecured|Secured)Debt", r"^DebtInstrumentCarryingAmount$",
    r"^DebtLongtermAndShorttermCombinedAmount$", r"^LineOfCredit$",
    r"^OtherLongTermDebt", r"^(OtherBorrowings|LongTermBorrowings?)$",
    r"^(OperatingLeaseLiability|FinanceLeaseLiability)(Current|Noncurrent)?$",
    r"^Deposits$", r"^ContractWithCustomerLiability", r"^DeferredRevenue",
    r"^(Tier1|TierOne|CommonEquityTier1|CommonEquityTierOne)", r"^RiskWeightedAssets$",
    r"^LiabilityForClaimsAndClaimsAdjustmentExpense$",
    # equity
    r"^StockholdersEquity", r"^MinorityInterest$",
    r"^RetainedEarningsAccumulatedDeficit$", r"^PreferredStockValue",
    r"^TemporaryEquityCarryingAmount",
    r"^RedeemableNoncontrollingInterestEquityCarryingAmount$",
    # cash flow
    r"^NetCashProvidedByUsedIn",
    r"^PaymentsToAcquire(Property|Productive|RealEstate|OilAndGas|Other|Businesses|Intangible)",
    r"^PaymentsFor(RepurchaseOf|CapitalImprovements|Software)", r"^PaymentsToDevelop",
    r"^CapitalExpenditure", r"^PaymentsOf(Dividends|Ordinary)",
    r"^ProceedsFrom(IssuanceOf(CommonStock|LongTermDebt|Debt|SeniorLongTermDebt|"
    r"UnsecuredDebt|SecuredDebt)|StockOptionsExercised|(Issuance|Sale)OfCommonStock|"
    r"RepaymentsOf(ShortTermDebt|CommercialPaper)|ShortTermDebt)",
    r"^Repayments?Of(LongTermDebt|Debt|SeniorDebt|ShortTermDebt|UnsecuredDebt|"
    r"SecuredDebt|NotesPayable)",
]
KEEP_RE = re.compile("|".join("(?:%s)" % p for p in KEEP_PATTERNS))
KEEP_DEI = {"EntityCommonStockSharesOutstanding", "EntityPublicFloat"}
EVENT_FORMS = {"10-K", "10-K/A", "10-Q", "10-Q/A", "8-K", "8-K/A", "20-F",
               "20-F/A", "40-F", "6-K", "NT 10-K", "NT 10-Q", "DEF 14A",
               "SC 13D", "SC 13D/A", "SCHEDULE 13D", "SCHEDULE 13D/A"}

# --------------------------------------------------------------------------
# Small helpers
# --------------------------------------------------------------------------
LOG_LINES = []
REPORT = {
    "started_utc": dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%d %H:%M:%S"),
    "repo": REPO,
    "python": platform.python_version(),
    "versions": {},
    "sec_user_agent_set": bool(SEC_UA),
    "stages": {},
}


class Capture(logging.Handler):
    """Keeps the first error messages a library logs (for the report)."""

    def __init__(self):
        logging.Handler.__init__(self)
        self.lines = []

    def emit(self, record):
        if len(self.lines) < 80:
            try:
                self.lines.append(record.getMessage()[:300])
            except Exception:
                pass


YF_MESSAGES = Capture()


def log(msg):
    line = "[%7.1fs] %s" % (time.time() - T0, msg)
    print(line, flush=True)
    LOG_LINES.append(line)


def elapsed():
    return time.time() - T0


def path(*parts):
    return os.path.join(OUT, *parts)


def no_nan(obj):
    if isinstance(obj, float):
        return obj if obj == obj and obj not in (float("inf"), float("-inf")) else None
    if isinstance(obj, dict):
        return {str(k): no_nan(v) for k, v in obj.items()}
    if isinstance(obj, (list, tuple)):
        return [no_nan(v) for v in obj]
    return obj


def write_json(name, obj, gz=False):
    text = json.dumps(no_nan(obj), ensure_ascii=False, default=str, allow_nan=False)
    if gz:
        with gzip.open(path(name), "wt", encoding="utf-8") as fh:
            fh.write(text)
    else:
        with open(path(name), "w", encoding="utf-8") as fh:
            fh.write(text)


def flush_report():
    """Write the log and the report so far (so a timeout still leaves evidence)."""
    try:
        REPORT["elapsed_s"] = round(elapsed(), 1)
        with open(path("report.json"), "w", encoding="utf-8") as fh:
            REPORT["yfinance_messages"] = list(YF_MESSAGES.lines)
            json.dump(clean(REPORT, 5000), fh, ensure_ascii=False, indent=1, default=str)
        with open(path("log.txt"), "w", encoding="utf-8") as fh:
            fh.write("\n".join(LOG_LINES) + "\n")
    except Exception as exc:                      # never let reporting kill the run
        print("could not write report: %r" % (exc,), flush=True)


def clean(obj, max_rows=60, depth=0):
    """Turn anything (pandas, numpy, dates, NaN ...) into plain JSON data."""
    if obj is None or isinstance(obj, (bool, str)):
        return obj
    if isinstance(obj, int):
        return obj
    if isinstance(obj, float):
        return obj if obj == obj and obj not in (float("inf"), float("-inf")) else None
    if depth > 8:
        return str(obj)[:200]
    try:
        import numpy as np
        import pandas as pd
    except Exception:                             # pragma: no cover
        np = pd = None
    if pd is not None:
        if obj is pd.NaT:
            return None
        if isinstance(obj, pd.DataFrame):
            return frame_to_obj(obj, max_rows)
        if isinstance(obj, pd.Series):
            head = obj.head(max_rows)
            return {"_type": "Series", "len": int(len(obj)),
                    "index": [clean(i, max_rows, depth + 1) for i in head.index.tolist()],
                    "data": [clean(v, max_rows, depth + 1) for v in head.tolist()]}
        if isinstance(obj, (pd.Timestamp, pd.Timedelta, pd.Period)):
            return str(obj)
    if np is not None:
        if isinstance(obj, np.generic):
            return clean(obj.item(), max_rows, depth + 1)
        if isinstance(obj, np.ndarray):
            return [clean(v, max_rows, depth + 1) for v in obj.tolist()[:max_rows]]
    if isinstance(obj, (dt.datetime, dt.date, dt.time)):
        return obj.isoformat()
    if isinstance(obj, dict):
        return {str(k): clean(v, max_rows, depth + 1) for k, v in obj.items()}
    if isinstance(obj, (list, tuple, set)):
        return [clean(v, max_rows, depth + 1) for v in list(obj)[:max_rows]]
    return str(obj)[:500]


def frame_to_obj(df, max_rows=60):
    part = df.head(max_rows)
    cols = [" | ".join(str(x) for x in c) if isinstance(c, tuple) else str(c)
            for c in part.columns.tolist()]
    idx = [" | ".join(str(x) for x in i) if isinstance(i, tuple) else str(i)
           for i in part.index.tolist()]
    rows = [[clean(v, max_rows, 2) for v in row]
            for row in part.astype(object).values.tolist()]
    return {"_type": "DataFrame", "shape": [int(df.shape[0]), int(df.shape[1])],
            "truncated": bool(len(df) > max_rows),
            "columns": cols, "index": idx, "data": rows}


_tls = threading.local()


def session():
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
            r = session().get(url, headers=headers or {"User-Agent": GENERIC_UA},
                              timeout=timeout)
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


SEC_LIMIT = RateLimiter(6)        # SEC allows 10 per second; stay well below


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


def get_yf():
    import yfinance as yf
    return yf


def run_stage(name, fn, *args):
    """Run one stage; record status, timing and any error; never raise."""
    log("=== stage: %s" % name)
    t = time.time()
    info = {"status": "running"}
    REPORT["stages"][name] = info
    result = None
    try:
        result = fn(info, *args)
        if info["status"] == "running":
            info["status"] = "ok"
    except Exception as exc:
        info["status"] = "error"
        info["error"] = "%s: %s" % (type(exc).__name__, str(exc)[:400])
        info["traceback"] = traceback.format_exc()[-1800:]
        log("stage %s failed: %s" % (name, info["error"]))
    info["seconds"] = round(time.time() - t, 1)
    log("=== stage %s -> %s in %.1fs" % (name, info["status"], info["seconds"]))
    flush_report()
    return result


# --------------------------------------------------------------------------
# Stage 1 - index constituents
# --------------------------------------------------------------------------
WIKI = {
    "sp500": ("https://en.wikipedia.org/wiki/List_of_S%26P_500_companies", 480, 520),
    "ndx": ("https://en.wikipedia.org/wiki/Nasdaq-100", 95, 110),
    "dow": ("https://en.wikipedia.org/wiki/Dow_Jones_Industrial_Average", 30, 30),
    "sp100": ("https://en.wikipedia.org/wiki/S%26P_100", 98, 105),
}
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
    """Find the constituents table among all tables on a page."""
    seen = []
    for i, raw in enumerate(tables):
        df = flatten_columns(raw)
        seen.append({"table": i, "rows": int(len(df)), "columns": [str(c) for c in df.columns][:10]})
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
            return rows, {"table": i, "columns": [str(c) for c in cols]}, seen
    return None, None, seen


def find_symbol_dicts(obj, found=None):
    """Collect dicts that have a 'symbol' key from an unknown JSON shape."""
    if found is None:
        found = []
    if isinstance(obj, dict):
        if isinstance(obj.get("symbol"), str):
            found.append(obj)
        for v in obj.values():
            find_symbol_dicts(v, found)
    elif isinstance(obj, list):
        for v in obj:
            find_symbol_dicts(v, found)
    return found


def stage_universe(info):
    import pandas as pd
    lists, sources = {}, {}
    for key, (url, lo, hi) in WIKI.items():
        try:
            html = http_get(url, headers={"User-Agent": GENERIC_UA}).text
            tables = pd.read_html(io.StringIO(html))
            rows, meta, seen = parse_constituents(tables, lo, hi)
            if rows:
                lists[key] = rows
                sources[key] = {"source": "wikipedia", "count": len(rows), "meta": meta}
                log("%s: %d names from Wikipedia" % (key, len(rows)))
            else:
                sources[key] = {"source": "wikipedia", "error": "table not found",
                                "tables_seen": seen[:40]}
                log("%s: constituents table not recognised (%d tables)" % (key, len(seen)))
        except Exception as exc:
            sources[key] = {"source": "wikipedia", "error": str(exc)[:300]}
            log("%s: Wikipedia failed: %s" % (key, str(exc)[:200]))

    if "sp500" not in lists:                      # fallback 1: public GitHub dataset
        try:
            url = ("https://raw.githubusercontent.com/datasets/s-and-p-500-companies/"
                   "main/data/constituents.csv")
            df = pd.read_csv(io.StringIO(http_get(url).text))
            rows = []
            for _, r in df.iterrows():
                item = {"symbol": clean_symbol(r.get("Symbol")),
                        "name": str(r.get("Security")), "sector": str(r.get("GICS Sector")),
                        "sub": str(r.get("GICS Sub-Industry"))}
                try:
                    item["cik"] = int(float(r.get("CIK")))
                except Exception:
                    pass
                if SYMBOL_RE.match(item["symbol"]):
                    rows.append(item)
            if len(rows) > 400:
                lists["sp500"] = rows
                sources["sp500_fallback"] = {"source": "github datasets", "count": len(rows)}
                log("sp500: %d names from the GitHub dataset fallback" % len(rows))
        except Exception as exc:
            sources["sp500_fallback"] = {"error": str(exc)[:300]}

    try:                                          # always test the Nasdaq list too
        r = http_get("https://api.nasdaq.com/api/quote/list-type/nasdaq100",
                     headers={"User-Agent": BROWSER_UA, "Accept": "application/json"},
                     tries=2)
        found = find_symbol_dicts(r.json())
        syms = sorted({clean_symbol(d["symbol"]) for d in found if SYMBOL_RE.match(clean_symbol(d["symbol"]))})
        sources["ndx_nasdaq_api"] = {"count": len(syms), "sample_row": clean(found[0]) if found else None}
        if "ndx" not in lists and 95 <= len(syms) <= 110:
            by_sym = {clean_symbol(d["symbol"]): d for d in found}
            lists["ndx"] = [{"symbol": s, "name": str(by_sym[s].get("companyName", ""))} for s in syms]
            log("ndx: %d names from the Nasdaq list fallback" % len(syms))
    except Exception as exc:
        sources["ndx_nasdaq_api"] = {"error": str(exc)[:300]}

    if "dow" not in lists:
        lists["dow"] = [{"symbol": s} for s in DOW_FALLBACK]
        sources["dow_fallback"] = {"source": "hard-coded list, may be out of date"}

    members = {}
    for key, rows in lists.items():
        for item in rows:
            m = members.setdefault(item["symbol"], {"symbol": item["symbol"], "in": []})
            m["in"].append(key)
            for f in ("name", "sector", "sub", "cik"):
                if f in item and f not in m and str(item[f]) not in ("", "nan"):
                    m[f] = item[f]
    if not members:
        for s in MINI_FALLBACK:
            members[s] = {"symbol": s, "in": ["mini_fallback"]}
        sources["mini_fallback"] = True
    out = []
    for sym in sorted(members):
        m = members[sym]
        m["yahoo"] = sym.replace(".", "-")
        out.append(m)
    write_json("universe.json", {"created_utc": REPORT["started_utc"], "sources": sources,
                                 "members": out})
    info["counts"] = {k: len(v) for k, v in lists.items()}
    info["union"] = len(out)
    info["sources"] = sources
    if "sp500" not in lists or "ndx" not in lists:
        info["status"] = "partial"
        info["error"] = "could not read: %s" % ", ".join(k for k in ("sp500", "ndx", "sp100") if k not in lists)
    log("universe: %d unique tickers %s" % (len(out), info["counts"]))
    return out


# --------------------------------------------------------------------------
# Stage 2 - SEC EDGAR company facts and filing lists
# --------------------------------------------------------------------------
def day_count(start, end):
    try:
        return (dt.date.fromisoformat(end) - dt.date.fromisoformat(start)).days
    except Exception:
        return None


def keep_tag(taxonomy, tag):
    if taxonomy == "ifrs-full":
        return True
    if taxonomy == "dei":
        return tag in KEEP_DEI
    if taxonomy == "us-gaap":
        return KEEP_RE.search(tag) is not None
    return False


def compact_facts(company_facts):
    """Shrink one SEC companyfacts document.

    Returns (kept, inventory):
      kept      {"taxonomy:Tag": {unit: [[start|None, end, value, form, last_filed, first_filed], ...]}}
      inventory {"taxonomy:Tag": [number_of_facts, latest_end, latest_value, latest_period_days]}
    For every (start, end) period the most recently filed value is kept.
    """
    kept, inventory = {}, {}
    for taxonomy, tags in (company_facts.get("facts") or {}).items():
        for tag, body in (tags or {}).items():
            keep = keep_tag(taxonomy, tag)
            n_facts, latest = 0, None
            units_out = {}
            for unit, facts in ((body or {}).get("units") or {}).items():
                n_facts += len(facts)
                best = {}
                for f in facts:
                    end = f.get("end") or ""
                    if latest is None or end >= (latest.get("end") or ""):
                        latest = f
                    if not keep:
                        continue
                    start = f.get("start")
                    if start:
                        days = day_count(start, end)
                        if days is None:
                            continue
                        if 330 <= days <= 400:
                            if end < ANNUAL_FROM:
                                continue
                        elif end < RECENT_FROM:
                            continue
                    elif end < ANNUAL_FROM:
                        continue
                    key = (start or "", end)
                    filed = f.get("filed") or ""
                    cur = best.get(key)
                    if cur is None:
                        best[key] = [f.get("val"), f.get("form"), filed, filed]
                    else:
                        if filed >= cur[2]:
                            cur[0], cur[1], cur[2] = f.get("val"), f.get("form"), filed
                        if filed and (not cur[3] or filed < cur[3]):
                            cur[3] = filed
                if keep and best:
                    units_out[unit] = [[k[0] or None, k[1], v[0], v[1], v[2], v[3]]
                                       for k, v in sorted(best.items(),
                                                          key=lambda kv: (kv[0][1], kv[0][0]))]
            if latest is None:
                last = ["", None, None]
            else:
                l_start, l_end = latest.get("start"), latest.get("end") or ""
                last = [l_end, latest.get("val"), day_count(l_start, l_end) if l_start else 0]
            inventory["%s:%s" % (taxonomy, tag)] = [n_facts] + last
            if units_out:
                kept["%s:%s" % (taxonomy, tag)] = units_out
    return kept, inventory


def compact_submissions(sub):
    """Keep company profile fields and the recent important filings."""
    out = {}
    for k in ("name", "sic", "sicDescription", "category", "fiscalYearEnd",
              "stateOfIncorporation", "entityType", "tickers", "exchanges"):
        if k in sub:
            out[k] = sub.get(k)
    recent = ((sub.get("filings") or {}).get("recent") or {})
    forms = recent.get("form") or []
    n = len(forms)

    def col(name):
        v = recent.get(name) or []
        return v if len(v) == n else [None] * n

    dates, reports = col("filingDate"), col("reportDate")
    items, accs, docs = col("items"), col("accessionNumber"), col("primaryDocument")
    out["recent_count"] = n
    cutoff = (dt.date.today() - dt.timedelta(days=180)).isoformat()
    counts = {}
    filings = []
    for i in range(n):
        form = forms[i]
        if dates[i] and dates[i] >= cutoff:
            counts[form] = counts.get(form, 0) + 1
        if form in EVENT_FORMS and len(filings) < 80:
            filings.append([form, dates[i], reports[i], items[i], accs[i], docs[i]])
    out["forms_last_180d"] = counts
    out["filings"] = filings          # [form, filed, period, 8-K items, accession, document]
    return out


def fetch_company(cik, symbols):
    res = {"cik": cik, "symbols": symbols}
    try:
        r = sec_get("https://data.sec.gov/api/xbrl/companyfacts/CIK%010d.json" % cik)
        doc = r.json()
        res["bytes"] = len(r.content)
        res["name"] = doc.get("entityName")
        res["facts"], res["inventory"] = compact_facts(doc)
        del doc
    except Exception as exc:
        res["facts_error"] = str(exc)[:300]
    try:
        r = sec_get("https://data.sec.gov/submissions/CIK%010d.json" % cik)
        res["sub"] = compact_submissions(r.json())
    except Exception as exc:
        res["sub_error"] = str(exc)[:300]
    return res


def stage_edgar(info, universe):
    if not SEC_UA:
        info["status"] = "skipped"
        info["reason"] = ("未设置 SEC_USER_AGENT：到仓库 Settings → Secrets and variables → "
                          "Actions 新建这个 secret 后重新运行")
        log("EDGAR skipped: SEC_USER_AGENT is not set")
        return None
    if "@" not in SEC_UA:
        log("warning: SEC_USER_AGENT has no e-mail address in it")
        info["warning"] = "SEC_USER_AGENT should contain an e-mail address"

    t_stage = time.time()
    ticker_map = {}
    try:
        data = sec_get("https://www.sec.gov/files/company_tickers.json").json()
        for row in (data.values() if isinstance(data, dict) else data):
            ticker_map[str(row.get("ticker", "")).upper()] = int(row.get("cik_str"))
        info["ticker_map_size"] = len(ticker_map)
        log("SEC ticker map: %d tickers" % len(ticker_map))
    except Exception as exc:
        info["ticker_map_error"] = str(exc)[:300]
        log("SEC ticker map failed: %s" % str(exc)[:200])

    by_cik, unmapped = {}, []
    for m in universe:
        cik = ticker_map.get(m["yahoo"].upper()) or ticker_map.get(m["symbol"].upper()) or m.get("cik")
        if not cik:
            unmapped.append(m["symbol"])
            continue
        by_cik.setdefault(int(cik), []).append(m["symbol"])
    info["companies"] = len(by_cik)
    info["unmapped"] = unmapped
    log("EDGAR: %d companies to fetch, %d tickers without a CIK" % (len(by_cik), len(unmapped)))
    if not by_cik:
        raise RuntimeError("no CIK could be resolved (ticker map: %s)"
                           % info.get("ticker_map_error", "loaded but empty match"))

    ok = fail = sub_ok = 0
    failures, sizes, stopped = [], [], None
    shard_no, in_shard = 0, 0
    facts_fh = gzip.open(path("edgar_facts_%02d.jsonl.gz" % shard_no), "wt", encoding="utf-8")
    inv_fh = gzip.open(path("edgar_tag_inventory.jsonl.gz"), "wt", encoding="utf-8")
    sub_fh = gzip.open(path("edgar_submissions.jsonl.gz"), "wt", encoding="utf-8")
    index_rows = []
    pool = ThreadPoolExecutor(max_workers=5)
    try:
        futures = {pool.submit(fetch_company, cik, syms): cik for cik, syms in sorted(by_cik.items())}
        done = 0
        for fut in as_completed(futures):
            done += 1
            res = fut.result()
            base = {"cik": res["cik"], "symbols": res["symbols"], "name": res.get("name")}
            if "facts" in res:
                ok += 1
                sizes.append(res.get("bytes", 0))
                n_rows = sum(len(rows) for units in res["facts"].values() for rows in units.values())
                line = dict(base)
                line["facts"] = res["facts"]
                facts_fh.write(json.dumps(line, separators=(",", ":"), allow_nan=False) + "\n")
                inv = dict(base)
                inv["tags"] = res["inventory"]
                inv_fh.write(json.dumps(inv, separators=(",", ":"), allow_nan=False) + "\n")
                index_rows.append([res["cik"], ",".join(res["symbols"]), shard_no,
                                   len(res["facts"]), n_rows, len(res["inventory"])])
                in_shard += 1
                if in_shard >= SHARD_SIZE:
                    facts_fh.close()
                    shard_no, in_shard = shard_no + 1, 0
                    facts_fh = gzip.open(path("edgar_facts_%02d.jsonl.gz" % shard_no),
                                         "wt", encoding="utf-8")
            else:
                fail += 1
                failures.append({"cik": res["cik"], "symbols": res["symbols"],
                                 "error": res.get("facts_error")})
            if "sub" in res:
                sub_ok += 1
                line = dict(base)
                line.update(res["sub"])
                sub_fh.write(json.dumps(line, separators=(",", ":"), default=str) + "\n")
            if done % 50 == 0:
                log("EDGAR progress: %d/%d (ok %d, failed %d)" % (done, len(futures), ok, fail))
            if fail >= 25 and ok < fail:
                stopped = "too many failures - probably blocked"
            elif time.time() - t_stage > EDGAR_BUDGET_S:
                stopped = "time budget reached"
            if stopped:
                for f in futures:
                    f.cancel()
                break
    finally:
        pool.shutdown(wait=True, cancel_futures=True)
        facts_fh.close()
        inv_fh.close()
        sub_fh.close()

    with open(path("edgar_index.csv"), "w", encoding="utf-8") as fh:
        fh.write("cik,symbols,shard,kept_tags,kept_rows,all_tags\n")
        for row in sorted(index_rows):
            fh.write("%s,%s,%s,%s,%s,%s\n" % (row[0], row[1].replace(",", " "), row[2], row[3], row[4], row[5]))
    info.update({"facts_ok": ok, "facts_failed": fail, "submissions_ok": sub_ok,
                 "failures": failures[:60], "stopped_early": stopped,
                 "shards": shard_no + 1,
                 "avg_source_mb": round(sum(sizes) / max(1, len(sizes)) / 1e6, 2),
                 "output_mb": round(sum(os.path.getsize(path(f)) for f in os.listdir(OUT)
                                        if f.startswith("edgar_")) / 1e6, 2)})
    log("EDGAR done: %d ok, %d failed, output %.1f MB" % (ok, fail, info["output_mb"]))
    if ok == 0:
        raise RuntimeError("no company facts could be downloaded: %s" % (failures[:2],))
    return ok


# --------------------------------------------------------------------------
# Stage 3 - daily prices from Yahoo Finance
# --------------------------------------------------------------------------
PRICE_FIELDS = ["Open", "High", "Low", "Close", "Adj Close", "Volume"]


def split_download(df, wanted):
    """Split a yfinance download table into {symbol: tidy frame}."""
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
        tidy["symbol"] = str(sym)
        for field in PRICE_FIELDS:
            col = field.lower().replace(" ", "")
            if field not in sub.columns:
                tidy[col] = None
            elif field == "Volume":
                tidy[col] = pd.to_numeric(sub[field], errors="coerce").round().astype("Int64").values
            else:
                tidy[col] = pd.to_numeric(sub[field], errors="coerce").round(4).values
        out[str(sym)] = tidy
    return out


def stage_prices(info, symbols):
    import pandas as pd
    yf = get_yf()
    t_stage = time.time()
    frames, chunks = {}, []
    size = 60
    for start in range(0, len(symbols), size):
        if time.time() - t_stage > PRICES_BUDGET_S:
            info["stopped_early"] = "time budget reached"
            break
        chunk = symbols[start:start + size]
        t = time.time()
        err = None
        try:
            df = yf.download(chunk, period="2y", interval="1d", auto_adjust=False,
                             actions=False, group_by="ticker", threads=True,
                             progress=False, timeout=20)
            got = split_download(df, chunk)
        except Exception as exc:
            got, err = {}, "%s: %s" % (type(exc).__name__, str(exc)[:200])
        frames.update(got)
        chunks.append({"start": start, "asked": len(chunk), "got": len(got),
                       "seconds": round(time.time() - t, 1), "error": err})
        log("prices chunk %d: %d/%d in %.1fs %s" % (start // size, len(got), len(chunk),
                                                    time.time() - t, err or ""))
        time.sleep(4)

    missing = [s for s in symbols if s not in frames]
    retried = 0
    if missing and time.time() - t_stage < PRICES_BUDGET_S:
        log("prices: retrying %d missing symbols after a pause" % len(missing))
        time.sleep(20)
        for start in range(0, min(len(missing), 120), 20):
            chunk = missing[start:start + 20]
            try:
                df = yf.download(chunk, period="2y", interval="1d", auto_adjust=False,
                                 actions=False, group_by="ticker", threads=False,
                                 progress=False, timeout=20)
                got = split_download(df, chunk)
                frames.update(got)
                retried += len(got)
            except Exception as exc:
                log("prices retry failed: %s" % str(exc)[:200])
            time.sleep(5)
    missing = [s for s in symbols if s not in frames]

    info.update({"asked": len(symbols), "got": len(frames), "recovered_on_retry": retried,
                 "missing": missing[:150], "chunks": chunks})
    if frames:
        allp = pd.concat(list(frames.values()), ignore_index=True)
        allp.to_csv(path("prices_2y.csv.gz"), index=False, compression="gzip")
        info["rows"] = int(len(allp))
        info["first_date"] = str(allp["date"].min())
        info["last_date"] = str(allp["date"].max())
        info["output_mb"] = round(os.path.getsize(path("prices_2y.csv.gz")) / 1e6, 2)
        per = allp.groupby("symbol")["date"].count()
        info["median_days_per_symbol"] = float(per.median())
    log("prices: %d of %d symbols" % (len(frames), len(symbols)))
    if not frames:
        raise RuntimeError("no price data at all - Yahoo is probably refusing this runner")
    return len(frames)


# --------------------------------------------------------------------------
# Stage 4 - every per-ticker dataset Yahoo offers, for a few tickers
# --------------------------------------------------------------------------
def stage_yahoo_samples(info):
    yf = get_yf()
    os.makedirs(path("yahoo_samples"), exist_ok=True)
    t_stage = time.time()
    table = {}
    bad_streak = 0
    for sym in YAHOO_SAMPLE:
        if time.time() - t_stage > SAMPLES_BUDGET_S:
            info["stopped_early"] = "time budget reached"
            break
        if bad_streak >= 10:
            info["stopped_early"] = "10 failed datasets in a row"
            break
        ticker = yf.Ticker(sym)
        doc, status = {}, {}
        for prop in YAHOO_PROPS:
            if bad_streak >= 10 or time.time() - t_stage > SAMPLES_BUDGET_S + 60:
                break
            t = time.time()
            try:
                val = getattr(ticker, prop)
                if prop == "fast_info":
                    val = {k: val[k] for k in list(val.keys())}
                size = len(val) if hasattr(val, "__len__") else (0 if val is None else 1)
                doc[prop] = clean(val, 40 if prop not in ("news",) else 5)
                status[prop] = "ok:%d" % size if size else "empty"
                bad_streak = 0 if size else bad_streak
            except Exception as exc:
                doc[prop] = {"_error": "%s: %s" % (type(exc).__name__, str(exc)[:300])}
                status[prop] = "ERR %s" % type(exc).__name__
                bad_streak += 1
            doc.setdefault("_seconds", {})[prop] = round(time.time() - t, 2)
            time.sleep(0.35)
        write_json(os.path.join("yahoo_samples", "%s.json" % sym), doc)
        table[sym] = status
        n_ok = sum(1 for v in status.values() if v.startswith("ok"))
        log("yahoo sample %s: %d/%d datasets ok" % (sym, n_ok, len(status)))
        time.sleep(1.5)
    info["by_symbol"] = table
    totals = {}
    for status in table.values():
        for prop, v in status.items():
            t = totals.setdefault(prop, {"ok": 0, "empty": 0, "error": 0})
            t["ok" if v.startswith("ok") else "empty" if v == "empty" else "error"] += 1
    info["by_dataset"] = totals
    n_ok = sum(t["ok"] for t in totals.values())
    if n_ok == 0:
        raise RuntimeError("no Yahoo per-ticker dataset could be read")
    return n_ok


# --------------------------------------------------------------------------
# Stage 5 - how many per-ticker Yahoo calls survive in a row
# --------------------------------------------------------------------------
def stage_yahoo_rate(info, symbols):
    yf = get_yf()
    t_stage = time.time()
    rows, streak = [], 0
    for sym in symbols[:45]:
        if time.time() - t_stage > RATE_BUDGET_S:
            info["stopped_early"] = "time budget reached"
            break
        t = time.time()
        row = {"symbol": sym, "info": False, "eps_trend": False}
        try:
            ticker = yf.Ticker(sym)
            data = ticker.get_info() or {}
            row["info"] = len(data) > 10
            row["fields"] = {k: clean(data.get(k)) for k in INFO_KEYS if data.get(k) is not None}
            trend = ticker.eps_trend
            row["eps_trend"] = trend is not None and len(trend) > 0
        except Exception as exc:
            row["error"] = "%s: %s" % (type(exc).__name__, str(exc)[:200])
        row["seconds"] = round(time.time() - t, 2)
        rows.append(row)
        streak = 0 if row["info"] else streak + 1
        if streak >= 6:
            info["stopped_early"] = "6 failures in a row"
            break
        time.sleep(0.8)
    write_json("yahoo_rate_test.json", rows)
    info["tried"] = len(rows)
    info["info_ok"] = sum(1 for r in rows if r["info"])
    info["eps_trend_ok"] = sum(1 for r in rows if r["eps_trend"])
    info["errors"] = sorted({r["error"][:80] for r in rows if "error" in r})[:8]
    if rows:
        info["avg_seconds"] = round(sum(r["seconds"] for r in rows) / len(rows), 2)
    log("yahoo rate test: info ok %d/%d, eps_trend ok %d/%d" % (
        info["info_ok"], len(rows), info["eps_trend_ok"], len(rows)))
    if rows and info["info_ok"] == 0:
        raise RuntimeError("every per-ticker Yahoo call failed")
    return info["info_ok"]


# --------------------------------------------------------------------------
# Stage 6 - macro series from FRED
# --------------------------------------------------------------------------
def stage_fred(info):
    since = (dt.date.today() - dt.timedelta(days=45)).isoformat()
    out, ok = {}, 0
    for sid in ["VIXCLS", "BAMLH0A0HYM2", "DGS10", "DGS2", "T10Y2Y", "DFF"]:
        try:
            text = http_get("https://fred.stlouisfed.org/graph/fredgraph.csv?id=%s&cosd=%s"
                            % (sid, since), tries=2).text
            lines = [ln for ln in text.strip().splitlines() if ln.strip()]
            out[sid] = {"header": lines[0] if lines else None, "tail": lines[-4:]}
            ok += 1 if len(lines) > 2 else 0
        except Exception as exc:
            out[sid] = {"error": str(exc)[:300]}
        time.sleep(0.5)
    write_json("fred_sample.json", out)
    info["series_ok"] = ok
    info["series_tried"] = len(out)
    if ok == 0:
        raise RuntimeError("no FRED series could be downloaded")
    return ok


# --------------------------------------------------------------------------
# Stage 7 - backup sources (only a handful of calls each)
# --------------------------------------------------------------------------
def stage_backups(info):
    today = dt.date.today()
    since = (today - dt.timedelta(days=45)).isoformat()
    nasdaq_headers = {"User-Agent": BROWSER_UA, "Accept": "application/json, text/plain, */*"}
    tests = [
        ("nasdaq_quote_info", "https://api.nasdaq.com/api/quote/AAPL/info?assetclass=stocks", nasdaq_headers),
        ("nasdaq_historical", "https://api.nasdaq.com/api/quote/AAPL/historical?assetclass=stocks"
                              "&fromdate=%s&todate=%s&limit=60" % (since, today.isoformat()), nasdaq_headers),
        ("nasdaq_earnings_forecast", "https://api.nasdaq.com/api/analyst/AAPL/earnings-forecast", nasdaq_headers),
        ("nasdaq_estimate_momentum", "https://api.nasdaq.com/api/analyst/AAPL/estimate-momentum", nasdaq_headers),
        ("nasdaq_target_price", "https://api.nasdaq.com/api/analyst/AAPL/targetprice", nasdaq_headers),
        ("nasdaq_ratings", "https://api.nasdaq.com/api/analyst/AAPL/ratings", nasdaq_headers),
        ("nasdaq_earnings_surprise", "https://api.nasdaq.com/api/company/AAPL/earnings-surprise", nasdaq_headers),
        ("nasdaq_insider_trades", "https://api.nasdaq.com/api/company/AAPL/insider-trades?limit=10&type=ALL", nasdaq_headers),
        ("nasdaq_earnings_calendar", "https://api.nasdaq.com/api/calendar/earnings?date=%s"
                                     % (today - dt.timedelta(days=(today.weekday() - 3) % 7 or 7)).isoformat(),
         nasdaq_headers),
        ("nasdaq_quote_info_bank", "https://api.nasdaq.com/api/quote/JPM/info?assetclass=stocks", nasdaq_headers),
        ("stooq_daily", "https://stooq.com/q/d/l/?s=aapl.us&i=d", {"User-Agent": BROWSER_UA}),
        ("stooq_quote", "https://stooq.com/q/l/?s=aapl.us&f=sd2t2ohlcv&h&e=csv", {"User-Agent": BROWSER_UA}),
    ]
    out, ok = {}, 0
    for name, url, headers in tests:
        t = time.time()
        try:
            r = session().get(url, headers=headers, timeout=20)
            body = r.text or ""
            good = r.status_code == 200 and len(body) > 40
            out[name] = {"url": url, "http": r.status_code, "bytes": len(body),
                         "content_type": r.headers.get("content-type"),
                         "head": body[:1800], "tail": body[-300:] if len(body) > 2200 else ""}
            ok += 1 if good else 0
        except Exception as exc:
            out[name] = {"url": url, "error": "%s: %s" % (type(exc).__name__, str(exc)[:300])}
        out[name]["seconds"] = round(time.time() - t, 2)
        time.sleep(1.2)
    write_json("backup_sources.json", out)
    info["ok"] = ok
    info["tried"] = len(tests)
    info["by_test"] = {k: (v.get("http") if "http" in v else "error") for k, v in out.items()}
    if ok == 0:
        raise RuntimeError("no backup endpoint answered")
    return ok


# --------------------------------------------------------------------------
# Summary
# --------------------------------------------------------------------------
STAGE_TITLES = [
    ("universe", "指数成分股（Wikipedia 等）"),
    ("edgar", "财务报表（SEC EDGAR 官方接口）"),
    ("prices", "两年日线行情（Yahoo Finance）"),
    ("yahoo_samples", "一致预期、财报日、评级等（Yahoo Finance）"),
    ("yahoo_rate", "Yahoo 连续逐只查询测试"),
    ("fred", "宏观数据（FRED）"),
    ("backups", "备用数据源（Nasdaq、Stooq）"),
]


def write_summary():
    icon = {"ok": "✅", "error": "❌", "skipped": "⏭️", "partial": "⚠️"}
    lines = ["# 数据源探测结果", "",
             "运行时间（UTC）：%s　总耗时：%.0f 秒" % (REPORT["started_utc"], elapsed()), "",
             "| 数据 | 结果 | 说明 |", "|---|---|---|"]
    for key, title in STAGE_TITLES:
        st = REPORT["stages"].get(key)
        if not st:
            lines.append("| %s | ⏭️ | 未运行 |" % title)
            continue
        note = ""
        if key == "universe":
            note = "去重后 %s 只 %s" % (st.get("union"), json.dumps(st.get("counts", {})))
        elif key == "edgar":
            note = st.get("reason") or "成功 %s 家，失败 %s 家，输出 %s MB" % (
                st.get("facts_ok"), st.get("facts_failed"), st.get("output_mb"))
        elif key == "prices":
            note = "取到 %s / %s 只，最新日期 %s" % (st.get("got"), st.get("asked"), st.get("last_date"))
        elif key == "yahoo_samples":
            tot = st.get("by_dataset") or {}
            note = "可用数据集 %d / %d 类" % (sum(1 for t in tot.values() if t["ok"]), len(tot))
        elif key == "yahoo_rate":
            note = "连续查询 %s 只，成功 %s 只" % (st.get("tried"), st.get("info_ok"))
        elif key == "fred":
            note = "成功 %s / %s 个序列" % (st.get("series_ok"), st.get("series_tried"))
        elif key == "backups":
            note = "可用 %s / %s 个接口" % (st.get("ok"), st.get("tried"))
        if st.get("status") in ("error", "partial"):
            note = (note + "　" if note and "None" not in note else "") + "问题：%s" % str(st.get("error", ""))[:160]
        note = note.replace("|", "/").replace("\n", " ")
        lines.append("| %s | %s | %s |" % (title, icon.get(st.get("status"), "?"), note))
    lines += ["", "详细内容见同目录下的 `report.json` 和 `log.txt`。",
              "有 ❌ 也属正常，这次运行的目的就是找出哪些数据源可用。", ""]
    with open(path("SUMMARY.md"), "w", encoding="utf-8") as fh:
        fh.write("\n".join(lines))
    print("\n".join(lines), flush=True)


# --------------------------------------------------------------------------
# Main
# --------------------------------------------------------------------------
def main():
    shutil.rmtree(OUT, ignore_errors=True)
    os.makedirs(OUT, exist_ok=True)
    yf_logger = logging.getLogger("yfinance")
    yf_logger.setLevel(logging.ERROR)
    yf_logger.addHandler(YF_MESSAGES)
    yf_logger.propagate = False
    for mod in ("pandas", "numpy", "requests", "yfinance", "lxml", "curl_cffi"):
        try:
            REPORT["versions"][mod] = getattr(__import__(mod), "__version__", "?")
        except Exception as exc:
            REPORT["versions"][mod] = "import failed: %s" % str(exc)[:120]
    log("python %s, packages %s" % (REPORT["python"], REPORT["versions"]))
    log("SEC_USER_AGENT set: %s" % bool(SEC_UA))
    flush_report()

    universe = run_stage("universe", stage_universe) or [
        {"symbol": s, "yahoo": s, "in": ["mini_fallback"]} for s in MINI_FALLBACK]
    run_stage("edgar", stage_edgar, universe)

    yahoo_symbols = [m["yahoo"] for m in universe]
    run_stage("prices", stage_prices, yahoo_symbols + BENCHMARKS)
    if elapsed() < TOTAL_BUDGET_S:
        run_stage("yahoo_samples", stage_yahoo_samples)
    if elapsed() < TOTAL_BUDGET_S:
        rest = [s for s in yahoo_symbols if s not in YAHOO_SAMPLE]
        step = max(1, len(rest) // 45)
        run_stage("yahoo_rate", stage_yahoo_rate, rest[::step])
    run_stage("fred", stage_fred)
    run_stage("backups", stage_backups)

    REPORT["finished_utc"] = dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
    try:
        write_summary()
    except Exception as exc:
        log("summary failed: %r" % (exc,))
    flush_report()
    return 0


if __name__ == "__main__":
    try:
        code = main()
    except BaseException as exc:                  # keep whatever evidence exists
        log("probe stopped unexpectedly: %r" % (exc,))
        REPORT["fatal"] = traceback.format_exc()[-2000:]
        flush_report()
        code = 1
    sys.exit(code)
