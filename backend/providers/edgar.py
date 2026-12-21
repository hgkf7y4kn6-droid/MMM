"""Annual fundamentals from SEC EDGAR's XBRL "company facts" API (free, public filings).

    GET https://www.sec.gov/files/company_tickers.json                    ticker -> CIK
    GET https://data.sec.gov/api/xbrl/companyfacts/CIK##########.json     every tagged fact a company filed

Only US-listed 10-K filers have us-gaap facts; foreign private issuers (20-F), ETFs and funds
answer "not found". No prices live here: pass a price provider as `quote_source` to get a quote.

SEC_USER_AGENT   required by the SEC's fair-access policy: "AppName contact@example.com".
                 Requests are also held under the SEC's 10-per-second limit.

How a year is built (build_years):
  - Only facts from 10-K filings count. Flow items (revenue, cash flow) must cover about a year,
    which keeps the quarterly figures that 10-Ks also carry out. Balance sheet items are the
    period-end value.
  - When several filings report the same period (a later 10-K restates the prior year), the most
    recently filed value wins.
  - Companies switch XBRL tags over time (e.g. revenue after ASC 606), so each field has an ordered
    list of tags and each year takes the first one it has.
  - The fiscal year is the calendar year of the period end; a 52/53-week year ending in the first
    days of January belongs to the year before.
  - A tag a company doesn't use leaves the field None ("not available"), never zero. A company that
    pays no dividend therefore has no dividend fields rather than zeros.
"""
from __future__ import annotations

import asyncio
import logging
import os
import re
import time
from datetime import date, datetime, timezone

import httpx

from analytics.models import CompanyFundamentals, FiscalYear, Provenance
from providers.base import ProviderUnavailable, SymbolNotFound
from providers.cache import cached

log = logging.getLogger("edgar")

TICKERS_URL = "https://www.sec.gov/files/company_tickers.json"
FACTS_URL = "https://data.sec.gov/api/xbrl/companyfacts/CIK{cik:010d}.json"
LICENSE_NOTE = ("Public filings from SEC EDGAR (XBRL company facts), as reported by each company. "
                "Not audited or adjusted by us.")
MAX_YEARS = 10
MIN_INTERVAL = 0.12                      # seconds between requests: under the SEC's 10/second

USD, USD_SHARES, SHARES = "USD", "USD/shares", "shares"

# Our field -> (unit, ordered us-gaap tags). Payment tags are reported as positive "cash spent",
# which is already our sign convention (analytics/models.py), so nothing is negated here.
FLOW_TAGS: dict[str, tuple[str, tuple[str, ...]]] = {
    "revenue": (USD, ("Revenues", "RevenueFromContractWithCustomerExcludingAssessedTax",
                      "RevenueFromContractWithCustomerIncludingAssessedTax", "SalesRevenueNet",
                      "SalesRevenueGoodsNet")),
    "operating_income": (USD, ("OperatingIncomeLoss",)),
    "pretax_income": (USD, ("IncomeLossFromContinuingOperationsBeforeIncomeTaxesExtraordinaryItemsNoncontrollingInterest",
                            "IncomeLossFromContinuingOperationsBeforeIncomeTaxesMinorityInterestAndIncomeLossFromEquityMethodInvestments")),
    "income_tax_expense": (USD, ("IncomeTaxExpenseBenefit",)),
    "interest_expense": (USD, ("InterestExpense", "InterestExpenseNonoperating", "InterestExpenseDebt")),
    "net_income": (USD, ("NetIncomeLoss", "ProfitLoss")),
    "diluted_eps": (USD_SHARES, ("EarningsPerShareDiluted",)),
    "diluted_shares": (SHARES, ("WeightedAverageNumberOfDilutedSharesOutstanding",)),
    "depreciation_amortization": (USD, ("DepreciationDepletionAndAmortization", "DepreciationAndAmortization",
                                        "DepreciationAmortizationAndAccretionNet")),
    "operating_cash_flow": (USD, ("NetCashProvidedByUsedInOperatingActivities",
                                  "NetCashProvidedByUsedInOperatingActivitiesContinuingOperations")),
    "capital_expenditures": (USD, ("PaymentsToAcquirePropertyPlantAndEquipment", "PaymentsToAcquireProductiveAssets")),
    "acquisitions": (USD, ("PaymentsToAcquireBusinessesNetOfCashAcquired",)),
    "debt_repaid": (USD, ("RepaymentsOfLongTermDebt", "RepaymentsOfDebt")),
    "debt_issued": (USD, ("ProceedsFromIssuanceOfLongTermDebt", "ProceedsFromIssuanceOfDebt")),
    "share_repurchases": (USD, ("PaymentsForRepurchaseOfCommonStock",)),
    "dividends_paid": (USD, ("PaymentsOfDividendsCommonStock", "PaymentsOfDividends")),
    "dividends_per_share": (USD_SHARES, ("CommonStockDividendsPerShareDeclared",
                                         "CommonStockDividendsPerShareCashPaid")),
}
INSTANT_TAGS: dict[str, tuple[str, tuple[str, ...]]] = {
    "cash_and_equivalents": (USD, ("CashAndCashEquivalentsAtCarryingValue",)),
    "short_term_investments": (USD, ("ShortTermInvestments", "MarketableSecuritiesCurrent")),
    "total_equity": (USD, ("StockholdersEquity",)),
}
# Total debt: a tag that already combines current and long-term, else long-term plus current.
DEBT_COMBINED = ("DebtLongtermAndShorttermCombinedAmount", "LongTermDebt")
DEBT_LONG, DEBT_CURRENT = "LongTermDebtNoncurrent", ("LongTermDebtCurrent", "DebtCurrent")
GOODWILL, INTANGIBLES = "Goodwill", "IntangibleAssetsNetExcludingGoodwill"


def _day(s: str) -> date:
    return date.fromisoformat(s[:10])


def _collect(facts: dict, tag: str, unit: str, instant: bool) -> dict[date, float]:
    """{period end: value} for one tag, 10-K facts only, newest filing winning per period."""
    rows = (((facts.get(tag) or {}).get("units") or {}).get(unit)) or []
    best: dict[date, tuple[str, float]] = {}
    for r in rows:
        if not str(r.get("form", "")).startswith("10-K") or r.get("val") is None or not r.get("end"):
            continue
        has_start = bool(r.get("start"))
        if instant == has_start:
            continue
        end = _day(r["end"])
        if has_start and not 340 <= (end - _day(r["start"])).days <= 380:
            continue
        filed = str(r.get("filed", ""))
        if end not in best or filed > best[end][0]:
            best[end] = (filed, float(r["val"]))
    return {end: v for end, (_, v) in best.items()}


def fiscal_year_of(end: date) -> int:
    return end.year - 1 if end.month == 1 and end.day <= 7 else end.year


def _first(facts: dict, unit: str, tags: tuple[str, ...], instant: bool) -> dict[date, float]:
    """Per period, the value from the first tag (in priority order) that has one."""
    merged: dict[date, float] = {}
    for tag in tags:
        for end, v in _collect(facts, tag, unit, instant).items():
            merged.setdefault(end, v)
    return merged


def build_years(company_facts: dict) -> list[FiscalYear]:
    facts = (company_facts.get("facts") or {}).get("us-gaap") or {}
    if not facts:
        return []
    by_field: dict[str, dict[date, float]] = {}
    for field, (unit, tags) in FLOW_TAGS.items():
        by_field[field] = _first(facts, unit, tags, instant=False)
    for field, (unit, tags) in INSTANT_TAGS.items():
        by_field[field] = _first(facts, unit, tags, instant=True)

    combined = _first(facts, USD, DEBT_COMBINED, instant=True)
    long_term = _collect(facts, DEBT_LONG, USD, instant=True)
    current = _first(facts, USD, DEBT_CURRENT, instant=True)
    by_field["total_debt"] = {**{e: long_term[e] + current.get(e, 0.0) for e in long_term}, **combined}
    goodwill, intangibles = _collect(facts, GOODWILL, USD, True), _collect(facts, INTANGIBLES, USD, True)
    by_field["goodwill_and_intangibles"] = {e: goodwill.get(e, 0.0) + intangibles.get(e, 0.0)
                                            for e in goodwill.keys() | intangibles.keys()}

    # One period end per fiscal year: the latest one any anchor field reports.
    anchors = ("revenue", "net_income", "operating_cash_flow", "total_equity")
    ends: dict[int, date] = {}
    for field in anchors:
        for end in by_field[field]:
            fy = fiscal_year_of(end)
            if fy not in ends or end > ends[fy]:
                ends[fy] = end
    years = []
    for fy, end in sorted(ends.items())[-MAX_YEARS:]:
        values = {field: series.get(end) for field, series in by_field.items()}
        if values["operating_income"] is not None and values["depreciation_amortization"] is not None:
            values["ebitda"] = values["operating_income"] + values["depreciation_amortization"]
        years.append(FiscalYear(fiscal_year=fy, period_end=end.isoformat(), **values))
    return years


# ------------------------------------------------------------------ HTTP
_gate = asyncio.Lock()
_last_request = 0.0


def _agent() -> str:
    agent = os.environ.get("SEC_USER_AGENT", "").strip()
    if not agent:
        log.error("SEC_USER_AGENT isn't set (the SEC requires 'AppName contact@example.com')")
        raise ProviderUnavailable("Company filings aren't available right now.")
    return agent


async def _get(url: str):
    global _last_request
    agent = _agent()
    async with _gate:                       # serialize + space requests under the SEC's rate limit
        wait = MIN_INTERVAL - (time.monotonic() - _last_request)
        if wait > 0:
            await asyncio.sleep(wait)
        _last_request = time.monotonic()
    async with httpx.AsyncClient(timeout=30, headers={"User-Agent": agent}) as client:
        resp = await client.get(url)
    if resp.status_code == 404:
        raise SymbolNotFound(url)
    if resp.status_code in (403, 429):
        log.warning("SEC refused %s (%s); check SEC_USER_AGENT and the request rate", url, resp.status_code)
        raise ProviderUnavailable("Company filings are busy right now; try again shortly.")
    resp.raise_for_status()
    return resp.json()


def _norm(symbol: str) -> str:
    return symbol.strip().upper().replace(".", "-")


async def _directory() -> dict:
    raw = await _get(TICKERS_URL)
    rows = [{"cik": int(r["cik_str"]), "symbol": str(r["ticker"]).upper(), "name": r["title"]} for r in raw.values()]
    return {"by_symbol": {r["symbol"]: r for r in rows}, "rows": rows}


class EdgarProvider:
    name = "sec-edgar"

    def __init__(self, quote_source=None):
        """quote_source: anything with `async quote(symbol)`; its failure never fails fundamentals."""
        self.quote_source = quote_source

    async def search(self, query: str) -> list[dict]:
        q = query.strip().upper()
        if not q:
            return []
        d = (await cached("edgar:tickers", 24 * 3600, _directory)).value
        exact = [r for r in d["rows"] if r["symbol"] == _norm(q)]
        prefix = [r for r in d["rows"] if r["symbol"].startswith(_norm(q)) and r not in exact]
        named = [r for r in d["rows"] if q in r["name"].upper() and r not in exact and r not in prefix]
        return [{"symbol": r["symbol"], "name": r["name"].title(), "sector": None, "demo": False}
                for r in (exact + prefix + named)[:10]]

    async def fundamentals(self, symbol: str) -> CompanyFundamentals:
        symbol = _norm(symbol)
        d = (await cached("edgar:tickers", 24 * 3600, _directory)).value
        entry = d["by_symbol"].get(symbol)
        if entry is None:
            raise SymbolNotFound(symbol)

        async def fetch():
            raw = await _get(FACTS_URL.format(cik=entry["cik"]))
            return {"name": raw.get("entityName"), "years": build_years(raw)}   # keep the small part, not the 10 MB

        res = await cached(f"edgar:facts:{entry['cik']}", 24 * 3600, fetch)
        if not res.value["years"]:
            raise ProviderUnavailable(f"No annual 10-K financial statements for {symbol} on EDGAR.")
        quote = None
        if self.quote_source is not None:
            try:
                quote = await self.quote_source.quote(symbol)
            except Exception as exc:
                log.info("no quote for %s: %s", symbol, exc)
        prov = Provenance(
            source="sec-edgar", retrieved_at=datetime.fromtimestamp(res.fetched_at, timezone.utc).isoformat(),
            stale=res.stale, license_note=LICENSE_NOTE,
            methodology="Annual 10-K figures as filed; the newest filing wins when a year is restated. Fiscal year is "
                        "the calendar year the period ends in. Dividends per share are as reported by each filing and "
                        "may not be adjusted for later splits. Missing figures are blank, never zero.")
        return CompanyFundamentals(symbol=symbol, name=res.value["name"] or entry["name"], sector=None,
                                   years=res.value["years"], provenance=prov, quote=quote)
