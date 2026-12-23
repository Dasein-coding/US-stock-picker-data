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

SLOW_QUOTE_KEYS = ("total_debt", "total_cash", "total_revenue", "beta", "sector_y", "industry_y", "target_mean",
                   "analysts", "rating_mean", "short_pct", "fin_currency", "name")
DEEP_EST_KEYS = ("surprises", "actions", "insider_buys", "insider_sales_count", "last_earnings")
CACHE_DAYS = 7
LOG = []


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

    def quotes(self, symbols):
        return self.s.get_quotes(symbols, log)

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
    """Symbols whose newest quarterly/annual report is not in the SEC's structured data yet."""
    out = []
    for r in recs:
        f = r.get("fund") or {}
        if "error" in f or not f.get("latest_period_end"):
            continue
        latest = None
        for row in (subs_by.get(r["symbol"]) or {}).get("filings") or []:
            if row[0] in ("10-Q", "10-K") and row[2]:
                latest = row[2]
                break
        if latest and (dt.date.fromisoformat(latest) - dt.date.fromisoformat(f["latest_period_end"])).days > 20:
            out.append(r["yahoo"])
    return out


def incomplete(recs):
    """Symbols whose SEC data lacks something the quote source's statements may supply although
    the latest report is there: a trailing figure this kind of company needs cannot be put
    together - a report in between is missing, the company does not tag a revenue total, or it
    states its capital spending under a tag of its own."""
    out = []
    for r in recs:
        f = r.get("fund") or {}
        if "error" in f or not f.get("ttm"):
            continue
        if any(not PL.has(f, k) for k in PL.needed(r.get("template"))):
            out.append(r["yahoo"])
    return out


def priority(recs):
    order = {"pick": 0, "candidate": 0, "tracked": 0, "wait": 1, "structural": 2, "not_cheap": 3, "gate_fail": 4}
    live = [r for r in recs if r.get("stage") in order]
    live.sort(key=lambda r: (order[r["stage"]], -((r.get("scores") or {}).get("composite") or 0)))
    return [r["yahoo"] for r in live]


def run(provider, out_dir, today, config, notice=None):
    cfg = merge_config(S.DEFAULT_CONFIG, config)
    status = {"started_utc": dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%d %H:%M"), "today": today.isoformat()}
    t_run = time.time()

    universe, status["universe"] = provider.universe(cfg.get("universe"))
    (facts_by, subs_by), status["edgar"] = provider.edgar(universe, today)
    symbols = [m["yahoo"] for m in universe]
    full, status["prices"] = provider.prices(symbols + S_BENCH)
    raw_quotes, status["quotes"] = provider.quotes(symbols)
    # without the two core sources the result would be empty or misleading: keep the
    # previous day's files instead (the failed run shows up in the Actions list)
    if len(full) < 0.7 * len(symbols):
        raise RuntimeError("行情数据不完整（%d/%d），本次不更新结果" % (len(full), len(symbols)))
    if len(facts_by) < 0.7 * len(symbols):
        raise RuntimeError("SEC 财务数据不完整（%d/%d），本次不更新结果：%s" % (
            len(facts_by), len(symbols), status["edgar"].get("error") or status["edgar"].get("stopped_early") or ""))

    batch = {s: N.normalise_quote(q, today) for s, q in raw_quotes.items()}
    frames, monthly, splits, patched = {}, {}, {}, 0
    for s, f in full.items():
        f, did = provider.patch_last_bar(f, batch.get(s) or {})
        patched += did
        splits[s] = provider.splits_of(f)
        monthly[s] = PL.month_ends(f)
        frames[s] = f.iloc[-520:].reset_index(drop=True)
    status["prices"]["patched_from_quote"] = patched
    log("frames: %d (latest session added from the quote for %d)" % (len(frames), patched))

    cache = read_json(os.path.join(out_dir, "data", "est_cache.json.gz"), {})
    c_quotes, c_ests = cache.get("quotes") or {}, cache.get("ests") or {}

    def fresh(entry):
        try:
            return (today - dt.date.fromisoformat(entry.get("_date"))).days <= CACHE_DAYS
        except Exception:
            return False

    def quotes_now(info_today):
        out = {}
        for s in symbols:
            q = {}
            old = c_quotes.get(s)
            if old and fresh(old):
                q.update({k: old[k] for k in SLOW_QUOTE_KEYS if k in old})
            if s in info_today:
                q.update({k: v for k, v in info_today[s].items() if k in SLOW_QUOTE_KEYS or k not in q})
            q.update(batch.get(s) or {})
            if q:
                out[s] = q
        return out

    def ests_now(est_today):
        out = {}
        for s in symbols:
            old = c_ests.get(s) if fresh(c_ests.get(s) or {}) else None
            new = est_today.get(s)
            if new and old:
                for k in DEEP_EST_KEYS:
                    if k not in new and k in old:
                        new[k] = old[k]
            if new or old:
                out[s] = new or old
        return out

    # ---- pass 1: everything that needs no per-ticker calls; decides whom to look at first
    quotes = quotes_now({})
    recs, _ = PL.build(universe, facts_by, subs_by, frames, quotes, ests_now({}), today,
                       monthly=monthly, splits=splits, log=log)
    S.score_universe(recs, cfg, today, rf=risk_free(frames, cfg))
    order = priority(recs)
    stale = stale_filers(recs, subs_by)
    holes = [s for s in incomplete(recs) if s not in stale]
    log("pass 1 done: %d scored, %d with a newer report than the SEC data, %d with something missing in it" % (
        len(order), len(stale), len(holes)))
    stale = stale + holes

    # ---- per-ticker data
    budget = cfg.get("budgets") or {}
    def safely(label, *args):
        try:
            return provider.ticker_data(*args, label)
        except Exception as exc:                    # e.g. the quote library is missing or changed
            log("%s failed: %s: %s" % (label, type(exc).__name__, str(exc)[:200]))
            return {}, {"ok": False, "asked": len(args[0]), "got": 0, "error": "%s: %s" % (type(exc).__name__, str(exc)[:160])}

    # statements first: they decide whether such a company passes the quality gate at all, and
    # the order in which the remaining per-ticker data is fetched follows from that
    statements = {}
    if stale:
        statements, status["statements"] = safely("statements", stale[:150], SRC.STATEMENT_SETS, False,
                                                  budget.get("statements_s", 300))
    if statements:
        try:
            recs, _ = PL.build(universe, facts_by, subs_by, frames, quotes, ests_now({}), today,
                               monthly=monthly, splits=splits, statements=statements, log=log)
            S.score_universe(recs, cfg, today, rf=risk_free(frames, cfg))
            order = priority(recs)
        except Exception as exc:                    # keep the order of pass 1
            log("re-ranking with statements failed: %s: %s" % (type(exc).__name__, str(exc)[:200]))

    basic, status["estimates"] = safely("estimates", order, SRC.BASIC_SETS, True, budget.get("estimates_s", 480))
    parse_errors = []

    def parsed(fn, sym, doc):
        try:
            return fn(doc, today)
        except Exception as exc:                    # one odd ticker must not stop the run
            parse_errors.append("%s: %s: %s" % (sym, type(exc).__name__, str(exc)[:120]))
            return {}

    info_today = {s: parsed(N.normalise_quote, s, d.get("info") or {}) for s, d in basic.items() if d.get("info")}
    info_today = {s: q for s, q in info_today.items() if q}
    # where the batch quote is missing, the per-ticker quote supplies the latest session
    late = 0
    for s, q in info_today.items():
        if s not in batch and s in frames:
            frames[s], did = provider.patch_last_bar(frames[s], q)
            late += did
    if late:
        status["prices"]["patched_from_quote"] = patched + late
        log("latest session added from per-ticker quotes for %d more symbols" % late)
    deep_n = int(budget.get("deep_symbols", 90))
    quotes = quotes_now(info_today)
    est_today = {s: parsed(N.normalise_estimates, s, d) for s, d in basic.items()}
    top = order[:deep_n]
    deep, status["events"] = safely("events", top, SRC.DEEP_SETS, False, budget.get("events_s", 240))
    for s, d in deep.items():
        merged = dict(basic.get(s) or {})
        merged.update(d)
        est_today[s] = parsed(N.normalise_estimates, s, merged)
    est_today = {s: e for s, e in est_today.items() if e}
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
    status["build"] = {k: v[:30] for k, v in build_stats.items()}
    status["coverage"] = {"quotes": len(quotes), "estimates_today": len(est_today), "estimates_used": len(ests),
                          "with_deep_data": len(deep), "stale_filers": len(stale), "supplemented": len(build_stats["supplemented"])}
    status["finished_utc"] = dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%d %H:%M")
    status["seconds"] = round(time.time() - t_run)
    doc, picks_log = PL.finish(recs, frames, cfg, today, picks_log=picks_log, rf=risk_free(frames, cfg), vix=vix,
                               data_status=status, log=log)

    # ---- write everything
    if notice:
        doc["notice"] = notice
    as_of = doc["as_of"]
    prev = read_json(os.path.join(out_dir, "data", "status.json"), {})
    new_day = prev.get("as_of") != as_of
    # a second run for the same data date that ends with other picks (after a change to the
    # code or the settings) is announced again; an identical one is not
    earlier = read_json(os.path.join(out_dir, "data", "history", as_of + ".json"), {}).get("picks")
    revised = (not new_day) and earlier is not None and list(earlier) != list(doc["picks"])
    size = write_page_data(os.path.join(out_dir, "docs", "data.json"), no_nan(doc))
    write_json(picks_path, no_nan(picks_log), indent=1)
    hist = {"as_of": as_of, "picks": doc["picks"],
            "stocks": {s["symbol"]: [s["stage"], s["scores"].get("composite"), s["scores"].get("quality"),
                                     s["scores"].get("valuation"), s["scores"].get("temporary"),
                                     s["scores"].get("timing"), s["scores"].get("quant"), s.get("price")]
                       for s in doc["stocks"]}}
    write_json(os.path.join(out_dir, "data", "history", as_of + ".json"), no_nan(hist))
    for s, q in info_today.items():
        c_quotes[s] = dict({k: q[k] for k in SLOW_QUOTE_KEYS if k in q}, _date=today.isoformat())
    for s, e in est_today.items():
        c_ests[s] = dict(e, _date=today.isoformat())
    write_json(os.path.join(out_dir, "data", "est_cache.json.gz"),
               no_nan({"quotes": {s: q for s, q in c_quotes.items() if fresh(q)},
                       "ests": {s: e for s, e in c_ests.items() if fresh(e)}}))
    status["as_of"] = as_of
    status["document_mb"] = round(size / 1e6, 2)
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
    for key, label in (("universe", "成分股"), ("edgar", "SEC 财务数据"), ("prices", "行情"), ("quotes", "批量报价"),
                       ("estimates", "分析师预期"), ("events", "事件数据"), ("statements", "季报补充")):
        st = status.get(key)
        if not st:
            continue
        got = st.get("got", st.get("facts", st.get("total", "")))
        asked = st.get("asked", st.get("companies", ""))
        lines.append("| %s | %s %s%s |" % (label, "✅" if st.get("ok") else "⚠️", got, ("/%s" % asked) if asked != "" else ""))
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
