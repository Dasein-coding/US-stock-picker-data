# -*- coding: utf-8 -*-
"""
Company fundamentals from SEC EDGAR XBRL facts.

Input: the compact per-company structure written by the data step

    {"us-gaap:Tag": {unit: [[start|None, end, value, form, last_filed, first_filed], ...]}}

Output: standardised line items (annual, quarterly, trailing twelve months)
and the ratios the screen uses.  Rules that matter:

  * a period is identified by its own start and end dates, never by the
    "fy/fp" labels of the filing it came from, and never by assuming that a
    quarter is 91 days long (some companies use 12/12/12/16-week years, and
    some change their fiscal year)
  * every line item has an ordered list of candidate tags; the first tag
    that has a value for a given period wins, period by period
  * single quarters and trailing twelve months are built by chaining
    reported periods end to end (and differences of year-to-date figures)
  * a number that cannot be derived is None - nothing is guessed
"""

import bisect
import datetime as dt
import math

# --------------------------------------------------------------------------
# Line items: ordered candidate tags (us-gaap unless prefixed)
# --------------------------------------------------------------------------
FLOW = {
    "revenue": ["Revenues", "RevenueFromContractWithCustomerExcludingAssessedTax",
                "RevenueFromContractWithCustomerIncludingAssessedTax", "SalesRevenueNet",
                "RevenuesNetOfInterestExpense", "RegulatedAndUnregulatedOperatingRevenue",
                "SalesRevenueGoodsNet", "RealEstateRevenueNet", "ElectricUtilityRevenue",
                "OperatingLeasesIncomeStatementLeaseRevenue", "OperatingLeaseLeaseIncome",
                "ifrs-full:Revenue"],
    "cogs": ["CostOfRevenue", "CostOfGoodsAndServicesSold", "CostOfGoodsSold", "CostOfServices"],
    "gross_profit": ["GrossProfit", "ifrs-full:GrossProfit"],
    "rnd": ["ResearchAndDevelopmentExpense",
            "ResearchAndDevelopmentExpenseExcludingAcquiredInProcessCost"],
    "sga": ["SellingGeneralAndAdministrativeExpense"],
    "operating_income": ["OperatingIncomeLoss", "ifrs-full:ProfitLossFromOperatingActivities"],
    "da": ["DepreciationDepletionAndAmortization", "DepreciationAndAmortization",
           "DepreciationAmortizationAndAccretionNet", "Depreciation",
           "ifrs-full:DepreciationAndAmortisationExpense"],
    "interest_expense": ["InterestExpense", "InterestExpenseNonoperating", "InterestExpenseDebt",
                         "InterestExpenseOperating", "InterestExpenseBorrowings",
                         "ifrs-full:InterestExpense", "ifrs-full:FinanceCosts",
                         "InterestPaidNet", "InterestPaid"],
    "pretax_income": [
        "IncomeLossFromContinuingOperationsBeforeIncomeTaxesExtraordinaryItemsNoncontrollingInterest",
        "IncomeLossFromContinuingOperationsBeforeIncomeTaxesMinorityInterestAndIncomeLossFromEquityMethodInvestments",
        "IncomeLossFromContinuingOperationsBeforeIncomeTaxesDomestic",
        "ifrs-full:ProfitLossBeforeTax"],
    "tax": ["IncomeTaxExpenseBenefit", "ifrs-full:IncomeTaxExpenseContinuingOperations"],
    "net_income": ["NetIncomeLoss", "NetIncomeLossAvailableToCommonStockholdersBasic", "ProfitLoss",
                   "ifrs-full:ProfitLossAttributableToOwnersOfParent", "ifrs-full:ProfitLoss"],
    "sbc": ["ShareBasedCompensation", "AllocatedShareBasedCompensationExpense",
            "ifrs-full:AdjustmentsForSharebasedPayments"],
    "cfo": ["NetCashProvidedByUsedInOperatingActivities",
            "NetCashProvidedByUsedInOperatingActivitiesContinuingOperations",
            "ifrs-full:CashFlowsFromUsedInOperatingActivities"],
    "capex": ["PaymentsToAcquirePropertyPlantAndEquipment", "PaymentsToAcquireProductiveAssets",
              "PaymentsToAcquireOtherPropertyPlantAndEquipment", "PaymentsForCapitalImprovements",
              "PaymentsToAcquireOilAndGasPropertyAndEquipment",
              "ifrs-full:PurchaseOfPropertyPlantAndEquipmentClassifiedAsInvestingActivities"],
    "buybacks": ["PaymentsForRepurchaseOfCommonStock", "PaymentsForRepurchaseOfEquity"],
    "dividends": ["PaymentsOfDividends", "PaymentsOfDividendsCommonStock", "PaymentsOfOrdinaryDividends",
                  "Dividends", "DividendsCommonStockCash", "DividendsCommonStock"],
    "stock_issued": ["ProceedsFromIssuanceOfCommonStock", "ProceedsFromIssuanceOrSaleOfEquity",
                     "ProceedsFromStockOptionsExercised"],
    "provisions": ["ProvisionForLoanLeaseAndOtherLosses", "ProvisionForLoanAndLeaseLosses",
                   "ProvisionForCreditLosses", "ProvisionForLoanLossesExpensed"],
    # used only to rebuild revenue for companies that do not tag a revenue total
    "total_costs": ["CostsAndExpenses"],
    "net_interest_income": ["InterestIncomeExpenseNet", "InterestRevenueExpenseNet"],
    "noninterest_income": ["NoninterestIncome"],
}
PER_SHARE = {
    "eps_diluted": ["EarningsPerShareDiluted", "EarningsPerShareBasic",
                    "ifrs-full:DilutedEarningsLossPerShare", "ifrs-full:BasicEarningsLossPerShare"],
}
SHARE_FLOW = {
    "shares_diluted": ["WeightedAverageNumberOfDilutedSharesOutstanding",
                       "WeightedAverageNumberOfSharesOutstandingBasic"],
}
STOCK = {
    "cash": ["CashAndCashEquivalentsAtCarryingValue",
             "CashCashEquivalentsRestrictedCashAndRestrictedCashEquivalents",
             "ifrs-full:CashAndCashEquivalents"],
    "st_investments": ["ShortTermInvestments", "MarketableSecuritiesCurrent",
                       "AvailableForSaleSecuritiesDebtSecuritiesCurrent", "OtherShortTermInvestments",
                       "DebtSecuritiesCurrent", "DebtSecuritiesAvailableForSaleExcludingAccruedInterestCurrent",
                       "ifrs-full:CurrentFinancialAssets"],
    "cash_and_sti": ["CashCashEquivalentsAndShortTermInvestments"],
    "receivables": ["AccountsReceivableNetCurrent", "ReceivablesNetCurrent",
                    "AccountsNotesAndLoansReceivableNetCurrent"],
    "inventory": ["InventoryNet"],
    "current_assets": ["AssetsCurrent", "ifrs-full:CurrentAssets"],
    "total_assets": ["Assets", "ifrs-full:Assets"],
    "ppe": ["PropertyPlantAndEquipmentNet",
            "PropertyPlantAndEquipmentAndFinanceLeaseRightOfUseAssetAfterAccumulatedDepreciationAndAmortization",
            "ifrs-full:PropertyPlantAndEquipment"],
    "goodwill": ["Goodwill", "ifrs-full:Goodwill"],
    "intangibles": ["IntangibleAssetsNetExcludingGoodwill", "FiniteLivedIntangibleAssetsNet"],
    "payables": ["AccountsPayableCurrent", "AccountsPayableAndAccruedLiabilitiesCurrent"],
    "current_liabilities": ["LiabilitiesCurrent", "ifrs-full:CurrentLiabilities"],
    "total_liabilities": ["Liabilities", "ifrs-full:Liabilities"],
    "liabilities_and_equity": ["LiabilitiesAndStockholdersEquity"],
    "debt_combined": ["DebtLongtermAndShorttermCombinedAmount", "DebtAndCapitalLeaseObligations",
                      "DebtAndFinanceLeaseObligations"],
    "lt_debt_total": ["LongTermDebt", "LongTermDebtAndCapitalLeaseObligationsIncludingCurrentMaturities"],
    "lt_debt_noncurrent": ["LongTermDebtNoncurrent", "LongTermDebtAndCapitalLeaseObligations",
                           "LongTermNotesPayable", "SeniorNotes", "ConvertibleLongTermNotesPayable",
                           "ConvertibleDebtNoncurrent", "ConvertibleNotesPayable",
                           "ifrs-full:NoncurrentBorrowings"],
    "lt_debt_current": ["LongTermDebtCurrent", "LongTermDebtAndCapitalLeaseObligationsCurrent",
                        "ConvertibleNotesPayableCurrent", "ConvertibleDebtCurrent"],
    "finance_lease_total": ["FinanceLeaseLiability"],
    "finance_lease_noncurrent": ["FinanceLeaseLiabilityNoncurrent"],
    "finance_lease_current": ["FinanceLeaseLiabilityCurrent"],
    "debt_current": ["DebtCurrent", "ifrs-full:CurrentBorrowings"],
    "st_borrowings": ["ShortTermBorrowings", "CommercialPaper", "OtherShortTermBorrowings",
                      "ShortTermNonBankLoansAndNotesPayable", "ShortTermBankLoansAndNotesPayable",
                      "NotesPayableCurrent"],
    # companies (mostly property trusts) that list each kind of borrowing on its own line
    "notes": ["NotesPayable", "SeniorNotes", "LongTermNotesPayable", "NotesAndLoansPayable"],
    "unsecured_debt": ["UnsecuredDebt", "UnsecuredLongTermDebt"],
    "secured_debt": ["SecuredDebt", "SecuredLongTermDebt"],
    "credit_line": ["LineOfCredit", "LongTermLineOfCredit"],
    "term_loans": ["LoansPayable", "LongTermLoansPayable", "OtherBorrowings"],
    "commercial_paper": ["CommercialPaper"],
    "lease_total": ["OperatingLeaseLiability"],
    "lease_noncurrent": ["OperatingLeaseLiabilityNoncurrent"],
    "lease_current": ["OperatingLeaseLiabilityCurrent"],
    "equity": ["StockholdersEquity", "ifrs-full:EquityAttributableToOwnersOfParent"],
    "equity_total": ["StockholdersEquityIncludingPortionAttributableToNoncontrollingInterest",
                     "ifrs-full:Equity"],
    "minority": ["MinorityInterest", "ifrs-full:NoncontrollingInterests"],
    "retained_earnings": ["RetainedEarningsAccumulatedDeficit", "ifrs-full:RetainedEarnings"],
    "preferred": ["PreferredStockValue", "PreferredStockValueOutstanding"],
    "deferred_revenue": ["ContractWithCustomerLiabilityCurrent", "DeferredRevenueCurrent",
                         "ContractWithCustomerLiability"],
    "deposits": ["Deposits"],
    "loans": ["LoansAndLeasesReceivableNetReportedAmount",
              "FinancingReceivableExcludingAccruedInterestAfterAllowanceForCreditLoss"],
}
SHARE_STOCK = {
    "shares_out": ["dei:EntityCommonStockSharesOutstanding", "CommonStockSharesOutstanding"],
}



def engine_tags():
    """Every tag this module reads, as "taxonomy:Tag" (the data step keeps only these)."""
    out = set()
    for table in (FLOW, PER_SHARE, SHARE_FLOW, STOCK, SHARE_STOCK):
        for tags in table.values():
            for t in tags:
                out.add(t if ":" in t else "us-gaap:" + t)
    for t in ("us-gaap:Assets", "ifrs-full:Assets", "us-gaap:NetIncomeLoss", "ifrs-full:ProfitLoss",
              "us-gaap:Revenues", "ifrs-full:Revenue", "us-gaap:StockholdersEquity", "ifrs-full:Equity"):
        out.add(t)
    return out


# lines taken from the quote source even where the filings never state them (see supplement_ok)
SUPPLEMENT_ALONE = ("capex", "revenue", "net_income", "cfo", "eps_diluted", "shares_diluted")

DAY = dt.timedelta(days=1)
YEAR_LO, YEAR_HI = 350, 381          # days in a "full year" period (52 or 53 weeks, leap years)
QTR_LO, QTR_HI = 77, 120             # days in a single quarter (12 to 17 weeks)


def to_date(s):
    return dt.date.fromisoformat(s)


def key(tag):
    return tag if ":" in tag else "us-gaap:" + tag


def safe_div(a, b):
    if a is None or b is None or b == 0:
        return None
    return a / b


def plus(*vals):
    """Sum where missing values count as zero; None only if all are missing."""
    have = [v for v in vals if v is not None]
    return sum(have) if have else None


def avg(a, b):
    if a is None:
        return b
    if b is None:
        return a
    return (a + b) / 2.0


def clamp(v, lo, hi):
    return None if v is None else max(lo, min(hi, v))


def length(start, end):
    return (end - start).days + 1


# --------------------------------------------------------------------------
# Periods of one line item
# --------------------------------------------------------------------------
class Flow(object):
    """Every reported period of one line item, as date intervals.

    pieces  {(start, end): value}   reported periods plus differences of
                                    periods that share a start (or an end)
    filed   {(start, end): date}    when the value first became public
    """

    def __init__(self, direct, additive=True):
        self.direct = {k: v[0] for k, v in direct.items()}
        self.tag = {k: v[2] for k, v in direct.items()}
        self.filed = {k: v[1] for k, v in direct.items()}
        self.refiled = {k: (v[3] if len(v) > 3 else v[1]) for k, v in direct.items()}
        self.form = {k: (v[4] if len(v) > 4 else "") for k, v in direct.items()}
        self.pieces = dict(self.direct)
        if additive:
            self.derive()
        self.by_end = {}
        for (s, e), v in self.pieces.items():
            self.by_end.setdefault(e, []).append((s, v))
        self.ends = sorted(self.by_end)

    def derive(self):
        """Add differences of periods that share a start or an end.

        Year-to-date minus the previous year-to-date gives a quarter; full year
        minus nine months gives the fourth quarter.  Repeated a few times so that
        e.g. full year - Q1 - Q2 - Q3 also yields the fourth quarter.
        """
        for _ in range(3):
            by_start, by_end = {}, {}
            for (s, e), v in self.pieces.items():
                by_start.setdefault(s, []).append((e, v))
                by_end.setdefault(e, []).append((s, v))
            added = {}
            for s, lst in by_start.items():          # same start: later minus earlier
                lst.sort()
                for (e1, v1), (e2, v2) in zip(lst, lst[1:]):
                    k = (e1 + DAY, e2)
                    if 20 <= (e2 - e1).days <= 300 and k not in self.pieces and k not in added:
                        added[k] = (v2 - v1, max(self.filed.get((s, e1)) or "", self.filed.get((s, e2)) or ""))
            for e, lst in by_end.items():            # same end: longer minus shorter
                lst.sort()
                for (s1, v1), (s2, v2) in zip(lst, lst[1:]):
                    k = (s1, s2 - DAY)
                    if 20 <= (s2 - s1).days <= 300 and k not in self.pieces and k not in added:
                        added[k] = (v1 - v2, max(self.filed.get((s1, e)) or "", self.filed.get((s2, e)) or ""))
            if not added:
                break
            for k, (v, f) in added.items():
                self.pieces[k] = v
                self.filed[k] = f

    # ---- look-ups --------------------------------------------------------
    def latest_end(self):
        ends = [e for (s, e) in self.direct if length(s, e) <= YEAR_HI]
        return max(ends) if ends else None

    def annual(self):
        """{period_end: value} for periods of about one year."""
        out, how_close = {}, {}
        for (s, e), v in self.direct.items():
            n = length(s, e)
            if YEAR_LO <= n <= YEAR_HI:
                gap = abs(n - 365)
                if e not in out or gap < how_close[e]:
                    out[e], how_close[e] = v, gap
        return out

    def quarter(self, end, tolerance=0):
        """Single-quarter value ending at `end` -> (value, start) or (None, None)."""
        best = None
        for e in self.near(end, tolerance):
            for s, v in self.by_end.get(e, ()):
                n = length(s, e)
                if QTR_LO <= n <= QTR_HI:
                    direct = (s, e) in self.direct
                    rank = (abs((e - end).days), 0 if direct else 1, abs(n - 91))
                    if best is None or rank < best[0]:
                        best = (rank, v, s)
        return (None, None) if best is None else (best[1], best[2])

    def near(self, date, tolerance):
        if tolerance == 0:
            return [date] if date in self.by_end else []
        lo = bisect.bisect_left(self.ends, date - dt.timedelta(days=tolerance))
        hi = bisect.bisect_right(self.ends, date + dt.timedelta(days=tolerance))
        return self.ends[lo:hi]

    def trailing(self, end, lo=YEAR_LO, hi=YEAR_HI, max_parts=6):
        """Sum of end-to-end periods covering about one year up to `end`.

        Returns (value, days_covered, number_of_parts, known_since) or None.
        """
        best = [None]

        def walk(e, days, total, parts, filed):
            for s, v in self.by_end.get(e, ()):
                d = days + length(s, e)
                if d > hi:
                    continue
                f = max(filed, self.filed.get((s, e)) or "")
                if d >= lo:
                    rank = (parts + 1, abs(d - 365))
                    if best[0] is None or rank < best[0][0]:
                        best[0] = (rank, total + v, d, parts + 1, f)
                elif parts + 1 < max_parts:
                    walk(s - DAY, d, total + v, parts + 1, f)

        walk(end, 0, 0.0, 0, "")
        if best[0] is None:
            return None
        return best[0][1], best[0][2], best[0][3], best[0][4]

    def ttm(self, end):
        """Trailing twelve months at `end`; a 330-400 day chain is scaled to 365 days."""
        t = self.trailing(end)
        if t is not None:
            return t[0]
        t = self.trailing(end, 330, 400)
        if t is not None:
            return t[0] * 365.0 / t[1]
        return None


class Company(object):
    """All periods of one company."""

    def __init__(self, facts, currency=None, splits=None):
        """splits: [(date, ratio)] stock splits, e.g. (2024-06-10, 10.0).  Per-share figures and
        share counts are then restated to today's share basis: a figure counts as stated on
        the basis of the day it was last filed, so every later split is applied to it."""
        self.facts = facts or {}
        self.currency = currency or self.detect_currency()
        self.cache = {}
        self.supplement = {}                         # line item -> "same" | "close" | "unchecked" | "differs"
        self.unsupplemented = {}                     # line item -> its periods from the filings alone
        self.units_fixed = {}                        # shares / EPS / net income -> periods put right
        self.splits = sorted((d if isinstance(d, dt.date) else to_date(str(d)[:10]), float(r))
                             for d, r in (splits or []) if r and float(r) > 0)

    def split_factor(self, filed):
        """Product of the ratios of all splits after the date a figure was (last) filed."""
        if not self.splits or not filed:
            return 1.0
        try:
            day = to_date(str(filed)[:10])
        except ValueError:
            return 1.0
        k = 1.0
        for d, r in self.splits:
            if d > day:
                k *= r
        return k

    # ---- units -----------------------------------------------------------
    def detect_currency(self):
        counts = {}
        for tag in ("us-gaap:Assets", "ifrs-full:Assets", "us-gaap:NetIncomeLoss",
                    "ifrs-full:ProfitLoss", "us-gaap:Revenues", "ifrs-full:Revenue",
                    "us-gaap:StockholdersEquity", "ifrs-full:Equity"):
            for unit, rows in (self.facts.get(tag) or {}).items():
                if len(unit) == 3 and unit.isupper():
                    counts[unit] = counts.get(unit, 0) + len(rows)
        if not counts:
            return "USD"
        return max(counts.items(), key=lambda kv: kv[1])[0]

    def rows(self, tag, kind):
        units = self.facts.get(key(tag)) or {}
        if not units:
            return []
        want = {"money": self.currency, "shares": "shares",
                "per_share": self.currency + "/shares"}.get(kind, "pure")
        return units.get(want, [])

    # ---- flows -----------------------------------------------------------
    def item(self, name):
        """(candidate tags, kind of unit, additive?) of one flow item."""
        if name in FLOW:
            return FLOW[name], "money", True
        if name in PER_SHARE:
            return PER_SHARE[name], "per_share", True
        return SHARE_FLOW[name], "shares", False

    def sec_periods(self, name):
        """{(start, end): (value, first filed, tag, last filed, form)} from the filings' own tags."""
        if ("sec", name) not in self.cache:
            tags, kind, _ = self.item(name)
            direct = {}
            for tag in tags:
                self.take_rows(direct, tag, kind)
            self.cache[("sec", name)] = direct
        return self.cache[("sec", name)]

    def flow(self, name):
        if name in self.cache:
            return self.cache[name]
        _, kind, additive = self.item(name)
        direct = dict(self.sec_periods(name))
        if name in ("shares_diluted", "eps_diluted", "net_income"):
            self.fix_units(name, direct)
        if name == "revenue":
            self.rebuild_revenue(direct)
        # "yq:" rows: quarters from the quote source for periods the filings data lacks
        if self.rows("yq:" + name, kind) and self.supplement_ok(name, direct, kind):
            before = dict(direct)
            # a period the filings give, stated or as a difference of two stated periods
            # (the fourth quarter = full year - nine months), keeps the filings' figure
            held = Flow(before, True).pieces if additive else before
            self.take_rows(direct, "yq:" + name, kind, held)
            if len(direct) > len(before):
                self.unsupplemented[name] = before
        f = Flow(direct, additive)
        self.cache[name] = f
        return f

    def sec_periods_recent(self, end, days=500):
        """Names among the core items for which the filings have any period in the last `days`."""
        out = set()
        for n in ("revenue", "net_income", "cfo", "capex"):
            if any(0 <= (end - k[1]).days <= days for k in self.sec_periods(n)):
                out.add(n)
        return out

    def filled(self, name, end):
        """True when the trailing figure of `name` at `end` exists only thanks to quarters from
        the quote source (the filings alone do not give a complete year)."""
        now = self.flow(name).ttm(end)               # builds the item (and notes what was added)
        before = self.unsupplemented.get(name)
        if before is None or now is None:
            return False
        return Flow(before, True).ttm(end) is None

    # ---- unit errors -----------------------------------------------------
    def unit_fixes(self):
        """Figures that a filing states in the wrong unit.

        Some filings give the share count in thousands or millions for some periods and in
        single units for others; a few do the same with EPS or with net income.  Within one
        period EPS x shares must be close to net income, so a gap of about 1,000x or
        1,000,000x between them is a unit error.  Which of the three is off is read from the
        company's own usual levels (medians over the periods where the three agree): the
        figure that sits that same factor away from its usual level is the one corrected.
        A share count that cannot be checked this way but lies a thousand or a million times
        away from the usual level is corrected as well; one that is far off without a unit
        explaining it is dropped, as is an EPS above 5,000 in absolute terms.

        Returns {"shares_diluted": {period: factor or None}, "eps_diluted": {...},
        "net_income": {...}}; None means: drop the figure."""
        if "units" in self.cache:
            return self.cache["units"]
        ni, eps, sh = (self.sec_periods(n) for n in ("net_income", "eps_diluted", "shares_diluted"))

        def gap(k):
            """log10 of EPS x shares / net income for one period (0 = they agree)."""
            if k not in ni or k not in eps:
                return None
            a, b, c = eps[k][0], sh[k][0], ni[k][0]
            if abs(a) < 0.02 or b <= 0 or a * c <= 0:
                return None
            return math.log10(a * b / c)

        def middle(vals):
            vals = sorted(vals)
            return vals[len(vals) // 2] if len(vals) >= 4 else None

        gaps = {k: gap(k) for k in sh}
        agree = [k for k, g in gaps.items() if g is not None and abs(g) <= 0.3]
        usual = middle(sh[k][0] for k in agree)
        usual_eps = middle(abs(eps[k][0]) for k in agree)
        fix = {"shares_diluted": {}, "eps_diluted": {}, "net_income": {}}
        for k, g in gaps.items():
            if g is None:
                continue
            n = int(round(g / 3.0))
            if n == 0 or abs(g - 3 * n) > 0.3:
                continue                             # they agree, or differ for another reason
            if not usual:                            # too little history to tell: go by the EPS
                which = "shares_diluted" if abs(eps[k][0]) <= 5000 else "eps_diluted"
            else:
                d = math.log10(sh[k][0] / usual)
                e = math.log10(abs(eps[k][0]) / usual_eps)
                if abs(d - 3 * n) <= 0.7:
                    which = "shares_diluted"         # the count is off its usual level by that factor
                elif abs(d) > 0.7:
                    continue                         # the count is off by something else: leave it
                elif abs(eps[k][0]) > 5000 or abs(e - 3 * n) <= 1.0:
                    which = "eps_diluted"            # the count is where it always is, the EPS is not
                elif abs(e) <= 1.5:
                    which = "net_income"             # count and EPS are both as usual: profit is off
                else:
                    continue
            fix[which][k] = 1000.0 ** (n if which == "net_income" else -n)
        if usual:
            for k in sh:
                if k in fix["shares_diluted"]:
                    continue
                v = sh[k][0]
                if v <= 0:
                    fix["shares_diluted"][k] = None
                    continue
                d = math.log10(v / usual)
                if abs(d) <= 2.3:                    # within 200x: splits and buybacks, not units
                    continue
                # without the check against profit only a count that lands right on the usual
                # level is taken for a unit error (a shell with 1,000 shares before a listing is not)
                n = int(round(d / 3.0))
                fix["shares_diluted"][k] = 1000.0 ** -n if n and abs(d - 3 * n) <= 0.15 else None
        for k in eps:
            if k not in fix["eps_diluted"] and abs(eps[k][0]) > 5000:
                fix["eps_diluted"][k] = None
        self.cache["units"] = fix
        return fix

    def fix_units(self, name, direct):
        fixes = self.unit_fixes()[name]
        for k, factor in fixes.items():
            if k not in direct:
                continue
            if factor is None:
                del direct[k]
            else:
                direct[k] = (direct[k][0] * factor,) + tuple(direct[k][1:])
        self.units_fixed[name] = len(fixes)

    def take_rows(self, direct, tag, kind, held=()):
        """Add the periods of one tag that no earlier (preferred) tag has.

        held: periods the filings already cover (supplement rows only).  A supplement period
        is skipped when the filings have the same period, also when its dates are a few days
        off (same end within 10 days and same length within 20)."""
        near = {}
        for k in held:
            near.setdefault((k[1].year, k[1].month), []).append(k)
        for row in self.rows(tag, kind):
            if row[0] is None or row[2] is None:
                continue
            k = (to_date(row[0]), to_date(row[1]))
            if k[1] < k[0] or k in direct or k in held:
                continue
            if held:
                y, m = k[1].year, k[1].month
                around = near.get((y, m), []) + near.get((y, m - 1) if m > 1 else (y - 1, 12), []) \
                    + near.get((y, m + 1) if m < 12 else (y + 1, 1), [])
                if any(abs((h[1] - k[1]).days) <= 10 and abs(length(*h) - length(*k)) <= 20 for h in around):
                    continue
            value = float(row[2])
            if kind != "money" and self.splits and not tag.startswith("yq:"):
                adj = self.split_factor(row[4] or row[5])
                value = value / adj if kind == "per_share" else value * adj
            direct[k] = (value, row[5] or row[4] or "", tag, row[4] or row[5] or "", row[3] or "")

    def supplement_ok(self, name, direct, kind):
        """May the quote source's quarters be joined to the filings for this line item?

        Only where both mean the same thing.  The quote source states some lines on its own
        definition - its "cost of revenue" of a health insurer is seven times the cost line
        in the filings - and one such quarter joined to three quarters from the filings gives
        a figure that means nothing.  So the quarters both sources have ("yc:" rows = every
        period of the quote source) are compared: the item is supplemented when the typical
        (median) difference is at most 25%.  Measured on real data the two are identical for
        profit, cash flow, EPS and share counts, a few per cent apart for some depreciation
        and interest lines (a slightly different scope), and far apart only where the
        definition is another one."""
        diffs = []
        check = self.rows("yc:" + name, kind)
        if direct and check:
            # money items: quarters derived from year-to-date figures count as well (exact);
            # per-share items and share counts: only quarters stated in the filings
            base = Flow(dict(direct), kind == "money")
            yearly = base.annual()
            for row in check:
                if row[0] is None or row[2] is None:
                    continue
                start, end = to_date(row[0]), to_date(row[1])
                if length(start, end) <= QTR_HI:
                    q, _ = base.quarter(end, 6)
                else:                                # a fiscal year of the source's annual table
                    close = [e for e in yearly if abs((e - end).days) <= 6]
                    q = yearly[min(close, key=lambda e: abs((e - end).days))] if close else None
                if q is None:
                    continue
                v = float(row[2])
                top = max(abs(v), abs(q))
                diffs.append(abs(v - q) / top if top > 0 else 0.0)
        if diffs:
            diffs.sort()
            typical = diffs[len(diffs) // 2]
            verdict = "same" if typical <= 0.03 else ("close" if typical <= 0.25 else "differs")
        else:
            verdict = "unchecked"
        self.supplement[name] = verdict
        # nothing to compare with (the filings never state the line): only the figures a company
        # cannot be judged without are taken on trust; for the rest the engine's own fallbacks
        # stay in place, so that a company's figures keep one definition over time
        return verdict in ("same", "close") or (verdict == "unchecked" and name in SUPPLEMENT_ALONE)

    def rebuild_revenue(self, direct):
        """Fill periods without a revenue figure from identities of the income statement.

        Banks: net interest income plus non-interest income is what a bank's revenue is, so it
        fills missing periods and replaces a tagged value far below it (a stray component).

        Others: total costs and expenses plus pre-tax profit.  That equals revenue only on a
        single-step statement with nothing between the two (a gain on a sale or interest income
        would be counted as revenue), so it is used in two cases only: the company has tagged
        no revenue for five years (oil and gas producers that head the statement "revenues and
        other"), or the identity is confirmed on the company's own figures - over the last five
        years, on the periods that have both, it matches the tagged revenue within 5% at least
        seven times out of ten.  Then it also replaces a stray tagged value."""
        self.revenue_rebuilt = 0
        tagged = dict(direct)

        def rebuilt(a, b):
            fa, fb = self.sec_periods(a), self.sec_periods(b)
            return {k: (fa[k][0] + fb[k][0], max(fa[k][1], fb[k][1]), max(fa[k][3], fb[k][3]), fa[k][4])
                    for k in fa if k in fb and fa[k][0] + fb[k][0] > 0}

        def use(values, label):
            for k, (total, filed, refiled, form) in values.items():
                have = direct.get(k)
                if have is None or have[0] < 0.2 * total:
                    direct[k] = (total, filed, label, refiled, form)
                    self.revenue_rebuilt += 1

        bank = rebuilt("net_interest_income", "noninterest_income")
        if bank:
            use(bank, "derived:interest+fees")
            return
        costs = rebuilt("total_costs", "pretax_income")
        if not costs:
            return
        latest = max(k[1] for k in costs)
        recent = [k for k in tagged if (latest - k[1]).days <= 1830]
        both = [k for k in recent if k in costs]
        confirmed = len(both) >= 3 and sum(1 for k in both if abs(tagged[k][0] - costs[k][0]) <= 0.05 * costs[k][0]) >= 0.7 * len(both)
        if not recent or confirmed:
            use(costs, "derived:costs+pretax")

    def latest_end(self):
        """End date of the most recent reported period."""
        ends = [self.flow(n).latest_end() for n in ("net_income", "revenue", "cfo", "pretax_income")]
        ends = [e for e in ends if e is not None]
        return max(ends) if ends else None

    def fiscal_years(self):
        """Fiscal year end dates (ascending).

        Some companies also print "twelve months ended" columns in their quarterly reports;
        those are year-long periods but not fiscal years, so periods whose latest filing is a
        quarterly report do not count (unless the company has nothing else)."""
        votes, strict = {}, {}
        for n in ("net_income", "revenue", "cfo", "pretax_income", "operating_income"):
            f = self.flow(n)
            for (s, e) in f.direct:
                if YEAR_LO <= length(s, e) <= YEAR_HI:
                    votes[e] = votes.get(e, 0) + 1
                    if not str(f.form.get((s, e)) or "").upper().startswith("10-Q"):
                        strict[e] = strict.get(e, 0) + 1
        votes = strict or votes
        out = []
        for e in sorted(votes):
            if out and (e - out[-1]).days < 200:     # the same year end reported twice
                if votes[e] > votes[out[-1]]:
                    out[-1] = e
                continue
            out.append(e)
        return out

    def year_ago(self, name, end):
        """The period end of `name` about one year before `end` (same point of the year)."""
        f = self.flow(name)
        cands = f.near(end - dt.timedelta(days=364), 12)
        if not cands:
            return None
        return min(cands, key=lambda e: abs((end - e).days - 364))

    # ---- balances --------------------------------------------------------
    def stock(self, name):
        if ("s", name) in self.cache:
            return self.cache[("s", name)]
        if name in STOCK:
            tags, kind = STOCK[name], "money"
        else:
            tags, kind = SHARE_STOCK[name], "shares"
        out, used = {}, {}
        for tag in list(tags) + ["yq:" + name]:
            extra = tag.startswith("yq:")
            for row in self.rows(tag, kind):
                if row[0] is not None or row[2] is None:
                    continue
                d = to_date(row[1])
                if extra and self.has_balance_sheet(d):
                    continue                         # the source's balance sheet only where the filings have none
                if d not in out:
                    out[d] = float(row[2])
                    if kind == "shares" and self.splits and not extra:
                        out[d] *= self.split_factor(row[4] or row[5])
                    used[d] = tag
        self.cache[("s", name)] = out
        self.cache[("tag", name)] = used
        return out

    def restatement_gap(self, end, days=460):
        """How far the revenue periods of the last `days` are from adding up (0 = they add up).

        After a spin-off or the sale of a business a company restates the periods of the current
        report and its comparatives, but not the reports filed before.  A year-to-date figure then
        no longer equals the earlier year-to-date plus the quarter, and the trailing year built
        from "this year to date + last full year - last year to date" mixes the old and the new
        scope.  Returns the largest relative gap found, None when nothing can be checked."""
        sec = self.sec_periods("revenue")
        by_end = {}
        for (s, e), v in sec.items():
            if 0 <= (end - e).days <= days:
                by_end.setdefault(e, []).append((s, v[0]))
        worst = None
        for e, lst in by_end.items():
            quarter = [(s, v) for s, v in lst if QTR_LO <= length(s, e) <= QTR_HI]
            if not quarter:
                continue
            q_start, q = quarter[0]
            for s, ytd in lst:
                if not 150 <= length(s, e) <= 300:   # two or three quarters to date
                    continue
                earlier = sec.get((s, q_start - DAY))
                if earlier is None or not ytd:
                    continue
                gap = abs(ytd - (earlier[0] + q)) / abs(ytd)
                worst = gap if worst is None else max(worst, gap)
        return worst

    def has_balance_sheet(self, date, tolerance=10):
        """Do the filings give a balance sheet (total assets or equity) for this date?"""
        if "balance_dates" not in self.cache:
            dates = set()
            for name in ("total_assets", "equity"):
                for tag in STOCK[name]:
                    for row in self.rows(tag, "money"):
                        if row[0] is None and row[2] is not None:
                            dates.add(to_date(row[1]))
            self.cache["balance_dates"] = sorted(dates)
        dates = self.cache["balance_dates"]
        i = bisect.bisect_left(dates, date - dt.timedelta(days=tolerance))
        return i < len(dates) and dates[i] <= date + dt.timedelta(days=tolerance)

    def tag_at(self, name, date, tolerance=10):
        """Name of the tag that supplies `name` at `date` ("" when there is none)."""
        self.stock(name)
        used = self.cache[("tag", name)]
        if date in used:
            return used[date]
        near = [d for d in used if abs((d - date).days) <= tolerance]
        return used[min(near, key=lambda d: abs((d - date).days))] if near else ""

    def at(self, name, date, tolerance=10):
        """Balance at `date` (nearest reported date within `tolerance` days)."""
        if date is None:
            return None
        s = self.stock(name)
        if date in s:
            return s[date]
        best = None
        for d, v in s.items():
            gap = abs((d - date).days)
            if gap <= tolerance and (best is None or gap < best[0]):
                best = (gap, v)
        return None if best is None else best[1]

    def latest_stock(self, name, not_after=None):
        s = self.stock(name)
        dates = [d for d in s if not_after is None or d <= not_after]
        if not dates:
            return None, None
        d = max(dates)
        return d, s[d]

    # ---- composite balances ----------------------------------------------
    def at_max(self, name, date, tolerance=10):
        """Largest of the candidate tags at a date (for items where companies use several
        overlapping tags and the first one found may be only a part)."""
        best = None
        for tag in STOCK[name]:
            for row in self.rows(tag, "money"):
                if row[0] is None and row[2] is not None and abs((to_date(row[1]) - date).days) <= tolerance:
                    v = float(row[2])
                    if best is None or v > best:
                        best = v
        return best

    def debt_exact(self, date):
        """Interest-bearing debt at one balance-sheet date, without operating leases.

        Companies tag debt in several ways, so several constructions are tried and the
        largest is used (the usual error is to miss a part, not to count one twice).
        Returns (value, complete); `complete` is False when only short-term parts were found.
        """
        lt_total = self.at("lt_debt_total", date)
        lt_non = self.at("lt_debt_noncurrent", date)
        lt_cur = self.at("lt_debt_current", date)
        debt_cur = self.at("debt_current", date)
        st = self.at("st_borrowings", date)
        full = []
        combined = self.at("debt_combined", date)
        if combined is not None:
            full.append(combined)
        if lt_total is not None:                     # "LongTermDebt" normally includes the current part
            extra = st if st is not None else (
                (debt_cur - lt_cur) if debt_cur is not None and lt_cur is not None and debt_cur >= lt_cur else None)
            full.append(plus(lt_total, extra))
        if lt_non is not None:
            current = debt_cur if debt_cur is not None else plus(lt_cur, st)
            full.append(plus(lt_non, current))
        notes = self.at_max("notes", date)
        unsecured = self.at("unsecured_debt", date)
        secured = self.at("secured_debt", date)
        if notes is not None or unsecured is not None or secured is not None:
            lines = plus(notes, self.at("credit_line", date), self.at("term_loans", date),
                         self.at("commercial_paper", date))
            full.append(plus(max(lines or 0.0, unsecured or 0.0), secured))
        # finance (capital) leases are borrowings too; add them unless the debt tags used
        # already say they include them
        fin = self.at("finance_lease_total", date)
        if fin is None:
            fin = plus(self.at("finance_lease_noncurrent", date), self.at("finance_lease_current", date))
        inside = any("Lease" in self.tag_at(n, date) for n in ("debt_combined", "lt_debt_total", "lt_debt_noncurrent"))
        if inside:
            fin = None
        if full:
            return plus(max(full), fin), True
        current = debt_cur if debt_cur is not None else plus(lt_cur, st)
        return current, False

    def debt_dates(self):
        if "debt_dates" not in self.cache:
            dates = set()
            for name in ("debt_combined", "lt_debt_total", "lt_debt_noncurrent", "notes", "unsecured_debt",
                         "secured_debt", "debt_current", "lt_debt_current", "st_borrowings"):
                dates.update(self.stock(name) if name != "notes" else
                             [to_date(r[1]) for tag in STOCK["notes"] for r in self.rows(tag, "money") if r[0] is None])
            self.cache["debt_dates"] = sorted(dates)
        return self.cache["debt_dates"]

    def total_debt(self, date, max_age=400):
        """Debt at `date`, or the latest complete figure up to `max_age` days earlier.

        Some companies give the long-term part only once a year (or under their own tag
        in quarterly reports); a slightly old complete figure is better than a part.
        Returns (value, as_of_date) - (None, None) when nothing is known.
        """
        k = ("debt", date, max_age)
        if k in self.cache:
            return self.cache[k]
        value, complete = self.debt_exact(date)
        out = (value, date) if complete else None
        if out is None:
            for d in reversed(self.debt_dates()):
                if d >= date:
                    continue
                if (date - d).days > max_age:
                    break
                v, ok = self.debt_exact(d)
                if ok:
                    out = (v, d)
                    break
            if out is None:
                # no long-term borrowings reported anywhere near: the short-term part is all there is
                out = (value, date) if value is not None else (None, None)
        self.cache[k] = out
        return out

    def lease_liabilities(self, date):
        """Operating lease liabilities (current plus non-current) at a date."""
        total = self.at("lease_total", date)
        if total is not None:
            return total
        return plus(self.at("lease_noncurrent", date), self.at("lease_current", date))

    def liquidity(self, date):
        """Cash plus short-term investments."""
        both = self.at("cash_and_sti", date)
        own = plus(self.at("cash", date), self.at_max("st_investments", date))
        if both is None:
            return own
        return both if own is None else max(both, own)

    def equity_all(self, date):
        total = self.at("equity_total", date)
        if total is not None:
            return total
        return plus(self.at("equity", date), self.at("minority", date))

    def liabilities(self, date):
        v = self.at("total_liabilities", date)
        if v is not None:
            return v
        both, eq = self.at("liabilities_and_equity", date), self.equity_all(date)
        if both is None:
            both = self.at("total_assets", date)
        return None if both is None or eq is None else both - eq


# --------------------------------------------------------------------------
# Ratios
# --------------------------------------------------------------------------
def period_boundaries(facts):
    """Dates on which the reporting periods of the filings end (ISO strings).  The quote source
    moves period ends to the month end; its periods are put back on these dates before they
    are joined to the filings (normalize.statement_facts).

    A date counts when at least two periods of the main lines end on it, or at least three
    start the day after it (that is how the end of a period shows whose own report is missing
    from the data).  A single stray date - a filing that states one figure for June to May
    instead of the 52 weeks - is not a period end of the company."""
    co = Company(facts)
    ends, starts = {}, {}
    for n in ("net_income", "revenue", "cfo", "pretax_income"):
        for (s, e) in co.sec_periods(n):
            if length(s, e) <= YEAR_HI:
                ends[e] = ends.get(e, 0) + 1
                starts[s - DAY] = starts.get(s - DAY, 0) + 1
    out = {d for d, n in ends.items() if n >= 2} | {d for d, n in starts.items() if n >= 3}
    return sorted(d.isoformat() for d in out)


def growth(new, old):
    if new is None or old is None or old <= 0:
        return None
    return new / old - 1.0


def cagr(new, old, years):
    if new is None or old is None or old <= 0 or new <= 0 or years <= 0:
        return None
    return (new / old) ** (1.0 / years) - 1.0


def median(vals):
    v = sorted(x for x in vals if x is not None)
    if not v:
        return None
    m = len(v) // 2
    return v[m] if len(v) % 2 else (v[m - 1] + v[m]) / 2.0


def stdev(vals):
    v = [x for x in vals if x is not None]
    if len(v) < 3:
        return None
    mu = sum(v) / len(v)
    return math.sqrt(sum((x - mu) ** 2 for x in v) / len(v))


ANNUAL_ITEMS = ("revenue", "cogs", "gross_profit", "operating_income", "da", "interest_expense",
                "pretax_income", "tax", "net_income", "sbc", "cfo", "capex", "buybacks", "dividends",
                "stock_issued", "rnd", "sga", "provisions")
BALANCE_ITEMS = ("receivables", "inventory", "current_assets", "total_assets", "ppe", "goodwill",
                 "intangibles", "payables", "current_liabilities", "equity", "retained_earnings",
                 "deposits", "loans", "deferred_revenue")


def year_snapshot(co, fy_end):
    """Standardised figures for one completed fiscal year."""
    s = {"fy_end": fy_end.isoformat()}
    for name in ANNUAL_ITEMS:
        s[name] = co.flow(name).annual().get(fy_end)
    s["eps_diluted"] = co.flow("eps_diluted").annual().get(fy_end)
    s["shares_diluted"] = co.flow("shares_diluted").annual().get(fy_end)
    if s["gross_profit"] is None and s["revenue"] is not None and s["cogs"] is not None:
        s["gross_profit"] = s["revenue"] - s["cogs"]
    for name in BALANCE_ITEMS:
        s[name] = co.at(name, fy_end)
    s["total_liabilities"] = co.liabilities(fy_end)
    s["debt"], _ = co.total_debt(fy_end)
    s["cash"] = co.liquidity(fy_end)
    s["equity_all"] = co.equity_all(fy_end)
    due = co.at("debt_current", fy_end)
    s["current_debt"] = due if due is not None else plus(co.at("lt_debt_current", fy_end), co.at("st_borrowings", fy_end))
    s["capital"] = capital_employed(s["total_assets"], s["cash"], s["current_liabilities"], s["current_debt"])
    s["capital_fin"] = capital_financing(s["debt"], s["equity_all"], s["cash"])
    s["fcf"] = None if s["cfo"] is None else s["cfo"] - (s["capex"] or 0.0)
    s["ebit"] = ebit_of(s["operating_income"], s["pretax_income"], s["interest_expense"], s["net_income"], s["tax"])
    s["ebitda"] = None if s["ebit"] is None else s["ebit"] + (s["da"] or 0.0)
    return s


def ebit_of(operating_income, pretax, interest, net_income=None, tax=None):
    """Operating profit; when a company does not tag it, pre-tax profit plus interest
    (pre-tax profit itself falls back to net income plus tax)."""
    if operating_income is not None:
        return operating_income
    if pretax is None and net_income is not None:
        pretax = net_income + (tax or 0.0)
    if pretax is not None:
        return pretax + (interest or 0.0)
    return None


def capital_employed(total_assets, cash, current_liabilities, current_debt):
    """Invested capital, operating approach: assets less cash less non-interest-bearing
    current liabilities.  It does not depend on how long-term debt happens to be tagged."""
    if total_assets is None or current_liabilities is None:
        return None
    return total_assets - (cash or 0.0) - (current_liabilities - (current_debt or 0.0))


def capital_financing(debt, equity_all, cash):
    """Invested capital, financing approach (for balance sheets without a current /
    non-current split): debt plus equity less cash."""
    if equity_all is None or debt is None:
        return None
    return debt + equity_all - (cash or 0.0)


def tax_rate(tax, pretax):
    r = safe_div(tax, pretax)
    if r is None or pretax is None or pretax <= 0:
        return 0.21
    return clamp(r, 0.0, 0.35)


def invested_capital(debt, equity_all, cash):
    if equity_all is None:
        return None
    return (debt or 0.0) + equity_all - (cash or 0.0)


def roic_value(ebit, tax, pretax, ic_now, ic_prev):
    """After-tax operating profit over average invested capital."""
    if ebit is None:
        return None
    ic = avg(ic_now, ic_prev)
    if ic is None or ic <= 0:
        return None
    return ebit * (1.0 - tax_rate(tax, pretax)) / ic


def piotroski(cur, prev):
    """Nine-point F-score from two consecutive annual snapshots.  Returns (score, tests used)."""
    tests = []
    ta, ta_prev = cur["total_assets"], prev["total_assets"]
    roa = safe_div(cur["net_income"], ta)
    roa_prev = safe_div(prev["net_income"], ta_prev)
    tests.append(None if roa is None else roa > 0)
    tests.append(None if cur["cfo"] is None else cur["cfo"] > 0)
    tests.append(None if roa is None or roa_prev is None else roa > roa_prev)
    tests.append(None if cur["cfo"] is None or cur["net_income"] is None else cur["cfo"] > cur["net_income"])
    lev, lev_prev = safe_div(cur["debt"], ta), safe_div(prev["debt"], ta_prev)
    tests.append(None if lev is None or lev_prev is None else lev <= lev_prev)
    cr = safe_div(cur["current_assets"], cur["current_liabilities"])
    cr_prev = safe_div(prev["current_assets"], prev["current_liabilities"])
    tests.append(None if cr is None or cr_prev is None else cr > cr_prev)
    sh, sh_prev = cur["shares_diluted"], prev["shares_diluted"]
    tests.append(None if sh is None or sh_prev is None else sh <= sh_prev * 1.005)
    gm, gm_prev = safe_div(cur["gross_profit"], cur["revenue"]), safe_div(prev["gross_profit"], prev["revenue"])
    tests.append(None if gm is None or gm_prev is None else gm > gm_prev)
    at_, at_prev = safe_div(cur["revenue"], ta), safe_div(prev["revenue"], ta_prev)
    tests.append(None if at_ is None or at_prev is None else at_ > at_prev)
    used = [t for t in tests if t is not None]
    if len(used) < 6:
        return None, len(used)
    # scale to nine points when a test (often current ratio or gross margin) is not available
    return round(sum(1 for t in used if t) * 9.0 / len(used), 1), len(used)


def beneish(cur, prev):
    """Beneish M-score (eight variables).  Above -1.78 suggests possible earnings management."""
    try:
        dsri = (cur["receivables"] / cur["revenue"]) / (prev["receivables"] / prev["revenue"])
        gmi = (prev["gross_profit"] / prev["revenue"]) / (cur["gross_profit"] / cur["revenue"])
        soft = lambda s: 1.0 - ((s["current_assets"] + s["ppe"]) / s["total_assets"])      # noqa: E731
        aqi = soft(cur) / soft(prev) if soft(prev) > 0 else 1.0
        sgi = cur["revenue"] / prev["revenue"]
        dep = lambda s: s["da"] / (s["da"] + s["ppe"])                                     # noqa: E731
        depi = dep(prev) / dep(cur)
        sgai = ((cur["sga"] / cur["revenue"]) / (prev["sga"] / prev["revenue"])
                if cur.get("sga") and prev.get("sga") else 1.0)
        lev = lambda s: s["total_liabilities"] / s["total_assets"]                         # noqa: E731
        lvgi = lev(cur) / lev(prev)
        tata = (cur["net_income"] - cur["cfo"]) / cur["total_assets"]
    except (TypeError, ZeroDivisionError):
        return None
    m = (-4.84 + 0.92 * dsri + 0.528 * gmi + 0.404 * aqi + 0.892 * sgi + 0.115 * depi
         - 0.172 * sgai + 4.679 * tata - 0.327 * lvgi)
    return round(m, 2)


def altman(s, market_cap):
    """Altman Z-score for non-financial companies."""
    try:
        ta = s["total_assets"]
        wc = s["current_assets"] - s["current_liabilities"]
        z = (1.2 * wc / ta + 1.4 * s["retained_earnings"] / ta + 3.3 * s["operating_income"] / ta
             + 0.6 * market_cap / s["total_liabilities"] + 1.0 * s["revenue"] / ta)
    except (TypeError, ZeroDivisionError):
        return None
    return round(z, 2)


TTM_ITEMS = ("revenue", "cogs", "gross_profit", "operating_income", "da", "interest_expense",
             "pretax_income", "tax", "net_income", "sbc", "cfo", "capex", "buybacks", "dividends",
             "stock_issued", "rnd", "sga", "provisions")


def ttm_block(co, end):
    """Trailing-twelve-month figures at a period end."""
    t = {name: co.flow(name).ttm(end) for name in TTM_ITEMS}
    if t["gross_profit"] is None and t["revenue"] is not None and t["cogs"] is not None:
        t["gross_profit"] = t["revenue"] - t["cogs"]
    t["fcf"] = None if t["cfo"] is None else t["cfo"] - (t["capex"] or 0.0)
    t["ebit"] = ebit_of(t["operating_income"], t["pretax_income"], t["interest_expense"], t["net_income"], t["tax"])
    t["ebit_estimated"] = t["operating_income"] is None and t["ebit"] is not None
    t["ebitda"] = None if t["ebit"] is None else t["ebit"] + (t["da"] or 0.0)
    t["eps"] = co.flow("eps_diluted").ttm(end)
    return t


def balance_block(co, end):
    b = {name: co.at(name, end) for name in BALANCE_ITEMS}
    b["total_liabilities"] = co.liabilities(end)
    b["debt"], as_of = co.total_debt(end)
    b["debt_as_of"] = None if as_of is None else as_of.isoformat()
    b["cash"] = co.liquidity(end)
    b["equity_all"] = co.equity_all(end)
    b["minority"] = co.at("minority", end)
    b["preferred"] = co.at("preferred", end)
    due = co.at("debt_current", end)
    b["debt_due_1y"] = due if due is not None else plus(co.at("lt_debt_current", end), co.at("st_borrowings", end))
    b["net_debt"] = None if b["debt"] is None and b["cash"] is None else (b["debt"] or 0.0) - (b["cash"] or 0.0)
    b["capital"] = capital_employed(b["total_assets"], b["cash"], b["current_liabilities"], b["debt_due_1y"])
    b["capital_fin"] = capital_financing(b["debt"], b["equity_all"], b["cash"])
    b["lease_liabilities"] = co.lease_liabilities(end)
    return b


def diluted_shares(co, end):
    """Weighted diluted shares of the latest quarter (else of the latest longer period)."""
    return diluted_shares_filed(co, end)[0]


def diluted_shares_filed(co, end):
    """(shares, date of the filing the figure comes from) - the filing date tells on which
    share basis the figure is stated when the company has split its stock since."""
    f = co.flow("shares_diluted")
    v, start = f.quarter(end)
    if v is not None:
        return v, f.refiled.get((start, end), "")
    for e in reversed([x for x in f.ends if x <= end][-6:]):
        for s, x in f.by_end[e]:
            return x, f.refiled.get((s, e), "")
    return None, ""


def analyze(facts, price=None, shares_hint=None, today=None, overlay=None, splits=None):
    """All fundamental figures for one company.

    facts        compact EDGAR facts for the company
    price        latest share price (for market value based ratios); may be None
    shares_hint  share count from the quote source (used for market value when given)
    overlay      optional current figures from the quote source, used in preference to the
                 XBRL balance sheet where tags vary too much between companies:
                 {"market_cap", "enterprise_value", "total_debt", "total_cash"}
    splits       [(date, ratio)] stock splits; EPS and share counts are put on today's basis
    Returns a dict; values that cannot be computed are None.
    """
    overlay = overlay or {}
    co = Company(facts, splits=splits)
    fys = co.fiscal_years()
    out = {"currency": co.currency, "fiscal_year_ends": [e.isoformat() for e in fys[-12:]]}
    end = co.latest_end()
    if end is None or len(fys) < 2:
        out["error"] = "fewer than two fiscal years of data"
        return out
    today = today or dt.date.today()
    out["latest_period_end"] = end.isoformat()
    out["latest_is_fiscal_year_end"] = end in fys
    out["data_age_days"] = (today - end).days
    f_ni = co.flow("net_income")
    known = [f_ni.filed.get(k) for k in f_ni.direct if k[1] == end]
    out["latest_filed"] = min([k for k in known if k], default=None)
    # where the newest period comes from ("quote" = supplemented, see normalize.statement_facts)
    newest = [co.flow(n).tag.get(k, "") for n in ("net_income", "revenue") for k in co.flow(n).direct if k[1] == end]
    out["latest_source"] = "quote" if newest and all(t.startswith("yq:") for t in newest) else "sec"
    # an earlier report missing from the filings data and taken from the quote source instead
    # trailing figures that exist only thanks to the quote source's statements: a report missing
    # in the middle of the filings data (the item is there in other recent periods), or a line
    # the company states under a tag of its own (no recent period in the filings data at all)
    recent = co.sec_periods_recent(end)
    patched = [n for n in ("net_income", "revenue", "cfo") if co.filled(n, end)]
    out["gap_filled"] = out["latest_source"] == "sec" and any(n in recent for n in patched)
    out["capex_source"] = "quote" if co.filled("capex", end) else "sec"

    # ---- annual history
    snaps = [year_snapshot(co, e) for e in fys[-11:]]
    snaps = [s for s in snaps if s["net_income"] is not None or s["revenue"] is not None]
    out["years"] = len(snaps)
    if len(snaps) < 2:
        out["error"] = "fewer than two usable fiscal years"
        return out
    last_fy, prev_fy = snaps[-1], snaps[-2]

    # ---- trailing twelve months, now and one year earlier
    t = ttm_block(co, end)
    out["revenue_source"] = "sec" if not getattr(co, "revenue_rebuilt", 0) else "sec, rebuilt from other lines"
    quoted = overlay.get("revenue_ttm")
    if quoted and (t["revenue"] is None or 0 <= t["revenue"] < float(quoted) / 3.0):
        # no revenue in the filings data, or a figure under a third of what the quote source
        # shows: a tagged component (fee income of a landlord, say) instead of the total
        t["revenue"] = float(quoted)
        out["revenue_source"] = "quote"
    elif "revenue" in patched and "revenue" not in recent:
        out["revenue_source"] = "quote"              # no revenue tag at all: the source's own quarters
    out["ttm"] = t
    prior_end = co.year_ago("net_income", end) or co.year_ago("revenue", end) or co.year_ago("cfo", end)
    if prior_end is not None:
        tp = ttm_block(co, prior_end)
    else:
        tp = {}
    out["ttm_year_ago"] = {k: tp.get(k) for k in ("revenue", "operating_income", "net_income", "eps", "cfo", "fcf")}

    # ---- balance sheet at the latest period
    b = balance_block(co, end)
    out["balance"] = b

    # ---- share count
    sh_date, shares = co.latest_stock("shares_out")
    diluted = diluted_shares(co, end)
    if shares is None or (sh_date is not None and (end - sh_date).days > 200):
        shares, sh_date = diluted, end
    out["shares_reported"] = shares
    out["shares_as_of"] = None if sh_date is None else sh_date.isoformat()
    out["shares_diluted"] = diluted
    if shares_hint:
        shares = shares_hint
    out["shares"] = shares

    # ---- profitability and returns
    m = {}
    m["gross_margin"] = safe_div(t["gross_profit"], t["revenue"])
    m["operating_margin"] = safe_div(t["ebit"], t["revenue"])
    m["net_margin"] = safe_div(t["net_income"], t["revenue"])
    m["fcf_margin"] = safe_div(t["fcf"], t["revenue"])
    m["sbc_to_revenue"] = safe_div(t["sbc"], t["revenue"])
    m["fcf_after_sbc_margin"] = safe_div(None if t["fcf"] is None else t["fcf"] - (t["sbc"] or 0.0), t["revenue"])
    m["fcf_conversion"] = safe_div(t["fcf"], t["net_income"]) if (t["net_income"] or 0) > 0 else None
    m["cfo_to_net_income"] = safe_div(t["cfo"], t["net_income"]) if (t["net_income"] or 0) > 0 else None
    year_ago = end - dt.timedelta(days=364)
    cap = "capital" if b["capital"] is not None else "capital_fin"
    m["capital_basis"] = "operating" if cap == "capital" else "financing"
    ic_now = b[cap]
    ic_prev = balance_block(co, co.year_ago("net_income", end) or year_ago)[cap]
    if t["tax"] is not None and t["pretax_income"] is not None:
        tax_now, pretax_now = t["tax"], t["pretax_income"]
    else:                                           # no interim tax data: use the last full year
        tax_now, pretax_now = last_fy["tax"], last_fy["pretax_income"]
    m["tax_rate_used"] = tax_rate(tax_now, pretax_now)
    m["roic"] = roic_value(t["ebit"], tax_now, pretax_now, ic_now, ic_prev)
    m["ebit_margin"] = safe_div(t["ebit"], t["revenue"])
    eq_avg = avg(b["equity"], co.at("equity", year_ago))
    m["roe"] = safe_div(t["net_income"], eq_avg) if eq_avg and eq_avg > 0 else None
    ta_avg = avg(b["total_assets"], co.at("total_assets", year_ago))
    m["roa"] = safe_div(t["net_income"], ta_avg)
    m["gross_profit_to_assets"] = safe_div(t["gross_profit"], ta_avg)
    m["accruals_ratio"] = safe_div(None if t["net_income"] is None or t["cfo"] is None
                                   else t["net_income"] - t["cfo"], ta_avg)
    m["asset_turnover"] = safe_div(t["revenue"], ta_avg)

    # history of annual ratios (for stability and "own normal" comparisons)
    roic_hist, roe_hist, om_hist, gm_hist, fcfm_hist = [], [], [], [], []
    for i, s in enumerate(snaps):
        om_hist.append(safe_div(s["ebit"], s["revenue"]))
        gm_hist.append(safe_div(s["gross_profit"], s["revenue"]))
        fcfm_hist.append(safe_div(s["fcf"], s["revenue"]))
        if i == 0:
            roic_hist.append(None)
            roe_hist.append(None)
            continue
        p = snaps[i - 1]
        roic_hist.append(roic_value(s["ebit"], s["tax"], s["pretax_income"], s[cap], p[cap]))
        e_avg = avg(s["equity"], p["equity"])
        roe_hist.append(safe_div(s["net_income"], e_avg) if e_avg and e_avg > 0 else None)
    rnd = lambda xs: [None if v is None else round(v, 4) for v in xs[-10:]]                 # noqa: E731
    m["roic_5y_median"] = median(roic_hist[-5:])
    m["roic_history"] = rnd(roic_hist)
    m["roe_5y_median"] = median(roe_hist[-5:])
    m["roe_history"] = rnd(roe_hist)
    m["operating_margin_5y_median"] = median(om_hist[-5:])
    m["operating_margin_5y_stdev"] = stdev(om_hist[-5:])
    m["operating_margin_history"] = rnd(om_hist)
    m["gross_margin_5y_median"] = median(gm_hist[-5:])
    m["gross_margin_history"] = rnd(gm_hist)
    m["fcf_margin_5y_median"] = median(fcfm_hist[-5:])
    fcf5 = [s["fcf"] for s in snaps[-5:]]
    m["fcf_positive_years_5"] = sum(1 for v in fcf5 if v is not None and v > 0)
    m["fcf_years_available_5"] = sum(1 for v in fcf5 if v is not None)
    ni5 = [s["net_income"] for s in snaps[-5:]]
    m["profit_positive_years_5"] = sum(1 for v in ni5 if v is not None and v > 0)
    m["profit_years_available_5"] = sum(1 for v in ni5 if v is not None)
    out["profitability"] = m

    # ---- balance sheet strength
    h = {}
    pos_ebitda = t["ebitda"] is not None and t["ebitda"] > 0
    # current debt and cash: the quote source's standardised totals when available
    # (its debt figure includes lease obligations, so operating leases are taken out again)
    if overlay.get("total_debt") is not None:
        debt_now = max(0.0, overlay["total_debt"] - (b["lease_liabilities"] or 0.0))
        h["debt_source"] = "quote"
        # does the filing-based figure agree?  (decides whether its history can be trusted)
        base = (overlay.get("market_cap") or 0.0) + debt_now
        gap = abs((b["debt"] or 0.0) - debt_now)
        h["xbrl_debt_gap_to_ev"] = safe_div(gap, base)
        h["xbrl_debt_agrees"] = base > 0 and gap / base <= 0.05
    else:
        debt_now, h["debt_source"] = b["debt"], "xbrl"
        # sanity check against the interest bill: debt far below interest / 12% is incomplete
        implied = None if not t["interest_expense"] else t["interest_expense"] / 0.12
        h["xbrl_debt_agrees"] = None if b["debt"] is None else not (implied and b["debt"] < implied)
    cash_now = overlay["total_cash"] if overlay.get("total_cash") is not None else b["cash"]
    h["debt"], h["cash"] = debt_now, cash_now
    h["net_debt"] = None if debt_now is None and cash_now is None else (debt_now or 0.0) - (cash_now or 0.0)
    h["net_debt_to_ebitda"] = safe_div(h["net_debt"], t["ebitda"]) if pos_ebitda and debt_now is not None else None
    h["debt_to_ebitda"] = safe_div(debt_now, t["ebitda"]) if pos_ebitda else None
    if t["interest_expense"] and t["interest_expense"] > 0 and t["ebit"] is not None:
        h["interest_coverage"] = t["ebit"] / t["interest_expense"]
    else:
        h["interest_coverage"] = None
    h["has_interest_data"] = t["interest_expense"] is not None
    h["current_ratio"] = safe_div(b["current_assets"], b["current_liabilities"])
    h["debt_to_equity"] = safe_div(debt_now, b["equity_all"]) if (b["equity_all"] or 0) > 0 else None
    h["equity_to_assets"] = safe_div(b["equity_all"], b["total_assets"])
    h["debt_due_1y_to_cash"] = safe_div(b["debt_due_1y"], cash_now)
    h["goodwill_to_assets"] = safe_div(plus(b["goodwill"], b["intangibles"]), b["total_assets"])
    h["net_cash"] = None if h["net_debt"] is None else h["net_debt"] < 0
    out["health"] = h

    # ---- growth
    g = {}
    rev = [s["revenue"] for s in snaps]
    eps = [s["eps_diluted"] for s in snaps]
    g["revenue_cagr_3y"] = cagr(rev[-1], rev[-4], 3) if len(rev) >= 4 else None
    g["revenue_cagr_5y"] = cagr(rev[-1], rev[-6], 5) if len(rev) >= 6 else None
    g["eps_cagr_3y"] = cagr(eps[-1], eps[-4], 3) if len(eps) >= 4 else None
    g["eps_cagr_5y"] = cagr(eps[-1], eps[-6], 5) if len(eps) >= 6 else None
    yoy = [growth(rev[i], rev[i - 1]) for i in range(1, len(rev))]
    g["revenue_growth_years_positive_5"] = sum(1 for v in yoy[-5:] if v is not None and v > 0)
    g["revenue_growth_stdev_5y"] = stdev(yoy[-5:])

    def quarter_yoy(name, back=0):
        """Year-on-year growth of the latest single quarter (back=1: the quarter before it)."""
        f = co.flow(name)
        e = end
        for _ in range(back):
            _, start = f.quarter(e)
            if start is None:
                return None
            e = start - DAY
        cur, _ = f.quarter(e)
        old, _ = f.quarter(e - dt.timedelta(days=364), 12)
        return growth(cur, old)

    g["revenue_yoy_latest_q"] = quarter_yoy("revenue")
    g["revenue_yoy_prior_q"] = quarter_yoy("revenue", 1)
    g["revenue_acceleration"] = (None if g["revenue_yoy_latest_q"] is None or g["revenue_yoy_prior_q"] is None
                                 else g["revenue_yoy_latest_q"] - g["revenue_yoy_prior_q"])
    g["eps_yoy_latest_q"] = quarter_yoy("eps_diluted")
    g["operating_income_yoy_latest_q"] = quarter_yoy("operating_income")
    g["net_income_yoy_latest_q"] = quarter_yoy("net_income")
    g["revenue_ttm_yoy"] = growth(t["revenue"], tp.get("revenue"))
    g["eps_ttm_yoy"] = growth(t["eps"], tp.get("eps"))
    g["net_income_ttm_yoy"] = growth(t["net_income"], tp.get("net_income"))
    g["fcf_ttm_yoy"] = growth(t["fcf"], tp.get("fcf"))
    om_prior = safe_div(tp.get("operating_income"), tp.get("revenue"))
    g["operating_margin_change_1y"] = (None if m["operating_margin"] is None or om_prior is None
                                       else m["operating_margin"] - om_prior)
    sh_hist = [s["shares_diluted"] for s in snaps]
    g["share_count_change_1y"] = growth(diluted, sh_hist[-1]) if end not in fys else (
        growth(sh_hist[-1], sh_hist[-2]) if len(sh_hist) >= 2 else None)
    g["share_count_cagr_3y"] = cagr(sh_hist[-1], sh_hist[-4], 3) if len(sh_hist) >= 4 else None
    out["growth"] = g

    # ---- quality checks
    q = {}
    q["piotroski_f"], q["piotroski_tests"] = piotroski(last_fy, prev_fy)
    q["beneish_m"] = beneish(last_fy, prev_fy)
    dso = lambda s: safe_div(s["receivables"], s["revenue"])                               # noqa: E731
    q["dso_change"] = (None if dso(last_fy) is None or dso(prev_fy) is None
                       else (dso(last_fy) - dso(prev_fy)) * 365.0)
    dio = lambda s: safe_div(s["inventory"], s["cogs"])                                    # noqa: E731
    q["inventory_days_change"] = (None if dio(last_fy) is None or dio(prev_fy) is None
                                  else (dio(last_fy) - dio(prev_fy)) * 365.0)
    out["quality"] = q

    # ---- market value based figures
    bv = dict(b)
    bv["debt"], bv["cash"] = h["debt"], h["cash"]
    out["valuation"] = valuation_block(price, shares, t, bv, overlay)
    if out["valuation"].get("market_cap") is not None:
        z = dict(last_fy)
        z["operating_income"] = t["ebit"] if t["ebit"] is not None else last_fy["ebit"]
        z["revenue"] = t["revenue"] if t["revenue"] is not None else last_fy["revenue"]
        for k in ("total_assets", "total_liabilities", "current_assets", "current_liabilities", "retained_earnings"):
            z[k] = b[k] if b[k] is not None else last_fy[k]
        q["altman_z"] = altman(z, out["valuation"]["market_cap"])
    else:
        q["altman_z"] = None

    # ---- compact history for the page
    out["annual"] = [{k: s.get(k) for k in ("fy_end", "revenue", "operating_income", "net_income",
                                            "eps_diluted", "cfo", "fcf", "debt", "cash", "shares_diluted")}
                     for s in snaps[-10:]]
    out["coverage"] = {k: t[k] is not None for k in ("revenue", "ebit", "net_income", "cfo")}
    out["coverage"].update({"debt": b["debt"] is not None, "cash": b["cash"] is not None,
                            "equity": b["equity_all"] is not None, "shares": shares is not None})
    out["restatement_gap"] = co.restatement_gap(end)
    if co.supplement:                            # which lines the quote source could supply
        out["supplement"] = dict(co.supplement)
    if any(co.units_fixed.values()):                 # periods with share counts / EPS in a wrong unit
        out["unit_fixes"] = {k: v for k, v in co.units_fixed.items() if v}
    return out


def valuation_block(price, shares, t, b, overlay=None):
    """Market-value ratios from a price, a share count, TTM figures and a balance sheet."""
    overlay = overlay or {}
    v = {"price": price, "market_cap": None}
    mc = overlay.get("market_cap")
    if mc is None and price is not None and shares is not None:
        mc = price * shares
    if mc is None:
        return v
    v["market_cap"] = mc
    ev = mc + (b.get("debt") or 0.0) - (b.get("cash") or 0.0) + (b.get("minority") or 0.0) + (b.get("preferred") or 0.0)
    v["enterprise_value"] = ev
    pos = lambda x: x if x is not None and x > 0 else None                                 # noqa: E731
    # market value over total profit (not price over EPS): stays right across share splits
    v["pe_ttm"] = safe_div(mc, pos(t.get("net_income"))) or safe_div(price, pos(t.get("eps")))
    v["earnings_yield"] = safe_div(t.get("net_income"), mc)
    ffo = None if t.get("net_income") is None or t.get("da") is None else t["net_income"] + t["da"]
    v["p_ffo"] = safe_div(mc, pos(ffo))
    v["p_fcf"] = safe_div(mc, pos(t.get("fcf")))
    v["fcf_yield"] = safe_div(t.get("fcf"), mc)
    v["fcf_yield_ev"] = safe_div(t.get("fcf"), ev) if ev > 0 else None
    v["ev_ebit"] = safe_div(ev, pos(t.get("ebit"))) if ev > 0 else None
    v["ebit_yield_ev"] = safe_div(t.get("ebit"), ev) if ev > 0 else None
    v["ev_ebitda"] = safe_div(ev, pos(t.get("ebitda"))) if ev > 0 else None
    v["ev_sales"] = safe_div(ev, pos(t.get("revenue"))) if ev > 0 else None
    v["p_sales"] = safe_div(mc, pos(t.get("revenue")))
    v["p_book"] = safe_div(mc, pos(b.get("equity")))
    tangible = None if b.get("equity") is None else b["equity"] - (b.get("goodwill") or 0.0) - (b.get("intangibles") or 0.0)
    v["p_tangible_book"] = safe_div(mc, pos(tangible))
    net_buyback = None if t.get("buybacks") is None else t["buybacks"] - (t.get("stock_issued") or 0.0)
    v["buyback_yield"] = safe_div(net_buyback, mc)
    v["dividend_yield"] = safe_div(t.get("dividends"), mc)
    v["dividend_yield_after_30pct_tax"] = None if v["dividend_yield"] is None else v["dividend_yield"] * 0.7
    v["shareholder_yield_net"] = plus(v["buyback_yield"], v["dividend_yield_after_30pct_tax"])
    v["payout_to_fcf"] = safe_div(plus(t.get("dividends"), t.get("buybacks")), pos(t.get("fcf")))
    return v


# --------------------------------------------------------------------------
# Valuation history (what the market paid for this company in the past)
# --------------------------------------------------------------------------
HIST_MULTIPLES = (("pe", "pe_ttm"), ("ev_ebit", "ev_ebit"), ("p_fcf", "p_fcf"), ("ev_sales", "ev_sales"),
                  ("p_book", "p_book"), ("ev_ebitda", "ev_ebitda"), ("p_ffo", "p_ffo"), ("p_sales", "p_sales"))


def valuation_history(facts, month_prices, splits=None, years=10, price_now=None):
    """Month-end valuation multiples using only figures that were public at the time.

    month_prices  list of (date, split-adjusted close), ascending
    splits        list of (date, ratio), e.g. (2024-06-10, 10.0) for a 10-for-1 split
    price_now     latest price; adds "now" (today's multiples on the same basis as the
                  history) and "stats" (where today sits in the company's own history)
    Returns {"series": {"pe": [(date, v)...], ...}, "now": {...}, "stats": {...}}
    """
    co = Company(facts, splits=splits)             # share counts restated to today's basis
    f_ni = co.flow("net_income")
    known = {}                                       # period end -> date it became public
    for (s, e) in f_ni.direct:
        filed = f_ni.filed.get((s, e))
        if filed and length(s, e) <= YEAR_HI:
            d = to_date(filed)
            if e not in known or d < known[e]:
                known[e] = d
    ends = sorted(known)
    out = {"series": {name: [] for name, _ in HIST_MULTIPLES}, "now": {}, "stats": {}}
    if not ends or not month_prices:
        return out
    cache = {}

    def figures(end):
        if end not in cache:
            cache[end] = (ttm_block(co, end), balance_block(co, end), diluted_shares(co, end))
        return cache[end]

    first = month_prices[-1][0] - dt.timedelta(days=int(365.25 * years))
    for date, price in month_prices:
        if price is None or date < first:
            continue
        usable = [e for e in ends if known[e] <= date and (date - e).days <= 270]
        if not usable:
            continue
        t, b, sh = figures(usable[-1])
        if sh is None or sh <= 0:
            continue
        v = valuation_block(price, sh, t, b)
        for name, k in HIST_MULTIPLES:
            if v.get(k) is not None and 0 < v[k] < 500:
                out["series"][name].append((date.isoformat(), round(v[k], 3)))
    if price_now is not None:
        t, b, sh = figures(ends[-1])
        if sh:
            v = valuation_block(price_now, sh, t, b)
            for name, k in HIST_MULTIPLES:
                cur = v.get(k)
                out["now"][name] = None if cur is None or cur <= 0 else round(cur, 3)
                vals = sorted(x for _, x in out["series"][name])
                if len(vals) < 12:
                    continue
                st = {"n": len(vals), "median": vals[len(vals) // 2], "p25": vals[len(vals) // 4],
                      "p75": vals[(3 * len(vals)) // 4], "min": vals[0], "max": vals[-1]}
                # a multiple that cannot be computed today (losses) counts as "most expensive"
                st["pct"] = 1.0 if cur is None or cur <= 0 else round(sum(1 for x in vals if x <= cur) / float(len(vals)), 3)
                out["stats"][name] = st
    return out


def percentile_rank(series, value):
    """Share of past observations at or below `value` (0 = cheapest in the sample)."""
    vals = [v for _, v in series if v is not None]
    if value is None or len(vals) < 12:
        return None
    return sum(1 for v in vals if v <= value) / float(len(vals))
