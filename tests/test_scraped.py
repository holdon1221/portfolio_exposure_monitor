import asyncio
import json
from datetime import datetime, timezone
from decimal import Decimal

import pytest

from portfolio_monitor.adapters import check_distinct_credentials
from portfolio_monitor.adapters.common import ParseError, ProviderError, guarded_fetch
from portfolio_monitor.adapters.scraped import ScrapedAdapter, parse_amount
from portfolio_monitor.config import AccountConfig, ConfigError
from portfolio_monitor.models import CashQuality, FetchStatus, InstrumentKey, NavQuality

ACC = "99999999-9999-4999-8999-999999999999"
NOW = datetime(2026, 12, 1, 0, 0, tzinfo=timezone.utc)
ISA = "111-22-333444"
PENSION = "111-22-555666"

B = "miraeasset"
ACCOUNTS = {"brokerId": B, "accounts": [
    {"brokerId": B, "accountNumber": ISA, "accountType": "ISA", "totalAssetRaw": "8,987,000원"},
    {"brokerId": B, "accountNumber": PENSION, "accountType": "연금저축", "totalAssetRaw": "3,000,000원"},
]}
HOLDINGS = {"brokerId": B, "holdings": [
    {"brokerId": B, "accountNumber": ISA, "category": "domestic_stock", "productName": "KODEX 200",
     "productCode": "A069500", "quantityRaw": "100주", "currentPriceRaw": "35,000",
     "evaluationAmountRaw": "3,500,000원"},
    {"brokerId": B, "accountNumber": ISA, "category": "foreign_stock", "productName": "Apple", "productCode": "AAPL",
     "currency": "USD", "quantityRaw": "10", "currentPriceRaw": "170.50", "evaluationAmountRaw": "2,387,000",
     "nativeEvaluationAmountRaw": "1,705.00", "fxRateRaw": "1,400"},
    {"brokerId": B, "accountNumber": ISA, "category": "fund", "productName": "미래에셋 펀드",
     "productCode": "K55101BT3740", "quantityRaw": "1,000,000좌", "evaluationAmountRaw": "1,100,000원"},
    {"brokerId": B, "accountNumber": ISA, "category": "cash", "productName": "예수금",
     "evaluationAmountRaw": "2,000,000원"},
    {"brokerId": B, "accountNumber": PENSION, "category": "fund", "productName": "연금펀드",
     "productCode": "K55101BT9999", "quantityRaw": "500좌", "evaluationAmountRaw": "3,000,000원"},
]}


def fake_call(accounts=ACCOUNTS, holdings=HOLDINGS, calls=None):
    async def call(socket, tool, args, timeout):
        if calls is not None:
            calls.append((socket, tool, args))
        if isinstance(accounts, Exception) and tool == "get_normalized_accounts":
            raise accounts
        return accounts if tool == "get_normalized_accounts" else holdings
    return call


def make(call, number=ISA, confirmed=True, provider="mirae", account_type=None):
    return ScrapedAdapter(ACC, provider, {"socket": "/run/pem/mirae.sock", "account_number": number},
                          clock=lambda: NOW, nav_confirmed=confirmed, call=call, account_type=account_type)


def run(adapter):
    return asyncio.run(guarded_fetch(ACC, 10, adapter.fetch, now=lambda: NOW))


@pytest.mark.parametrize("raw,units,expected", [
    ("10,500,000원", ("원", "KRW"), "10500000"), ("-1,234", (), "-1234"), ("(1,234)", (), "-1234"),
    ("1,234.56 USD", ("USD",), "1234.56"), ("100주", ("주", "좌"), "100"), ("₩5,000", ("원", "KRW"), "5000"),
    (" 7 ", (), "7"), ("1234567", (), "1234567"), ("+0.5", (), "0.5"),
])
def test_parse_amount(raw, units, expected):
    assert parse_amount(raw, "x", units) == Decimal(expected)


@pytest.mark.parametrize("raw,units", [
    ("", ()), ("-", ()), ("abc", ()), ("1.2.3", ()), ("NaN", ()), (None, ()), (True, ()), ("1,2,3원", ("원",)),
    ("(-1,234)", ()), ("1,23", ()), ("12,3456", ()), ("1,234 USD", ("원", "KRW")), ("100주", ()), ("+12.5%", ()),
    ("1,234원원", ("원",)), ("1 234", ()), ("₩5,000원", ("원", "KRW")), ("1,234 원 원", ("원",)),
])
def test_parse_amount_rejects(raw, units):
    with pytest.raises(ParseError):
        parse_amount(raw, "x", units)


def test_isa_account_itemized():
    calls = []
    fetch = run(make(fake_call(calls=calls)))
    assert fetch.status is FetchStatus.OK
    assert [c[1] for c in calls] == ["get_normalized_accounts", "get_normalized_holdings"]
    assert calls[1][2] == {"accountNumber": ISA}
    assert fetch.equity_reported == {"KRW": Decimal("8987000")}
    assert fetch.cash == {} and fetch.cash_quality is CashQuality.MISSING
    by_key = {p.position_key: p for p in fetch.positions}
    assert set(by_key) == {"domestic_stock:069500:KRW", "foreign_stock:AAPL:USD", "fund:K55101BT3740:unknown"}
    assert fetch.detail["unconverted_cash"] == {"unknown": "2000000"}
    assert by_key["domestic_stock:069500:KRW"].quantity == Decimal("100")
    assert by_key["foreign_stock:AAPL:USD"].market_value == Decimal("1705.00")
    assert by_key["foreign_stock:AAPL:USD"].currency == "USD"
    assert by_key["foreign_stock:AAPL:USD"].extra["value_krw"] == Decimal("2387000")
    assert by_key["fund:K55101BT3740:unknown"].instrument == InstrumentKey("fund", "SCRAPED", "K55101BT3740")
    assert fetch.detail["non_holding_remainder_krw"] == Decimal("0")
    assert fetch.nav_quality is NavQuality.PROXY


def test_pension_account_selected_separately():
    deposit = {"brokerId": B, "accountNumber": PENSION, "category": "cash", "currency": "KRW",
               "evaluationAmountRaw": "0원"}
    holdings = {"brokerId": B, "holdings": [*HOLDINGS["holdings"], deposit]}
    fetch = run(make(fake_call(holdings=holdings), number=PENSION, account_type="pension"))
    assert [(p.position_key, p.instrument.venue) for p in fetch.positions] == [("fund:K55101BT9999:unknown", "SCRAPED")]
    assert fetch.equity_reported == {"KRW": Decimal("3000000")}
    assert fetch.detail["non_holding_remainder_krw"] == Decimal("0")
    assert fetch.nav_quality is NavQuality.PROXY
    missing = run(make(fake_call(), number=PENSION, account_type="pension"))
    assert missing.nav_quality is NavQuality.INDETERMINATE and not missing.detail["reconciliation"]["deposit_reported"]


def test_mirae_never_guesses_an_unverified_account_or_holding_owner():
    assert run(make(fake_call(), account_type="pension")).error_code == "account_type_unverified"
    holdings = {"brokerId": B, "holdings": [{**HOLDINGS["holdings"][0], "accountNumber": "unknown"}]}
    fetch = run(make(fake_call(holdings=holdings), account_type="isa"))
    assert fetch.error_code == "holding_account_unverified" and not fetch.positions


def test_unconfirmed_rule_is_indeterminate():
    assert run(make(fake_call(), confirmed=False)).nav_quality is NavQuality.INDETERMINATE


@pytest.mark.parametrize("total", ["5,000,000", "10,500,000"])
def test_unexplained_difference_is_indeterminate(total):
    accounts = json.loads(json.dumps(ACCOUNTS))
    accounts["accounts"][0]["totalAssetRaw"] = total
    fetch = run(make(fake_call(accounts=accounts)))
    assert fetch.status is FetchStatus.OK and fetch.nav_quality is NavQuality.INDETERMINATE
    assert fetch.detail["reconciliation"]["itemized_matches_total"] is False


def test_foreign_rows_need_native_value_and_rate():
    holdings = json.loads(json.dumps(HOLDINGS))
    del holdings["holdings"][1]["nativeEvaluationAmountRaw"]
    fetch = run(make(fake_call(holdings=holdings)))
    assert fetch.nav_quality is NavQuality.INDETERMINATE
    assert fetch.detail["reconciliation"]["foreign_values_in_krw"] is False
    holdings = json.loads(json.dumps(HOLDINGS))
    holdings["holdings"][1]["evaluationAmountRaw"] = "1,705"
    fetch = run(make(fake_call(holdings=holdings)))
    assert fetch.detail["reconciliation"]["foreign_values_in_krw"] is False


@pytest.mark.parametrize("target", ["accounts", "holdings", "account_row", "holding_row"])
def test_broker_identity_is_checked(target):
    accounts, holdings = json.loads(json.dumps(ACCOUNTS)), json.loads(json.dumps(HOLDINGS))
    {"accounts": lambda: accounts.update(brokerId="shinhansec"),
     "holdings": lambda: holdings.update(brokerId="shinhansec"),
     "account_row": lambda: accounts["accounts"][1].update(brokerId="shinhansec"),
     "holding_row": lambda: holdings["holdings"][4].update(brokerId="shinhansec")}[target]()
    assert run(make(fake_call(accounts=accounts, holdings=holdings))).error_code == "broker_mismatch"


def test_unresolved_or_quantityless_items_are_indeterminate():
    holdings = json.loads(json.dumps(HOLDINGS))
    holdings["holdings"].append({"brokerId": B, "accountNumber": ISA, "category": "financial_product",
                                 "productName": "ELS 1234", "evaluationAmountRaw": "100,000"})
    fetch = run(make(fake_call(holdings=holdings)))
    assert fetch.status is FetchStatus.OK and fetch.nav_quality is NavQuality.INDETERMINATE
    unresolved = [p for p in fetch.positions if p.instrument.kind == "unresolved"]
    assert len(unresolved) == 1 and "ELS" not in unresolved[0].instrument.symbol


def test_account_not_found_and_duplicates():
    assert run(make(fake_call(), number="999-99-999999")).error_code == "account_not_found"
    dup = {"brokerId": B, "accounts": ACCOUNTS["accounts"] + [dict(ACCOUNTS["accounts"][0])]}
    assert run(make(fake_call(accounts=dup))).error_code == "duplicate_account"


@pytest.mark.parametrize("mutate,code", [
    (lambda h: h["holdings"][0].update(category="weird"), "unexpected_item"),
    (lambda h: h["holdings"][0].update(evaluationAmountRaw="n/a"), "bad_number"),
    (lambda h: h["holdings"][0].pop("quantityRaw"), "missing_quantity"),
    (lambda h: h["holdings"].append(dict(h["holdings"][0])), "duplicate_item"),
    (lambda h: h.update(holdings={}), "unexpected_shape"),
])
def test_malformed_holdings_fail(mutate, code):
    holdings = json.loads(json.dumps(HOLDINGS))
    mutate(holdings)
    fetch = run(make(fake_call(holdings=holdings)))
    assert fetch.status is FetchStatus.PARSE_FAILED and fetch.error_code == code and fetch.positions == []


def test_bridge_errors_never_yield_balances():
    fetch = run(make(fake_call(accounts=ProviderError("bridge_unavailable"))))
    assert fetch.status is FetchStatus.FAILED and fetch.error_code == "bridge_unavailable"
    assert fetch.cash == {} and fetch.equity_reported is None


def test_raw_omits_account_numbers_and_names():
    fetch = run(make(fake_call()))
    text = json.dumps([r.payload for r in fetch.raw], ensure_ascii=False)
    for secret in ("111-22", "333444", "KODEX", "Apple", "펀드"):
        assert secret not in text


def test_scraped_accounts_need_distinct_numbers():
    a = AccountConfig(id=ACC, provider="mirae", type="isa", label="ISA", secret="m1")
    b = AccountConfig(id="12121212-1212-4212-8212-121212121212", provider="mirae", type="pension", label="P",
                      secret="m2")
    check_distinct_credentials([a, b], {"m1": {"socket": "/s", "account_number": ISA},
                                        "m2": {"socket": "/s", "account_number": PENSION}})
    with pytest.raises(ConfigError):
        check_distinct_credentials([a, b], {"m1": {"socket": "/s", "account_number": ISA},
                                            "m2": {"socket": "/s", "account_number": ISA.replace("-", "")}})


def test_foreign_cash_uses_native_amount_or_flags():
    holdings = json.loads(json.dumps(HOLDINGS))
    holdings["holdings"].append({"brokerId": B, "accountNumber": ISA, "category": "cash", "currency": "USD",
                                 "evaluationAmountRaw": "140,000", "nativeEvaluationAmountRaw": "100.00",
                                 "fxRateRaw": "1,400"})
    accounts = json.loads(json.dumps(ACCOUNTS))
    accounts["accounts"][0]["totalAssetRaw"] = "9,127,000"
    fetch = run(make(fake_call(accounts=accounts, holdings=holdings)))
    assert fetch.cash == {"USD": Decimal("100.00")}
    assert fetch.nav_quality is NavQuality.PROXY
    del holdings["holdings"][-1]["fxRateRaw"]
    fetch = run(make(fake_call(accounts=accounts, holdings=holdings)))
    assert fetch.cash == {"USD": Decimal("100.00")} and fetch.cash_quality is CashQuality.MISSING
    assert fetch.nav_quality is NavQuality.INDETERMINATE


def test_native_amount_mistaken_for_krw_is_flagged():
    holdings = json.loads(json.dumps(HOLDINGS))
    holdings["holdings"][1].update(evaluationAmountRaw="0.50", nativeEvaluationAmountRaw="0.50", fxRateRaw="1")
    fetch = run(make(fake_call(holdings=holdings)))
    assert fetch.detail["reconciliation"]["foreign_values_in_krw"] is False
    assert fetch.nav_quality is NavQuality.INDETERMINATE


def test_cash_without_currency_but_fx_fields_is_flagged():
    holdings = json.loads(json.dumps(HOLDINGS))
    holdings["holdings"][3].update(nativeEvaluationAmountRaw="1,428.57", fxRateRaw="1,400")
    fetch = run(make(fake_call(holdings=holdings)))
    assert fetch.cash == {}
    assert fetch.detail["reconciliation"]["foreign_values_in_krw"] is False
    assert fetch.nav_quality is NavQuality.INDETERMINATE


def test_regression_missing_currency_is_not_attributed_to_krw():
    from portfolio_monitor.exposure.valuation import Market, value_account
    accounts, holdings = json.loads(json.dumps(ACCOUNTS)), json.loads(json.dumps(HOLDINGS))
    accounts["accounts"][0]["totalAssetRaw"] = "8,992,000원"
    holdings["holdings"].append({"brokerId": B, "accountNumber": ISA, "category": "foreign_stock",
                                 "productName": "Synthetic", "productCode": "ABCD", "quantityRaw": "1",
                                 "evaluationAmountRaw": "5,000원"})
    fetch = run(make(fake_call(accounts=accounts, holdings=holdings)))
    by_category = {p.extra["category"]: p for p in fetch.positions}
    assert by_category["foreign_stock"].extra["currency_reported"] is False
    assert by_category["fund"].extra["currency_reported"] is False
    assert by_category["domestic_stock"].extra["currency_reported"] is True
    assert fetch.detail["cash_currency_reported"] is False and "KRW" not in fetch.cash
    from portfolio_monitor.classification.resolver import rule_classification
    result = value_account(fetch, Market({}, {"KRW": Decimal(1), "USD": Decimal(1400)}), rule_classification,
                           lambda k: None)
    assert result.currencies["unknown|unknown"]["krw"] == Decimal(3_105_000) and not result.currency_complete
    assert "KRW|security" in result.currencies and "KRW|fiat" not in result.currencies
    cash = [leaf for leaf in result.leaves if leaf.classification.asset_class == "Cash"]
    assert sum(leaf.exposure for leaf in cash) == Decimal(2_000_000)


def test_regression_unreported_fund_currency_never_prices_in_krw():
    from portfolio_monitor.exposure.valuation import Market, value_account
    accounts, holdings = json.loads(json.dumps(ACCOUNTS)), json.loads(json.dumps(HOLDINGS))
    holdings["holdings"][2]["productCode"] = "KABCDEFGHIJK"
    holdings["holdings"][2]["currentPriceRaw"] = "0.00002"
    fetch = run(make(fake_call(accounts=accounts, holdings=holdings)))
    fund = next(p for p in fetch.positions if p.instrument.symbol == "KABCDEFGHIJK")
    assert fund.instrument.venue == "SCRAPED"
    assert fund.currency is None and fund.price is None and fund.extra["currency_reported"] is False
    result = value_account(fetch, Market({}, {"KRW": Decimal(1), "USD": Decimal(1400)}), lambda k: None,
                           lambda k: None)
    assert "unattributed|unattributed" not in result.currencies
    from portfolio_monitor.exposure.valuation import Quote
    quoted = value_account(fetch, Market({fund.instrument: Quote(Decimal(1), "KRW", "nav")},
                                         {"KRW": Decimal(1), "USD": Decimal(1400)}), lambda k: None, lambda k: None)
    assert "unattributed|unattributed" not in quoted.currencies and quoted.nav_krw == result.nav_krw


def test_regression_unlisted_scraped_cash_currency_stays_unknown():
    holdings = json.loads(json.dumps(HOLDINGS))
    holdings["holdings"].append({"brokerId": B, "accountNumber": ISA, "category": "cash", "currency": "USDT",
                                 "evaluationAmountRaw": "140,000", "nativeEvaluationAmountRaw": "100.00",
                                 "fxRateRaw": "1,400"})
    accounts = json.loads(json.dumps(ACCOUNTS))
    accounts["accounts"][0]["totalAssetRaw"] = "9,127,000"
    fetch = run(make(fake_call(accounts=accounts, holdings=holdings)))
    assert fetch.status is FetchStatus.OK and fetch.cash.get("USDT") == Decimal("100.00")


def test_regression_overlapping_alias_units_parse_whole_suffixes():
    from portfolio_monitor.models import CURRENCIES, configure_currencies
    saved = (tuple(CURRENCIES["fiat"]), dict(CURRENCIES["aliases"]))
    try:
        configure_currencies(saved[0], {"XKRW": "KRW", "SD": "USD"})
        plain = json.loads(json.dumps(HOLDINGS))
        for h in plain["holdings"]:
            if h["category"] == "cash" and not h.get("currency"):
                h["currency"] = "KRW"
        base = run(make(fake_call(holdings=plain)))
        holdings = json.loads(json.dumps(plain))
        for h in holdings["holdings"]:
            if h["category"] == "domestic_stock":
                h["currency"], h["currentPriceRaw"] = "XKRW", "35,000 XKRW"
            if h["category"] == "foreign_stock":
                h["currency"] = "SD"
                h["currentPriceRaw"], h["nativeEvaluationAmountRaw"] = "170.50 USD", "1,705.00 USD"
        aliased = run(make(fake_call(holdings=holdings)))
        assert aliased.status is base.status
        assert {p.position_key: (p.price, p.market_value) for p in aliased.positions} == \
            {p.position_key: (p.price, p.market_value) for p in base.positions}
        assert {p.currency for p in aliased.positions} == {"XKRW", "SD", None}
        configure_currencies(saved[0], {"USD2": "USD"})
        digits = json.loads(json.dumps(plain))
        for h in digits["holdings"]:
            if h["category"] == "foreign_stock":
                h["currency"] = "USD2"
                h["currentPriceRaw"], h["nativeEvaluationAmountRaw"] = "170.50 USD2", "1,705.00 USD2"
        numbered = run(make(fake_call(holdings=digits)))
        assert numbered.status is base.status
        assert {p.position_key: p.price for p in numbered.positions} == {p.position_key: p.price for p in base.positions}
        assert {p.currency for p in numbered.positions} == {"KRW", "USD2", None}
    finally:
        configure_currencies(*saved)


def test_regression_scraped_rows_apply_configured_aliases():
    from portfolio_monitor.models import CURRENCIES, configure_currencies
    saved = (tuple(CURRENCIES["fiat"]), dict(CURRENCIES["aliases"]))
    try:
        configure_currencies(saved[0], {"WON": "KRW", "USX": "USD"})
        plain = json.loads(json.dumps(HOLDINGS))
        for h in plain["holdings"]:
            if h["category"] == "cash" and not h.get("currency"):
                h["currency"] = "KRW"
        base = run(make(fake_call(holdings=plain)))
        holdings = json.loads(json.dumps(plain))
        for h in holdings["holdings"]:
            h["currency"] = {"USD": "USX", "KRW": "WON"}.get(h.get("currency"), h.get("currency"))
            if h["currency"] == "USX":
                for field in ("nativeEvaluationAmountRaw", "currentPriceRaw"):
                    if h.get(field):
                        h[field] = f"{h[field]} USX"
        aliased = run(make(fake_call(holdings=holdings)))
        assert aliased.status is base.status
        assert {p.position_key: (p.price, p.market_value) for p in aliased.positions} == \
            {p.position_key: (p.price, p.market_value) for p in base.positions}
        assert {p.currency for p in aliased.positions} == {"KRW", "USX", None}
        assert aliased.cash == {"WON": base.cash["KRW"]}
        assert aliased.nav_quality == base.nav_quality and aliased.cash_quality == base.cash_quality
        assert {p.instrument for p in aliased.positions} >= {p.instrument for p in base.positions
                                                             if p.extra.get("currency_reported")}
    finally:
        configure_currencies(*saved)


@pytest.mark.parametrize("code", ["KRW", "WON"])
def test_scraped_krw_rejects_contradictory_native_amount_or_rate(code):
    from portfolio_monitor.classification.resolver import Classifier
    from portfolio_monitor.exposure.valuation import Market, value_account
    from portfolio_monitor.models import CURRENCIES, configure_currencies

    saved = (tuple(CURRENCIES["fiat"]), dict(CURRENCIES["aliases"]))
    configure_currencies(saved[0], {"WON": "KRW"})
    try:
        adapter = make(fake_call())
        values = {"currency": code, "evaluationAmountRaw": "140000", "nativeEvaluationAmountRaw": "100",
                  "fxRateRaw": "1400"}
        items = [{"category": "cash", **values},
                 {"category": "fund", "productCode": "SYNTHFUND", "quantityRaw": "1", **values}]
        for native, fx in [("100", "1400"), ("100", "1"), ("100", "N/A"), ("N/A", "1")]:
            for item in items:
                item["nativeEvaluationAmountRaw"] = native
                item["fxRateRaw"] = fx
            fetch = adapter._build({"totalAssetRaw": "280000"}, items, NOW, NOW)
            assert fetch.cash == {} and fetch.cash_quality is CashQuality.MISSING
            assert not fetch.detail["reconciliation"]["foreign_values_in_krw"]
            result = value_account(fetch, Market({}, {"KRW": Decimal(1)}), Classifier({}), lambda k: None)
            assert {key: (row["native"], row["krw"]) for key, row in result.currencies.items()} == {
                f"{code}|fiat": (None, Decimal(140000)),
                f"{code}|security": (None, Decimal(140000)),
            }
            assert result.nav_krw == Decimal(280000) and result.nav_quality == "indeterminate"
            assert not result.currency_complete
    finally:
        configure_currencies(*saved)


def test_regression_unconvertible_cash_and_krw_aliases_stay_visible():
    from portfolio_monitor.classification.resolver import Classifier
    from portfolio_monitor.exposure.valuation import Market, value_account
    from portfolio_monitor.models import CURRENCIES, configure_currencies
    saved = (tuple(CURRENCIES["fiat"]), dict(CURRENCIES["aliases"]))
    try:
        configure_currencies(saved[0], {"WON": "KRW"})
        holdings = json.loads(json.dumps(HOLDINGS))
        for h in holdings["holdings"]:
            if h["category"] == "cash" and not h.get("currency"):
                h["currency"] = "KRW"
        holdings["holdings"].append({"brokerId": B, "accountNumber": ISA, "category": "cash", "currency": "XCG",
                                     "evaluationAmountRaw": "10000 WON"})
        fetch = run(make(fake_call(holdings=holdings)))
        assert fetch.status is FetchStatus.OK and fetch.detail["unconverted_cash"] == {"XCG": "10000"}
        result = value_account(fetch, Market({}, {"KRW": Decimal(1), "USD": Decimal(1400)}), Classifier({}),
                               lambda k: None)
        row = result.currencies["XCG|unknown"]
        assert row["krw"] == Decimal(10000) and row["native"] is None and not result.currency_complete
        cash = [leaf for leaf in result.leaves if leaf.entity == "cash:XCG"]
        assert [(leaf.classification.asset_class, leaf.exposure) for leaf in cash] == [("Cash", Decimal(10000))]
        assert not any(leaf.classification.asset_class == "Unknown data" and leaf.entity.startswith("remainder")
                       for leaf in result.leaves)
    finally:
        configure_currencies(*saved)


def test_regression_scraped_fund_keys_retain_existing_classification_evidence():
    from portfolio_monitor.adapters.scraped import _instrument
    from portfolio_monitor.classification.resolver import Classifier
    key, _ = _instrument({"category": "fund", "productCode": "K55101BT3740"})
    assert key == InstrumentKey("fund", "SCRAPED", "K55101BT3740")
    assert Classifier({})(key) is None
    classified = Classifier({("fund", "KR", key.symbol): {
        "classification_id": 1, "asset_class": "Fixed Income", "sector": None, "industry_group": None,
        "industry": None, "sub_industry": None, "entity": None, "fund": 1,
    }})
    assert classified(key).asset_class == "Fixed Income" and classified.used == {"1"}
    first = _instrument({"category": "fund", "productCode": "ABC", "productName": "A fund"})[0]
    second = _instrument({"category": "fund", "productCode": "ABC", "productName": "B fund"})[0]
    assert first.kind == second.kind == "unresolved" and first != second


def test_regression_reconciled_sub_unit_fx_rates_are_accepted():
    holdings = json.loads(json.dumps(HOLDINGS))
    for h in holdings["holdings"]:
        if h["category"] == "cash" and not h.get("currency"):
            h["currency"] = "KRW"
    holdings["holdings"].append({"brokerId": B, "accountNumber": ISA, "category": "cash", "currency": "IDR",
                                 "evaluationAmountRaw": "10,000", "nativeEvaluationAmountRaw": "100,000",
                                 "fxRateRaw": "0.10"})
    fetch = run(make(fake_call(holdings=holdings)))
    assert fetch.status is FetchStatus.OK and fetch.cash.get("IDR") == Decimal(100000)
    from portfolio_monitor.classification.resolver import Classifier
    from portfolio_monitor.exposure.valuation import Market, value_account
    result = value_account(fetch, Market({}, {"KRW": Decimal(1), "USD": Decimal(1400)}), Classifier({}),
                           lambda k: None)
    assert result.currencies["IDR|fiat"]["krw"] == Decimal(10000)
    zero = json.loads(json.dumps(holdings))
    zero["holdings"][-1].update({"evaluationAmountRaw": "900", "nativeEvaluationAmountRaw": "0", "fxRateRaw": "0.055"})
    assert "IDR" not in run(make(fake_call(holdings=zero))).cash
    placeholder = json.loads(json.dumps(holdings))
    placeholder["holdings"][-1].update({"nativeEvaluationAmountRaw": "10,000", "fxRateRaw": "1"})
    assert "IDR" not in run(make(fake_call(holdings=placeholder))).cash


def test_regression_broker_krw_cash_reconciles_and_reported_native_survives():
    from portfolio_monitor.classification.resolver import Classifier
    from portfolio_monitor.exposure.valuation import Market, Quote, value_account
    holdings = json.loads(json.dumps(HOLDINGS))
    holdings["holdings"].append({"brokerId": B, "accountNumber": ISA, "category": "cash", "currency": "USD",
                                 "evaluationAmountRaw": "140,000", "nativeEvaluationAmountRaw": "100.00",
                                 "fxRateRaw": "1,400"})
    accounts = json.loads(json.dumps(ACCOUNTS))
    accounts["accounts"][0]["totalAssetRaw"] = "9,127,000"
    fetch = run(make(fake_call(accounts=accounts, holdings=holdings)))
    moved = value_account(fetch, Market({}, {"KRW": Decimal(1), "USD": Decimal(1410)}), Classifier({}), lambda k: None)
    assert moved.nav_quality != "indeterminate"
    assert not [leaf for leaf in moved.leaves if leaf.classification.asset_class == "Unknown data"
                and leaf.entity.startswith("remainder")]
    aapl = next(p for p in fetch.positions if p.instrument.symbol == "AAPL")
    no_usd = value_account(fetch, Market({aapl.instrument: Quote(Decimal("238700"), "KRW", "live")}, {"KRW": Decimal(1)}),
                           Classifier({}), lambda k: None)
    assert no_usd.currencies["USD|security"]["native"] == aapl.market_value


@pytest.mark.parametrize("broker_rate", ["1400", None, "N/A"])
def test_scraped_cash_and_fund_preserve_broker_values_and_use_current_fx(broker_rate):
    from portfolio_monitor.classification.resolver import Classifier
    from portfolio_monitor.exposure.valuation import Market, Quote, value_account

    adapter = make(fake_call())
    values = {"currency": "USD", "evaluationAmountRaw": "140000", "nativeEvaluationAmountRaw": "100 USD"}
    if broker_rate is not None:
        values["fxRateRaw"] = broker_rate
    fetch = adapter._build({"totalAssetRaw": "280000"}, [
        {"category": "cash", **values},
        {"category": "fund", "productCode": "SYNTHFUND", "quantityRaw": "1", **values},
    ], NOW, NOW)
    result = value_account(fetch, Market({}, {"KRW": Decimal(1), "USD": Decimal(1500)}),
                           Classifier({}), lambda k: None)
    assert {key: (row["native"], row["krw"]) for key, row in result.currencies.items()} == {
        "USD|fiat": (Decimal(100), Decimal(150000)),
        "USD|security": (Decimal(100), Decimal(150000)),
        "unattributed|unattributed": (None, Decimal(-20000)),
    }
    assert result.nav_krw == Decimal(280000)
    if broker_rate == "1400":
        assert result.nav_quality == "proxy" and result.currency_complete
    else:
        assert result.nav_quality == "indeterminate" and not result.currency_complete
        assert fetch.cash_quality is CashQuality.MISSING
    prices = {fetch.positions[0].instrument: Quote(Decimal(120), "GBP", "live")}
    fallback = value_account(fetch, Market(prices, {"KRW": Decimal(1)}), Classifier({}), lambda k: None)
    assert {key: (row["native"], row["krw"]) for key, row in fallback.currencies.items()} == {
        "USD|fiat": (Decimal(100), Decimal(140000)),
        "USD|security": (Decimal(100), Decimal(140000)),
    }


def test_scraped_foreign_holding_without_native_amount_ignores_malformed_broker_rate():
    holdings = json.loads(json.dumps(HOLDINGS))
    holding = holdings["holdings"][1]
    del holding["nativeEvaluationAmountRaw"]
    holding["fxRateRaw"] = "N/A"
    fetch = run(make(fake_call(holdings=holdings)))
    assert fetch.status is FetchStatus.OK and fetch.nav_quality is NavQuality.INDETERMINATE
    assert fetch.equity_reported == {"KRW": Decimal(8987000)}
    aapl = next(p for p in fetch.positions if p.instrument.symbol == "AAPL")
    assert aapl.market_value is None and aapl.extra["value_krw"] == Decimal(2387000)


@pytest.mark.parametrize("provider", ["shinhan", "mirae"])
def test_regression_legacy_scraped_fetches_replay_unverified_currencies_as_unknown(tmp_path, provider):
    from portfolio_monitor.classification.resolver import Classifier
    from portfolio_monitor.exposure.valuation import Market, value_account
    from portfolio_monitor.models import AccountFetch, Position
    from portfolio_monitor.storage import repo
    from portfolio_monitor.storage.db import connect, migrate
    account = AccountConfig(id="cccccccc-cccc-4ccc-8ccc-cccccccccccc", provider=provider, type="isa", label="M",
                            secret="m")
    legacy = AccountFetch(account_id=account.id, status=FetchStatus.OK, requested_at=NOW, received_at=NOW,
                          cash={"KRW": Decimal(1000)}, cash_quality=CashQuality.EXACT, nav_quality=NavQuality.PROXY,
                          equity_reported={"KRW": Decimal(4000)},
                          positions=[Position("fund:K55101BT3740:KRW", InstrumentKey("fund", "KR", "K55101BT3740"),
                                              Decimal(1), "KRW", None, Decimal(2000), extra={"value_krw": "2000"}),
                                     Position("domestic_stock:069500:KRW", InstrumentKey("stock", "XKRX", "069500"),
                                              Decimal(1), "KRW", Decimal(1000), Decimal(1000),
                                              extra={"value_krw": "1000"})])
    conn = connect(tmp_path / "m.db")
    migrate(conn)
    repo.register_account(conn, account, NOW)
    run_id = repo.record_fetch(conn, legacy, NOW, 0, NOW)
    loaded = repo.load_fetch(conn, run_id)
    assert json.loads(conn.execute("SELECT cash FROM account_snapshots WHERE run_id = ?", (run_id,)).fetchone()[0]) \
        == {"KRW": "1000"}
    conn.close()
    assert loaded.cash == {} and loaded.cash_quality is CashQuality.MISSING
    assert loaded.detail["unconverted_cash"] == {"unknown": "1000"}
    by_key = {p.position_key: p for p in loaded.positions}
    assert by_key["fund:K55101BT3740:KRW"].extra["currency_reported"] is False
    assert "currency_reported" not in by_key["domestic_stock:069500:KRW"].extra
    result = value_account(loaded, Market({}, {"KRW": Decimal(1)}), Classifier({}), lambda k: None)
    assert {key: (row["native"], row["krw"]) for key, row in result.currencies.items()} == {
        "unknown|unknown": (None, Decimal(3000)),
        "KRW|security": (Decimal(1000), Decimal(1000)),
    }
    assert result.nav_krw == Decimal(4000) and result.nav_quality == "proxy" and not result.currency_complete
    assert [(leaf.entity, leaf.exposure) for leaf in result.leaves if leaf.classification.asset_class == "Cash"] == [
        ("cash:unknown", Decimal(1000)),
    ]
