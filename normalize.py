# -*- coding: utf-8 -*-
"""
Turn raw quote-source data into the small plain dictionaries the scoring uses.

The inputs are plain JSON-like objects (the data step converts pandas tables with
`to_plain` first), so everything here can be tested without a network connection.
"""

import bisect
import datetime as dt
import math

VERSION = "4.2"                 # the same in every file of one release (checked by run_daily.check_files)


def num(v):
    if v is None or isinstance(v, bool):
        return None
    try:
        v = float(v)
    except (TypeError, ValueError):
        return None
    return None if math.isnan(v) or math.isinf(v) else v


def to_plain(obj, max_rows=80, depth=0):
    """pandas / numpy / dates -> plain JSON data (tables become {columns, index, data})."""
    if obj is None or isinstance(obj, (bool, str, int)):
        return obj
    if isinstance(obj, float):
        return obj if obj == obj and obj not in (float("inf"), float("-inf")) else None
    if depth > 8:
        return str(obj)[:200]
    try:
        import numpy as np
        import pandas as pd
    except Exception:                               # pragma: no cover
        np = pd = None
    if pd is not None:
        if obj is pd.NaT:
            return None
        if isinstance(obj, pd.DataFrame):
            part = obj.head(max_rows)
            cols = [" | ".join(str(x) for x in c) if isinstance(c, tuple) else str(c) for c in part.columns.tolist()]
            idx = [" | ".join(str(x) for x in i) if isinstance(i, tuple) else str(i) for i in part.index.tolist()]
            rows = [[to_plain(v, max_rows, 2) for v in row] for row in part.astype(object).values.tolist()]
            return {"_type": "DataFrame", "shape": [int(obj.shape[0]), int(obj.shape[1])],
                    "truncated": bool(len(obj) > max_rows), "columns": cols, "index": idx, "data": rows}
        if isinstance(obj, pd.Series):
            head = obj.head(max_rows)
            return {"_type": "Series", "len": int(len(obj)),
                    "index": [to_plain(i, max_rows, depth + 1) for i in head.index.tolist()],
                    "data": [to_plain(v, max_rows, depth + 1) for v in head.tolist()]}
        if isinstance(obj, (pd.Timestamp, pd.Timedelta, pd.Period)):
            return str(obj)
    if np is not None:
        if isinstance(obj, np.generic):
            return to_plain(obj.item(), max_rows, depth + 1)
        if isinstance(obj, np.ndarray):
            return [to_plain(v, max_rows, depth + 1) for v in obj.tolist()[:max_rows]]
    if isinstance(obj, (dt.datetime, dt.date, dt.time)):
        return obj.isoformat()
    if isinstance(obj, dict):
        return {str(k): to_plain(v, max_rows, depth + 1) for k, v in obj.items()}
    if isinstance(obj, (list, tuple, set)):
        return [to_plain(v, max_rows, depth + 1) for v in list(obj)[:max_rows]]
    return str(obj)[:500]


def rows_of(table):
    """A plain table -> list of (index_label, {column: value})."""
    if not isinstance(table, dict) or table.get("_type") != "DataFrame":
        return []
    cols = table.get("columns") or []
    out = []
    for label, row in zip(table.get("index") or [], table.get("data") or []):
        out.append((label, dict(zip(cols, row))))
    return out


def by_index(table, keep=None):
    out = {}
    for label, row in rows_of(table):
        out[str(label)] = {k: v for k, v in row.items() if keep is None or k in keep}
    return out


def day(value):
    """Anything date-like -> 'YYYY-MM-DD' or None."""
    if value in (None, "", "NaT", "nan"):
        return None
    if isinstance(value, (int, float)):
        try:
            # exchange time is 4-5 hours behind UTC; this keeps the US calendar date
            return (dt.datetime(1970, 1, 1) + dt.timedelta(seconds=float(value) - 5 * 3600)).date().isoformat()
        except (OverflowError, ValueError):
            return None
    s = str(value)[:10]
    try:
        dt.date.fromisoformat(s)
    except ValueError:
        return None
    return s


def utc_day(value):
    """A calendar date sent as midnight UTC (fiscal period ends) -> 'YYYY-MM-DD' or None."""
    if isinstance(value, bool):
        return None
    if not isinstance(value, (int, float)):
        return day(value)
    try:
        return (dt.datetime(1970, 1, 1) + dt.timedelta(seconds=float(value))).date().isoformat()
    except (OverflowError, ValueError):
        return None


def whole_share_count(listed, implied, cap, price, other_prices=()):
    """The share count behind a company's whole market value -> (count, basis).

    The quote source's plain count holds the listed share class alone - Dell's class C
    without the classes A and B, Alphabet's class A, Hershey's common stock without class B -
    while its market value and its "implied" count cover every class.  Market value worked
    out from the plain count would be too small for these companies (by half for Dell), and
    every ratio built on it too cheap.

    listed        sharesOutstanding             implied   impliedSharesOutstanding
    cap           the source's market value     price     the regular-session price
    other_prices  prices the market value may stand on instead (after hours, the day before):
                  when one of them explains it with the plain count, there is one class only
    basis         "all": checked against the whole company's value; "listed": nothing to check
                  the plain count against."""
    ok = lambda x: x is not None and x > 0                                                 # noqa: E731
    by_value = cap / price if ok(cap) and ok(price) else None
    if not ok(listed):
        whole = implied if ok(implied) else by_value
        return (whole, "all") if ok(whole) else (None, None)
    if not ok(implied) and by_value is None:
        return listed, "listed"
    # the explicit count first; the value-based one needs a wider margin (a market value and a
    # price taken a moment apart differ slightly), and neither may be absurdly large
    if ok(implied) and 1.02 * listed < implied <= 25.0 * listed:
        return implied, "all"
    if by_value is not None and 1.05 * listed < by_value <= 25.0 * listed:
        if any(ok(p) and abs(cap / p / listed - 1.0) <= 0.02 for p in other_prices):
            return listed, "all"
        return by_value, "all"
    absurd = any(x is not None and x > 25.0 * listed for x in (implied, by_value))
    return listed, "listed" if absurd else "all"


def normalise_quote(info, today=None):
    """Selected quote fields under stable names."""
    if not isinstance(info, dict) or not info:
        return {}
    g = info.get
    today = today or dt.date.today()
    price = num(g("regularMarketPrice")) or num(g("currentPrice"))
    listed = num(g("sharesOutstanding"))
    shares, basis = whole_share_count(listed, num(g("impliedSharesOutstanding")), num(g("marketCap")), price,
                                      [num(g(k)) for k in ("postMarketPrice", "preMarketPrice", "regularMarketPreviousClose")])
    q = {
        "price": price,
        "date": day(g("regularMarketTime")),
        "open": num(g("regularMarketOpen")), "high": num(g("regularMarketDayHigh")),
        "low": num(g("regularMarketDayLow")), "volume": num(g("regularMarketVolume")),
        "prev_close": num(g("regularMarketPreviousClose")),
        "market_cap": num(g("marketCap")), "shares": shares, "shares_basis": basis,
        "shares_listed": listed if shares and listed and shares > 1.02 * listed else None,
        "eps_fwd": num(g("forwardEps")) or num(g("epsForward")), "eps_cy": num(g("epsCurrentYear")),
        "eps_ttm": num(g("trailingEps")) or num(g("epsTrailingTwelveMonths")),
        "name": g("longName") or g("shortName"), "currency": g("currency"), "fin_currency": g("financialCurrency"),
        "total_debt": num(g("totalDebt")), "total_cash": num(g("totalCash")), "beta": num(g("beta")),
        "total_revenue": num(g("totalRevenue")),
        "sector_y": g("sector"), "industry_y": g("industry"),
        "target_mean": num(g("targetMeanPrice")), "analysts": num(g("numberOfAnalystOpinions")),
        "rating_mean": num(g("recommendationMean")), "short_pct": num(g("shortPercentOfFloat")),
        "quote_type": g("quoteType"), "market_state": g("marketState"),
        # fiscal calendar as the quote source sees it: which year its "current year" estimate refers to
        "last_fy_end": utc_day(g("lastFiscalYearEnd")), "next_fy_end": utc_day(g("nextFiscalYearEnd")),
        "most_recent_quarter": utc_day(g("mostRecentQuarter")),
    }
    nxt = day(g("earningsTimestampStart")) or day(g("earningsTimestamp"))
    if nxt and nxt >= today.isoformat():
        q["next_earnings"] = nxt
        q["next_earnings_estimated"] = bool(g("isEarningsDateEstimate")) if g("isEarningsDateEstimate") is not None else None
    last = day(g("earningsTimestamp"))
    if last and last < today.isoformat():
        q["last_earnings"] = last
    return {k: v for k, v in q.items() if v is not None}


TREND_COLS = ("current", "7daysAgo", "30daysAgo", "60daysAgo", "90daysAgo")
REV_COLS = ("upLast7days", "upLast30days", "downLast30days", "downLast7Days")


def normalise_estimates(raw, today=None):
    """Per-ticker analyst and event data -> the `est` dictionary used by scoring.

    raw: {"eps_trend", "eps_revisions", "earnings_estimate", "revenue_estimate",
          "earnings_history", "calendar", "analyst_price_targets", "upgrades_downgrades",
          "insider_transactions", "earnings_dates"} - each a plain object or missing.
    """
    today = today or dt.date.today()
    raw = raw or {}
    est = {}
    trend = by_index(raw.get("eps_trend"), TREND_COLS)
    if trend:
        est["trend"] = {k: {c: num(v.get(c)) for c in TREND_COLS} for k, v in trend.items()}
    rev = by_index(raw.get("eps_revisions"), REV_COLS)
    if rev:
        est["revisions"] = {k: {c: num(v.get(c)) for c in REV_COLS} for k, v in rev.items()}
    e = by_index(raw.get("earnings_estimate"), ("avg", "low", "high", "yearAgoEps", "numberOfAnalysts", "growth"))
    if e:
        est["eps_est"] = {k: {c: num(x) for c, x in v.items()} for k, v in e.items()}
    r = by_index(raw.get("revenue_estimate"), ("avg", "low", "high", "numberOfAnalysts", "yearAgoRevenue", "growth"))
    if r:
        est["rev_est"] = {k: {c: num(x) for c, x in v.items()} for k, v in r.items()}

    sur = []
    for label, row in rows_of(raw.get("earnings_history")):
        s = num(row.get("surprisePercent"))
        if s is not None and day(label):
            sur.append({"quarter": day(label), "actual": num(row.get("epsActual")),
                        "estimate": num(row.get("epsEstimate")), "surprise": s})
    if sur:
        est["surprises"] = sorted(sur, key=lambda x: x["quarter"])

    cal = raw.get("calendar") if isinstance(raw.get("calendar"), dict) else {}
    dates = cal.get("Earnings Date") or []
    if not isinstance(dates, list):
        dates = [dates]
    future = sorted(d for d in (day(x) for x in dates) if d and d >= today.isoformat())
    if future:
        est["next_earnings"] = future[0]
        est["next_earnings_estimated"] = bool(cal.get("Is Earnings Date Estimate")) if "Is Earnings Date Estimate" in cal else None
    past = []
    for label, row in rows_of(raw.get("earnings_dates")):
        d = day(label)
        if d and d < today.isoformat() and num(row.get("Reported EPS")) is not None:
            past.append(d)
        elif d and d >= today.isoformat() and "next_earnings" not in est:
            est["next_earnings"] = d
    if past:
        est["last_earnings"] = max(past)

    t = raw.get("analyst_price_targets")
    if isinstance(t, dict) and num(t.get("mean")):
        est["target"] = {k: num(t.get(k)) for k in ("mean", "median", "low", "high")}

    acts = []
    for label, row in rows_of(raw.get("upgrades_downgrades")):
        d = day(label)
        if not d or (today - dt.date.fromisoformat(d)).days > 90:
            continue
        acts.append({"date": d, "firm": row.get("Firm"), "action": row.get("Action"),
                     "to": row.get("ToGrade"), "from": row.get("FromGrade"),
                     "target": num(row.get("currentPriceTarget"))})
    if acts:
        est["actions"] = acts[:40]

    buys, sells = [], 0
    insider = rows_of(raw.get("insider_transactions"))
    for _, row in insider:
        d = day(row.get("Start Date"))
        text = str(row.get("Text") or "")
        if not d or (today - dt.date.fromisoformat(d)).days > 200:
            continue
        if text.startswith("Purchase"):
            buys.append({"date": d, "insider": row.get("Insider"), "position": row.get("Position"),
                         "shares": num(row.get("Shares")), "value": num(row.get("Value"))})
        elif text.startswith("Sale"):
            sells += 1
    if buys:
        est["insider_buys"] = buys
    if insider or isinstance(raw.get("insider_transactions"), dict):   # the list was fetched (it may be empty)
        est["insider_sales_count"] = sells
        est.setdefault("insider_buys", [])
    return est


# labels of the quote source's statements -> our standard line items
STATEMENT_FLOW = {
    "Total Revenue": "revenue", "Cost Of Revenue": "cogs", "Gross Profit": "gross_profit",
    "Operating Income": "operating_income", "Pretax Income": "pretax_income", "Tax Provision": "tax",
    "Net Income": "net_income", "Interest Expense": "interest_expense",
    "Reconciled Depreciation": "da", "Operating Cash Flow": "cfo",
    "Stock Based Compensation": "sbc", "Research And Development": "rnd",
    "Selling General And Administration": "sga",
}
STATEMENT_FLOW_NEGATED = {"Capital Expenditure": "capex", "Repurchase Of Capital Stock": "buybacks",
                          "Cash Dividends Paid": "dividends"}
STATEMENT_PER_SHARE = {"Diluted EPS": ("eps_diluted", "USD/shares"), "Diluted Average Shares": ("shares_diluted", "shares")}
STATEMENT_STOCK = {
    "Total Assets": "total_assets", "Current Assets": "current_assets", "Current Liabilities": "current_liabilities",
    "Total Liabilities Net Minority Interest": "total_liabilities", "Stockholders Equity": "equity",
    "Cash And Cash Equivalents": "cash", "Cash Cash Equivalents And Short Term Investments": "cash_and_sti",
    "Accounts Receivable": "receivables", "Inventory": "inventory", "Net PPE": "ppe", "Goodwill": "goodwill",
    "Retained Earnings": "retained_earnings", "Accounts Payable": "payables",
    "Long Term Debt": "lt_debt_noncurrent", "Current Debt": "debt_current",
}


def statement_facts(raw, after=None, boundaries=None):
    """Statements of the quote source -> extra fact rows in the compact format.

    Used for companies whose SEC structured data lacks something: the newest quarter (filers
    that report several legal entities in one document), a report in the middle, or a line the
    company states under a tag of its own (capital spending, most often).  The rows are stored
    under pseudo tags "yq:<item>", which the fundamentals step reads after all real tags and
    only for periods the filings do not have.

    after       last period end the SEC data has.  Quarters that end later are chained from it:
                the first of them starts the day after, so the periods join up.
    boundaries  period ends of the filings (ISO dates).  The source shows period ends as month
                ends even for companies on a 52/53-week calendar (up to three weeks off where
                quarters are 12 or 16 weeks long); a date within 25 days of one of the filings'
                own dates is moved onto it, so that the same period has the same dates in both.

    Every row is also returned under "yc:<item>" (never used as a figure): the fundamentals
    step compares those with the filings to see whether the source states the line the same
    way before it joins a "yq:" period to periods from the filings.

    The source's own trailing-twelve-month tables ("ttm_income_stmt", "ttm_cashflow") are
    returned under "yt:<item>" as one-year periods.  They are never joined to other periods:
    the fundamentals step reads them only when a trailing figure cannot be chained (the
    quarterly tables often have a quarter with some lines still empty).
    """
    out = {}
    if isinstance(after, str):
        after = dt.date.fromisoformat(after[:10])
    cut = "" if after is None else (after + dt.timedelta(days=20)).isoformat()
    marks = sorted(str(b)[:10] for b in (boundaries or []))
    one = dt.timedelta(days=1)

    def snap(iso):
        """The filings' own date for a period end of the source (itself when none is near)."""
        if not iso or not marks:
            return iso
        d = dt.date.fromisoformat(iso)
        i = bisect.bisect_left(marks, iso)
        best = None
        for m in marks[max(0, i - 1):i + 1]:
            gap = abs((dt.date.fromisoformat(m) - d).days)
            if gap <= 25 and (best is None or gap < best[0]):
                best = (gap, m)
        return best[1] if best else iso

    def columns(table):
        return [snap(day(c)) for c in table.get("columns") or []]

    def month_end_before(e, months):
        m = e.month - months
        first = dt.date(e.year + (m - 1) // 12, (m - 1) % 12 + 1, 1)
        return (first.replace(day=28) + dt.timedelta(days=4)).replace(day=1) - one

    def before(end, days, months):
        """The period end one quarter (or one year) earlier, when the table does not show it."""
        e = dt.date.fromisoformat(end)
        guess = e - dt.timedelta(days=days)
        back = snap(guess.isoformat())
        if back in marks:
            return dt.date.fromisoformat(back)
        return month_end_before(e, months) if (e + one).day == 1 else guess

    def quarters(table):
        """[(start, end, column position)] for every quarter of a table, oldest first."""
        cols = columns(table)
        ends = sorted({d for d in cols if d})
        res, lost = [], False
        for i, end in enumerate(ends):
            e = dt.date.fromisoformat(end)
            beyond = after is not None and end > cut             # newer than anything in the filings
            if beyond and lost:
                continue
            if beyond and (i == 0 or ends[i - 1] <= cut):
                prev = after
            elif i > 0:
                prev = dt.date.fromisoformat(ends[i - 1])
            else:
                prev = before(end, 91, 3)
            if not 60 <= (e - prev).days <= 125:
                if beyond:
                    lost = True                                  # a gap: later quarters cannot be joined up
                    continue
                prev = before(end, 91, 3)                        # a hole in the table: this quarter stands alone
            res.append(((prev + one).isoformat(), end, cols.index(end)))
        return res

    def years(table):
        """[(start, end, column position)] for every fiscal year of an annual table."""
        cols = columns(table)
        ends = sorted({d for d in cols if d})
        res = []
        for i, end in enumerate(ends):
            e = dt.date.fromisoformat(end)
            prev = dt.date.fromisoformat(ends[i - 1]) if i > 0 else None
            if prev is None or not 350 <= (e - prev).days <= 381:
                prev = before(end, 365, 12)
            if 350 <= (e - prev).days <= 381:
                res.append(((prev + one).isoformat(), end, cols.index(end)))
        return res

    def put(item, unit, row):
        out.setdefault("yq:" + item, {}).setdefault(unit, []).append(row)
        out.setdefault("yc:" + item, {}).setdefault(unit, []).append(row)

    def flows(table, spans):
        for label, row in zip(table.get("index") or [], table.get("data") or []):
            label = str(label)
            item, sign, unit = STATEMENT_FLOW.get(label), 1.0, "USD"
            if item is None and label in STATEMENT_FLOW_NEGATED:
                item, sign = STATEMENT_FLOW_NEGATED[label], -1.0
            if item is None and label in STATEMENT_PER_SHARE:
                item, unit = STATEMENT_PER_SHARE[label]
            if item is None:
                continue
            for start, end, pos in spans:
                v = num(row[pos]) if pos < len(row) else None
                if v is not None:
                    put(item, unit, [start, end, v * sign, "yahoo", end, end])

    for name, spans_of in (("quarterly_income_stmt", quarters), ("quarterly_cashflow", quarters),
                           ("income_stmt", years), ("cashflow", years)):
        table = raw.get(name)
        if isinstance(table, dict):
            flows(table, spans_of(table))

    def trailing(table):
        """The trailing-twelve-month column of a table -> "yt:" rows (one-year periods)."""
        for pos, end in enumerate(columns(table)):
            if not end:
                continue
            e = dt.date.fromisoformat(end)
            try:
                start = e.replace(year=e.year - 1) + one
            except ValueError:                       # 29 February
                start = e - dt.timedelta(days=364)
            for label, row in zip(table.get("index") or [], table.get("data") or []):
                label = str(label)
                item, sign, unit = STATEMENT_FLOW.get(label), 1.0, "USD"
                if item is None and label in STATEMENT_FLOW_NEGATED:
                    item, sign = STATEMENT_FLOW_NEGATED[label], -1.0
                if item is None and label == "Diluted EPS":
                    item, unit = "eps_diluted", "USD/shares"
                v = num(row[pos]) if item is not None and pos < len(row) else None
                if v is not None:
                    out.setdefault("yt:" + item, {}).setdefault(unit, []).append(
                        [start.isoformat(), end, v * sign, "yahoo-ttm", end, end])

    for name in ("ttm_income_stmt", "ttm_cashflow"):
        table = raw.get(name)
        if isinstance(table, dict):
            trailing(table)
    if not out:
        return {}
    bal = raw.get("quarterly_balance_sheet")
    if isinstance(bal, dict):
        cols = columns(bal)
        for label, row in zip(bal.get("index") or [], bal.get("data") or []):
            item = STATEMENT_STOCK.get(str(label))
            if not item:
                continue
            for end, value in zip(cols, row):
                v = num(value)
                if end is not None and v is not None:
                    out.setdefault("yq:" + item, {}).setdefault("USD", []).append([None, end, v, "yahoo", end, end])
    return out
