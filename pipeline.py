# -*- coding: utf-8 -*-
"""
From prepared data to the daily result (no network access in this file).

    build()   one record per company: fundamentals, technicals, valuation history
    finish()  scores, funnel, picks, tracking of earlier picks, output document

The data step (run_daily.py) and the offline test both call these functions.
"""

import datetime as dt

import fundamentals as F
import normalize as N
import scoring as S
import technicals as T

ENGINE_VERSION = "4.2"
VERSION = ENGINE_VERSION        # the same in every file of one release (checked by run_daily.check_files)


def month_ends(df):
    """Daily frame -> [(date, close)] with the last trading day of each month."""
    out, last_key, last = [], None, None
    for d, c in zip(df["date"].astype(str).str[:10].values, df["close"].values):
        key = d[:7]
        if last_key is not None and key != last_key and last is not None:
            out.append(last)
        if c == c and c is not None:
            last = (dt.date.fromisoformat(d), float(c))
        last_key = key
    if last is not None and (not out or out[-1][0] != last[0]):
        out.append(last)
    return out


def merge_monthly(old_months, df):
    """Older month-end closes (from the long history) followed by those of the daily frame."""
    new = month_ends(df)
    if not old_months:
        return new
    first = new[0][0] if new else dt.date.max
    older = [(d if isinstance(d, dt.date) else dt.date.fromisoformat(str(d)[:10]), float(c))
             for d, c in old_months if c is not None]
    return [x for x in older if x[0] < first] + new


NEEDED = {"general": ("net_income", "cfo", "revenue", "capex"), "bank": ("net_income", "cfo")}


def needed(template):
    """The trailing figures a company of this kind cannot do without."""
    return NEEDED.get(template, ("net_income", "cfo", "revenue"))


def has(fund, key):
    """Does a result have this trailing figure from reported statements?  (Revenue taken from the
    quote's summary field does not count.)"""
    t = fund.get("ttm") or {}
    return t.get(key) is not None and not (key == "revenue" and fund.get("revenue_source") == "quote")


def ttm_known(fund, keys=("net_income", "cfo", "revenue", "capex", "eps")):
    return sum(1 for k in keys if has(fund, k))


def verdict(new, old, need=("net_income", "cfo", "revenue", "capex")):
    """Is the result with the quote source's statements an improvement?  -> (yes/no, reason)

    It must not lose a figure this kind of company needs - the source sometimes has a new
    quarter only in part (seen: EPS but no net income yet), and a complete older picture is
    worth more than a newer one with holes - and it must reach a newer period or supply a
    needed figure that was missing."""
    if "error" in new:
        return False, "计算失败：%s" % new["error"]
    lost = [k for k in need if old["ttm"].get(k) is not None and new["ttm"].get(k) is None]
    if lost:
        differs = [k for k, v in (new.get("supplement") or {}).items() if v == "differs"]
        return False, "新一期缺少 %s%s" % ("、".join(lost), ("（口径不同未采用：%s）" % "、".join(differs)) if differs else "")
    if new["latest_period_end"] > old["latest_period_end"]:
        return True, "新一期 %s" % new["latest_period_end"]
    gained = [k for k in need if has(new, k) and not has(old, k)]
    if gained:
        return True, "补上 %s" % "、".join(gained)
    return False, "没有更新的一期，也没有补上缺少的数字"


def better(new, old, need=("net_income", "cfo", "revenue", "capex")):
    return verdict(new, old, need)[0]


def capex_tables(raw):
    """What the quote source's cash flow tables hold on capital spending, in a few words - for
    the status page, when a company has no capital spending figure from either source."""
    out = []
    try:
        for name, short in (("quarterly_cashflow", "季度"), ("cashflow", "年度"), ("ttm_cashflow", "滚动")):
            table = raw.get(name)
            if not isinstance(table, dict):
                out.append("%s表无" % short)
                continue
            labels = [str(x) for x in table.get("index") or []]
            cols = [str(c)[:10] for c in (table.get("columns") or [])[:2]]
            if "Capital Expenditure" in labels:
                row = (table.get("data") or [])[labels.index("Capital Expenditure")]
                filled = sum(1 for v in row if v is not None and v == v)
                out.append("%s表 %d/%d 列有数（%s）" % (short, filled, len(row), "、".join(cols)))
            else:
                near = [x for x in labels if "PPE" in x or "Capital Exp" in x or "Purchase Of" in x][:3]
                out.append("%s表没有资本开支一行（%s；相近的行：%s）" % (short, "、".join(cols), "、".join(near) or "无"))
    except Exception as exc:
        out.append("%s: %s" % (type(exc).__name__, str(exc)[:60]))
    return "；".join(out)


def results_day(est, flags, quote, today):
    """The day of the latest results release ('YYYY-MM-DD' or None): the most recent of the
    dates the sources give (one of them may come from a cache).

    A results filing (8-K item 2.02) that is followed within two months by the company's
    scheduled earnings date is not that release: preliminary figures put out ahead of it
    (January trading updates, figures for a conference).  It is left out, so that neither the
    fiscal year of the estimates nor the "newer results are out" rule moves on it.  The
    scheduled date is today's from the quote (the cached one only without it); while the source
    marks it as its own estimate, a filing less than two weeks before it is taken for the
    release itself - such estimates are off by days."""
    def day(v):
        try:
            return dt.date.fromisoformat(str(v)[:10]) if v else None
        except ValueError:
            return None

    est, flags, quote = est or {}, flags or {}, quote or {}
    filings = [d for d in map(day, flags.get("results_dates") or [flags.get("last_results_date")]) if d and d <= today]
    source = quote if day(quote.get("next_earnings")) else est
    ahead = day(source.get("next_earnings"))
    if ahead:
        nearest = 0 if source.get("next_earnings_estimated") is False else 14
        filings = [d for d in filings if not nearest < (ahead - d).days < 60]
    dates = [d for d in (day(est.get("last_earnings")), day(quote.get("last_earnings"))) if d and d <= today] + filings
    return max(dates).isoformat() if dates else None


def check_runner():
    """Stop when the run script is older than this file (it would collect the data by the old
    rules and hand them to the new ones).  The script checks the other files itself
    (run_daily.check_files); this is the one case it cannot see.  Nothing to check when the
    records are built by something else than the run script (tests)."""
    import os
    import sys
    for name in ("__main__", "run_daily"):
        mod = sys.modules.get(name)
        if mod is not None and os.path.basename(getattr(mod, "__file__", "") or "") == "run_daily.py":
            have = getattr(mod, "VERSION", "4.1 或更早")
            if have != ENGINE_VERSION:
                raise RuntimeError("程序文件的版本不一致（run_daily.py：%s，pipeline.py：%s）。请把更新包里的全部文件重新上传（含 docs 文件夹），再运行一次。"
                                   % (have, ENGINE_VERSION))


def build(universe, facts_by_symbol, subs_by_symbol, frames, quotes, ests, today,
          monthly=None, splits=None, statements=None, log=print):
    """One record per universe member.

    universe          [{"symbol", "yahoo", "name", "sector", "sub", "in"}]
    facts_by_symbol   symbol -> compact SEC facts            (may lack some symbols)
    subs_by_symbol    symbol -> compact filing list
    frames            yahoo symbol -> daily price frame; must include SPY and the sector ETFs
    quotes            yahoo symbol -> normalised quote (normalize.normalise_quote)
    ests              yahoo symbol -> normalised estimates (normalize.normalise_estimates)
    monthly           yahoo symbol -> [(date, close)] older month-end closes, optional
    splits            yahoo symbol -> [(date, ratio)], optional
    statements        yahoo symbol -> raw quarterly statements for companies whose SEC data is stale
    """
    monthly, splits, statements = monthly or {}, splits or {}, statements or {}
    check_runner()
    bench = frames.get("SPY")
    recs, stats = [], {"no_facts": [], "no_prices": [], "supplemented": [], "crashed": [],
                       "not_supplemented": [], "capex_from_source": [], "repaired": [], "capex_missing": [],
                       "results_ahead": []}
    for m in universe:
        sym, ysym = m["symbol"], m.get("yahoo") or m["symbol"].replace(".", "-")
        quote = quotes.get(ysym) or {}
        sector = m.get("sector") or S.YAHOO_SECTOR.get(quote.get("sector_y") or "", None) or "Unknown"
        rec = {"symbol": sym, "yahoo": ysym, "name": m.get("name") or quote.get("name") or sym,
               "sector": sector, "sub": m.get("sub") or quote.get("industry_y") or "",
               "in": m.get("in") or [], "quote": quote, "est": ests.get(ysym) or {}}
        rec["template"] = S.template_of(sector, rec["sub"])
        if m.get("dup_of"):                         # second share class of a company already covered
            rec["tech"] = {"error": "duplicate share class"}
            rec["fund"] = {"error": "与 %s 是同一家公司的另一类股份，只分析 %s" % (m["dup_of"], m["dup_of"])}
            recs.append(rec)
            continue
        df = frames.get(ysym)
        flags = S.filing_flags(subs_by_symbol.get(sym), today)
        rec["filing_flags"] = flags
        try:
            last_results = results_day(rec["est"], flags, quote, today)
            rec["last_results"] = last_results
            if df is None or len(df) < 60:
                rec["tech"] = {"error": "not enough price history"}
                stats["no_prices"].append(sym)
            else:
                rec["tech"] = T.analyze(df, bench=bench, sector=frames.get(S.SECTOR_ETF.get(sector, "")),
                                        earnings_date=last_results)
            rec["price"] = rec["tech"].get("price")
            rec["price_date"] = rec["tech"].get("date")
            facts = facts_by_symbol.get(sym)
            if not facts:
                rec["fund"] = {"error": "no SEC financial data"}
                stats["no_facts"].append(sym)
            else:
                overlay = {"market_cap": quote.get("market_cap"), "total_debt": quote.get("total_debt"),
                           "total_cash": quote.get("total_cash"), "revenue_ttm": quote.get("total_revenue")}
                # the share counts and the EPS of the quote source: analyze() settles which count
                # the company's own figures stand on, and the market value at the price in use
                hints = {"shares_hint": quote.get("shares"), "listed_hint": quote.get("shares_listed"),
                         "eps_hint": quote.get("eps_ttm")}
                fund = F.analyze(facts, price=rec["price"], today=today, overlay=overlay, splits=splits.get(ysym), **hints)
                raw = statements.get(ysym)
                if raw and "error" not in fund:
                    extra = N.statement_facts(raw, fund["latest_period_end"], F.period_boundaries(facts))
                    # 1. capital spending as the quote source's cash flow statement has it, next
                    #    to the filings' tags: companies show parts of it on lines of their own,
                    #    so the larger of the two counts (Company.capex_pick)
                    checks = {k: v for k, v in extra.items() if k in ("yc:capex", "yt:capex")}
                    if checks:
                        facts = dict(facts)
                        facts.update(checks)
                        fund = F.analyze(facts, price=rec["price"], today=today, overlay=overlay, splits=splits.get(ysym), **hints)
                    # 2. the source's statements for what the SEC data lacks: quarters it does
                    #    not have yet, a report missing in between.  Kept only when it adds something.
                    if "error" not in fund and isinstance(raw.get("quarterly_income_stmt"), dict) \
                            and any(k.startswith("yq:") for k in extra):
                        more = dict(facts)
                        more.update(extra)
                        fund2 = F.analyze(more, price=rec["price"], today=today, overlay=overlay, splits=splits.get(ysym), **hints)
                        ok, why = verdict(fund2, fund, needed(rec["template"]))
                        if ok:
                            fund, facts = fund2, more
                            stats["supplemented"].append(sym)
                        else:
                            stats["not_supplemented"].append("%s：%s" % (sym, why))
                rec["fund"] = fund
                if "error" not in fund:
                    if raw and rec["template"] == "general" and (fund.get("ttm") or {}).get("capex") is None \
                            and fund.get("currency") in (None, "USD"):
                        stats["capex_missing"].append("%s：%s" % (sym, capex_tables(raw)))
                    if fund.get("capex_how") in ("quote", "quote_higher"):
                        stats["capex_from_source"].append(sym)
                    if fund.get("period_repairs"):
                        stats["repaired"].append(sym)
                    if S.results_ahead(rec):         # reported since, and the report is not in the data
                        stats["results_ahead"].append(sym)
                if "error" not in fund and df is not None and rec["price"]:
                    months = merge_monthly(monthly.get(ysym), df)
                    rec["hist"] = F.valuation_history(facts, months, splits=splits.get(ysym), years=10, price_now=rec["price"],
                                                      anchors={"revenue": quote.get("total_revenue")},
                                                      shares_now=fund.get("shares_attr") if fund.get("shares_how") != "filings" else None)
        except Exception as exc:                    # one bad company must not stop the run
            stats["crashed"].append("%s: %s: %s" % (sym, type(exc).__name__, str(exc)[:160]))
            rec.setdefault("tech", {"error": "calculation failed"})
            rec.setdefault("fund", {"error": "calculation failed"})
        recs.append(rec)
    log("records: %d | no SEC data %d | no prices %d | supplemented %d (not %d) | capex from the quote source %d | crashed %d" % (
        len(recs), len(stats["no_facts"]), len(stats["no_prices"]), len(stats["supplemented"]),
        len(stats["not_supplemented"]), len(stats["capex_from_source"]), len(stats["crashed"])))
    for c in stats["crashed"][:10]:
        log("  crashed: " + c)
    return recs, stats


# --------------------------------------------------------------------------
# Tracking of earlier picks (no personal trade data involved)
# --------------------------------------------------------------------------
def track_pick(pick, df, bench):
    """Follow one earlier pick through the price history since the day it was made.

    pick: {"symbol", "date", "price", "plan": {...}}.  Returns a status dict.
    A tranche counts as filled when the price traded inside (or through) its zone while the
    order was valid; nothing here knows whether the user actually bought.
    """
    out = {"symbol": pick["symbol"], "date": pick["date"], "price_at_pick": pick["price"], "status": "open",
           "tranches": [], "events": []}
    if df is None:
        out["status"] = "no_data"
        return out
    dates = df["date"].astype(str).str[:10].values
    after = [i for i, d in enumerate(dates) if d > pick["date"]]
    if not after:
        out["days"] = 0
        out["price_now"] = pick["price"]
        out["return_since_pick"] = 0.0
        return out
    part = df.iloc[after[0]:].reset_index(drop=True)
    pdates = part["date"].astype(str).str[:10].values
    hi, lo, close, vol = (part[c].astype(float).values for c in ("high", "low", "close", "volume"))
    v50 = df["volume"].astype(float).rolling(50, min_periods=20).mean().values[after[0]:]
    plan = pick.get("plan") or {}
    risk = plan.get("risk") or {}
    stop, review = risk.get("hard_stop"), risk.get("review_line")
    filled_pct, cost, stop_day = 0.0, 0.0, None
    # the hard stop ends the tracking
    for i in range(len(part)):
        if stop is not None and close[i] < stop:
            stop_day = i
            break
    last = stop_day if stop_day is not None else len(part) - 1
    for e in plan.get("entries") or []:
        z_lo, z_hi = e["zone"]
        fill = None
        for i in range(0, min(last + 1, e.get("valid_days", 30))):
            if e["step"] == 3:                      # right-side add: close above the level on volume,
                # but not far beyond the zone (the plan says not to chase)
                if z_lo <= close[i] <= z_hi * 1.02 and (v50[i] != v50[i] or vol[i] >= 1.2 * v50[i]):
                    fill = (i, float(close[i]))
                    break
            elif lo[i] <= z_hi:                     # limit order inside the zone
                px = min(z_hi, float(hi[i])) if lo[i] <= z_hi <= hi[i] or hi[i] < z_hi else z_hi
                fill = (i, float(px))
                break
        tr = {"step": e["step"], "action": e["action"], "pct": e["pct"], "zone": e["zone"], "filled": fill is not None}
        if fill:
            tr["fill_date"], tr["fill_price"] = str(pdates[fill[0]]), round(fill[1], 2)
            filled_pct += e["pct"]
            cost += e["pct"] * fill[1]
        else:
            tr["expired"] = len(part) >= e.get("valid_days", 30)
        out["tranches"].append(tr)
    out["filled_pct"] = filled_pct
    out["avg_cost"] = round(cost / filled_pct, 2) if filled_pct else None
    px_now = float(close[last])
    out["price_now"] = round(px_now, 2)
    out["days"] = int(last + 1)
    out["return_since_pick"] = round(px_now / pick["price"] - 1.0, 4)
    out["return_on_filled"] = None if not filled_pct else round(px_now / out["avg_cost"] - 1.0, 4)
    out["max_drawdown_since_pick"] = round(min(0.0, float(lo[:last + 1].min()) / pick["price"] - 1.0), 4)
    out["max_gain_since_pick"] = round(max(0.0, float(hi[:last + 1].max()) / pick["price"] - 1.0), 4)
    if bench is not None:
        b = dict(zip(bench["date"].astype(str).str[:10].values, bench["close"].astype(float).values))
        b0, b1 = b.get(pick["date"]), b.get(str(pdates[last]))
        if b0 and b1:
            out["spy_return"] = round(b1 / b0 - 1.0, 4)
            out["excess_return"] = round(out["return_since_pick"] - out["spy_return"], 4)
    if stop_day is not None:
        out["status"] = "stopped"
        out["events"].append({"date": str(pdates[stop_day]), "text": "收盘价 %.2f 跌破硬止损 %.2f，按计划清仓" % (close[stop_day], stop)})
    else:
        if review is not None:
            weekly_break = None
            for i in range(len(part)):
                d = dt.date.fromisoformat(str(pdates[i]))
                if i < len(part) - 1:
                    week_closed = dt.date.fromisoformat(str(pdates[i + 1])).isocalendar()[:2] != d.isocalendar()[:2]
                else:                               # the newest bar: a Friday close ends its week
                    week_closed = d.weekday() == 4
                if week_closed and close[i] < review:
                    weekly_break = i
                    break
            if weekly_break is not None:
                out["status"] = "review"
                out["events"].append({"date": str(pdates[weekly_break]), "text": "周收盘价 %.2f 跌破复核线 %.2f：按计划复核并减到半仓" % (close[weekly_break], review)})
        for tr in risk.get("trim") or []:
            if tr.get("level") and float(hi.max()) >= tr["level"]:
                i = int((hi >= tr["level"]).argmax())
                out["events"].append({"date": str(pdates[i]), "text": "最高价触及减仓位 %.2f" % tr["level"]})
        if out["status"] == "open" and out["days"] >= 189:
            out["status"] = "time_review"
            out["events"].append({"date": str(pdates[-1]), "text": "推荐已满约9个月，按计划做时间复核"})
    return out


# --------------------------------------------------------------------------
# Output document
# --------------------------------------------------------------------------
def pick_fields(d, keys):
    return {k: d.get(k) for k in keys if d.get(k) is not None}


def rnd(v, n=4):
    if isinstance(v, float):
        return round(v, n)
    if isinstance(v, dict):
        return {k: rnd(x, n) for k, x in v.items()}
    if isinstance(v, (list, tuple)):
        return [rnd(x, n) for x in v]
    return v


FUND_KEYS = {
    "ttm": ("revenue", "ebit", "net_income", "eps", "cfo", "capex", "fcf", "sbc", "da", "interest_expense",
            "buybacks", "dividends", "ebitda"),
    "profitability": ("gross_margin", "operating_margin", "net_margin", "fcf_margin", "fcf_after_sbc_margin",
                      "fcf_conversion", "roic", "roic_5y_median", "roe", "roe_5y_median", "roa",
                      "operating_margin_5y_median", "gross_margin_5y_median", "fcf_positive_years_5",
                      "profit_positive_years_5", "accruals_ratio", "capital_basis", "tax_rate_used",
                      "roic_history", "operating_margin_history"),
    "health": ("debt", "cash", "net_debt", "net_debt_to_ebitda", "debt_to_ebitda", "interest_coverage",
               "current_ratio", "debt_to_equity", "equity_to_assets", "net_cash", "debt_source",
               "xbrl_debt_agrees", "goodwill_to_assets"),
    "growth": ("revenue_cagr_3y", "revenue_cagr_5y", "eps_cagr_3y", "eps_cagr_5y", "revenue_yoy_latest_q",
               "revenue_yoy_prior_q", "eps_yoy_latest_q", "revenue_ttm_yoy", "eps_ttm_yoy",
               "operating_margin_change_1y", "share_count_change_1y", "share_count_cagr_3y"),
    "quality": ("piotroski_f", "beneish_m", "altman_z"),
    "valuation": ("market_cap", "enterprise_value", "pe_ttm", "ev_ebit", "ev_ebitda", "p_fcf", "fcf_yield",
                  "p_book", "ev_sales", "p_sales", "p_ffo", "dividend_yield", "buyback_yield", "earnings_yield"),
}
TECH_KEYS = ("date", "price", "chg_1d", "sma20", "sma50", "sma200", "vs_sma20", "vs_sma50", "vs_sma200",
             "sma200_slope_1m", "rsi14", "rsi14_week", "macd_hist", "boll_pct_b", "atr14_pct", "atr14_week_pct",
             "vol60", "high_52w", "low_52w", "from_high_52w", "from_low_52w", "ret_1w", "ret_1m", "ret_3m",
             "ret_6m", "ret_12m", "mom_12_1", "rel_spy_3m", "rel_sector_3m", "beta_1y", "vol_ratio_50d",
             "up_down_vol_20d", "days_since_earnings", "earnings_day_move", "since_earnings_move",
             "setup", "setup_notes", "timing_score", "timing_parts", "supports", "resistances",
             "days_since_low_3m", "dollar_vol_20d")
VIEW_KEYS = ("available", "eps_ntm", "pe_fwd", "eps_chg_90d", "eps_chg_30d", "rev_up_30d", "rev_down_30d",
             "eps_growth_fy1", "eps_growth_fy2", "rev_growth_fy1", "rev_growth_fy2", "analysts", "surprises",
             "beats_4q", "target_mean", "target_upside", "next_earnings", "next_earnings_estimated",
             "days_to_earnings", "year_end", "mixed")
FULL_STAGES = ("pick", "candidate", "tracked", "wait", "structural", "not_cheap")


MONEY_TTM = ("revenue", "ebit", "net_income", "cfo", "capex", "fcf", "sbc", "da", "interest_expense",
             "buybacks", "dividends", "ebitda")
TOP_STAGES = ("pick", "candidate", "tracked", "wait")


def mm(v):
    """Dollars -> millions of dollars with one decimal."""
    return None if v is None else round(v / 1e6, 1)


def export(r, spark=None):
    """The part of a record that goes into the output document.

    Money is stored in millions of US dollars.  Three levels of detail keep the file small:
    stocks in play (picks, candidates, watch list) carry everything; stocks that passed the
    quality gate but failed later carry the analysis without a plan; the rest carry the
    scores, the gate results and the key figures.
    """
    stage = r["stage"]
    out = {"symbol": r["symbol"], "name": r["name"], "sector": r["sector"],
           "sector_cn": S.SECTOR_CN.get(r["sector"], r["sector"]), "sub": r["sub"],
           "template": r["template"], "in": r["in"], "price": r.get("price"), "price_date": r.get("price_date"),
           "stage": stage, "stage_text": r["stage_text"], "scores": r.get("scores") or {}}
    if stage == "unsupported":
        return out
    f, t = r["fund"], r["tech"]
    top, mid = stage in TOP_STAGES, stage in FULL_STAGES
    out["chg_1d"] = t.get("chg_1d")
    out["market_cap"] = mm(f["valuation"].get("market_cap"))
    out["setup"] = t.get("setup")
    out["cyclical"] = bool(r.get("cyclical"))
    out["gate_pass"] = r["gate"]["pass"]
    # the rule texts are the same for every company of a kind: they go into the document once
    out["gate"] = [{"name": c["name"], "ok": c["ok"], "value": c["value"]}
                   if (mid or c["ok"] is not True) else {"name": c["name"], "ok": True}
                   for c in r["gate"]["checks"]]
    val = pick_fields(f["valuation"], FUND_KEYS["valuation"])
    for k in ("market_cap", "enterprise_value"):
        if k in val:
            val[k] = mm(val[k])
    fair = dict(r.get("fair") or {})
    if fair.get("assumptions", {}).get("owner_earnings") is not None:
        fair["assumptions"] = dict(fair["assumptions"], owner_earnings=mm(fair["assumptions"]["owner_earnings"]))
    val.update({"pe_fwd": r["view"].get("pe_fwd"), "hist_pct": r.get("hist_pct"), "sector_cheap_pct": r.get("sector_cheap_pct"),
                "fair": fair if mid else pick_fields(fair, ("method", "bear", "base", "bull", "mos")),
                "parts": r.get("valuation_parts"), "cheap": r.get("cheap")})
    if mid:
        val["hist"] = r.get("hist_detail")
    out["val"] = val
    fund = {"period": f.get("latest_period_end"), "age_days": f.get("data_age_days"),
            "source": f.get("latest_source"), "revenue_source": f.get("revenue_source"),
            "gap_filled": bool(f.get("gap_filled")), "capex_source": f.get("capex_source"), "shares": mm(f.get("shares"))}
    if f.get("capex_how") == "quote_higher":
        fund["capex_how"] = "quote_higher"
    how = f.get("shares_how")
    if how in ("all", "units", "unclear"):           # the quote source has two counts: which one fits
        fund["shares_how"] = how
        listed = (r.get("quote") or {}).get("shares_listed")
        if listed:
            fund["shares_listed"] = mm(listed)
        if how == "units":
            fund["share_factor"] = round(f.get("share_factor") or 1.0, 3)
    if r.get("last_results"):
        fund["last_results"] = r["last_results"]
    if f.get("latest_source") == "quote" and f.get("sec_latest_end"):
        fund["sec_period"] = f["sec_latest_end"]
    for k in ("ttm_as_of", "ttm_from_source", "period_repairs"):
        if f.get(k):
            fund[k] = f[k]
    for block in ("ttm", "profitability", "health", "growth", "quality"):
        fund[block] = pick_fields(f[block], FUND_KEYS[block])
    for k in MONEY_TTM:
        if k in fund["ttm"]:
            fund["ttm"][k] = mm(fund["ttm"][k])
    for k in ("debt", "cash", "net_debt"):
        if k in fund["health"]:
            fund["health"][k] = mm(fund["health"][k])
    for k in ("roic_history", "operating_margin_history"):
        hist = fund["profitability"].get(k)
        if not top or not hist or all(v is None for v in hist):
            fund["profitability"].pop(k, None)
    out["fund"] = fund
    tech = pick_fields(t, TECH_KEYS)
    if not top:
        for k in ("supports", "resistances", "timing_parts"):
            tech.pop(k, None)
    if not mid:
        tech = pick_fields(tech, ("rsi14", "vs_sma50", "vs_sma200", "from_high_52w", "ret_1m", "ret_3m", "ret_12m",
                                  "atr14_week_pct", "setup", "timing_score", "high_52w", "low_52w", "beta_1y"))
    out["tech"] = tech
    out["est"] = pick_fields(r["view"], VIEW_KEYS if mid else ("available", "pe_fwd", "eps_chg_90d", "next_earnings"))
    out["temp"] = {k: r["temporary"].get(k) for k in (("score", "parts", "price_chg_3m", "eps_chg_90d", "multiple_chg_3m",
                                                       "estimates", "red_flags") if mid else ("score",))}
    if mid:
        out["events"] = r["events"]
        years = (f.get("annual") or [])[-(10 if top else 6):]
        out["annual"] = [{"fy": y["fy_end"], "rev": mm(y.get("revenue")), "op": mm(y.get("operating_income")),
                          "ni": mm(y.get("net_income")), "eps": y.get("eps_diluted"), "fcf": mm(y.get("fcf")),
                          "sh": mm(y.get("shares_diluted"))} for y in years]
        out["thesis"] = r.get("thesis")
        out["quality_parts"] = r.get("quality_parts")
        out["quant_parts"] = r.get("quant_parts")
    if top:
        out["plan"] = r.get("plan")
        if spark is not None:
            out["spark"] = spark
    return rnd(out)


def sparkline(df, n=180):
    part = df.iloc[-n:]
    return {"start": str(part["date"].iloc[0])[:10], "end": str(part["date"].iloc[-1])[:10],
            "close": [round(float(c), 2) for c in part["close"].values]}


def finish(recs, frames, cfg, today, picks_log=None, rf=None, vix=None, data_status=None, log=print):
    """Score everything and assemble the output document.

    picks_log: list of earlier picks [{"symbol", "date", "price", "plan", ...}] (updated in place
               with today's picks).  Returns (document, picks_log).
    """
    picks_log = picks_log if picks_log is not None else []
    recent = {}
    for p in picks_log:
        if p["symbol"] not in recent or p["date"] > recent[p["symbol"]]:
            recent[p["symbol"]] = p["date"]
    days = {}
    for r in recs:
        if r.get("price_date"):
            days[r["price_date"]] = days.get(r["price_date"], 0) + 1
    # the data date is the session most stocks have (a few may lag by a day)
    as_of = max(days.items(), key=lambda kv: (kv[1], kv[0]))[0] if days else today.isoformat()
    # a pick made on the same data date is being regenerated, not repeated
    recent = {s: d for s, d in recent.items() if d < as_of}
    # a stock whose latest session could not be fetched is scored on an older close: it is
    # shown as it is, but cannot be recommended today
    stale = []
    for r in recs:
        r["price_stale"] = bool(r.get("price_date") and r["price_date"] < as_of)
        if r["price_stale"]:
            stale.append(r["symbol"])
    errors = []
    picks = S.score_universe(recs, cfg, today, rf=rf, recent_picks=recent, errors=errors)
    by_sym = {r["symbol"]: r for r in recs}
    live = [r for r in recs if r["stage"] != "unsupported"]

    picks_log[:] = [p for p in picks_log if p["date"] != as_of]
    for rank, sym in enumerate(picks, 1):
        r = by_sym[sym]
        picks_log.append({"symbol": sym, "yahoo": r["yahoo"], "name": r["name"], "sector": r["sector"],
                          "date": as_of, "rank": rank, "price": r["price"],
                          "scores": r["scores"], "setup": r["tech"].get("setup"),
                          "fair": {k: r["fair"].get(k) for k in ("method", "bear", "base", "bull", "mos")},
                          "plan": r["plan"],
                          "summary": (r["thesis"]["valuation"][:2] + r["thesis"]["temporary"][:1])})
    bench = frames.get("SPY")
    tracking = []
    for p in sorted(picks_log, key=lambda x: (x["date"], x.get("rank", 0)), reverse=True):
        try:
            st = track_pick(p, frames.get(p.get("yahoo") or p["symbol"].replace(".", "-")), bench)
        except Exception as exc:
            errors.append("%s 推荐跟踪: %s: %s" % (p["symbol"], type(exc).__name__, str(exc)[:140]))
            st = {"symbol": p["symbol"], "date": p["date"], "price_at_pick": p.get("price"), "status": "no_data",
                  "tranches": [], "events": []}
        st.update({"name": p.get("name"), "sector": p.get("sector"), "rank": p.get("rank"),
                   "composite": (p.get("scores") or {}).get("composite"),
                   "review_line": ((p.get("plan") or {}).get("risk") or {}).get("review_line"),
                   "hard_stop": ((p.get("plan") or {}).get("risk") or {}).get("hard_stop"),
                   "fair_base": (p.get("fair") or {}).get("base")})
        # does the stock still pass the screens on today's data?  (a recommendation is a
        # view at one date; the reasons for it can fall away)
        now = by_sym.get(p["symbol"])
        if p["date"] < as_of and st.get("status") in ("open", "review", "time_review"):
            if now is None:
                st["events"].append({"date": as_of, "text": "已不在选股池中"})
            elif now["stage"] in ("gate_fail", "not_cheap", "structural"):
                st["now_stage"] = now["stage"]
                st["events"].append({"date": as_of, "text": "按最新数据复核，已不满足入选条件：%s" % (
                    str(now.get("stage_text") or S.STAGE_CN.get(now["stage"], now["stage"]))[:80])})
        tracking.append(st)

    stocks = []
    for r in recs:
        spark = None
        try:
            if r["stage"] in ("pick", "candidate", "tracked", "wait") and frames.get(r["yahoo"]) is not None:
                spark = sparkline(frames[r["yahoo"]])
            stocks.append(export(r, spark))
        except Exception as exc:
            errors.append("%s 输出: %s: %s" % (r["symbol"], type(exc).__name__, str(exc)[:140]))
            stocks.append({"symbol": r["symbol"], "name": r.get("name"), "sector": r.get("sector"),
                           "sector_cn": S.SECTOR_CN.get(r.get("sector"), r.get("sector")), "sub": r.get("sub"),
                           "template": r.get("template"), "in": r.get("in") or [], "price": r.get("price"),
                           "price_date": r.get("price_date"), "stage": "unsupported",
                           "stage_text": "输出时出错，已跳过（见数据状态）", "scores": {}})
    picks = [s for s in picks if any(x["symbol"] == s and x["stage"] == "pick" for x in stocks)]
    order = {"pick": 0, "candidate": 1, "tracked": 2, "wait": 3, "structural": 4, "not_cheap": 5, "gate_fail": 6, "unsupported": 7}
    stocks.sort(key=lambda s: (order.get(s["stage"], 9), -(s["scores"].get("composite") or 0)))
    counts = {}
    for s in stocks:
        counts[s["stage"]] = counts.get(s["stage"], 0) + 1
    spy_t = T.analyze(bench) if bench is not None and len(bench) >= 60 else None
    rules = {}
    for r in live:
        for c in r["gate"]["checks"]:
            rules.setdefault(r["template"], {})[c["name"]] = c["rule"]
    doc = {
        "engine": ENGINE_VERSION, "as_of": as_of, "gate_rules": rules,
        "generated_utc": dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%d %H:%M"),
        "picks": picks, "counts": counts, "universe": len(recs),
        "market": S.market_regime(spy_t, vix, rf, live),
        "config": cfg, "tracking": tracking, "stocks": stocks,
        "data_status": dict(data_status or {}, scoring_errors=errors[:40], scoring_error_count=len(errors),
                            stale_prices=stale[:60], stale_price_count=len(stale)),
        "labels": {"stage": S.STAGE_CN, "template": S.TEMPLATE_CN, "setup": T.SETUP_NAMES},
    }
    log("stages: %s | picks: %s" % (counts, picks))
    for e in errors[:15]:
        log("  calculation error: " + e)
    return doc, picks_log
