# -*- coding: utf-8 -*-
"""
Daily run: collect data, score every company, write the results.

    python run_daily.py                 # live run (GitHub Actions)
    python run_daily.py --offline DIR   # test run on a saved data set, no network

Outputs (relative to --out, default the repository root):
    docs/data.json           everything the web page shows (one record per line)
    data/picks_log.json      every pick ever made, with its plan (for tracking)
    data/history/DATE.json   one small file per data date: stage and scores of every stock
    data/est_cache.json.gz   last good per-ticker quote details and estimates
    data/status.json         what was collected, what failed
    data/run_log.txt         log of the latest run
    data/notify.md           written when there are picks for a new data date, or when a second
                             run for the same date ends with other picks
"""

import argparse
import datetime as dt
import gzip
import json
import os
import sys
import time
import traceback

import normalize as N
import pipeline as PL
import scoring as S
import sources as SRC

VERSION = "4.2"                 # the same in every file of one release (see check_files)

SLOW_QUOTE_KEYS = ("total_debt", "total_cash", "total_revenue", "beta", "sector_y", "industry_y", "target_mean",
                   "analysts", "rating_mean", "short_pct", "fin_currency", "name", "eps_ttm", "eps_fwd", "shares",
                   "shares_basis", "shares_listed", "last_fy_end", "next_fy_end", "most_recent_quarter")
DEEP_EST_KEYS = ("surprises", "actions", "insider_buys", "insider_sales_count", "last_earnings", "next_earnings",
                 "next_earnings_estimated")
CACHE_DAYS = 7                 # quote details and estimates of an earlier run may stand in this long
DEEP_DAYS = 10                 # event data (fetched for the front of the list only)
LOG = []


def est_days(key):
    return DEEP_DAYS if key in DEEP_EST_KEYS else CACHE_DAYS


def quote_days(key):
    return CACHE_DAYS


def cache_view(entry, today, days_of):
    """The values of one cache entry that are still fresh.

    An entry is {"_date": date of its newest values, "_old": {key: date of an older value},
    key: value, ...}; a value counts as fresh for days_of(key) days."""
    if not isinstance(entry, dict):
        return {}
    base, older = entry.get("_date"), entry.get("_old") or {}
    out = {}
    for k, v in entry.items():
        if k.startswith("_"):
            continue
        try:
            age = (today - dt.date.fromisoformat(str(older.get(k, base))[:10])).days
        except Exception:
            continue
        if age <= days_of(k):
            out[k] = v
    return out


def cache_merge(entry, new, today, days_of):
    """Today's values written over the cached ones key by key -> the new entry ({} = nothing left).

    A value that today's run did not get keeps its own date, so it still expires on time; a
    partial answer of the source (some datasets only) therefore never wipes out what an
    earlier run had."""
    out, dates = {}, {}
    if isinstance(entry, dict):
        base, older = entry.get("_date"), entry.get("_old") or {}
        for k, v in cache_view(entry, today, days_of).items():
            out[k], dates[k] = v, str(older.get(k, base))[:10]
    for k, v in (new or {}).items():
        if not k.startswith("_") and v is not None:
            out[k], dates[k] = v, today.isoformat()
    if not out:
        return {}
    newest = max(dates.values())
    out["_date"] = newest
    behind = {k: d for k, d in dates.items() if d != newest}
    if behind:
        out["_old"] = behind
    return out


SHARE_KEYS = ("shares", "shares_basis", "shares_listed")


def fresh(have, new):
    """`new`, ready to be laid over `have` with update().

    The share count travels with the two fields that describe it (what it covers, the count
    of the listed class), so a newer count never keeps the description of an older one.  And
    an answer that holds the listed class alone does not replace a count of all classes: when
    `have` knows both counts and the new one is just the listed count again, the count of all
    classes stays."""
    count = new.get("shares")
    if not count:
        return new
    whole, listed = have.get("shares"), have.get("shares_listed")
    if (whole and listed and have.get("shares_basis") == "all" and not new.get("shares_listed")
            and whole > 1.05 * count and abs(count / listed - 1.0) <= 0.05):
        return {k: v for k, v in new.items() if k not in SHARE_KEYS}
    for k in SHARE_KEYS[1:]:
        if k not in new:
            have.pop(k, None)
    return new


def settle_shares(quote):
    """Drop a share count of unknown coverage: one cached before the listed share class and the
    whole company were told apart (for Dell or Alphabet it holds less than half the shares).
    The filings' count then stands in until the quote source answers again."""
    if quote.get("shares") and not quote.get("shares_basis"):
        quote.pop("shares")
    return quote


def log(msg):
    line = "[%s] %s" % (dt.datetime.now(dt.timezone.utc).strftime("%H:%M:%S"), msg)
    LOG.append(line)
    print(line, flush=True)


def merge_config(base, extra):
    out = json.loads(json.dumps(base))
    for k, v in (extra or {}).items():
        if isinstance(v, dict) and isinstance(out.get(k), dict):
            out[k].update(v)
        else:
            out[k] = v
    return out


def read_json(path, default):
    try:
        if path.endswith(".gz"):
            with gzip.open(path, "rt", encoding="utf-8") as fh:
                return json.load(fh)
        with open(path, encoding="utf-8") as fh:
            return json.load(fh)
    except Exception:
        return default


def write_json(path, obj, indent=None):
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    text = json.dumps(obj, ensure_ascii=False, allow_nan=False, default=str,
                      separators=(",", ":") if indent is None else None, indent=indent)
    if path.endswith(".gz"):
        with gzip.GzipFile(path, "wb", mtime=0) as fh:      # mtime=0: same data -> same file
            fh.write(text.encode("utf-8"))
    else:
        with open(path, "w", encoding="utf-8") as fh:
            fh.write(text)
    return len(text)


def write_page_data(path, doc):
    """The page's data file: a JSON array with one record per line - first the summary of
    the run, then one line per stock (line-based, so day-to-day changes store compactly)."""
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    dump = lambda o: json.dumps(o, ensure_ascii=False, allow_nan=False, default=str, separators=(",", ":"))  # noqa: E731
    head = {k: v for k, v in doc.items() if k != "stocks"}
    lines = [dump(head)] + [dump(s) for s in doc["stocks"]]
    text = "[\n" + ",\n".join(lines) + "\n]\n"
    with open(path, "w", encoding="utf-8") as fh:
        fh.write(text)
    return len(text.encode("utf-8"))


def no_nan(obj):
    if isinstance(obj, float):
        return obj if obj == obj and obj not in (float("inf"), float("-inf")) else None
    if isinstance(obj, dict):
        return {str(k): no_nan(v) for k, v in obj.items()}
    if isinstance(obj, (list, tuple)):
        return [no_nan(v) for v in obj]
    return obj


# --------------------------------------------------------------------------
# Data providers: the live one and a test one that reads a saved data set
# --------------------------------------------------------------------------
class Live(object):
    def __init__(self):
        self.s = SRC

    def universe(self, overrides):
        return self.s.get_universe(overrides, log)

    def edgar(self, universe, today):
        return self.s.get_edgar(universe, today, log=log)

    def prices(self, symbols):
        return self.s.get_prices(symbols, log=log)

    def recent_bars(self, symbols):
        return self.s.get_recent_bars(symbols, log=log)

    def market_state(self):
        return self.s.market_state(log=log)

    def quotes(self, symbols):
        return self.s.get_quotes(symbols, log=log)

    def chart_quotes(self, symbols):
        return self.s.get_chart_quotes(symbols, log=log)

    def ticker_data(self, symbols, sets, with_info, budget_s, label):
        return self.s.get_ticker_data(symbols, sets, with_info=with_info, budget_s=budget_s, log=log, label=label)

    def splits_of(self, frame):
        return self.s.splits_of(frame)

    def patch_last_bar(self, frame, quote):
        return self.s.patch_last_bar(frame, quote)


class Offline(object):
    """Reads the output of the earlier data probe (prices for two years, a few quotes)."""

    def __init__(self, folder):
        import glob
        import pandas as pd
        self.folder = folder
        self.uni = read_json(os.path.join(folder, "universe.json"), {})["members"]
        self.facts, self.subs = {}, {}
        for f in sorted(glob.glob(os.path.join(folder, "edgar_facts_*.jsonl.gz"))):
            with gzip.open(f, "rt", encoding="utf-8") as fh:
                for line in fh:
                    c = json.loads(line)
                    self.facts[c["cik"]] = c
        with gzip.open(os.path.join(folder, "edgar_submissions.jsonl.gz"), "rt", encoding="utf-8") as fh:
            for line in fh:
                c = json.loads(line)
                self.subs[c["cik"]] = c
        px = pd.read_csv(os.path.join(folder, "prices_2y.csv.gz"))
        px["stocksplits"] = 0.0
        self.frames = {s: g.drop(columns=["symbol"]).sort_values("date").reset_index(drop=True) for s, g in px.groupby("symbol")}
        self.rate = read_json(os.path.join(folder, "yahoo_rate_test.json"), [])
        self.samples = {}
        for f in glob.glob(os.path.join(folder, "yahoo_samples", "*.json")):
            self.samples[os.path.basename(f)[:-5]] = read_json(f, {})

    def universe(self, overrides):
        return [dict(m) for m in self.uni], {"ok": True, "total": len(self.uni), "sp500": "测试数据"}

    def edgar(self, universe, today):
        bad = ("DEF", "PRE", "DEFC", "DEFR")
        sym2cik = {s: cik for cik, c in self.facts.items() for s in c["symbols"]}
        facts_by, subs_by = {}, {}
        for m in universe:
            cik = sym2cik.get(m["symbol"])
            if cik is None:
                continue
            m["cik"] = cik
            first = self.facts[cik]["symbols"][0]
            if first != m["symbol"]:
                m["dup_of"] = first
            # The saved set was made before proxy statements were excluded: where a proxy
            # repeated a figure it replaced the annual report as "latest filing", sometimes in
            # another scale.  Drop only those out-of-scale rows (the live step never keeps them).
            f = {}
            for tag, units in self.facts[cik]["facts"].items():
                f[tag] = {}
                for u, rows in units.items():
                    ref = sorted(abs(r[2]) for r in rows if r[2] and r[0] and not str(r[3]).startswith(bad)
                                 and 350 <= (dt.date.fromisoformat(r[1]) - dt.date.fromisoformat(r[0])).days <= 381)
                    med = ref[len(ref) // 2] if ref else None
                    f[tag][u] = [r for r in rows if not (med and str(r[3]).startswith(bad) and r[2] is not None
                                                         and abs(r[2]) < med / 50.0)]
            facts_by[m["symbol"]] = f
            subs_by[m["symbol"]] = self.subs.get(cik)
        return (facts_by, subs_by), {"ok": True, "companies": len(facts_by), "facts": len(facts_by)}

    def prices(self, symbols):
        got = {s: self.frames[s] for s in symbols if s in self.frames}
        return got, {"ok": True, "asked": len(symbols), "got": len(got)}

    def recent_bars(self, symbols):
        return {}, {"ok": True, "asked": len(symbols), "got": 0}

    def market_state(self):
        return {"open": False, "today": None, "session": None, "source": "offline"}

    def chart_quotes(self, symbols):
        return {}, {"ok": True, "asked": len(symbols), "got": 0}

    def quotes(self, symbols):
        out = {r["symbol"]: dict(r.get("fields") or {}, symbol=r["symbol"]) for r in self.rate if r.get("fields")}
        for s, d in self.samples.items():
            out[s] = d.get("info") or {}
        out = {s: q for s, q in out.items() if s in symbols}
        return out, {"ok": True, "asked": len(symbols), "got": len(out)}

    def ticker_data(self, symbols, sets, with_info, budget_s, label):
        out = {}
        for s in symbols:
            d = self.samples.get(s)
            if not d:
                continue
            doc = {k: d[k] for k in sets if k in d}
            if with_info:
                doc["info"] = d.get("info") or {}
            out[s] = doc
        return out, {"ok": True, "asked": len(symbols), "got": len(out)}

    def splits_of(self, frame):
        return []

    def patch_last_bar(self, frame, quote):
        return SRC.patch_last_bar(frame, quote)


# --------------------------------------------------------------------------
# The run
# --------------------------------------------------------------------------
def stale_filers(recs, subs_by):
    """Symbols that have reported a newer period than the fundamentals hold.

    Three signs, any of which is enough:
      * the list of filings shows a 10-Q/10-K for a later period (filed, not yet in the SEC's
        structured data);
      * results were released too long after the latest period to be about it - the weeks
        between an earnings release and the report itself (scoring.results_ahead);
      * the quote source names a later "most recent quarter"."""
    out = []
    for r in recs:
        f = r.get("fund") or {}
        if "error" in f or not f.get("latest_period_end"):
            continue
        try:
            have = dt.date.fromisoformat(f["latest_period_end"])
            latest = None
            for row in (subs_by.get(r["symbol"]) or {}).get("filings") or []:
                if row[0] in ("10-Q", "10-K") and row[2]:
                    latest = row[2]
                    break
            newer = [latest, (r.get("quote") or {}).get("most_recent_quarter")]
            if any(d and (dt.date.fromisoformat(str(d)[:10]) - have).days > 20 for d in newer) or S.results_ahead(r):
                out.append(r["yahoo"])
        except ValueError:                          # a date that is none
            continue
    return out


def incomplete(recs):
    """Symbols whose SEC data lacks something the quote source's statements may supply although
    the latest report is there: a trailing figure this kind of company needs cannot be put
    together (a report in between is missing, the company does not tag a revenue total, or it
    states its capital spending under a tag of its own), or the newest quarter came without
    its cash flow statement."""
    out = []
    for r in recs:
        f = r.get("fund") or {}
        if "error" in f or not f.get("ttm"):
            continue
        late = f.get("ttm_as_of") or {}
        if any(not PL.has(f, k) for k in PL.needed(r.get("template"))) or late.get("cfo") or late.get("capex"):
            out.append(r["yahoo"])
    return out


def capex_checks(recs):
    """Symbols whose capital spending is to be checked against the quote source's cash flow
    statement: every ordinary company that passes the quality gate (free cash flow is part of
    that gate and of the valuation), and those with an "other assets" tag for their spending or
    next to it - there is then often a line the standard tags do not cover."""
    out = []
    for r in recs:
        f = r.get("fund") or {}
        if "error" in f or r.get("template") != "general" or r.get("stage") == "unsupported":
            continue
        if (r.get("gate") or {}).get("pass") or "Other" in str(f.get("capex_tag") or "") or f.get("capex_second_line"):
            out.append(r["yahoo"])
    return out


def priority(recs):
    order = {"pick": 0, "candidate": 0, "tracked": 0, "wait": 1, "structural": 2, "not_cheap": 3, "gate_fail": 4}
    live = [r for r in recs if r.get("stage") in order]
    live.sort(key=lambda r: (order[r["stage"]], -((r.get("scores") or {}).get("composite") or 0)))
    return [r["yahoo"] for r in live]


def last_bar(frame):
    return None if frame is None or len(frame) == 0 else str(frame["date"].iloc[-1])[:10]


def lagging(frames, symbols, expected=None):
    """(symbols whose daily history ends before the session the others end on, that session).
    expected: a session date known from elsewhere (the benchmark's chart data)."""
    days = {}
    for sym in symbols:
        d = last_bar(frames.get(sym))
        if d:
            days[d] = days.get(d, 0) + 1
    if not days:
        return [], expected
    target = max(days.items(), key=lambda kv: (kv[1], kv[0]))[0]
    if expected and expected > target:
        target = expected
    return [sym for sym in symbols if (last_bar(frames.get(sym)) or "") < target and frames.get(sym) is not None], target


def check_files():
    """Stop before anything is computed when the program files are not of one release.

    The files call into each other; an upload that leaves one of them behind would either
    fail company by company or - worse - run through on a mix of old and new rules and show
    figures that are wrong without saying so.  A stopped run keeps the previous results and
    shows up as failed in the Actions list."""
    import fundamentals
    import plan
    mods = {"fundamentals.py": fundamentals, "normalize.py": N, "pipeline.py": PL, "plan.py": plan, "scoring.py": S}
    found = {name: getattr(mod, "VERSION", "4.1 或更早") for name, mod in mods.items()}
    found["run_daily.py"] = VERSION
    if set(found.values()) != {PL.ENGINE_VERSION}:
        raise RuntimeError("程序文件的版本不一致（%s）。请把更新包里的全部文件重新上传（含 docs 文件夹），再运行一次。" % "，".join(
            "%s：%s" % kv for kv in sorted(found.items())))


def page_notice(out_dir):
    """A line for the top of the page and the reminder when the web page file is not of this
    release (it reads the results with other rules than those that wrote them); None when it
    is, or when there is no page file next to the results (test runs)."""
    import re
    path = os.path.join(out_dir, "docs", "index.html")
    if not os.path.exists(path):
        return None
    try:
        with open(path, encoding="utf-8") as fh:
            m = re.search(r'PAGE_VERSION\s*=\s*"([^"]+)"', fh.read())
    except (OSError, UnicodeDecodeError):
        return None
    have = m.group(1) if m else "4.1 或更早"
    if have == PL.ENGINE_VERSION:
        return None
    return "网页文件 docs/index.html 是 %s 版，计算程序是 %s 版，页面显示可能有误：请把更新包里的 docs 文件夹一并上传" % (have, PL.ENGINE_VERSION)


def run(provider, out_dir, today, config, notice=None):
    check_files()
    cfg = merge_config(S.DEFAULT_CONFIG, config)
    status = {"started_utc": dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%d %H:%M"), "today": today.isoformat()}
    t_run = time.time()
    notices = [n for n in (notice, page_notice(out_dir)) if n]

    universe, status["universe"] = provider.universe(cfg.get("universe"))
    (facts_by, subs_by), status["edgar"] = provider.edgar(universe, today)
    symbols = [m["yahoo"] for m in universe]
    full, status["prices"] = provider.prices(symbols + S_BENCH)
    # without the two core sources the result would be empty or misleading: keep the
    # previous day's files instead (the failed run shows up in the Actions list)
    if len(full) < 0.7 * len(symbols):
        raise RuntimeError("行情数据不完整（%d/%d），本次不更新结果" % (len(full), len(symbols)))
    if len(facts_by) < 0.7 * len(symbols):
        raise RuntimeError("SEC 财务数据不完整（%d/%d），本次不更新结果：%s" % (
            len(facts_by), len(symbols), status["edgar"].get("error") or status["edgar"].get("stopped_early") or ""))

    def safely(what, call, *args):
        """A data request that may fail as a whole without stopping the run."""
        try:
            return call(*args)
        except Exception as exc:
            log("%s failed: %s: %s" % (what, type(exc).__name__, str(exc)[:200]))
            return {}, {"ok": False, "asked": len(args[0]) if args else 0, "got": 0,
                        "error": "%s: %s" % (type(exc).__name__, str(exc)[:160])}

    # ---- the latest sessions.  The long download can end one session early; a second request
    # by dates, the quotes and (last) the chart data of single symbols each fill what is missing.
    try:
        market = provider.market_state() or {}
    except Exception as exc:
        market = {"open": False, "error": "%s: %s" % (type(exc).__name__, str(exc)[:120])}
    status["market"] = market
    recent, status["recent_bars"] = safely("recent bars", provider.recent_bars, symbols + S_BENCH)
    added = 0
    for sym in list(full):
        full[sym], n = SRC.merge_bars(full[sym], recent.get(sym))
        added += bool(n)
    # while the market is open today's bar is still moving: it is left out everywhere, and
    # the result is that of the last completed session
    live_day = market.get("today") if market.get("open") else None
    cut = 0
    if live_day:
        for sym in list(full):
            full[sym], n = SRC.drop_from(full[sym], live_day)
            cut += bool(n)
    raw_quotes, status["quotes"] = safely("batch quotes", provider.quotes, symbols)

    def tidy(quote):
        if live_day and SRC.strip_live(quote, live_day):
            tidy.cut += 1
        return quote
    tidy.cut = 0

    batch = {sym: tidy(N.normalise_quote(q, today)) for sym, q in raw_quotes.items()}
    frames, monthly, splits, patched = {}, {}, {}, 0
    for sym, f in full.items():
        f, did = provider.patch_last_bar(f, batch.get(sym) or {})
        patched += did
        splits[sym] = provider.splits_of(f)
        monthly[sym] = PL.month_ends(f)
        frames[sym] = f.iloc[-520:].reset_index(drop=True)
    expected = market.get("session") if market.get("source") == "chart" and not live_day else None
    log("frames: %d | latest session added by the second request for %d, from the quote for %d%s" % (
        len(frames), added, patched, " | market open: today's bar left out for %d" % cut if live_day else ""))

    cache = read_json(os.path.join(out_dir, "data", "est_cache.json.gz"), {})
    c_quotes, c_ests = cache.get("quotes") or {}, cache.get("ests") or {}

    def quotes_now(info_today):
        out = {}
        for sym in symbols:
            q = {k: v for k, v in cache_view(c_quotes.get(sym), today, quote_days).items() if k in SLOW_QUOTE_KEYS}
            if sym in info_today:
                q.update(fresh(q, {k: v for k, v in info_today[sym].items() if k in SLOW_QUOTE_KEYS or k not in q}))
            q.update(fresh(q, batch.get(sym) or {}))
            settle_shares(q)
            if q:
                out[sym] = q
        return out

    def ests_now(est_today):
        out = {}
        for sym in symbols:
            e = cache_view(c_ests.get(sym), today, est_days)
            e.update(est_today.get(sym) or {})
            if e.get("next_earnings") and str(e["next_earnings"]) < today.isoformat():
                e.pop("next_earnings", None)
                e.pop("next_earnings_estimated", None)
            if e:
                out[sym] = e
        return out

    # ---- pass 1: everything that needs no per-ticker calls; decides whom to look at first
    quotes = quotes_now({})
    recs, _ = PL.build(universe, facts_by, subs_by, frames, quotes, ests_now({}), today,
                       monthly=monthly, splits=splits, log=log)
    S.score_universe(recs, cfg, today, rf=risk_free(frames, cfg))
    order = priority(recs)
    stale = stale_filers(recs, subs_by)
    holes = [x for x in incomplete(recs) if x not in stale]
    log("pass 1 done: %d scored | %d that have reported a newer period than the SEC data holds | %d with something missing in it" % (
        len(order), len(stale), len(holes)))
    # the companies that can still be recommended first, in case the requests run out
    rank = {sym: i for i, sym in enumerate(order)}
    stale = sorted(stale + holes, key=lambda sym: rank.get(sym, len(rank)))

    # ---- per-ticker data
    budget = cfg.get("budgets") or {}

    def tickers(label, *args):
        return safely(label, provider.ticker_data, *args, label)

    # statements first: they decide whether such a company passes the quality gate at all, and
    # the order in which the remaining per-ticker data is fetched follows from that
    statements = {}
    if stale:
        statements, status["statements"] = tickers("statements", stale[:int(budget.get("statements", 180))],
                                                   SRC.STATEMENT_SETS, False, budget.get("statements_s", 360))
    if statements:
        try:
            recs, _ = PL.build(universe, facts_by, subs_by, frames, quotes, ests_now({}), today,
                               monthly=monthly, splits=splits, statements=statements, log=log)
            S.score_universe(recs, cfg, today, rf=risk_free(frames, cfg))
            order = priority(recs)
        except Exception as exc:                    # keep the order of pass 1
            log("re-ranking with statements failed: %s: %s" % (type(exc).__name__, str(exc)[:200]))

    basic, status["estimates"] = tickers("estimates", order, SRC.BASIC_SETS, True, budget.get("estimates_s", 540))
    parse_errors = []

    def parsed(fn, sym, doc):
        try:
            return fn(doc, today)
        except Exception as exc:                    # one odd ticker must not stop the run
            parse_errors.append("%s: %s: %s" % (sym, type(exc).__name__, str(exc)[:120]))
            return {}

    info_today = {sym: tidy(parsed(N.normalise_quote, sym, d.get("info") or {})) for sym, d in basic.items() if d.get("info")}
    info_today = {sym: q for sym, q in info_today.items() if q}

    # ---- the latest session for symbols that still lack it: per-ticker quotes, the batch
    # quotes once more (the refusal that stopped them earlier has usually passed by now),
    # then the chart data of each remaining symbol
    def patch_from(source):
        n = 0
        for sym, q in source.items():
            if sym in frames and q:
                frames[sym], did = provider.patch_last_bar(frames[sym], q)
                n += did
        return n

    late = patch_from({sym: q for sym, q in info_today.items() if sym not in batch})
    behind, target = lagging(frames, symbols, expected)
    again = 0
    if behind and len(batch) < 0.9 * len(symbols):
        more, status["quotes_retry"] = safely("batch quotes (second attempt)", provider.quotes,
                                              [x for x in symbols if x not in batch])
        for sym, q in more.items():
            batch[sym] = tidy(N.normalise_quote(q, today))
        again = patch_from({sym: batch[sym] for sym in more if sym in batch})
        behind, target = lagging(frames, symbols, expected)
    charted = 0
    if behind:
        rank = {sym: i for i, sym in enumerate(order)}        # the stocks that matter most first
        behind.sort(key=lambda sym: rank.get(sym, len(rank)))
        chart, status["chart_quotes"] = safely("chart quotes", provider.chart_quotes, behind)
        charted = patch_from({sym: tidy(dict(q)) for sym, q in chart.items()})
        behind, target = lagging(frames, symbols, expected)
    status["prices"].update({"patched_from_quote": patched + late + again + charted, "added_by_second_request": added,
                             "live_bars_left_out": cut, "behind": behind[:40], "behind_count": len(behind),
                             "session": target})
    if late or again or charted:
        log("latest session added later: %d from per-ticker quotes, %d from the second batch, %d from chart data" % (
            late, again, charted))
    if behind:
        log("still without the session of %s: %d symbols, e.g. %s" % (target, len(behind), ", ".join(behind[:8])))
    if len(behind) > 0.5 * len(symbols):
        notices.append("最新一个交易日（%s）的行情没有取到，结果按此前一个交易日的收盘计算" % target)
    elif not live_day and market.get("source") != "chart" and target and (market.get("last_close_day") or "") > target:
        notices.append("行情只到 %s，%s 的日线没有取到（该日若休市则属正常）" % (target, market["last_close_day"]))

    # ---- capital spending of every company that can still be recommended, against the quote
    # source's cash flow statement (after the estimates: those matter more if requests run out)
    wanted = set(capex_checks(recs)) - set(statements)
    checks = [x for x in order if x in wanted][:int(budget.get("capex_checks", 320))]
    if checks:
        cash, status["cash_flow_checks"] = tickers("cash flow statements", checks, SRC.CASHFLOW_SETS, False,
                                                   budget.get("capex_checks_s", 300))
        for sym, doc in cash.items():
            statements.setdefault(sym, doc)

    deep_n = int(budget.get("deep_symbols", 90))
    quotes = quotes_now(info_today)
    est_today = {sym: parsed(N.normalise_estimates, sym, d) for sym, d in basic.items()}
    top = order[:deep_n]
    deep, status["events"] = tickers("events", top, SRC.DEEP_SETS, False, budget.get("events_s", 240))
    for sym, d in deep.items():
        merged = dict(basic.get(sym) or {})
        merged.update(d)
        est_today[sym] = parsed(N.normalise_estimates, sym, merged)
    est_today = {sym: e for sym, e in est_today.items() if e}
    if parse_errors:
        status["parse_errors"] = parse_errors[:30]
        log("could not parse quote data for %d tickers, e.g. %s" % (len(parse_errors), parse_errors[0]))

    # ---- final pass
    ests = ests_now(est_today)
    recs, build_stats = PL.build(universe, facts_by, subs_by, frames, quotes, ests, today,
                                 monthly=monthly, splits=splits, statements=statements, log=log)
    picks_path = os.path.join(out_dir, "data", "picks_log.json")
    picks_log = read_json(picks_path, [])
    vix = last_close(frames, "^VIX")
    status["build"] = {k: v[:60] for k, v in build_stats.items()}
    with_est = sum(1 for e in ests.values() if e.get("trend"))
    status["coverage"] = {"quotes": len(quotes), "estimates_today": len(est_today), "estimates_used": len(ests),
                          "with_consensus": with_est, "with_deep_data": len(deep), "stale_filers": len(stale),
                          "supplemented": len(build_stats["supplemented"]),
                          "capex_from_source": len(build_stats["capex_from_source"])}
    status["finished_utc"] = dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%d %H:%M")
    status["seconds"] = round(time.time() - t_run)
    doc, picks_log = PL.finish(recs, frames, cfg, today, picks_log=picks_log, rf=risk_free(frames, cfg), vix=vix,
                               data_status=status, log=log)

    # ---- write everything
    as_of = doc["as_of"]
    if live_day and (cut or tidy.cut):
        notices.append("本次运行时美股仍在交易，盘中价格未采用：结果按上一交易日（%s）收盘计算" % as_of)
    n_stale = doc["data_status"].get("stale_price_count") or 0
    if n_stale > 0.05 * len(symbols):
        notices.append("有 %d 只股票没有取到 %s 的行情，这些股票今日不参与推荐" % (n_stale, as_of))
    if notices:
        doc["notice"] = "；".join(notices)
    prev = read_json(os.path.join(out_dir, "data", "status.json"), {})
    new_day = prev.get("as_of") != as_of
    # a second run for the same data date that ends with other picks (after a change to the
    # code or the settings) is announced again; an identical one is not
    earlier = read_json(os.path.join(out_dir, "data", "history", as_of + ".json"), {}).get("picks")
    revised = (not new_day) and earlier is not None and list(earlier) != list(doc["picks"])
    size = write_page_data(os.path.join(out_dir, "docs", "data.json"), no_nan(doc))
    write_json(picks_path, no_nan(picks_log), indent=1)
    hist = {"as_of": as_of, "picks": doc["picks"],
            "stocks": {x["symbol"]: [x["stage"], x["scores"].get("composite"), x["scores"].get("quality"),
                                     x["scores"].get("valuation"), x["scores"].get("temporary"),
                                     x["scores"].get("timing"), x["scores"].get("quant"), x.get("price")]
                       for x in doc["stocks"]}}
    write_json(os.path.join(out_dir, "data", "history", as_of + ".json"), no_nan(hist))
    # the cache: today's values over the earlier ones key by key (see cache_merge)
    new_quotes, new_ests = {}, {}
    for sym in symbols:
        got = dict(info_today.get(sym) or {})
        got.update(fresh(got, batch.get(sym) or {}))
        before = c_quotes.get(sym)
        if got.get("shares") and isinstance(before, dict):       # a new count replaces its description too
            before = {k: v for k, v in before.items() if k not in ("shares_basis", "shares_listed")}
        entry = cache_merge(before, {k: got[k] for k in SLOW_QUOTE_KEYS if k in got}, today, quote_days)
        if entry:
            new_quotes[sym] = entry
        entry = cache_merge(c_ests.get(sym), est_today.get(sym), today, est_days)
        if entry:
            new_ests[sym] = entry
    write_json(os.path.join(out_dir, "data", "est_cache.json.gz"), no_nan({"quotes": new_quotes, "ests": new_ests}))
    status["as_of"] = as_of
    status["document_mb"] = round(size / 1e6, 2)
    status["stale_price_count"] = n_stale
    write_json(os.path.join(out_dir, "data", "status.json"), no_nan(status), indent=1)
    notify = os.path.join(out_dir, "data", "notify.md")
    if os.path.exists(notify):
        os.remove(notify)
    if (cfg.get("notify") or {}).get("github_issue", True) and ((doc["picks"] and new_day) or revised):
        with open(notify, "w", encoding="utf-8") as fh:
            fh.write(notify_text(doc, earlier if revised else None))
    summary = summary_text(doc, status)
    if os.environ.get("GITHUB_STEP_SUMMARY"):
        with open(os.environ["GITHUB_STEP_SUMMARY"], "a", encoding="utf-8") as fh:
            fh.write(summary)
    log("done in %.0fs: data date %s, %d picks, document %.2f MB" % (time.time() - t_run, as_of, len(doc["picks"]), size / 1e6))
    return doc, status


S_BENCH = SRC.BENCHMARKS


def last_close(frames, sym):
    f = frames.get(sym)
    if f is None or len(f) == 0:
        return None
    v = f["close"].iloc[-1]
    return None if v != v else float(v)


def risk_free(frames, cfg):
    v = last_close(frames, "^TNX")
    if v is None or not 0.3 < v < 15:
        return cfg["model"]["risk_free_default"]
    return v / 100.0


def page_url():
    repo = os.environ.get("GITHUB_REPOSITORY", "")
    if "/" not in repo:
        return None
    owner, name = repo.split("/", 1)
    return "https://%s.github.io/%s/" % (owner.lower(), name)


def notify_text(doc, replaced=None):
    """The reminder.  replaced: the picks an earlier run announced for the same data date."""
    by = {s["symbol"]: s for s in doc["stocks"]}
    # first line: the title of the notification; the text starts on line 3
    lines = ["选股提醒 %s%s：%s" % (doc["as_of"], "（更新）" if replaced is not None else "", "、".join(doc["picks"]) or "无推荐"), "",
             "数据日期 %s，今日推荐 %d 只。" % (doc["as_of"], len(doc["picks"])), ""]
    if replaced is not None:
        gone = [s for s in replaced if s not in doc["picks"]]
        lines += ["这是同一数据日期的重新计算，取代此前的提醒（此前为：%s）。%s" % (
            "、".join(replaced) or "无推荐", ("不再推荐：" + "、".join(gone) + "。") if gone else ""), ""]
    for i, sym in enumerate(doc["picks"], 1):
        s = by[sym]
        first = ((s.get("plan") or {}).get("entries") or [{}])[0]
        zone = first.get("zone") or ["—", "—"]
        lines.append("%d. **%s** %s｜现价 %s｜综合分 %s｜首档 %s%%，区间 %s–%s" % (
            i, sym, s["name"], s["price"], s["scores"].get("composite"), first.get("pct", "—"), zone[0], zone[1]))
    if doc.get("notice"):
        lines += ["", "注意：" + str(doc["notice"])]
    lines += ["", "完整分析和建仓计划见网页" + (("：" + page_url()) if page_url() else "。"), "",
              "以上为模型按公开数据计算的结果，仅作决策参考，下单前请自行核实。"]
    return "\n".join(lines) + "\n"


def summary_text(doc, status):
    lines = ["## 选股结果 %s" % doc["as_of"], "",
             "今日推荐：%s" % ("、".join(doc["picks"]) or "无"), "",
             "| 阶段 | 数量 |", "|---|---|"]
    for k, v in doc["counts"].items():
        lines.append("| %s | %d |" % (S.STAGE_CN.get(k, k), v))
    lines += ["", "| 数据 | 结果 |", "|---|---|"]
    for key, label in (("universe", "成分股"), ("edgar", "SEC 财务数据"), ("prices", "行情"), ("recent_bars", "最近几日行情"),
                       ("quotes", "批量报价"), ("quotes_retry", "批量报价（再试）"), ("chart_quotes", "单只行情（备用）"),
                       ("estimates", "分析师预期"), ("events", "事件数据"), ("statements", "季报补充"),
                       ("cash_flow_checks", "资本开支核对")):
        st = status.get(key)
        if not st:
            continue
        got = st.get("got", st.get("facts", st.get("total", "")))
        asked = st.get("asked", st.get("companies", ""))
        lines.append("| %s | %s %s%s |" % (label, "✅" if st.get("ok") else "⚠️", got, ("/%s" % asked) if asked != "" else ""))
    market = status.get("market") or {}
    lines += ["", "运行时美股%s；数据日期 %s；未取到该日行情的股票 %s 只。" % (
        "仍在交易（未采用盘中价格）" if market.get("open") else "已收盘", doc["as_of"], status.get("stale_price_count", 0))]
    if doc.get("notice"):
        lines += ["", "注意：" + str(doc["notice"])]
    return "\n".join(lines) + "\n"


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", default=".")
    ap.add_argument("--offline", default=None, help="folder with a saved data set (test run, no network)")
    ap.add_argument("--today", default=None)
    ap.add_argument("--notice", default=None, help="a line shown at the top of the page (used for test runs)")
    args = ap.parse_args()
    today = dt.date.fromisoformat(args.today) if args.today else dt.datetime.now(dt.timezone.utc).date()
    config = read_json(os.path.join(args.out, "config.json"), {})
    code = 0
    try:
        provider = Offline(args.offline) if args.offline else Live()
        run(provider, args.out, today, config, notice=args.notice)
    except Exception as exc:
        code = 1
        log("RUN FAILED: %s: %s" % (type(exc).__name__, exc))
        log(traceback.format_exc()[-3000:])
    finally:
        try:
            os.makedirs(os.path.join(args.out, "data"), exist_ok=True)
            with open(os.path.join(args.out, "data", "run_log.txt"), "w", encoding="utf-8") as fh:
                fh.write("\n".join(LOG) + "\n")
        except Exception:
            pass
    return code


if __name__ == "__main__":
    sys.exit(main())
