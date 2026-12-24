# -*- coding: utf-8 -*-
"""
Position-building plan for one stock (long only).

Everything is expressed as a percentage of the TARGET position (max 100%),
never in money, so it works for any account size.

Input : the technical snapshot from technicals.analyze(), plus optional
        valuation anchors (fair value estimates) and the next earnings date.
Output: a dict with
          entries   - ordered tranches with price zones and trigger conditions
          risk      - review line, hard stop, trim and exit rules
          notes     - practical order-handling notes
The plan is a rule-based template.  It is decision support, not advice.
"""

VERSION = "4.2"                 # the same in every file of one release (checked by run_daily.check_files)


def r2(x):
    return None if x is None else round(float(x), 2)


def zone(lo, hi):
    lo, hi = min(lo, hi), max(lo, hi)
    return [r2(lo), r2(hi)]


def pick_support(supports, below, min_gap, floor=None):
    """Nearest support at least `min_gap` (price units) under `below`; strongest wins on ties."""
    cands = [s for s in supports if s["price"] <= below - min_gap and (floor is None or s["price"] >= floor)]
    if not cands:
        return None
    near = max(c["price"] for c in cands)
    close = [c for c in cands if c["price"] >= near * 0.985]
    return max(close, key=lambda c: (c["strength"], c["price"]))


def pick_resistance(resistances, above, min_gap):
    cands = [s for s in resistances if s["price"] >= above + min_gap]
    if not cands:
        return None
    near = min(c["price"] for c in cands)
    close = [c for c in cands if c["price"] <= near * 1.015]
    return max(close, key=lambda c: (c["strength"], -c["price"]))


def build_plan(t, fair=None, days_to_earnings=None):
    """Create the plan.

    t                 technical snapshot (dict)
    fair              optional {"bear": p, "base": p, "bull": p} per-share value estimates
    days_to_earnings  trading days until the next earnings report, if known
    """
    price = t.get("price")
    atr_w = t.get("atr14_week") or (None if t.get("atr14") is None else t["atr14"] * 2.2)
    atr_d = t.get("atr14")
    if price is None or atr_w is None or atr_d is None:
        return {"status": "no_plan", "reason": "价格历史不足，无法生成建仓计划"}
    setup = t.get("setup", "neutral")
    sup, res = t.get("supports") or [], t.get("resistances") or []
    plan = {"status": "ok", "setup": setup, "price_ref": r2(price), "as_of": t.get("date"),
            "atr_week_pct": round(atr_w / price, 4), "entries": [], "notes": []}

    if setup == "falling":
        r1 = pick_resistance(res, price, 0.3 * atr_d)
        plan["status"] = "wait"
        plan["reason"] = "股价仍在下跌，没有企稳信号，暂不建仓"
        plan["watch_for"] = [
            "出现更高的低点，并且收盘站回20日均线" + ("（现约 %.2f）" % t["sma20"] if t.get("sma20") else ""),
            "MACD 柱状线连续3日回升，或出现 RSI 底背离",
        ]
        if r1:
            plan["watch_for"].append("放量收在 %.2f（%s）之上" % (r1["price"], r1["kind"]))
        return plan
    if setup == "extended":
        s1 = pick_support(sup, price, 0.8 * atr_w)
        plan["status"] = "wait"
        plan["reason"] = "股价短期涨幅较大、偏离均线，等待回调后再建仓"
        target = s1["price"] if s1 else price - 1.5 * atr_w
        plan["watch_for"] = ["回落到 %.2f 附近%s" % (target, "（%s）" % s1["kind"] if s1 else "（约低1.5倍周ATR）"),
                             "RSI 回到50以下"]
        return plan

    # ---- first tranche: at or slightly below the current price
    first_lo = price - 0.8 * atr_d
    near = pick_support(sup, price, 0.0, floor=first_lo)
    if near is not None:
        first_lo = max(first_lo, near["price"])
    first_zone = zone(first_lo, price)

    # ---- left-side add: the next real support, about one weekly ATR lower
    s1 = pick_support(sup, first_zone[0], 0.6 * atr_w, floor=price - 2.2 * atr_w)
    left_mid = s1["price"] if s1 else price - 1.0 * atr_w
    left_zone = zone(left_mid - 0.25 * atr_d, left_mid + 0.35 * atr_d)
    left_why = ("回落到%s（%.2f）一带" % (s1["kind"], s1["price"]) if s1
                else "回落约1倍周ATR（周ATR约为股价的 %.1f%%）" % (atr_w / price * 100))

    # ---- deeper support, used for the review line
    s2 = pick_support(sup, left_zone[0], 0.6 * atr_w, floor=price - 4.0 * atr_w)
    deep = s2["price"] if s2 else left_mid - 1.0 * atr_w

    # ---- right-side confirmation level
    r1 = pick_resistance(res, price, 0.5 * atr_d)
    confirm = r1["price"] if r1 else price + 1.0 * atr_w
    confirm_why = "%s（%.2f）" % (r1["kind"], r1["price"]) if r1 else "%.2f（约高1倍周ATR）" % confirm

    if setup == "pullback":
        weights = (40, 30, 30)
        first_trigger = "质量和估值条件全部通过，且处于上升趋势中的回调位置；用限价单在区间内分两到三笔成交"
    elif setup == "base":
        weights = (25, 25, 50)
        first_trigger = "深跌后已出现企稳信号；先建小底仓，主要仓位等右侧确认"
    elif setup == "post_earnings":
        weights = (30, 30, 40)
        first_trigger = "财报后大跌已满3个交易日且未再创新低；先建底仓"
    else:
        weights = (30, 35, 35)
        first_trigger = "质量和估值条件通过，但技术形态不明确；首档仓位从轻"

    cum = 0
    entries = []
    cum += weights[0]
    entries.append({"step": 1, "action": "首次建仓", "pct": weights[0], "cum_pct": cum,
                    "zone": first_zone, "trigger": first_trigger, "valid_days": 5})
    cum += weights[1]
    entries.append({"step": 2, "action": "左侧加仓", "pct": weights[1], "cum_pct": cum,
                    "zone": left_zone,
                    "trigger": left_why + "，且基本面评分没有下降、没有新的负面事件",
                    "valid_days": 30})
    cum += weights[2]
    entries.append({"step": 3, "action": "右侧加仓", "pct": weights[2], "cum_pct": cum,
                    "zone": zone(confirm, confirm + 0.6 * atr_d),
                    "trigger": "收盘站上%s，当日成交量不低于50日均量的1.2倍；"
                               "或下次财报后指引未下修且股价守住财报日低点" % confirm_why,
                    "valid_days": 60})
    plan["entries"] = entries

    # ---- earnings rule
    if days_to_earnings is not None and 0 <= days_to_earnings <= 5:
        plan["earnings_rule"] = ("距下次财报约 %d 个交易日：财报前累计仓位不超过目标的 50%%，"
                                 "其余档位留到财报后" % days_to_earnings)
        plan["pre_earnings_cap_pct"] = 50
    elif days_to_earnings is not None:
        plan["earnings_rule"] = "下次财报约在 %d 个交易日后；临近财报5个交易日内，累计仓位不超过目标的 50%%" % days_to_earnings
        plan["pre_earnings_cap_pct"] = 50

    # ---- planned average cost if every tranche fills at the middle of its zone
    mids = [(e["zone"][0] + e["zone"][1]) / 2.0 for e in entries]
    avg_cost = sum(m * e["pct"] for m, e in zip(mids, entries)) / 100.0
    avg_two = (mids[0] * entries[0]["pct"] + mids[1] * entries[1]["pct"]) / (entries[0]["pct"] + entries[1]["pct"])

    # ---- risk controls
    # hard stop: 3 weekly ATRs under the planned average of the first two tranches, but never
    # less than 15% or more than 30%; the review line sits between the left-side add and the stop
    stop_pct = max(0.15, min(0.30, 3.0 * atr_w / price))
    hard_stop = avg_two * (1.0 - stop_pct)
    review = min(deep, left_zone[0]) - 0.5 * atr_w
    review = max(review, avg_two * (1.0 - 0.75 * stop_pct))
    review = min(review, left_zone[0] - 0.25 * atr_w)
    if review <= hard_stop:
        review = hard_stop + 0.25 * (avg_two - hard_stop)
    risk = {
        "review_line": r2(review),
        "review_rule": "周收盘价跌破 %.2f：立即复核。基本面未变则减到目标仓位的一半，并暂停所有加仓；"
                       "基本面已变则清仓" % review,
        "hard_stop": r2(hard_stop),
        "hard_stop_rule": "收盘价跌破 %.2f（比前两档的计划均价低约 %.0f%%）：无条件清仓，之后再重新评估"
                          % (hard_stop, (1.0 - hard_stop / avg_two) * 100),
        "planned_avg_cost_two_tranches": r2(avg_two),
        "planned_avg_cost_all": r2(avg_cost),
        "max_loss_from_avg_two": round(1.0 - hard_stop / avg_two, 4),
        "trim": [], "exit": [],
    }
    if fair and fair.get("base"):
        base, bull = fair.get("base"), fair.get("bull")
        # a level to take profit at must lie clear of the whole entry plan: above the top of
        # the highest tranche (the right-side add) and a tenth above the planned average cost.
        # A scenario value closer than that is no target - the stock is then cheap against
        # its own history rather than against this estimate, and the third rule below applies.
        floor = max(max(e["zone"][1] for e in entries) * 1.05, avg_cost * 1.10)
        first = base > floor
        if first:
            risk["trim"].append({"pct_of_position": 33, "level": r2(base),
                                 "rule": "到达基准情景估值 %.2f（较现价 +%.0f%%）：减仓约三分之一"
                                         % (base, (base / price - 1) * 100)})
        if bull and bull > floor and bull > base * 1.05:
            risk["trim"].append({"pct_of_position": 33, "level": r2(bull),
                                 "rule": "到达乐观情景估值 %.2f（较现价 +%.0f%%）：%s减仓约三分之一"
                                         % (bull, (bull / price - 1) * 100, "再" if first else "")})
    risk["trim"].append({"pct_of_position": 25, "level": None,
                         "rule": "估值回到自身历史 70% 分位以上，或周线 RSI 高于 75 且股价高出200日均线 25% 以上：减仓约四分之一"})
    risk["trail_rule"] = ("盈利超过 %.0f%% 后，把复核线上移到平均成本；之后以50日均线作为移动复核线"
                          % (max(10.0, 2.0 * atr_w / price * 100)))
    risk["exit"] = [
        "逻辑证伪：公司下修全年指引，或未来十二个月 EPS 一致预期在30天内被下调超过 10%",
        "质量门槛失守：最新财报后 ROIC、杠杆、利息覆盖或现金流任一项跌出准入标准",
        "出现会计或治理红旗：财报重述、审计师变更、延迟申报、CFO 突然离任并伴随指引下调",
        "时间：首次建仓满 9 个月，股价仍低于平均成本且基本面没有改善，降到半仓并复核",
    ]
    plan["risk"] = risk

    plan["notes"] = []
    if atr_w / price > 0.08:
        plan["notes"].append("这只股票波动很大（周ATR约为股价的 %.0f%%）：目标仓位本身建议设为平时的一半" % (atr_w / price * 100))
    plan["notes"] += [
        "全部用限价单，默认只在常规交易时段成交；避开开盘后前 15–30 分钟",
        "第 1 档 %d 个交易日内未成交就重新评估，不提高限价追买" % entries[0]["valid_days"],
        "股价直接上涨、没有回到第 2 档区间：不追，只保留第 3 档的右侧条件",
        "第 2 档和第 3 档先到先执行；累计仓位不超过目标仓位的 100%",
        "跳空低开到某一档区间下方时，先确认是否有公司层面的新消息，再决定是否执行该档",
    ]
    return plan
