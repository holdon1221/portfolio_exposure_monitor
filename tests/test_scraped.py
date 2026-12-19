import asyncio
import json
from datetime import datetime, timezone
from decimal import Decimal

import pytest

from portfolio_monitor.adapters import check_distinct_credentials
from portfolio_monitor.adapters.common import ParseError, ProviderError, guarded_fetch
from portfolio_monitor.adapters.scraped import ScrapedAdapter, parse_amount
from portfolio_monitor.config import AccountConfig, ConfigError
from portfolio_monitor.models import CashQuality, FetchStatus, NavQuality

ACC = "99999999-9999-4999-8999-999999999999"
NOW = datetime(2026, 12, 1, 0, 0, tzinfo=timezone.utc)
ISA = "111-22-333444"
PENSION = "111-22-555666"

ACCOUNTS = {"accounts": [
    {"accountNumber": ISA, "displayAccountNumber": "111-22-3***44", "accountType": "ISA", "ownerName": "홍길동",
     "totalAssetRaw": "10,500,000원"},
    {"accountNumber": PENSION, "accountType": "연금저축", "totalAssetRaw": "3,000,000원"},
]}
HOLDINGS = {"holdings": [
    {"accountNumber": ISA, "category": "domestic_stock", "productName": "KODEX 200", "productCode": "A069500",
     "quantityRaw": "100주", "currentPriceRaw": "35,000", "evaluationAmountRaw": "3,500,000원"},
    {"accountNumber": ISA, "category": "foreign_stock", "productName": "Apple", "productCode": "AAPL",
     "currency": "USD", "quantityRaw": "10", "currentPriceRaw": "170.50", "evaluationAmountRaw": "2,387,000"},
    {"accountNumber": ISA, "category": "fund", "productName": "미래에셋 펀드", "productCode": "K55101BT3740",
     "quantityRaw": "1,000,000좌", "evaluationAmountRaw": "1,100,000원"},
    {"accountNumber": ISA, "category": "cash", "productName": "예수금", "evaluationAmountRaw": "2,000,000원"},
    {"accountNumber": PENSION, "category": "fund", "productName": "연금펀드", "productCode": "K55101BT9999",
     "quantityRaw": "500좌", "evaluationAmountRaw": "3,000,000원"},
]}


def fake_call(accounts=ACCOUNTS, holdings=HOLDINGS, calls=None):
    async def call(socket, tool, args, timeout):
        if calls is not None:
            calls.append((socket, tool, args))
        if isinstance(accounts, Exception) and tool == "get_normalized_accounts":
            raise accounts
        return accounts if tool == "get_normalized_accounts" else holdings
    return call


def make(call, number=ISA, confirmed=True, provider="mirae"):
    return ScrapedAdapter(ACC, provider, {"socket": "/run/pem/mirae.sock", "account_number": number},
                          clock=lambda: NOW, nav_confirmed=confirmed, call=call)


def run(adapter):
    return asyncio.run(guarded_fetch(ACC, 10, adapter.fetch, now=lambda: NOW))


@pytest.mark.parametrize("raw,expected", [
    ("10,500,000원", "10500000"), ("-1,234", "-1234"), ("+12.5%", "12.5"), ("(1,234)", "-1234"),
    ("1,234.56 USD", "1234.56"), ("100주", "100"), ("₩5,000", "5000"), (" 7 ", "7"),
])
def test_parse_amount(raw, expected):
    assert parse_amount(raw, "x") == Decimal(expected)


@pytest.mark.parametrize("raw", ["", "-", "abc", "1.2.3", "NaN", None, True, "1,2,3원원"])
def test_parse_amount_rejects(raw):
    with pytest.raises(ParseError):
        parse_amount(raw, "x")


def test_isa_account_itemized():
    calls = []
    fetch = run(make(fake_call(calls=calls)))
    assert fetch.status is FetchStatus.OK
    assert [c[1] for c in calls] == ["get_normalized_accounts", "get_normalized_holdings"]
    assert calls[1][2] == {"accountNumber": ISA}
    assert fetch.equity_reported == {"KRW": Decimal("10500000")}
    assert fetch.cash == {"KRW": Decimal("2000000")} and fetch.cash_quality is CashQuality.PROXY
    by_key = {p.position_key: p for p in fetch.positions}
    assert set(by_key) == {"domestic_stock:069500:KRW", "foreign_stock:AAPL:USD", "fund:K55101BT3740:KRW"}
    assert by_key["domestic_stock:069500:KRW"].quantity == Decimal("100")
    assert by_key["foreign_stock:AAPL:USD"].market_value == Decimal("2387000")
    assert by_key["fund:K55101BT3740:KRW"].instrument.kind == "fund"
    assert fetch.detail["non_holding_remainder_krw"] == Decimal("1513000")
    assert fetch.nav_quality is NavQuality.PROXY


def test_pension_account_selected_separately():
    fetch = run(make(fake_call(), number=PENSION))
    assert [p.position_key for p in fetch.positions] == ["fund:K55101BT9999:KRW"]
    assert fetch.equity_reported == {"KRW": Decimal("3000000")}
    assert fetch.detail["non_holding_remainder_krw"] == Decimal("0")


def test_unconfirmed_rule_is_indeterminate():
    assert run(make(fake_call(), confirmed=False)).nav_quality is NavQuality.INDETERMINATE


def test_itemized_above_total_is_indeterminate():
    accounts = json.loads(json.dumps(ACCOUNTS))
    accounts["accounts"][0]["totalAssetRaw"] = "5,000,000"
    fetch = run(make(fake_call(accounts=accounts)))
    assert fetch.status is FetchStatus.OK and fetch.nav_quality is NavQuality.INDETERMINATE
    assert fetch.detail["reconciliation"]["itemized_not_above_total"] is False


def test_unresolved_or_quantityless_items_are_indeterminate():
    holdings = json.loads(json.dumps(HOLDINGS))
    holdings["holdings"].append({"accountNumber": ISA, "category": "financial_product", "productName": "ELS 1234",
                                 "evaluationAmountRaw": "100,000"})
    fetch = run(make(fake_call(holdings=holdings)))
    assert fetch.status is FetchStatus.OK and fetch.nav_quality is NavQuality.INDETERMINATE
    unresolved = [p for p in fetch.positions if p.instrument.kind == "unresolved"]
    assert len(unresolved) == 1 and "ELS" not in unresolved[0].instrument.symbol


def test_account_not_found_and_duplicates():
    assert run(make(fake_call(), number="999-99-999999")).error_code == "account_not_found"
    dup = {"accounts": ACCOUNTS["accounts"] + [dict(ACCOUNTS["accounts"][0])]}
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
    for secret in ("111-22", "333444", "홍길동", "KODEX", "Apple", "펀드"):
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
