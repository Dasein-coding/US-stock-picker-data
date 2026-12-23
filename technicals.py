# -*- coding: utf-8 -*-
"""
Technical indicators, price levels and entry "setups" from daily bars.

Input for every function: a pandas DataFrame for ONE symbol, sorted by date,
with columns: date, open, high, low, close, adjclose, volume.

  * close     - split-adjusted price (what a broker chart shows); used for
                every level, moving average and oscillator
  * adjclose  - also adjusted for dividends; used for returns only

Everything here is plain arithmetic on public prices.  No forecasts.
"""

import math

import numpy as np
import pandas as pd

TRADING_DAYS = 252


# --------------------------------------------------------------------------
# Basic series
# --------------------------------------------------------------------------
def sma(s, n):
    return s.rolling(n, min_periods=n).mean()


def ema(s, n):
    return s.ewm(span=n, adjust=False, min_periods=n).mean()


def wilder(s, n):
    """Wilder smoothing (used by RSI and ATR): seeded with a simple average
    of the first n values, then prev * (n - 1) / n + value / n."""
    x = s.values.astype(float)
    out = np.full(len(x), np.nan)
    valid = np.where(~np.isnan(x))[0]
    if len(valid) < n:
        return pd.Series(out, index=s.index)
    start = valid[0]
    if np.isnan(x[start:start + n]).any():        # gaps at the start: fall back to ewm
        return s.ewm(alpha=1.0 / n, adjust=False, min_periods=n).mean()
    prev = x[start:start + n].mean()
    out[start + n - 1] = prev
    k = (n - 1.0) / n
    for i in range(start + n, len(x)):
        v = x[i]
        if v == v:
            prev = prev * k + v / n
        out[i] = prev
    return pd.Series(out, index=s.index)


def rsi(close, n=14):
    delta = close.diff()
    gain = wilder(delta.clip(lower=0.0), n)
    loss = wilder((-delta).clip(lower=0.0), n)
    rs = gain / loss.replace(0.0, np.nan)
    out = 100.0 - 100.0 / (1.0 + rs)
    return out.where(loss != 0.0, 100.0).where(gain.notna())


def macd(close, fast=12, slow=26, signal=9):
    line = ema(close, fast) - ema(close, slow)
    sig = line.ewm(span=signal, adjust=False, min_periods=signal).mean()
    return line, sig, line - sig


def true_range(high, low, close):
    prev = close.shift(1)
    return pd.concat([high - low, (high - prev).abs(), (low - prev).abs()], axis=1).max(axis=1)


def atr(high, low, close, n=14):
    return wilder(true_range(high, low, close), n)


def bollinger(close, n=20, k=2.0):
    mid = sma(close, n)
    sd = close.rolling(n, min_periods=n).std(ddof=0)
    upper, lower = mid + k * sd, mid - k * sd
    width = (upper - lower) / mid
    pct_b = (close - lower) / (upper - lower).replace(0.0, np.nan)
    return mid, upper, lower, pct_b, width


def to_weekly(df):
    """Weekly bars (week ending Friday) from daily bars."""
    d = df.copy()
    d["date"] = pd.to_datetime(d["date"])
    d = d.set_index("date")
    w = pd.DataFrame({
        "open": d["open"].resample("W-FRI").first(),
        "high": d["high"].resample("W-FRI").max(),
        "low": d["low"].resample("W-FRI").min(),
        "close": d["close"].resample("W-FRI").last(),
        "adjclose": d["adjclose"].resample("W-FRI").last(),
        "volume": d["volume"].resample("W-FRI").sum(),
    }).dropna(subset=["close"])
    return w


def last(s, default=None):
    """Last non-missing value of a series as a plain float."""
    if s is None or len(s) == 0:
        return default
    v = s.iloc[-1]
    if v is None or (isinstance(v, float) and math.isnan(v)) or pd.isna(v):
        return default
    return float(v)


def pct(a, b):
    """a / b - 1 as a float, or None."""
    if a is None or b is None or b == 0:
        return None
    return float(a) / float(b) - 1.0


def ret_over(s, days):
    """Total return over the last `days` trading days."""
    s = s.dropna()
    if len(s) <= days:
        return None
    return pct(s.iloc[-1], s.iloc[-1 - days])


def percentile_of_last(s):
    """Where the last value sits within the series (0 = lowest, 1 = highest)."""
    s = s.dropna()
    if len(s) < 30:
        return None
    return float((s <= s.iloc[-1]).mean())


# --------------------------------------------------------------------------
# Support / resistance
# --------------------------------------------------------------------------
def swing_points(high, low, k=5):
    """Local highs and lows: a bar that is the extreme of k bars on both sides."""
    highs, lows = [], []
    h, l = high.values, low.values
    n = len(h)
    for i in range(k, n - k):
        if h[i] == np.nanmax(h[i - k:i + k + 1]) and h[i] > h[i - 1]:
            highs.append((i, float(h[i])))
        if l[i] == np.nanmin(l[i - k:i + k + 1]) and l[i] < l[i - 1]:
            lows.append((i, float(l[i])))
    return highs, lows


def cluster_levels(points, tol=0.015):
    """Merge nearby levels; each cluster keeps its mean, touch count and last index."""
    out = []
    for idx, price in sorted(points, key=lambda p: p[1]):
        if out and abs(price / out[-1]["price"] - 1.0) <= tol:
            c = out[-1]
            c["price"] = (c["price"] * c["touches"] + price) / (c["touches"] + 1)
            c["touches"] += 1
            c["last_index"] = max(c["last_index"], idx)
        else:
            out.append({"price": price, "touches": 1, "last_index": idx})
    return out


def anchored_vwap(df, start_pos):
    """Volume weighted average price from row `start_pos` to the end."""
    part = df.iloc[start_pos:]
    vol = part["volume"].astype(float)
    if len(part) == 0 or vol.sum() <= 0:
        return None
    typical = (part["high"] + part["low"] + part["close"]) / 3.0
    return float((typical * vol).sum() / vol.sum())


def find_levels(df, price, atr_d, earnings_pos=None, lookback=252):
    """Supports below and resistances above the current price.

    Returns two lists of dicts {price, kind, strength}, nearest first.
    """
    part = df.iloc[-lookback:].reset_index(drop=True)
    close = df["close"]
    highs, lows = swing_points(part["high"], part["low"], 5)
    levels = []
    for c in cluster_levels(lows):
        levels.append({"price": c["price"], "kind": "前低", "strength": min(3, c["touches"])})
    for c in cluster_levels(highs):
        levels.append({"price": c["price"], "kind": "前高", "strength": min(3, c["touches"])})
    for n, strength in ((20, 1), (50, 2), (200, 3)):
        v = last(sma(close, n))
        if v:
            levels.append({"price": v, "kind": "%d日均线" % n, "strength": strength})
    hi52, lo52 = float(part["high"].max()), float(part["low"].min())
    levels.append({"price": hi52, "kind": "52周高点", "strength": 3})
    levels.append({"price": lo52, "kind": "52周低点", "strength": 3})
    lo_pos = len(df) - len(part) + int(part["low"].values.argmin())
    v = anchored_vwap(df, lo_pos)
    if v:
        levels.append({"price": v, "kind": "52周低点起算的锚定VWAP", "strength": 2})
    if earnings_pos is not None and 0 <= earnings_pos < len(df):
        v = anchored_vwap(df, earnings_pos)
        if v:
            levels.append({"price": v, "kind": "上次财报日起算的锚定VWAP", "strength": 2})
        if earnings_pos >= 1:                      # unfilled earnings gap edges
            before = float(df["close"].iloc[earnings_pos - 1])
            day = df.iloc[earnings_pos]
            if float(day["low"]) > before * 1.02 or float(day["high"]) < before * 0.98:
                levels.append({"price": before, "kind": "财报缺口边缘", "strength": 2})
    tol = max(0.004 * price, 0.15 * (atr_d or 0.0))
    supports = sorted([x for x in levels if x["price"] < price - tol], key=lambda x: -x["price"])
    resistances = sorted([x for x in levels if x["price"] > price + tol], key=lambda x: x["price"])
    return merge_close(supports, price), merge_close(resistances, price)


def merge_close(levels, price, tol=0.012):
    """Combine levels that sit within ~1% of each other into one stronger level."""
    out = []
    for lv in levels:
        if out and abs(lv["price"] / out[-1]["price"] - 1.0) <= tol:
            o = out[-1]
            o["kind"] = o["kind"] if lv["kind"] in o["kind"] else o["kind"] + "、" + lv["kind"]
            o["strength"] = min(5, o["strength"] + lv["strength"])
            o["price"] = (o["price"] + lv["price"]) / 2.0
        else:
            out.append(dict(lv))
    for o in out:
        o["price"] = round(o["price"], 2)
        o["distance"] = round(o["price"] / price - 1.0, 4)
    return out


# --------------------------------------------------------------------------
# One symbol -> all indicators
# --------------------------------------------------------------------------
def analyze(df, bench=None, sector=None, earnings_date=None):
    """Compute the indicator snapshot for one symbol.

    df, bench, sector: daily frames (bench = SPY, sector = sector ETF), may be None.
    earnings_date: 'YYYY-MM-DD' of the most recent earnings report, if known.
    Returns a flat dict (None where there is not enough history).
    """
    df = df.dropna(subset=["close"]).reset_index(drop=True)
    n = len(df)
    out = {"bars": n}
    if n < 60:
        out["error"] = "not enough price history"
        return out
    close, high, low, vol = df["close"], df["high"], df["low"], df["volume"].astype(float)
    adj = df["adjclose"].fillna(df["close"])
    price = float(close.iloc[-1])
    out["date"] = str(df["date"].iloc[-1])[:10]
    out["price"] = round(price, 4)
    out["prev_close"] = round(float(close.iloc[-2]), 4)
    out["chg_1d"] = pct(price, float(close.iloc[-2]))

    # --- trend
    ma = {k: sma(close, k) for k in (20, 50, 200)}
    for k in (20, 50, 200):
        v = last(ma[k])
        out["sma%d" % k] = None if v is None else round(v, 4)
        out["vs_sma%d" % k] = pct(price, v)
    s200 = ma[200].dropna()
    out["sma200_slope_1m"] = pct(s200.iloc[-1], s200.iloc[-21]) if len(s200) > 21 else None
    s50 = ma[50].dropna()
    out["sma50_slope_1m"] = pct(s50.iloc[-1], s50.iloc[-21]) if len(s50) > 21 else None
    out["sma50_above_200"] = (None if out["sma50"] is None or out["sma200"] is None
                              else bool(out["sma50"] > out["sma200"]))
    dist200 = (close / ma[200] - 1.0).dropna()
    out["dist200_z"] = (None if len(dist200) < 120 or dist200.std(ddof=0) == 0 else
                        float((dist200.iloc[-1] - dist200.mean()) / dist200.std(ddof=0)))

    # --- oscillators
    r = rsi(close, 14)
    out["rsi14"] = last(r)
    out["rsi14_min_10d"] = last(r.rolling(10).min())
    line, sig, hist = macd(close)
    out["macd"], out["macd_signal"], out["macd_hist"] = last(line), last(sig), last(hist)
    h = hist.dropna()
    out["macd_hist_rising_3d"] = bool(len(h) > 3 and h.iloc[-1] > h.iloc[-2] > h.iloc[-3])
    cross = (hist > 0) & (hist.shift(1) <= 0)
    out["macd_bull_cross_days_ago"] = days_since(cross, 30)
    mid, upper, lower, pct_b, width = bollinger(close)
    out["boll_upper"], out["boll_lower"] = last(upper), last(lower)
    out["boll_pct_b"] = last(pct_b)
    out["boll_width_pctile"] = percentile_of_last(width.iloc[-252:])

    # --- volatility
    a = atr(high, low, close, 14)
    out["atr14"] = last(a)
    out["atr14_pct"] = None if out["atr14"] is None else out["atr14"] / price
    rets = adj.pct_change()
    for k in (20, 60):
        sd = rets.iloc[-k:].std(ddof=0) if n > k else None
        out["vol%d" % k] = None if sd is None or pd.isna(sd) else float(sd * math.sqrt(TRADING_DAYS))
    weekly = to_weekly(df)
    if len(weekly) >= 20:
        wa = atr(weekly["high"], weekly["low"], weekly["close"], 14)
        out["atr14_week"] = last(wa)
        out["rsi14_week"] = last(rsi(weekly["close"], 14))
        w30 = sma(weekly["close"], 30)
        out["vs_sma30_week"] = pct(price, last(w30))
    else:
        out["atr14_week"] = out["rsi14_week"] = out["vs_sma30_week"] = None
    out["atr14_week_pct"] = None if out["atr14_week"] is None else out["atr14_week"] / price

    # --- range position and drawdown
    look = min(n, 252)
    hi52, lo52 = float(high.iloc[-look:].max()), float(low.iloc[-look:].min())
    out["high_52w"], out["low_52w"] = round(hi52, 4), round(lo52, 4)
    out["from_high_52w"] = pct(price, hi52)
    out["from_low_52w"] = pct(price, lo52)
    out["range_pos_52w"] = None if hi52 == lo52 else (price - lo52) / (hi52 - lo52)
    roll_hi = high.rolling(252, min_periods=60).max()
    dd = (close / roll_hi - 1.0)
    out["drawdown_pctile"] = percentile_of_last(dd)        # 0 = deepest drawdown in the sample
    out["days_since_high_52w"] = int(look - 1 - int(np.argmax(high.iloc[-look:].values)))
    out["days_since_low_52w"] = int(look - 1 - int(np.argmin(low.iloc[-look:].values)))
    look3 = min(n, 63)
    out["low_3m"] = round(float(low.iloc[-look3:].min()), 4)
    out["days_since_low_3m"] = int(look3 - 1 - int(np.argmin(low.iloc[-look3:].values)))
    down = (close.diff() < 0).astype(int)
    streak = 0
    for v in down.values[::-1]:
        if v == 1:
            streak += 1
        else:
            break
    out["down_days_streak"] = streak

    # --- returns and momentum (total return)
    for label, d in (("1w", 5), ("1m", 21), ("3m", 63), ("6m", 126), ("12m", 252)):
        out["ret_" + label] = ret_over(adj, d)
    a_ = adj.dropna()
    out["mom_12_1"] = pct(a_.iloc[-22], a_.iloc[-253]) if len(a_) > 253 else None
    out["mom_6_1"] = pct(a_.iloc[-22], a_.iloc[-127]) if len(a_) > 127 else None

    # --- volume
    v50 = vol.rolling(50, min_periods=30).mean()
    out["volume"] = float(vol.iloc[-1])
    out["vol_ratio_50d"] = None if last(v50) in (None, 0.0) else float(vol.iloc[-1] / last(v50))
    out["vol_ratio_5d_50d"] = None if last(v50) in (None, 0.0) else float(vol.iloc[-5:].mean() / last(v50))
    out["dollar_vol_20d"] = float((close * vol).iloc[-20:].mean())
    chg = close.diff()
    up_v, dn_v = vol.where(chg > 0, 0.0).iloc[-20:].sum(), vol.where(chg < 0, 0.0).iloc[-20:].sum()
    out["up_down_vol_20d"] = None if dn_v == 0 else float(up_v / dn_v)
    obv = (np.sign(chg).fillna(0.0) * vol).cumsum()
    out["obv_slope_20d"] = None if n < 40 or v50.iloc[-1] in (0.0, np.nan) or pd.isna(v50.iloc[-1]) else float(
        (obv.iloc[-1] - obv.iloc[-21]) / (v50.iloc[-1] * 20.0))
    big_down = (rets < -0.04) & (vol > 2.0 * v50)
    out["capitulation_days_ago"] = days_since(big_down, 30)

    # --- relative strength
    for name, other in (("spy", bench), ("sector", sector)):
        rel = relative(df, other)
        for label, d in (("1m", 21), ("3m", 63), ("6m", 126)):
            out["rel_%s_%s" % (name, label)] = None if rel is None else ret_over(rel, d)
        out["rs_line_%s_slope_1m" % name] = None if rel is None or len(rel) < 30 else pct(
            rel.iloc[-5:].mean(), rel.iloc[-26:-21].mean())
    out["beta_1y"] = beta(df, bench)

    # --- price structure
    highs, lows = swing_points(high.iloc[-130:].reset_index(drop=True), low.iloc[-130:].reset_index(drop=True), 5)
    out["higher_low"] = bool(len(lows) >= 2 and lows[-1][1] > lows[-2][1])
    out["lower_high"] = bool(len(highs) >= 2 and highs[-1][1] < highs[-2][1])
    out["last_swing_low"] = lows[-1][1] if lows else None
    out["last_swing_high"] = highs[-1][1] if highs else None
    out["reclaimed_sma20"] = bool(out["sma20"] is not None and price > out["sma20"]
                                  and (close.iloc[-6:-1] < ma[20].iloc[-6:-1]).any())
    out["reclaimed_sma50"] = bool(out["sma50"] is not None and price > out["sma50"]
                                  and (close.iloc[-11:-1] < ma[50].iloc[-11:-1]).any())
    lo20_close, lo20_rsi = close.iloc[-20:], r.iloc[-20:]
    prev_close, prev_rsi = close.iloc[-60:-20], r.iloc[-60:-20]
    out["rsi_bull_divergence"] = bool(
        len(prev_close) >= 20 and prev_rsi.notna().any()
        and lo20_close.min() < prev_close.min() and lo20_rsi.min() > prev_rsi.min() + 2.0)

    # --- earnings anchor
    e_pos = None
    if earnings_date:
        dates = df["date"].astype(str).str[:10]
        idx = np.where(dates.values >= str(earnings_date)[:10])[0]
        if len(idx) and idx[0] < n:
            e_pos = int(idx[0])
            out["days_since_earnings"] = int(n - 1 - e_pos)
            if e_pos >= 1:
                out["earnings_gap"] = pct(float(df["open"].iloc[e_pos]), float(close.iloc[e_pos - 1]))
                out["earnings_day_move"] = pct(float(close.iloc[e_pos]), float(close.iloc[e_pos - 1]))
                out["since_earnings_move"] = pct(price, float(close.iloc[e_pos]))
    for k in ("days_since_earnings", "earnings_gap", "earnings_day_move", "since_earnings_move"):
        out.setdefault(k, None)

    supports, resistances = find_levels(df, price, out["atr14"], e_pos)
    out["supports"], out["resistances"] = supports[:6], resistances[:6]
    out["setup"], out["setup_notes"] = classify_setup(out)
    out["timing_score"], out["timing_parts"] = timing_score(out)
    return out


def days_since(flags, window):
    """Trading days since the last True within `window` bars, else None."""
    tail = flags.iloc[-window:].values
    hits = np.where(tail)[0]
    if len(hits) == 0:
        return None
    return int(len(tail) - 1 - hits[-1])


def relative(df, other):
    """Ratio series of this symbol's total-return price to another one's."""
    if other is None or len(other) < 30:
        return None
    a = pd.Series(df["adjclose"].fillna(df["close"]).values, index=df["date"].astype(str).str[:10])
    b = pd.Series(other["adjclose"].fillna(other["close"]).values, index=other["date"].astype(str).str[:10])
    a, b = a[~a.index.duplicated()], b[~b.index.duplicated()]
    both = pd.concat([a, b], axis=1, join="inner").dropna()
    if len(both) < 30:
        return None
    return both.iloc[:, 0] / both.iloc[:, 1]


def beta(df, bench, days=252):
    if bench is None:
        return None
    a = pd.Series(df["adjclose"].fillna(df["close"]).values, index=df["date"].astype(str).str[:10])
    b = pd.Series(bench["adjclose"].fillna(bench["close"]).values, index=bench["date"].astype(str).str[:10])
    a, b = a[~a.index.duplicated()], b[~b.index.duplicated()]
    both = pd.concat([a, b], axis=1, join="inner").dropna().pct_change().dropna().iloc[-days:]
    if len(both) < 120:
        return None
    var = both.iloc[:, 1].var(ddof=0)
    if var == 0:
        return None
    return float(both.iloc[:, 0].cov(both.iloc[:, 1], ddof=0) / var)


# --------------------------------------------------------------------------
# Setups and timing
# --------------------------------------------------------------------------
SETUP_NAMES = {
    "pullback": "上升趋势中的回调",
    "base": "深跌后筑底",
    "post_earnings": "财报跳空后企稳",
    "falling": "仍在下跌",
    "extended": "已明显上涨、偏离均线",
    "neutral": "无明确形态",
}


def classify_setup(t):
    """Name the current price pattern.  Returns (key, list of reasons in Chinese)."""
    notes = []
    need = ("vs_sma200", "vs_sma50", "sma200_slope_1m", "from_high_52w", "rsi14")
    if any(t.get(k) is None for k in need):
        return "neutral", ["历史数据不足，无法判断形态"]
    above200 = t["vs_sma200"] > 0
    rising200 = t["sma200_slope_1m"] > 0
    dd = t["from_high_52w"]
    stabilising = sum(1 for k in ("higher_low", "reclaimed_sma20", "reclaimed_sma50",
                                  "macd_hist_rising_3d", "rsi_bull_divergence") if t.get(k))
    if t.get("macd_bull_cross_days_ago") is not None and t["macd_bull_cross_days_ago"] <= 10:
        stabilising += 1

    e_days, e_gap = t.get("days_since_earnings"), t.get("earnings_day_move")
    if e_days is not None and e_gap is not None and 3 <= e_days <= 25 and e_gap <= -0.06:
        held = t.get("since_earnings_move") is not None and t["since_earnings_move"] > -0.03
        notes.append("财报日下跌 %.1f%%，至今 %d 个交易日" % (e_gap * 100, e_days))
        if held and stabilising >= 1:
            notes.append("财报后未再创新低，出现企稳迹象")
            return "post_earnings", notes
        notes.append("财报后仍在走弱，尚未企稳")
        return "falling", notes

    near200 = t["vs_sma200"] > -0.05               # allow a small undercut of the 200-day line
    if rising200 and near200 and -0.25 <= dd <= -0.05 and t["rsi14"] <= 50 and t["vs_sma50"] <= 0.02:
        where = "之上" if above200 else "附近（略低于均线）"
        notes.append("200日均线仍在上行，价格在其%s，距52周高点 %.1f%%" % (where, dd * 100))
        notes.append("RSI %.0f，回落到50日均线附近或下方" % t["rsi14"])
        return "pullback", notes
    if above200 and rising200:
        if t["vs_sma50"] > 0.08 or t["rsi14"] >= 70:
            notes.append("价格高于50日均线 %.1f%%，RSI %.0f" % (t["vs_sma50"] * 100, t["rsi14"]))
            return "extended", notes
        notes.append("处于上升趋势，但没有回调到位")
        return "neutral", notes

    if dd <= -0.20:
        since_low = t.get("days_since_low_3m")
        new_low = since_low is not None and since_low < 8
        if stabilising >= 2 and not new_low:
            notes.append("距52周高点 %.1f%%，近3个月低点出现在 %d 个交易日前，此后未再跌破" % (dd * 100, since_low))
            notes.append("出现 %d 项企稳信号" % stabilising)
            return "base", notes
        notes.append("距52周高点 %.1f%%，%s" % (
            dd * 100, "近3个月低点出现在 %d 个交易日前，底部尚未确认" % since_low if new_low else "企稳信号不足"))
        return "falling", notes

    if not above200 and not rising200 and t["vs_sma50"] < 0 and stabilising == 0:
        notes.append("价格在下行的200日和50日均线之下，没有企稳信号")
        return "falling", notes
    notes.append("趋势不明确")
    return "neutral", notes


def timing_score(t):
    """0-100 score for 'is this a sensible moment to start buying'.

    It never decides WHAT to buy - only whether the entry timing is reasonable.
    """
    parts = {}
    setup = t.get("setup")
    parts["setup"] = {"pullback": 30, "base": 26, "post_earnings": 22, "neutral": 10,
                      "extended": 2, "falling": 0}.get(setup, 8)
    r = t.get("rsi14")
    parts["oversold"] = 0 if r is None else float(np.interp(r, [20, 30, 45, 60, 75], [20, 20, 12, 5, 0]))
    b = t.get("boll_pct_b")
    parts["band"] = 0 if b is None else float(np.interp(b, [0.0, 0.2, 0.5, 1.0], [10, 8, 4, 0]))
    signals = 0
    for k, w in (("higher_low", 6), ("reclaimed_sma20", 5), ("reclaimed_sma50", 5),
                 ("macd_hist_rising_3d", 4), ("rsi_bull_divergence", 5)):
        signals += w if t.get(k) else 0
    if t.get("macd_bull_cross_days_ago") is not None and t["macd_bull_cross_days_ago"] <= 10:
        signals += 5
    parts["stabilising"] = min(20, signals)
    v = 0
    if t.get("up_down_vol_20d") is not None:
        v += float(np.interp(t["up_down_vol_20d"], [0.6, 1.0, 1.6], [0, 4, 8]))
    if t.get("capitulation_days_ago") is not None and t["capitulation_days_ago"] >= 3:
        v += 2
    parts["volume"] = min(10, v)
    rs = t.get("rs_line_sector_slope_1m")
    if rs is None:
        rs = t.get("rs_line_spy_slope_1m")
    parts["relative"] = 5 if rs is None else float(np.interp(rs, [-0.08, 0.0, 0.05], [0, 5, 10]))
    score = sum(parts.values())
    if setup == "falling":
        score = min(score, 35.0)
    parts = {k: round(float(v), 1) for k, v in parts.items()}
    return round(float(min(100.0, score)), 1), parts
