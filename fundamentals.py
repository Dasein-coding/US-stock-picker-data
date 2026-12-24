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
    that has a value for a given period wins, period by period.  Three
    lines are read with more care, because companies state them under tags
    of different coverage: revenue (Company.revenue_tags), depreciation and
    amortisation (Company.da_rows, da_total) and interest expense
    (Company.interest_rows)
  * single quarters and trailing twelve months are built by chaining
    reported periods end to end (and differences of year-to-date figures)
  * a number that cannot be derived is None - nothing is guessed
"""

import bisect
import datetime as dt
import math

VERSION = "4.2"                 # the same in every file of one release (checked by run_daily.check_files)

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
    # depreciation and amortisation as one line of the cash flow statement.  Companies that show
    # the two apart (Danaher, Broadcom) have no such line: see "depreciation", "amortization"
    # and da_total().  Among several tags the one with the largest figures is the total
    # (Company.da_rows).
    "da": ["DepreciationDepletionAndAmortization", "DepreciationAndAmortization",
           "DepreciationAmortizationAndAccretionNet", "ifrs-full:DepreciationAndAmortisationExpense"],
    "depreciation": ["Depreciation"],
    "amortization": ["AmortizationOfIntangibleAssets"],
    # the combined tags and the depreciation tag read as one line: for companies that use one
    # in the annual report and the other in the quarterly ones, a trailing year can only be
    # put together across the two
    "da_any": ["DepreciationDepletionAndAmortization", "DepreciationAndAmortization",
               "DepreciationAmortizationAndAccretionNet", "Depreciation",
               "ifrs-full:DepreciationAndAmortisationExpense"],
    "interest_expense": ["InterestExpense", "InterestAndDebtExpense", "InterestExpenseNonoperating",
                         "InterestExpenseDebt", "InterestExpenseOperating", "InterestExpenseBorrowings",
                         "ifrs-full:InterestExpense", "ifrs-full:FinanceCosts",
                         "InterestPaidNet", "InterestPaid"],
    # interest income less interest expense, for companies that state nothing else: a negative
    # figure is a net expense (Company.interest_ttm)
    "interest_net": ["InterestIncomeExpenseNonoperatingNet", "InterestIncomeExpenseNet"],
    "pretax_income": [
        "IncomeLossFromContinuingOperationsBeforeIncomeTaxesExtraordinaryItemsNoncontrollingInterest",
        "IncomeLossFromContinuingOperationsBeforeIncomeTaxesMinorityInterestAndIncomeLossFromEquityMethodInvestments",
        "ifrs-full:ProfitLossBeforeTax"],
    "tax": ["IncomeTaxExpenseBenefit", "ifrs-full:IncomeTaxExpenseContinuingOperations"],
    "net_income": ["NetIncomeLoss", "NetIncomeLossAvailableToCommonStockholdersBasic", "ProfitLoss",
                   "ifrs-full:ProfitLossAttributableToOwnersOfParent", "ifrs-full:ProfitLoss"],
    "sbc": ["ShareBasedCompensation", "AllocatedShareBasedCompensationExpense",
            "ifrs-full:AdjustmentsForSharebasedPayments"],
    "cfo": ["NetCashProvidedByUsedInOperatingActivities",
            "NetCashProvidedByUsedInOperatingActivitiesContinuingOperations",
            "ifrs-full:CashFlowsFromUsedInOperatingActivities"],
    # capital spending on plant and equipment: the first of these tags a company uses, period
    # by period (alternative names for the main line of the cash flow statement).  The two
    # "other ..." tags come last: where a company also has a named line (oil and gas property,
    # say), that one is its capital spending and the "other" line a small addition to it.
    "capex": ["PaymentsToAcquirePropertyPlantAndEquipment", "PaymentsToAcquireProductiveAssets",
              "PaymentsForCapitalImprovements", "PaymentsToAcquireOilAndGasPropertyAndEquipment",
              "PaymentsToExploreAndDevelopOilAndGasProperties", "PaymentsToAcquireMachineryAndEquipment",
              "ifrs-full:PurchaseOfPropertyPlantAndEquipmentClassifiedAsInvestingActivities",
              "PaymentsToAcquireOtherPropertyPlantAndEquipment", "PaymentsToAcquireOtherProductiveAssets"],
    # spending that companies show on lines of their own next to it and that is just as much a
    # cost of staying in business: software written or bought for own use, other intangibles
    # (licences, spectrum).  Added to the line above (see Company.capex_extras).
    "capex_software": ["PaymentsForSoftware"],
    "capex_software_dev": ["PaymentsToDevelopSoftware"],
    "capex_software_buy": ["PaymentsToAcquireSoftware"],
    "capex_intangibles": ["PaymentsToAcquireIntangibleAssets"],
    "buybacks": ["PaymentsForRepurchaseOfCommonStock", "PaymentsForRepurchaseOfEquity"],
    "dividends": ["PaymentsOfDividends", "PaymentsOfDividendsCommonStock", "PaymentsOfOrdinaryDividends",
                  "Dividends", "DividendsCommonStockCash", "DividendsCommonStock"],
    "stock_issued": ["ProceedsFromIssuanceOfCommonStock", "ProceedsFromIssuanceOrSaleOfEquity",
                     "ProceedsFromStockOptionsExercised"],
    "provisions": ["ProvisionForLoanLeaseAndOtherLosses", "ProvisionForLoanAndLeaseLosses",
                   "ProvisionForCreditLosses", "ProvisionForLoanLossesExpensed"],
    # used only to rebuild revenue for companies that do not tag a revenue total
    "total_costs": ["CostsAndExpenses"],
    # claims paid by an insurer.  Read for one purpose: a health insurer that also sells goods
    # (pharmacy) states a cost of goods sold, and revenue less that alone is no gross profit
    "benefits": ["PolicyholderBenefitsAndClaimsIncurredNet"],
    "net_interest_income": ["InterestIncomeExpenseNet", "InterestRevenueExpenseNet"],
    "noninterest_income": ["NoninterestIncome"],
}
PER_SHARE = {
    # the continuing-operations figures come last: they only supply periods the plain tags lack
    # (General Dynamics states its quarters under them and its years under the plain tag;
    # Halliburton the other way round), so that a trailing year can be put together at all
    "eps_diluted": ["EarningsPerShareDiluted", "EarningsPerShareBasic",
                    "ifrs-full:DilutedEarningsLossPerShare", "ifrs-full:BasicEarningsLossPerShare",
                    "IncomeLossFromContinuingOperationsPerDilutedShare",
                    "IncomeLossFromContinuingOperationsPerBasicShare"],
    # dividends per share: for companies whose total dividend payment cannot be read from the
    # cash flow statement tags (Simon Property, Public Storage, BlackRock), see ttm_block
    "dps": ["CommonStockDividendsPerShareCashPaid", "CommonStockDividendsPerShareDeclared"],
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
# revenue tags that by their meaning are a company's total (the others can be one part of it)
REVENUE_TOTALS = ("Revenues", "SalesRevenueNet", "RevenuesNetOfInterestExpense",
                  "RegulatedAndUnregulatedOperatingRevenue", "RealEstateRevenueNet", "ifrs-full:Revenue")
# flows that only ever add up within a year (never negative): for these a year-to-date figure
# can be checked against the periods it contains
POSITIVE = ("revenue", "cogs", "rnd", "sga", "da", "da_any", "depreciation", "amortization", "interest_expense", "sbc",
            "capex", "capex_software", "capex_software_dev", "capex_software_buy", "capex_intangibles",
            "buybacks", "dividends", "total_costs", "benefits")
# a cost that some filers state with a minus sign, and a few with a different sign from one report
# to the next (Disney: plus in the quarterly reports, minus in the annual one).  Read as an amount
# (Company.interest_rows).  Not so stock-based pay: a negative quarter there is a real reversal.
UNSIGNED = ("interest_expense",)
# interest paid in cash: read for interest expense only for periods that no expense tag covers
CASH_INTEREST = ("InterestPaidNet", "InterestPaid")
# cash flow statement lines: when the newest quarter's cash flow statement is not available
# yet, their trailing year is taken as of the quarter before (and reported as such)
CARRIED = ("cfo", "capex", "sbc", "da", "buybacks", "dividends", "stock_issued")
CARRY_DAYS = 200
# dividends from the per-share figures replace the cash flow statement's line only within this
# range of it (the line can hold twice the common dividend where a subsidiary's co-owners are paid)
DPS_BAND = (0.5, 1.5)
# a weighted share count this much older than the period it is wanted for is out of date
STALE_SHARES_DAYS = 400
# receivables below this share of revenue: the M-score's receivables index says nothing
TINY_RECEIVABLES = 0.02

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

    def __init__(self, facts, currency=None, splits=None, anchors=None):
        """splits: [(date, ratio)] stock splits, e.g. (2024-06-10, 10.0).  Per-share figures and
        share counts are then restated to today's share basis: a figure counts as stated on
        the basis of the day it was last filed, so every later split is applied to it.

        anchors: current figures of the quote source, used only to choose between tags that a
        company uses side by side: {"revenue": trailing revenue}."""
        self.facts = facts or {}
        self.currency = currency or self.detect_currency()
        self.cache = {}
        self.anchors = {k: v for k, v in (anchors or {}).items() if v}
        self.repairs = {}                            # line item -> periods a filing states wrongly, put right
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
        """{(start, end): (value, first filed, tag, last filed, form)} from the filings' own tags,
        with periods that a filing states wrongly put right (see repair)."""
        if ("sec", name) not in self.cache:
            tags, kind, _ = self.item(name)
            if name == "revenue":
                tags = self.revenue_tags(tags, kind)
            direct = {}
            if name == "da":
                direct = self.da_rows(tags, kind)
            elif name == "interest_expense":
                direct = self.interest_rows(tags, kind)
            else:
                for tag in tags:
                    self.take_rows(direct, tag, kind)
            if name == "revenue":
                self.whole_revenue(direct, tags, kind)
            if kind != "shares":
                self.repair(name, direct)
            if name == "capex":                      # plus software and other intangibles
                for k, extra in self.capex_extras(direct).items():
                    direct[k] = (direct[k][0] + extra,) + tuple(direct[k][1:])
            self.cache[("sec", name)] = direct
        return self.cache[("sec", name)]

    def da_rows(self, tags, kind):
        """Periods of the combined depreciation-and-amortisation line.

        A company's tags for it can differ in what they cover: McDonald's states the total
        under one tag and a part of it under another.  The tag with the largest figures of the
        last four years is the total: larger on the periods two tags both have, else larger
        per year (a tag that only exists since a merger doubled the figure is not "larger"
        than the one that covers the years before as well).  Another tag fills a period only
        where its level matches (within a quarter of the main tag's on the periods both have)
        or where the period lies before the main tag's first one (an earlier tag for the same
        line).  Negative figures are left out: the net accretion of an insurer is no cost."""
        rows = {}
        for tag in tags:
            got = {}
            self.take_rows(got, tag, kind)
            got = {k: v for k, v in got.items() if v[0] > 0}
            if got:
                rows[tag] = got
        if not rows:
            return {}
        latest = max(k[1] for got in rows.values() for k in got)
        since = latest - dt.timedelta(days=4 * 366)

        def level(got):
            per_year = sorted(v[0] * 365.0 / length(*k) for k, v in got.items() if k[1] >= since and length(*k) >= 80)
            return per_year[len(per_year) // 2] if per_year else 0.0

        def against(tag, other):
            """Median of tag / other on the periods of the last four years that both have
            (None with fewer than two)."""
            r = sorted(v[0] / rows[other][k][0] for k, v in rows[tag].items() if k in rows[other] and k[1] >= since)
            return r[len(r) // 2] if len(r) >= 2 else None

        order = sorted(rows, key=lambda t: (-level(rows[t]), tags.index(t)))
        top = order[0]
        for _ in range(len(order)):                  # until no tag is larger than `top` where both report
            bigger = [t for t in order if t != top and (against(t, top) or 0.0) > 1.0]
            if not bigger:
                break
            top = bigger[0]
        order = [top] + [t for t in order if t != top]
        main = rows[top]
        direct = dict(main)
        first = min(k[1] for k in main)
        for tag in order[1:]:
            ratios = sorted(v[0] / main[k][0] for k, v in rows[tag].items() if k in main)
            alike = bool(ratios) and 0.75 <= ratios[len(ratios) // 2] <= 1.33
            for k, v in rows[tag].items():
                if k not in direct and (alike or k[1] < first):
                    direct[k] = v
        return direct

    def interest_rows(self, tags, kind):
        """Periods of interest expense, read as amounts (some companies tag a cost with a minus
        sign, Disney with a different sign in the annual report than in the quarterly ones).

        Companies state it under several tags, and not all mean the same: Linde's income
        statement shows interest net of interest income, the notes the interest on its debt -
        more than twice as much.  Where two tags give a figure for the same period the larger
        one counts: a coverage ratio is to be measured against all the interest owed.  Interest
        paid in cash (the cash flow statement's supplementary line) stands in only for periods
        that no expense tag covers - often the full year of a company that states the expense
        quarter by quarter under another name."""
        direct = {}
        for group in ([t for t in tags if t not in CASH_INTEREST], [t for t in tags if t in CASH_INTEREST]):
            found = {}
            for tag in group:
                got = {}
                self.take_rows(got, tag, kind)
                for k, v in got.items():
                    v = (abs(v[0]),) + tuple(v[1:])
                    if k not in found or v[0] > found[k][0]:
                        found[k] = v
            for k, v in found.items():
                direct.setdefault(k, v)
        return direct

    def revenue_tags(self, tags, kind):
        """The revenue tags in the order to read them for this company.

        Many companies use two revenue tags side by side - one is the total, the other a part
        of it (revenue from contracts, without lease or other income) or a stray figure from
        a note - and "the first tag that has the period wins" then mixes the two.  So the
        company's main tag is read first: one with periods throughout the last six years (at
        least 70% as many as the best-covered tag; the first such tag in the standard order).
        The other tags only supply periods the main tag lacks (older years under an earlier
        tag).

        Where the quote source's trailing revenue is known it settles doubtful cases: the
        trailing year is worked out with each tag in recent use read first (and in the plain
        standard order), and an order that comes clearly closer to that figure (by more than
        half a percentage point, and within 10% of it) replaces the default.

        Such an order must stand on its first tag, though: that tag's own periods give the
        same trailing year, or it states the same figures as the default tag in the latest
        periods both report (a line that was renamed).  Invitation Homes tags its fee income - a twentieth of
        revenue - under "revenue from contracts" since 2026; chained with the full year 2025 of
        the main tag it came within 0.1% of the quote source's figure by chance, and the year
        before then looked like a quarter of the real one (revenue "up 334%")."""
        rows = {t: [r for r in self.rows(t, kind) if r[0] is not None and r[2] is not None] for t in tags}
        latest = max((r[1] for rs in rows.values() for r in rs), default=None)
        if latest is None:
            return tags
        since = (to_date(latest) - dt.timedelta(days=6 * 366)).isoformat()
        count = {t: sum(1 for r in rs if r[1] >= since) for t, rs in rows.items()}
        best = max(count.values())
        mains = [t for t in tags if count[t] and count[t] >= 0.7 * best]
        if not mains:
            return tags
        orders = [[t] + [x for x in tags if x != t] for t in mains]
        if list(tags) not in orders:
            orders.append(list(tags))
        choice = orders[0]
        anchor = self.anchors.get("revenue")
        if anchor:                                   # a tag in use for a few years only may be the total
            orders += [o for o in ([t] + [x for x in tags if x != t] for t in tags if count[t]) if o not in orders]
        if anchor and len(orders) > 1:
            def trailing(order):
                own = {}
                for t in order:
                    self.take_rows(own, t, kind)
                self.repair(None, own)
                f = Flow(own, True)
                e = f.latest_end()
                return None if e is None else f.ttm(e)

            def miss(order):
                v = trailing(order)
                return abs(v / float(anchor) - 1.0) if v else float("inf")

            def sound(order):
                first, default = order[0], orders[0][0]
                if first == default:
                    return True
                whole, alone = trailing(order), trailing(order[:1])
                if whole and alone and abs(alone / whole - 1.0) <= 0.02:
                    return True
                base = {(r[0], r[1]): r[2] for r in rows[default]}
                both = sorted((r[1], r[2] / base[(r[0], r[1])]) for r in rows[first] if base.get((r[0], r[1])))[-6:]
                return len(both) >= 4 and all(0.98 <= x <= 1.02 for _, x in both)
            errs = [miss(o) if sound(o) else float("inf") for o in orders]
            i = min(range(len(orders)), key=lambda j: errs[j])
            if errs[i] <= 0.10 and errs[0] > errs[i] + 0.005:
                choice = orders[i]
            self.cache["revenue_confirmed"] = errs[orders.index(choice)] <= 0.10
        self.cache["revenue_tag"] = choice[0]
        return choice

    def whole_revenue(self, direct, tags, kind):
        """Where the main revenue tag holds only a part.  The tag a company uses for its total
        today sometimes stood for one component in earlier years (service revenue next to
        rental income, say), while a tag that means "total revenue" carried the total then.
        A period takes the figure of such a tag when that is more than 2.2 times the main
        tag's figure and also closer to the company's recent level of revenue (the median of
        its last five full years, scaled to the length of the period).  The second
        condition keeps out totals stated before excise taxes, and after a spin-off - where
        the two differ by less - the main tag's restated figure, comparable with later years,
        stays.  Periods of the last three years are left alone when the quote source's revenue
        has confirmed the main tag."""
        main = tags[0]
        latest = max((k[1] for k in direct), default=None)
        if latest is None or main in REVENUE_TOTALS:
            return
        yearly = sorted((k[1], v[0]) for k, v in direct.items() if YEAR_LO <= length(*k) <= YEAR_HI and v[0] > 0)
        level = median([v for _, v in yearly[-5:]])
        if not level:
            return
        keep_from = latest - dt.timedelta(days=3 * 366) if self.cache.get("revenue_confirmed") else None
        for tag in tags[1:]:
            if tag not in REVENUE_TOTALS:
                continue
            other = {}
            self.take_rows(other, tag, kind)
            for k, row in other.items():
                have = direct.get(k)
                if have is None or have[2] != main or (keep_from is not None and k[1] > keep_from):
                    continue
                if not (row[0] > 0 and have[0] > 0 and row[0] > 2.2 * have[0]):
                    continue
                usual = level * length(*k) / 365.0
                if abs(math.log(row[0] / usual)) < abs(math.log(have[0] / usual)):
                    direct[k] = row

    def repair(self, name, direct):
        """Put right the periods that filings state wrongly (each seen on real filings):

          * the fourth quarter given as a copy of the full-year figure (the same value under
            the quarter's dates as under the year's), or as an amount that cannot be one
            quarter (over 60% of the year while the first nine months already hold more than
            half of it): the stated quarter is dropped; the quarter then follows from the year
            minus the nine months
          * the full-year figure given only under the fourth quarter's dates (there is no
            figure for the year, and the "quarter" exceeds the nine months before it): moved
            to the dates of the year
          * a full-year figure that a later quarterly report replaced with one that is smaller
            than a year-to-date figure of the same year: dropped

        The last two can only be recognised on lines that add up within a year (POSITIVE);
        for the other lines the verdict on revenue is followed where it is the same filing."""
        if not direct:
            return
        trial = name is None                         # a trial order of the revenue tags
        name = "revenue" if trial else name
        positive = name in POSITIVE
        lead = {} if name == "revenue" else self.revenue_fixes()
        done = {"duplicate": 0, "moved": 0, "dropped": 0}
        moved, dropped = {}, {}
        by_end = {}
        for (s, e) in direct:
            by_end.setdefault(e, []).append(s)
        for e in sorted(by_end):
            years = [a for a in by_end[e] if YEAR_LO <= length(a, e) <= YEAR_HI]
            quarters = [q for q in by_end[e] if QTR_LO <= length(q, e) <= QTR_HI]
            for a in list(years):
                row = direct[(a, e)]
                if not str(row[4]).upper().startswith("10-Q"):
                    continue
                if positive:
                    bad = row[0] >= 0 and any(direct[k][0] > 1.02 * row[0] for k in direct if k[0] == a and k[1] < e)
                else:
                    bad = (a, e) in lead.get("dropped", ())
                if bad:
                    dropped[(a, e)] = row[3]
                    del direct[(a, e)]
                    years.remove(a)
                    done["dropped"] += 1
            for q in quarters:
                value = direct[(q, e)][0]
                if years:
                    a = min(years, key=lambda x: abs(length(x, e) - 365))
                    year = direct[(a, e)][0]
                    # what the year had brought before this quarter: the nine-month figure, or
                    # (without one) the largest single piece reported for the year so far
                    ytd = direct.get((a, q - DAY))
                    inside = [abs(direct[k][0]) for k in direct if k[0] >= a and k[1] < q]
                    before = abs(ytd[0]) if ytd is not None else (max(inside) if inside else None)
                    copy = year != 0 and abs(value - year) <= 0.005 * abs(year) and before is not None \
                        and before >= 0.10 * abs(year)
                    too_big = positive and year > 0 and value > 0.6 * year and ytd is not None and ytd[0] > 0.55 * year
                    if copy or too_big:
                        del direct[(q, e)]
                        done["duplicate"] += 1
                    continue
                target = None
                if positive:
                    for k in list(direct):
                        if k[1] == q - DAY and 250 <= length(*k) <= 290 and YEAR_LO <= length(k[0], e) <= YEAR_HI:
                            ytd = direct[k][0]
                            if ytd > 0 and 1.05 * ytd < value < 2.2 * ytd:
                                target = (k[0], e)
                elif (q, e) in lead.get("moved", {}) and lead["moved"][(q, e)][1] == direct[(q, e)][3]:
                    target = lead["moved"][(q, e)][0]
                if target is not None and target not in direct:
                    moved[(q, e)] = (target, direct[(q, e)][3])
                    direct[target] = direct.pop((q, e))
                    done["moved"] += 1
        if trial:
            return
        if name == "revenue":
            self.cache["revenue_fixes"] = {"moved": moved, "dropped": dropped}
        if any(done.values()):
            self.repairs[name] = {k: v for k, v in done.items() if v}

    def revenue_fixes(self):
        self.sec_periods("revenue")
        return self.cache.get("revenue_fixes") or {}

    def capex_extras(self, main):
        """{period: amount} to add to the capital spending line `main`: what the company spent
        on software and on other intangibles, which many show on lines of their own.

        Software: the combined line when a company has one, else what was developed plus what
        was bought.  Other intangibles (licences, spectrum, capitalised development) count up
        to twice the company's own usual yearly amount: a purchase far above it is the
        acquisition of a brand, a product or a block of spectrum - a one-off like buying a
        business, not a running cost.  With fewer than three years to tell what is usual, the
        limit is the rest of that period's capital spending."""
        total, dev, buy, other = (self.sec_periods(n) for n in (
            "capex_software", "capex_software_dev", "capex_software_buy", "capex_intangibles"))
        yearly = [max(0.0, v[0]) for k, v in other.items() if YEAR_LO <= length(*k) <= YEAR_HI]
        usual = median(yearly) if len(yearly) >= 3 else None
        out = {}
        for k, row in main.items():
            soft = total[k][0] if k in total else (dev[k][0] if k in dev else 0.0) + (buy[k][0] if k in buy else 0.0)
            soft = max(0.0, soft)
            more = max(0.0, other[k][0]) if k in other else 0.0
            if more:
                limit = max(0.0, row[0]) + soft if usual is None else 2.0 * usual * length(*k) / 365.0
                more = min(more, limit)
            if soft + more > 0:
                out[k] = soft + more
        return out

    def flow(self, name):
        if name in self.cache:
            return self.cache[name]
        _, kind, additive = self.item(name)
        direct = dict(self.sec_periods(name))
        if name in ("shares_diluted", "eps_diluted", "net_income"):
            self.fix_units(name, direct)
        if name == "revenue":
            self.rebuild_revenue(direct)
        # "yq:" rows: quarters from the quote source for periods the filings data lacks.
        # Capital spending is not joined period by period: the two sources draw its scope
        # differently, so the trailing year is taken from one or the other (see capex_ttm).
        if name != "capex" and self.rows("yq:" + name, kind) and self.supplement_ok(name, direct, kind):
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

    # ---- the quote source's own figures -------------------------------------
    def source_flow(self, name):
        """The quote source's own periods of one line ("yc:" rows) as a Flow; None without any."""
        k = ("src", name)
        if k not in self.cache:
            _, kind, additive = self.item(name)
            direct = {}
            for row in self.rows("yc:" + name, kind):
                if row[0] is None or row[2] is None:
                    continue
                span = (to_date(row[0]), to_date(row[1]))
                if span[1] >= span[0] and span not in direct:
                    direct[span] = (float(row[2]), row[5] or "", "yc:" + name, row[4] or "", row[3] or "")
            self.cache[k] = Flow(direct, additive) if direct else None
        return self.cache[k]

    def source_ttm(self, name, end, tolerance=6):
        """Trailing year of a line at `end` on the quote source's own figures: its trailing
        table ("yt:" rows) or its quarters chained end to end.  None when it has neither."""
        _, kind, _ = self.item(name)
        best = None
        for row in self.rows("yt:" + name, kind):
            if row[2] is None:
                continue
            gap = abs((to_date(row[1]) - end).days)
            if gap <= tolerance and (best is None or gap < best[0]):
                best = (gap, float(row[2]))
        if best is not None:
            return best[1]
        f = self.source_flow(name)
        if f is None:
            return None
        for e in sorted(f.near(end, tolerance), key=lambda x: abs((x - end).days)):
            v = f.ttm(e)
            if v is not None:
                return v
        return None

    def source_allowed(self, name):
        """May a trailing figure be read straight from the quote source?  Only where its
        quarters were accepted for joining to the filings (supplement_ok)."""
        self.flow(name)
        verdict = self.supplement.get(name)
        return verdict in ("same", "close") or (verdict == "unchecked" and name in SUPPLEMENT_ALONE)

    def trailing_value(self, name, end):
        """Trailing year of a line at `end`: chained from reported periods, else the quote
        source's own trailing figure where that source is accepted for the line.
        Returns (value, from_source)."""
        if name == "da":
            used = []

            def piece(part):
                v, src = self.trailing_one(part, end)
                used.append(src)
                if v is None and part in ("depreciation", "amortization"):
                    # stated in the annual report only: the last fiscal year's figure (it moves slowly)
                    for e in reversed(self.fiscal_years()):
                        if 0 <= (end - e).days <= 460:
                            v = self.annual_one(part, e)
                            if v is not None:
                                break
                return v
            return da_total(piece), any(used)
        return self.trailing_one(name, end)

    def trailing_one(self, name, end):
        v = self.flow(name).ttm(end)
        if v is not None:
            return v, False
        if self.source_allowed(name):
            v = self.source_ttm(name, end)
            if v is not None:
                return v, True
        return None, False

    def interest_ttm(self, end):
        """Interest expense of the trailing year -> (amount, how, as of).

        how: None  chained from the reported periods (or the quote source's own figure)
             "carried"  as of an earlier period end or of the last fiscal year - many companies
                        state the figure in the annual report only
             "net"   only interest income less interest expense is stated.  The amount is then
                     that net figure with its sign: negative = a net expense
        as of: the period end the figure belongs to when it is not `end`."""
        v, _ = self.trailing_one("interest_expense", end)
        if v is not None:
            return v, None, None
        v, e = self.trailing_back("interest_expense", end)
        if v is not None:
            return v, "carried", e
        n, _ = self.trailing_one("interest_net", end)
        if n is not None:
            return n, "net", None
        n, e = self.trailing_back("interest_net", end)
        if n is not None:
            return n, "net", e
        return None, None, None

    def common_dividends(self, end):
        """Dividends on the common shares over the year up to `end`, from the per-share
        figures: for each of the four quarters the dividend per share times the shares of
        that quarter -> (amount, per share) or (None, None).

        Why not simply the cash flow statement's line: it counts every dividend the group
        pays - on preferred shares (banks), to the co-owners of subsidiaries (casino groups,
        General Motors) - and it counts payments, of which five can fall into twelve months
        (Coca-Cola pays on the first day of a quarter or the last one of the quarter before).

        Only single quarters count, each stated as such in a filing or left over from a
        stated full year after its three stated quarters: year-to-date figures of dividends
        per share cannot be chained, some companies repeat the quarterly rate under them
        (Amgen).  Per-share figure and share count of a quarter come from the same report,
        so their product does not depend on a later stock split."""
        k = ("common_dividends", end)
        if k in self.cache:
            return self.cache[k]
        # the rows as filed: the corrections made to lines that add up within a year (repair)
        # would read a fourth quarter equal to a non-cumulative "annual" figure as a mistake
        stated = {}
        for tag in PER_SHARE["dps"]:
            self.take_rows(stated, tag, "per_share")
        quarters, years = {}, {}
        for (s, e), v in stated.items():
            n = length(s, e)
            if QTR_LO <= n <= QTR_HI:
                if e not in quarters or abs(n - 91) < abs(length(quarters[e][0], e) - 91):
                    quarters[e] = (s, v[0])
            elif YEAR_LO <= n <= YEAR_HI:
                years[e] = (s, v[0])
        near = dt.timedelta(days=10)
        for e, (s, total) in years.items():           # a fourth quarter that only the annual report covers
            if any(abs((x - e).days) <= 10 for x in quarters):
                continue
            inside = sorted(x for x in quarters if s + dt.timedelta(days=60) <= x <= e - dt.timedelta(days=60))
            if len(inside) != 3 or abs((quarters[inside[0]][0] - s).days) > 10:
                continue
            if any(abs((quarters[b][0] - a).days) > 10 for a, b in zip(inside, inside[1:])):
                continue
            rest = total - sum(quarters[x][1] for x in inside)
            if rest >= -0.005:
                quarters[e] = (inside[-1] + DAY, max(rest, 0.0))
        shares = self.flow("shares_diluted")

        def count(e):
            v, _ = shares.quarter(e, 10)
            if v is None:                            # the fourth quarter: the year's average
                for x in sorted(shares.near(e, 10), key=lambda d: abs((d - e).days)):
                    longest = max(shares.by_end[x], key=lambda sv: length(sv[0], x))
                    return longest[1]
            return v

        amount, per_share, at = 0.0, 0.0, end
        for _ in range(4):
            close = [x for x in quarters if abs((x - at).days) <= near.days]
            if not close:
                amount = None
                break
            x = min(close, key=lambda d: abs((d - at).days))
            n = count(x)
            if not n or n <= 0 or quarters[x][1] < 0:
                amount = None
                break
            amount += quarters[x][1] * n
            per_share += quarters[x][1]
            at = quarters[x][0] - DAY
        if amount is not None and not YEAR_LO - 1 <= (end - at).days <= YEAR_HI:
            amount = None
        self.cache[k] = (amount, per_share) if amount is not None else (None, None)
        return self.cache[k]

    def trailing_back(self, name, end, days=CARRY_DAYS):
        """Trailing year of a cash flow line as of the latest earlier period end (within `days`)
        at which it can be put together -> (value, that end) or (None, None).  Capital spending
        falls back further on the last completed fiscal year (within 460 days)."""
        _, kind, _ = self.item(name)
        ends = {e for e in self.flow(name).ends if 0 < (end - e).days <= days}
        if name == "da":                             # stated in two parts by some companies
            ends.update(e for e in self.flow("depreciation").ends if 0 < (end - e).days <= days)
        src = self.source_flow(name)
        if src is not None:
            ends.update(e for e in src.ends if 0 < (end - e).days <= days)
        for row in self.rows("yt:" + name, kind):
            e = to_date(row[1])
            if 0 < (end - e).days <= days:
                ends.add(e)
        for e in sorted(ends, reverse=True):
            v = self.capex_ttm(e)[0] if name == "capex" else self.trailing_value(name, e)[0]
            if v is not None:
                return v, e
        if name in ("capex", "interest_expense", "interest_net"):
            for e in reversed(self.fiscal_years()):
                if 0 <= (end - e).days <= 460:
                    v = self.capex_annual(e)[0] if name == "capex" else self.annual_value(name, e)
                    if v is not None:
                        return v, e
        return None, None

    def annual_value(self, name, fy_end):
        """Figure of one fiscal year: the reported full-year period, else (for lines that add
        up) the periods of that year chained end to end."""
        if name == "da":
            return da_total(lambda part: self.annual_one(part, fy_end))
        return self.annual_one(name, fy_end)

    def annual_one(self, name, fy_end):
        f = self.flow(name)
        v = f.annual().get(fy_end)
        if v is None and self.item(name)[2]:
            t = f.trailing(fy_end)
            v = None if t is None else t[0]
        return v

    # ---- capital spending ---------------------------------------------------
    def capex_second_line(self, end, days=500):
        """Does the company report an "other ..." capital spending tag in recent periods that is
        not the line used?"""
        used = self.sec_periods("capex")
        for tag in FLOW["capex"][-2:]:
            for row in self.rows(tag, "money"):
                if row[0] is None or not row[2]:
                    continue
                k = (to_date(row[0]), to_date(row[1]))
                if 0 <= (end - k[1]).days <= days and k in used and used[k][2] != tag:
                    return True
        return False

    def capex_scope(self):
        """How much more the quote source counts as capital spending than the filings' tags
        give (1.0 = the same or less).  The typical ratio over the fiscal years both have:
        companies show parts of their spending on lines of their own, which the source adds in."""
        if "capex_scope" not in self.cache:
            ratios = []
            src = self.source_flow("capex")
            if src is not None:
                own = self.flow("capex").annual()
                for e, v in src.annual().items():
                    near = [x for x in own if abs((x - e).days) <= 6]
                    if near and v > 0 and own[near[0]] > 0:
                        ratios.append(v / own[near[0]])
            k = median(ratios)
            self.cache["capex_scope"] = 1.0 if k is None or k < 1.02 else k
        return self.cache["capex_scope"]

    def capex_pick(self, own, src):
        """The larger of the filings' figure and the quote source's -> (value, how).
        how: "sec", "quote" (the filings have none) or "quote_higher"."""
        if own is None:
            return (None, None) if src is None else (src, "quote")
        if src is not None:
            return (src, "quote_higher") if src > 1.02 * own else (own, "sec")
        k = self.capex_scope()
        return (own * k, "quote_higher") if k > 1.0 else (own, "sec")

    def capex_ttm(self, end):
        """Capital spending of the trailing year at `end` -> (value, how).  A negative result
        (year-to-date figures that were restated in between) counts as unknown."""
        own, src = self.flow("capex").ttm(end), self.source_ttm("capex", end)
        return self.capex_pick(None if own is not None and own < 0 else own,
                               None if src is not None and src < 0 else src)

    def capex_annual(self, fy_end):
        """Capital spending of one fiscal year -> (value, how)."""
        src = self.source_flow("capex")
        other = None
        if src is not None:
            yearly = src.annual()
            near = [x for x in yearly if abs((x - fy_end).days) <= 6]
            other = yearly[near[0]] if near else None
        return self.capex_pick(self.annual_value("capex", fy_end), other)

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
        """End date of the most recent reported period.

        The quote source's trailing-twelve-month tables can carry a company one period beyond
        its single quarters: for a while after a report the source shows the new quarter only
        in part (EPS, but not yet net income), while its trailing table is complete.  When
        that table gives both profit and revenue for a date later than every period at hand,
        and the source is accepted for both lines, that date is the latest period."""
        ends = [self.flow(n).latest_end() for n in ("net_income", "revenue", "cfo", "pretax_income")]
        ends = [e for e in ends if e is not None]
        end = max(ends) if ends else None
        if "source_end" not in self.cache:
            self.cache["source_end"] = None
            rows = {n: {to_date(r[1]) for r in self.rows("yt:" + n, "money") if r[2] is not None}
                    for n in ("net_income", "revenue")}
            both = sorted(rows["net_income"] & rows["revenue"])
            if both and end is not None and (both[-1] - end).days > 20 \
                    and self.source_allowed("net_income") and self.source_allowed("revenue"):
                self.cache["source_end"] = both[-1]
        return self.cache["source_end"] or end

    def fiscal_years(self):
        """Fiscal year end dates (ascending).

        Some companies also print "twelve months ended" columns in their quarterly reports;
        those are year-long periods but not fiscal years, so periods whose latest filing is a
        quarterly report do not count (unless the company has nothing else)."""
        if "fiscal_years" in self.cache:
            return self.cache["fiscal_years"]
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
        self.cache["fiscal_years"] = out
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

    def balance_end(self, end, back=130):
        """The date of the balance sheet to use for the period ending at `end`: that date, or -
        when no balance sheet for it is at hand yet - the latest earlier one within `back` days."""
        dates = set(self.stock("total_assets")) | set(self.stock("equity"))
        if any(abs((d - end).days) <= 10 for d in dates):
            return end
        earlier = [d for d in dates if 0 < (end - d).days <= back]
        return max(earlier) if earlier else end

    def tag_at(self, name, date, tolerance=10):
        """Name of the tag that supplies `name` at `date` ("" when there is none)."""
        self.stock(name)
        used = self.cache[("tag", name)]
        if date in used:
            return used[date]
        near = [d for d in used if abs((d - date).days) <= tolerance]
        return used[min(near, key=lambda d: abs((d - date).days))] if near else ""

    def at(self, name, date, tolerance=10):
        """Balance at `date` (nearest reported date within `tolerance` days).

        Shareholders' equity: many companies state only total equity and the part that belongs
        to the co-owners of subsidiaries (Procter & Gamble, Caterpillar, UnitedHealth); the
        shareholders' part is then the difference of the two."""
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
        if best is None and name == "equity":
            total = self.at("equity_total", date, tolerance)
            return None if total is None else total - (self.at("minority", date, tolerance) or 0.0)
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


def da_total(piece):
    """Depreciation and amortisation of a period from the lines a company states.

    piece(name) -> the figure for the period, or None, of
        "da"            the combined line of the cash flow statement
        "depreciation"  depreciation alone
        "amortization"  amortisation of intangible assets
        "da_any"        the combined tags and the depreciation tag read as one line

    Most companies state the combined line, and it is the total.  Some state the two parts only
    (Danaher, Broadcom: the amortisation of acquired intangibles is several times the
    depreciation).  For some the "combined" tag holds the depreciation alone, recognisable
    where the amortisation is larger than it, or where the two parts together are clearly more
    (the cash flow line is trusted up to a gap of a fifth: it also nets small other items)."""
    comb, dep, am = piece("da"), piece("depreciation"), piece("amortization")
    parts = None if dep is None else dep + (am or 0.0)
    if comb is not None and comb > 0:
        total = comb
        if am is not None and am > comb:
            total = comb + am
        elif parts is not None and comb < 0.8 * parts:
            total = parts
    elif parts is not None:
        total = parts
    else:
        total = piece("da_any")
        if total is not None and am is not None and am > total:
            total = total + am
    return total if total is not None and total > 0 else None


def year_snapshot(co, fy_end):
    """Standardised figures for one completed fiscal year."""
    s = {"fy_end": fy_end.isoformat()}
    for name in ANNUAL_ITEMS:
        s[name] = co.capex_annual(fy_end)[0] if name == "capex" else co.annual_value(name, fy_end)
    if s["interest_expense"] is None:               # only the net figure is stated
        net = co.annual_value("interest_net", fy_end)
        s["interest_expense"] = None if net is None or net >= 0 else -net
    s["eps_diluted"] = co.annual_value("eps_diluted", fy_end)
    s["shares_diluted"] = co.flow("shares_diluted").annual().get(fy_end)
    if s["gross_profit"] is None and s["revenue"] is not None and s["cogs"] is not None:
        s["gross_profit"] = s["revenue"] - s["cogs"] - (co.annual_value("benefits", fy_end) or 0.0)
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


def beneish_detail(cur, prev):
    """Beneish M-score (eight variables) -> (score or None, [indices set to the neutral value]).

    Above -1.78 suggests possible earnings management.  An index whose inputs a company does
    not report counts as 1, its neutral value: no gross profit line (many service companies),
    no receivables, no split between current and other assets.  The score then rests on the
    remaining variables - sales growth, accruals, leverage carry most of the weight.  With
    more than two of the four balance-sheet indices missing, or without revenue, total assets,
    liabilities, net income or operating cash flow in both years, there is no score.

    The receivables index is also neutral where last year's receivables were under 2% of
    revenue - a week of sales.  It is a ratio of two such shares, and on a base that small it
    measures nothing: Lowe's sells for cash (receivables 0.1% of sales), bought a distributor
    that sells on credit, the index came to 11 and the score to +7.25."""
    neutral = []

    def index(name, fn):
        try:
            v = fn()
        except (TypeError, ZeroDivisionError, KeyError):
            v = None
        if v is None or v <= 0:
            neutral.append(name)
            return 1.0
        return v

    def ratio(key):
        a, b = cur.get(key), prev.get(key)
        return None if not a or not b else (a / cur["revenue"]) / (b / prev["revenue"])

    soft = lambda s: 1.0 - ((s["current_assets"] + s["ppe"]) / s["total_assets"])          # noqa: E731
    dep = lambda s: s["da"] / (s["da"] + s["ppe"])                                         # noqa: E731
    lev = lambda s: s["total_liabilities"] / s["total_assets"]                             # noqa: E731
    try:
        sgi = cur["revenue"] / prev["revenue"]
        lvgi = lev(cur) / lev(prev)
        tata = (cur["net_income"] - cur["cfo"]) / cur["total_assets"]
    except (TypeError, ZeroDivisionError, KeyError):
        return None, []
    dsri = index("dsri", lambda: ratio("receivables") if (prev.get("receivables") or 0) >= TINY_RECEIVABLES * prev["revenue"] else None)
    gmi = index("gmi", lambda: 1.0 / ratio("gross_profit") if ratio("gross_profit") else None)
    aqi = index("aqi", lambda: soft(cur) / soft(prev) if soft(prev) > 0 and soft(cur) > 0 else 1.0)
    depi = index("depi", lambda: dep(prev) / dep(cur))
    if len(neutral) > 2:
        return None, neutral
    sgai = ((cur["sga"] / cur["revenue"]) / (prev["sga"] / prev["revenue"])
            if cur.get("sga") and prev.get("sga") else 1.0)
    m = (-4.84 + 0.92 * dsri + 0.528 * gmi + 0.404 * aqi + 0.892 * sgi + 0.115 * depi
         - 0.172 * sgai + 4.679 * tata - 0.327 * lvgi)
    return round(m, 2), neutral


def beneish(cur, prev):
    """The Beneish M-score alone (see beneish_detail)."""
    return beneish_detail(cur, prev)[0]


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
    """Trailing-twelve-month figures at a period end.

    Two fall-backs, both reported in the result:
      "from_source"  lines that could not be chained from reported periods and come from the
                     quote source's own trailing table (only lines the source states the same
                     way as the filings, see Company.source_allowed)
      "as_of"        {line: date} - cash flow lines whose trailing year ends earlier than `end`,
                     because the cash flow statement of the newest quarter is not available yet
    "capex_how" says where capital spending comes from (Company.capex_pick)."""
    t, from_source, as_of = {}, [], {}
    for name in TTM_ITEMS:
        if name == "capex":
            t[name], t["capex_how"] = co.capex_ttm(end)
        else:
            t[name], src = co.trailing_value(name, end)
            if src:
                from_source.append(name)
    for name in CARRIED:
        if t[name] is None:
            v, e = co.trailing_back(name, end)
            if v is not None:
                t[name], as_of[name] = v, e.isoformat()
                if name == "capex":
                    t["capex_how"] = co.capex_ttm(e)[1] or co.capex_annual(e)[1]
    # dividends on the common shares, where the per-share figures give them (see
    # Company.common_dividends); the cash flow statement's line stays when the two are far
    # apart - then one of them is not what it seems - and where there are no per-share figures
    t["dividends_how"] = None
    own, _ = co.common_dividends(end)
    paid = t["dividends"]
    if own is not None and own > 0 and (paid is None or (paid > 0 and DPS_BAND[0] <= own / paid <= DPS_BAND[1])):
        t["dividends"], t["dividends_how"] = own, "per_share"
        as_of.pop("dividends", None)
        if "dividends" in from_source:               # no longer the quote source's figure
            from_source.remove("dividends")
    t["interest_how"], t["interest_net"] = None, None
    if t["interest_expense"] is None:               # stated once a year, or only net of interest income
        v, how, e = co.interest_ttm(end)
        if how == "net":
            t["interest_net"] = v                    # income less expense
            if v < 0:
                t["interest_expense"], t["interest_how"] = -v, "net"
        elif v is not None:
            t["interest_expense"], t["interest_how"] = v, how
        if e is not None and t["interest_expense"] is not None:
            as_of["interest_expense"] = e.isoformat()
    if t["gross_profit"] is None and t["revenue"] is not None and t["cogs"] is not None:
        # ... less the claims of an insurer: UnitedHealth's cost of products sold is an eighth
        # of revenue, its medical costs seven tenths - "88% gross margin" without them
        t["gross_profit"] = t["revenue"] - t["cogs"] - (co.trailing_value("benefits", end)[0] or 0.0)
    t["fcf"] = None if t["cfo"] is None else t["cfo"] - (t["capex"] or 0.0)
    t["ebit"] = ebit_of(t["operating_income"], t["pretax_income"], t["interest_expense"], t["net_income"], t["tax"])
    t["ebit_estimated"] = t["operating_income"] is None and t["ebit"] is not None
    t["ebitda"] = None if t["ebit"] is None else t["ebit"] + (t["da"] or 0.0)
    t["eps"], src = co.trailing_value("eps_diluted", end)
    if src:
        from_source.append("eps")
    t["from_source"], t["as_of"] = from_source, as_of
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


def shares_for_history(co, end):
    """Share count for the market value at a past period end: the weighted diluted count of
    that period.

    A few companies state that count per share class only, and the data then holds none after
    some year (Hershey: 2014, Baker Hughes: 2021) - the last one would stay in use for every
    month since.  The count on the cover page or balance sheet of the report for `end` stands
    in then, if it is of the same order as that last figure (the count of one class among
    several is not: Erie's cover page gives its 2,542 class B shares)."""
    sh = diluted_shares(co, end)
    earlier = [x for x in co.flow("shares_diluted").ends if x <= end]
    if sh is None or not earlier or (end - earlier[-1]).days <= STALE_SHARES_DAYS:
        return sh
    d, out = co.latest_stock("shares_out", not_after=end + dt.timedelta(days=100))
    if out and d is not None and (end - d).days <= STALE_SHARES_DAYS and 0.5 <= out / sh <= 2.0:
        return out
    return sh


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


# How far the trailing EPS of the filings may be from the quote source's before it is not relied
# on for the price/earnings ratio (the gate's data check uses the same bounds by default)
EPS_GAP_SHARE, EPS_GAP_DOLLARS = 0.25, 0.20


def share_basis(listed, whole, implied):
    """Which of the quote source's share counts the company's own figures stand on
    -> (count behind net income and EPS, factor, how).

    listed   the quote source's count of the listed share class, when it reports a larger
             count for the whole company (else None)
    whole    its count for the whole company (the one its market value stands on)
    implied  trailing net profit / trailing EPS: the count the company's own figures imply

    The two counts of the source differ for two quite different reasons, and the figures tell
    them apart:
      "all"      several classes of ordinary shares (Dell, Alphabet, Hershey).  All of them
                 share in the reported profit: the whole count fits the profit per share.
      "units"    partnership units next to the listed shares (Interactive Brokers, Blackstone,
                 the operating partnerships of property trusts).  Their holders' part of the
                 profit is not in net income or EPS: the listed count fits.  The company as a
                 whole is `factor` times what the listed shares represent - market value,
                 profit and book equity are all stated for the whole (as if the units had
                 been exchanged), which leaves every ratio per share as it should be.
      "unclear"  neither count fits the company's own figures within 15% (shares issued or
                 bought back in bulk during the year, a count or a profit figure that is off).
                 The market value stays on the source's whole count; the data check
                 (scoring.data_check) says how far the two bases are apart.
      "one"      the source has one count.
    The market value always stands on count * factor - the source's whole count."""
    ok = lambda x: x is not None and x > 0                                                 # noqa: E731
    if not ok(whole):
        return (listed if ok(listed) else None), 1.0, "one"
    if not ok(listed) or whole <= 1.05 * listed:
        return whole, 1.0, "one"
    if not ok(implied):
        return whole, 1.0, "all"
    d_whole, d_listed = abs(math.log(whole / implied)), abs(math.log(listed / implied))
    if min(d_whole, d_listed) > math.log(1.15):
        return whole, 1.0, "unclear"
    if d_whole <= d_listed:
        return whole, 1.0, "all"
    return listed, whole / listed, "units"


def analyze(facts, price=None, shares_hint=None, today=None, overlay=None, splits=None,
            listed_hint=None, eps_hint=None):
    """All fundamental figures for one company.

    overlay["revenue_ttm"] (the quote source's trailing revenue) also serves to tell a
    company's main revenue tag from a partial one (Company.revenue_tags).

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
    co = Company(facts, splits=splits, anchors={"revenue": overlay.get("revenue_ttm")})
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
    out["latest_source"] = "quote" if (newest and all(t.startswith("yq:") for t in newest)) \
        or co.cache.get("source_end") == end else "sec"
    # how far the filings data itself reaches (later periods then come from the quote source)
    own_ends = [k[1] for n in ("net_income", "revenue") for k in co.sec_periods(n)]
    out["sec_latest_end"] = max(own_ends).isoformat() if own_ends else None
    # an earlier report missing from the filings data and taken from the quote source instead
    # trailing figures that exist only thanks to the quote source's statements: a report missing
    # in the middle of the filings data (the item is there in other recent periods), or a line
    # the company states under a tag of its own (no recent period in the filings data at all)
    recent = co.sec_periods_recent(end)
    patched = [n for n in ("net_income", "revenue", "cfo") if co.filled(n, end)]
    out["gap_filled"] = out["latest_source"] == "sec" and any(n in recent for n in patched)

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
    # capital spending: "sec" = the filings' tags, "quote" = the filings have none and the quote
    # source's cash flow statement supplies it, "quote_higher" = the source counts more as
    # capital spending than the tags give and the larger figure is used
    out["capex_how"] = t.get("capex_how")
    out["capex_source"] = "quote" if t.get("capex_how") == "quote" else "sec"
    out["capex_scope"] = round(co.capex_scope(), 3)
    latest_capex = max(co.sec_periods("capex"), key=lambda k: (k[1], k[0]), default=None)
    out["capex_tag"] = None if latest_capex is None else co.sec_periods("capex")[latest_capex][2]
    # a second line of capital spending next to the main one ("other property", "other productive
    # assets") is not added in - it is sometimes a part of the main line, sometimes the purchase
    # of businesses - but such a company is checked against the quote source's cash flow statement
    out["capex_second_line"] = co.capex_second_line(end)
    out["capex_checked"] = co.source_flow("capex") is not None or bool(co.rows("yt:capex", "money"))
    out["ttm_as_of"] = dict(t.get("as_of") or {})
    out["ttm_from_source"] = list(t.get("from_source") or [])
    prior_end = co.year_ago("net_income", end) or co.year_ago("revenue", end) or co.year_ago("cfo", end)
    if prior_end is not None:
        tp = ttm_block(co, prior_end)
    else:
        tp = {}
    out["ttm_year_ago"] = {k: tp.get(k) for k in ("revenue", "operating_income", "net_income", "eps", "cfo", "fcf")}

    # ---- balance sheet at the latest period (of the quarter before while the newest is missing)
    b_end = co.balance_end(end)
    b = balance_block(co, b_end)
    out["balance"] = b
    out["balance_as_of"] = b_end.isoformat() if b_end != end else None

    # ---- share count
    sh_date, shares = co.latest_stock("shares_out")
    diluted = diluted_shares(co, end)
    if shares is None or (sh_date is not None and (end - sh_date).days > 200):
        shares, sh_date = diluted, end
    elif diluted and shares < 0.6 * diluted:
        # the cover page of a company with several share classes gives one count per class and
        # the data keeps one of them (Erie Indemnity: its 2,542 class B shares).  Buy-backs never
        # take 40% of the shares within a quarter; the weighted count of the period stands in
        shares, sh_date = diluted, end
    out["shares_reported"] = shares
    out["shares_as_of"] = None if sh_date is None else sh_date.isoformat()
    out["shares_diluted"] = diluted
    factor, how = 1.0, "filings"
    if shares_hint:
        eps = t["eps"] if t.get("eps") is not None else eps_hint
        implied = (t["net_income"] / eps if eps is not None and eps >= 0.2 and (t.get("net_income") or 0) > 0 else None)
        shares, factor, how = share_basis(listed_hint, shares_hint, implied)
    out["shares_attr"] = shares                      # the count behind net income and EPS
    out["share_factor"] = factor                     # the whole company / what those shares represent
    out["shares_how"] = how
    shares = None if shares is None else shares * factor
    out["shares"] = shares                           # the count behind the market value
    overlay = dict(overlay)
    if price and shares:                             # market value at the price actually used
        overlay["market_cap"] = price * shares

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
    # interest expense.  Where a company states only "interest income less expense" and the
    # figure is positive, it earns more interest than it pays - unless it is a net debtor well
    # beyond what a positive figure can mean (then the filer shows its expense without the
    # minus sign, and the amount is the expense)
    interest, net = t["interest_expense"], t.get("interest_net")
    h["net_interest_income"] = None
    if interest is None and net is not None and net > 0:
        if pos_ebitda and (h["net_debt"] or 0.0) > 1.5 * t["ebitda"]:
            interest, t["interest_expense"], t["interest_how"] = net, net, "net"
        else:
            h["net_interest_income"] = net
    if interest and interest > 0 and t["ebit"] is not None:
        h["interest_coverage"] = t["ebit"] / interest
    else:
        h["interest_coverage"] = None
    h["has_interest_data"] = interest is not None
    h["interest_how"] = t.get("interest_how")
    # the same two measures on a cash basis: operating cash flow before interest.  Used for
    # property trusts, whose reported profit swings with gains on the sale of buildings.
    cash_ebitda = None if t["cfo"] is None else t["cfo"] + (interest or 0.0)
    h["cash_ebitda"] = cash_ebitda
    ok = cash_ebitda is not None and cash_ebitda > 0
    h["debt_to_cash_ebitda"] = safe_div(debt_now, cash_ebitda) if ok else None
    h["net_debt_to_cash_ebitda"] = safe_div(h["net_debt"], cash_ebitda) if ok and debt_now is not None else None
    h["cash_interest_coverage"] = (cash_ebitda / interest if ok and interest and interest > 0 else None)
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
    q["beneish_m"], q["beneish_neutral"] = beneish_detail(last_fy, prev_fy)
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
    # earnings per share that the quote source contradicts (a split not yet in the price data,
    # a figure on another basis) do not carry the price/earnings ratio; the gate's data check
    # reports the gap itself
    eps_ok = True
    if t.get("eps") is not None and eps_hint is not None:
        eps_ok = abs(t["eps"] - eps_hint) <= max(EPS_GAP_DOLLARS, EPS_GAP_SHARE * max(abs(t["eps"]), abs(eps_hint)))
    out["valuation"] = valuation_block(price, shares, t, bv, overlay, factor, eps_ok=eps_ok)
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
    if co.repairs:                                   # periods a filing states under wrong dates
        out["period_repairs"] = {k: dict(v) for k, v in co.repairs.items()}
    out["revenue_tag"] = co.cache.get("revenue_tag")
    return out


def valuation_block(price, shares, t, b, overlay=None, factor=1.0, eps_ok=True):
    """Market-value ratios from a price, a share count, TTM figures and a balance sheet.

    shares  the count behind the market value (the whole company)
    factor  whole company / what the shares behind net income stand for (share_basis): above 1
            where partnership units stand next to the listed shares.  Net income, book equity
            and the payouts to shareholders are then scaled up to the whole company, so that
            they are set against a market value of the same scope.
    eps_ok  False when the trailing EPS is contradicted by a second source: the price/earnings
            ratio then rests on market value over total profit"""
    overlay = overlay or {}
    k = factor if factor and factor > 1.0 else 1.0
    whole = lambda x: None if x is None else x * k                                         # noqa: E731
    v = {"price": price, "market_cap": None}
    mc = overlay.get("market_cap")
    if mc is None and price is not None and shares is not None:
        mc = price * shares
    if mc is None:
        return v
    v["market_cap"] = mc
    # with units counted in the market value, their holders' stake is in it already: the book
    # value of that same stake (the minority interest) is not added a second time
    minority = 0.0 if k > 1.02 else (b.get("minority") or 0.0)
    ev = mc + (b.get("debt") or 0.0) - (b.get("cash") or 0.0) + minority + (b.get("preferred") or 0.0)
    v["enterprise_value"] = ev
    pos = lambda x: x if x is not None and x > 0 else None                                 # noqa: E731
    # price over diluted earnings per share: the usual definition, and the figure anyone can
    # check from the two numbers on the page.  (Market value over total profit runs lower by
    # what was bought back during the year, by the dilution and - at banks - by the preferred
    # dividends.)  Where the filings give no single EPS figure - companies that report it by
    # share class - market value over total profit stands in.
    if t.get("eps") is not None and price and eps_ok:
        v["pe_ttm"] = safe_div(price, pos(t["eps"]))
        v["earnings_yield"] = safe_div(t["eps"], price)
        v["pe_basis"] = "eps"
    else:
        v["pe_ttm"] = safe_div(mc, pos(whole(t.get("net_income"))))
        v["earnings_yield"] = safe_div(whole(t.get("net_income")), mc)
        v["pe_basis"] = "profit" if t.get("eps") is None else "profit_check"
    # market value over operating cash flow: for property trusts the stand-in for price / FFO
    # (net income plus depreciation would count gains on the sale of buildings as earnings)
    v["p_ffo"] = safe_div(mc, pos(t.get("cfo")))
    v["p_fcf"] = safe_div(mc, pos(t.get("fcf")))
    v["fcf_yield"] = safe_div(t.get("fcf"), mc)
    v["fcf_yield_ev"] = safe_div(t.get("fcf"), ev) if ev > 0 else None
    v["ev_ebit"] = safe_div(ev, pos(t.get("ebit"))) if ev > 0 else None
    v["ebit_yield_ev"] = safe_div(t.get("ebit"), ev) if ev > 0 else None
    v["ev_ebitda"] = safe_div(ev, pos(t.get("ebitda"))) if ev > 0 else None
    v["ev_sales"] = safe_div(ev, pos(t.get("revenue"))) if ev > 0 else None
    v["p_sales"] = safe_div(mc, pos(t.get("revenue")))
    v["p_book"] = safe_div(mc, pos(whole(b.get("equity"))))
    tangible = None if b.get("equity") is None else b["equity"] * k - (b.get("goodwill") or 0.0) - (b.get("intangibles") or 0.0)
    v["p_tangible_book"] = safe_div(mc, pos(tangible))
    net_buyback = None if t.get("buybacks") is None else t["buybacks"] - (t.get("stock_issued") or 0.0)
    v["buyback_yield"] = safe_div(whole(net_buyback), mc)
    v["dividend_yield"] = safe_div(whole(t.get("dividends")), mc)
    v["dividend_yield_after_30pct_tax"] = None if v["dividend_yield"] is None else v["dividend_yield"] * 0.7
    v["shareholder_yield_net"] = plus(v["buyback_yield"], v["dividend_yield_after_30pct_tax"])
    v["payout_to_fcf"] = safe_div(whole(plus(t.get("dividends"), t.get("buybacks"))), pos(t.get("fcf")))
    return v


# --------------------------------------------------------------------------
# Valuation history (what the market paid for this company in the past)
# --------------------------------------------------------------------------
HIST_MULTIPLES = (("pe", "pe_ttm"), ("ev_ebit", "ev_ebit"), ("p_fcf", "p_fcf"), ("ev_sales", "ev_sales"),
                  ("p_book", "p_book"), ("ev_ebitda", "ev_ebitda"), ("p_ffo", "p_ffo"), ("p_sales", "p_sales"))


def valuation_history(facts, month_prices, splits=None, years=10, price_now=None, anchors=None, shares_now=None):
    """Month-end valuation multiples using only figures that were public at the time.

    month_prices  list of (date, split-adjusted close), ascending
    splits        list of (date, ratio), e.g. (2024-06-10, 10.0) for a 10-for-1 split
    price_now     latest price; adds "now" (today's multiples on the same basis as the
                  history) and "stats" (where today sits in the company's own history)
    shares_now    today's count of the shares that net income and EPS belong to, from the
                  quote source (analyze: "shares_attr").  Where the filings count their shares
                  in another unit - Berkshire in class A equivalents, set against the price of
                  a class B share; Erie only its 2,542 class B shares - the two differ by a
                  large factor, and every month's count is restated by it.  (Left as it was,
                  such a history holds multiples like 0.012, which three decimals cannot tell
                  apart.)
    Returns {"series": {"pe": [(date, v)...], ...}, "now": {...}, "stats": {...}}
    """
    co = Company(facts, splits=splits, anchors=anchors)     # share counts restated to today's basis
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
    scale = 1.0
    own_now = shares_for_history(co, ends[-1])
    if shares_now and own_now and not 0.5 <= shares_now / own_now <= 2.0:
        scale = shares_now / own_now

    def figures(end):
        if end not in cache:
            sh = shares_for_history(co, end)
            cache[end] = (ttm_block(co, end), balance_block(co, end), None if sh is None else sh * scale)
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
