"""EDGAR provider: turning SEC company facts into fiscal years (no network)."""
import asyncio
from datetime import date

import pytest

from providers import edgar
from providers.base import ProviderUnavailable, SymbolNotFound
from providers.cache import invalidate


def row(end, val, *, start=None, form="10-K", filed=None):
    r = {"end": end, "val": val, "form": form, "filed": filed or f"{end[:4]}-12-31"}
    if start:
        r["start"] = start
    return r


def facts(**tags):
    """tags: tag -> {unit: [rows]}"""
    return {"entityName": "Acme Corp", "facts": {"us-gaap": {t: {"units": u} for t, u in tags.items()}}}


def test_fiscal_year_assignment():
    assert edgar.fiscal_year_of(date(2024, 9, 28)) == 2024
    assert edgar.fiscal_year_of(date(2024, 12, 31)) == 2024
    assert edgar.fiscal_year_of(date(2025, 1, 3)) == 2024        # 52/53-week year ending just after New Year
    assert edgar.fiscal_year_of(date(2025, 1, 31)) == 2025


def test_quarterly_and_ten_q_facts_are_ignored():
    f = facts(Revenues={"USD": [
        row("2023-12-31", 400, start="2023-01-01"),
        row("2023-12-31", 100, start="2023-10-01"),                       # a Q4 figure inside the 10-K
        row("2023-09-30", 90, start="2023-07-01", form="10-Q"),
        row("2023-12-31", 999, start="2023-01-01", form="10-Q"),
    ]}, NetIncomeLoss={"USD": [row("2023-12-31", 50, start="2023-01-01")]})
    (y,) = edgar.build_years(f)
    assert y.fiscal_year == 2023 and y.revenue == 400 and y.net_income == 50


def test_restated_year_takes_the_newest_filing():
    f = facts(Revenues={"USD": [row("2022-12-31", 300, start="2022-01-01", filed="2023-02-01"),
                                row("2022-12-31", 310, start="2022-01-01", filed="2024-02-01")]},
              NetIncomeLoss={"USD": [row("2022-12-31", 10, start="2022-01-01")]})
    assert edgar.build_years(f)[0].revenue == 310


def test_tag_change_over_time_is_followed_per_year():
    f = facts(SalesRevenueNet={"USD": [row("2016-12-31", 100, start="2016-01-01")]},
              RevenueFromContractWithCustomerExcludingAssessedTax={"USD": [row("2019-12-31", 150, start="2019-01-01")]},
              NetIncomeLoss={"USD": [row("2016-12-31", 5, start="2016-01-01"), row("2019-12-31", 8, start="2019-01-01")]})
    assert {y.fiscal_year: y.revenue for y in edgar.build_years(f)} == {2016: 100, 2019: 150}


def test_missing_tags_are_none_not_zero_and_payments_stay_positive():
    f = facts(NetCashProvidedByUsedInOperatingActivities={"USD": [row("2023-12-31", 80, start="2023-01-01")]},
              PaymentsToAcquirePropertyPlantAndEquipment={"USD": [row("2023-12-31", 30, start="2023-01-01")]})
    (y,) = edgar.build_years(f)
    assert y.operating_cash_flow - y.capital_expenditures == 50
    assert y.dividends_paid is None and y.share_repurchases is None and y.revenue is None


def test_balance_sheet_debt_goodwill_and_ebitda():
    inst = lambda end, v: row(end, v)
    f = facts(NetIncomeLoss={"USD": [row("2023-12-31", 5, start="2023-01-01")]},
              LongTermDebtNoncurrent={"USD": [inst("2023-12-31", 70)]},
              LongTermDebtCurrent={"USD": [inst("2023-12-31", 10)]},
              Goodwill={"USD": [inst("2023-12-31", 40)]},
              IntangibleAssetsNetExcludingGoodwill={"USD": [inst("2023-12-31", 5)]},
              OperatingIncomeLoss={"USD": [row("2023-12-31", 20, start="2023-01-01")]},
              DepreciationDepletionAndAmortization={"USD": [row("2023-12-31", 6, start="2023-01-01")]})
    (y,) = edgar.build_years(f)
    assert y.total_debt == 80 and y.goodwill_and_intangibles == 45 and y.ebitda == 26


def test_combined_debt_tag_beats_the_sum():
    f = facts(NetIncomeLoss={"USD": [row("2023-12-31", 5, start="2023-01-01")]},
              LongTermDebt={"USD": [row("2023-12-31", 90)]}, LongTermDebtNoncurrent={"USD": [row("2023-12-31", 70)]})
    assert edgar.build_years(f)[0].total_debt == 90


def test_per_share_and_share_units():
    f = facts(NetIncomeLoss={"USD": [row("2023-12-31", 5, start="2023-01-01")]},
              EarningsPerShareDiluted={"USD/shares": [row("2023-12-31", 1.25, start="2023-01-01")]},
              CommonStockDividendsPerShareDeclared={"USD/shares": [row("2023-12-31", 0.8, start="2023-01-01")]},
              WeightedAverageNumberOfDilutedSharesOutstanding={"shares": [row("2023-12-31", 4e9, start="2023-01-01")]})
    (y,) = edgar.build_years(f)
    assert (y.diluted_eps, y.dividends_per_share, y.diluted_shares) == (1.25, 0.8, 4e9)


def test_no_us_gaap_facts_means_no_years():
    assert edgar.build_years({"facts": {"ifrs-full": {}}}) == []
    assert edgar.build_years({}) == []


def test_only_the_last_ten_years_are_kept():
    rows = [row(f"{y}-12-31", y, start=f"{y}-01-01") for y in range(2000, 2024)]
    years = edgar.build_years(facts(NetIncomeLoss={"USD": rows}))
    assert [y.fiscal_year for y in years] == list(range(2014, 2024))


# ------------------------------------------------------------------ provider (HTTP stubbed)
@pytest.fixture
def sec(monkeypatch):
    invalidate("edgar:")
    monkeypatch.setenv("SEC_USER_AGENT", "TestApp test@example.invalid")
    calls = []
    directory = {"0": {"cik_str": 1, "ticker": "ACME", "title": "ACME CORP"},
                 "1": {"cik_str": 2, "ticker": "BRK-B", "title": "BERKSHIRE HATHAWAY INC"}}
    company = facts(NetIncomeLoss={"USD": [row("2023-12-31", 5, start="2023-01-01")]})

    async def fake_get(url):
        calls.append(url)
        return directory if url == edgar.TICKERS_URL else company

    monkeypatch.setattr(edgar, "_get", fake_get)
    return calls


def run(coro):
    return asyncio.run(coro)


def test_fundamentals_resolve_ticker_and_cache(sec):
    p = edgar.EdgarProvider()
    c = run(p.fundamentals("acme"))
    assert c.name == "Acme Corp" and c.latest.net_income == 5 and c.quote is None
    assert c.provenance.source == "sec-edgar" and not c.provenance.demo
    run(p.fundamentals("ACME"))
    assert len(sec) == 2                                              # tickers once, facts once


def test_class_share_symbol_with_a_dot(sec):
    assert run(edgar.EdgarProvider().fundamentals("BRK.B")).symbol == "BRK-B"


def test_unknown_symbol_is_not_found(sec):
    with pytest.raises(SymbolNotFound):
        run(edgar.EdgarProvider().fundamentals("NOPE"))


def test_search_orders_exact_prefix_then_name(sec):
    res = run(edgar.EdgarProvider().search("ac"))
    assert [r["symbol"] for r in res] == ["ACME"]
    assert [r["symbol"] for r in run(edgar.EdgarProvider().search("berkshire"))] == ["BRK-B"]


def test_quote_source_failure_does_not_fail_fundamentals(sec):
    class Down:
        async def quote(self, symbol):
            raise ProviderUnavailable("down")
    assert run(edgar.EdgarProvider(quote_source=Down()).fundamentals("ACME")).quote is None


def test_company_with_no_annual_statements_is_unavailable(sec, monkeypatch):
    async def fake_get(url):
        return ({"0": {"cik_str": 1, "ticker": "ACME", "title": "ACME"}} if url == edgar.TICKERS_URL
                else {"entityName": "Acme", "facts": {}})
    monkeypatch.setattr(edgar, "_get", fake_get)
    invalidate("edgar:")
    with pytest.raises(ProviderUnavailable):
        run(edgar.EdgarProvider().fundamentals("ACME"))


def test_missing_user_agent_is_refused_without_leaking_the_setting(monkeypatch):
    monkeypatch.delenv("SEC_USER_AGENT", raising=False)
    with pytest.raises(ProviderUnavailable) as exc:
        run(edgar._get("https://data.sec.gov/x"))
    assert "SEC_USER_AGENT" not in str(exc.value)


# ------------------------------------------------------------------ registry wiring
def test_edgar_mode_routes_statements_to_edgar_and_prices_to_tiingo(monkeypatch):
    from providers import registry
    monkeypatch.setenv("TIINGO_API_KEY", "x")
    monkeypatch.setenv("MARKET_DATA_MODE", "live")
    monkeypatch.setenv("FUNDAMENTALS_PROVIDER", "edgar")
    registry.providers.cache_clear()
    try:
        p = registry.providers()
        assert isinstance(p.fundamentals_for("AAPL"), edgar.EdgarProvider)
        assert p.prices_for("AAPL") is p.live
        assert p.fundamentals_for("DEMO-ACME") is p.demo and p.prices_for("DEMO-ACME") is p.demo
    finally:
        registry.providers.cache_clear()


def test_default_mode_is_unchanged(monkeypatch):
    from providers import registry
    monkeypatch.setenv("TIINGO_API_KEY", "x")
    monkeypatch.setenv("MARKET_DATA_MODE", "live")
    monkeypatch.delenv("FUNDAMENTALS_PROVIDER", raising=False)
    registry.providers.cache_clear()
    try:
        p = registry.providers()
        assert p.fundamentals_for("AAPL") is p.live and p.edgar is None
    finally:
        registry.providers.cache_clear()
