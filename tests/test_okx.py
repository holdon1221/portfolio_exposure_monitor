import asyncio
import base64
import hashlib
import hmac
import json
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from decimal import Decimal

import httpx
import pytest

from portfolio_monitor.adapters import check_distinct_credentials
from portfolio_monitor.adapters.common import ReadOnlyClient, Spacing, guarded_fetch
from portfolio_monitor.config import AccountConfig, ConfigError
from portfolio_monitor.adapters.okx import OkxAdapter
from portfolio_monitor.models import FetchStatus, NavQuality

ACC = "33333333-3333-4333-8333-333333333333"
NOW = datetime(2026, 12, 1, 0, 0, 1, 234567, tzinfo=timezone.utc)
CREDS = {"api_key": "test-key", "secret_key": "test-secret", "passphrase": "test-pass"}


def ok(data):
    return {"code": "0", "msg": "", "data": data}


FIXTURES = {
    "/api/v5/account/balance": ok([{
        "totalEq": "51020.5", "uid": "999", "acctLv": "SECRET-ACCOUNT-1234", "details": [
            {"ccy": "USDT", "eq": "1000.5", "eqUsd": "1000.5", "cashBal": "972", "upl": "0.5", "liab": "0"},
            {"ccy": "BTC", "eq": "0.5", "eqUsd": "50000", "cashBal": "0.5", "upl": "0", "liab": "0"},
            {"ccy": "ETH", "eq": "0", "eqUsd": "0", "cashBal": "0"},
            {"ccy": "USD", "eq": "20", "eqUsd": "20", "cashBal": "20"},
        ],
    }]),
    "/api/v5/account/positions": ok([
        {"instType": "SWAP", "instId": "BTC-USDT-SWAP", "posId": "1", "posSide": "net", "pos": "-3",
         "mgnMode": "cross", "markPx": "100000", "notionalUsd": "300", "imr": "30", "upl": "-1", "ccy": "USDT"},
        {"instType": "SWAP", "instId": "ETH-USDT-SWAP", "posId": "2", "posSide": "long", "pos": "5",
         "mgnMode": "isolated", "markPx": "4000", "notionalUsd": "200", "margin": "20", "upl": "2", "ccy": "USDT"},
        {"instType": "SWAP", "instId": "ETH-USDT-SWAP", "posId": "3", "posSide": "short", "pos": "2",
         "mgnMode": "isolated", "markPx": "4000", "notionalUsd": "80", "margin": "8", "upl": "-1", "ccy": "USDT"},
        {"instType": "SWAP", "instId": "BTC-USD-SWAP", "posId": "4", "posSide": "net", "pos": "7",
         "mgnMode": "cross", "markPx": "100000", "notionalUsd": "700", "imr": "7", "upl": "0", "ccy": "BTC"},
        {"instType": "OPTION", "instId": "BTC-USD-261225-120000-C", "posId": "5", "posSide": "net", "pos": "1",
         "mgnMode": "cross", "markPx": "0.01", "notionalUsd": "1000", "deltaBS": "0.004", "ccy": "BTC"},
        {"instType": "MARGIN", "instId": "BTC-USDT", "posId": "6", "posSide": "net", "pos": "0.1",
         "mgnMode": "cross", "markPx": "100000", "ccy": "USDT", "posCcy": "BTC", "liab": "-10000",
         "liabCcy": "USDT"},
    ]),
    "/api/v5/asset/balances": ok([{"ccy": "USDC", "bal": "250", "availBal": "250", "frozenBal": "0"},
                                  {"ccy": "BTC", "bal": "0.01"}]),
    "/api/v5/finance/savings/balance": ok([{"ccy": "USDT", "amt": "300", "earnings": "1"}]),
    "/api/v5/asset/asset-valuation": ok([{"totalBal": "52000.12", "ts": "1764547200000",
                                          "details": {"funding": "1251", "trading": "50449.12", "earn": "300",
                                                      "classic": "0"}}]),
}
INSTRUMENTS = {
    "SWAP": ok([
        {"instId": "BTC-USDT-SWAP", "ctVal": "0.01", "ctMult": "1", "ctValCcy": "BTC", "ctType": "linear",
         "settleCcy": "USDT", "uly": "BTC-USDT", "instFamily": "BTC-USDT"},
        {"instId": "ETH-USDT-SWAP", "ctVal": "0.1", "ctMult": "1", "ctValCcy": "ETH", "ctType": "linear",
         "settleCcy": "USDT", "uly": "ETH-USDT", "instFamily": "ETH-USDT"},
        {"instId": "BTC-USD-SWAP", "ctVal": "100", "ctMult": "1", "ctValCcy": "USD", "ctType": "inverse",
         "settleCcy": "BTC", "uly": "BTC-USD", "instFamily": "BTC-USD"},
    ]),
    "OPTION": ok([
        {"instId": "BTC-USD-261225-120000-C", "ctVal": "1", "ctMult": "0.01", "ctValCcy": "BTC", "ctType": "",
         "settleCcy": "BTC", "uly": "BTC-USD", "instFamily": "BTC-USD"},
    ]),
}


class Recorder:
    def __init__(self, overrides=None):
        self.requests = []
        self.overrides = overrides or {}

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        path = request.url.path
        if path in self.overrides:
            return self.overrides[path](request)
        if path == "/api/v5/public/instruments":
            return httpx.Response(200, json=INSTRUMENTS[request.url.params["instType"]])
        return httpx.Response(200, json=FIXTURES[path])


def make(recorder, clock=lambda: NOW, confirmed=True):
    adapter = OkxAdapter(ACC, CREDS, transport=httpx.MockTransport(recorder), clock=clock, nav_confirmed=confirmed)
    adapter.spacing.min_interval = 0
    adapter.public_spacing = Spacing(0)
    return adapter


def run(adapter, now=lambda: NOW):
    async def warm_then_fetch():
        adapter._refresh_specs()
        await asyncio.gather(adapter._spec_task, return_exceptions=True)
        return await guarded_fetch(ACC, 10, adapter.fetch, now=now)
    return asyncio.run(warm_then_fetch())


def test_signature_matches_okx_scheme():
    rec = Recorder()
    run(make(rec))
    req = next(r for r in rec.requests if r.url.path == "/api/v5/asset/asset-valuation")
    assert req.headers["OK-ACCESS-TIMESTAMP"] == "2026-12-01T00:00:01.234Z"
    prehash = "2026-12-01T00:00:01.234ZGET/api/v5/asset/asset-valuation?ccy=USDT"
    expected = base64.b64encode(hmac.new(b"test-secret", prehash.encode(), hashlib.sha256).digest()).decode()
    assert req.headers["OK-ACCESS-SIGN"] == expected
    assert req.headers["OK-ACCESS-KEY"] == "test-key"
    assert req.headers["OK-ACCESS-PASSPHRASE"] == "test-pass"
    public = next(r for r in rec.requests if r.url.path == "/api/v5/public/instruments")
    assert "OK-ACCESS-KEY" not in public.headers


def test_only_get_requests_to_allowlisted_paths():
    rec = Recorder()
    run(make(rec))
    allowed = {"/api/v5/account/balance", "/api/v5/account/positions", "/api/v5/asset/balances",
               "/api/v5/finance/savings/balance", "/api/v5/asset/asset-valuation", "/api/v5/public/instruments"}
    assert {r.method for r in rec.requests} == {"GET"}
    assert {r.url.path for r in rec.requests} <= allowed


def test_allowlist_blocks_order_endpoint():
    adapter = make(Recorder())
    with pytest.raises(PermissionError):
        adapter.client.check("POST", "/api/v5/trade/order")
    with pytest.raises(PermissionError):
        adapter.client.check("GET", "/api/v5/asset/withdrawal-history")


def test_balances_and_nav_source():
    fetch = run(make(Recorder()))
    assert fetch.status is FetchStatus.OK
    assert fetch.observed_at == NOW and fetch.source_at is None
    assert fetch.equity_reported == {"USDT": Decimal("52000.12")}
    assert fetch.nav_quality is NavQuality.EXACT
    assert fetch.cash == {"USD": Decimal("20")}
    spot = {p.position_key: p.quantity for p in fetch.positions if p.instrument.kind == "asset"}
    assert spot == {
        "trading:USDT": Decimal("972"),
        "isolated_margin:USDT": Decimal("28"),
        "trading_upl:USDT": Decimal("0.5"),
        "trading:BTC": Decimal("0.5"),
        "funding:USDC": Decimal("250"),
        "funding:BTC": Decimal("0.01"),
        "earn:savings:USDT": Decimal("300"),
    }
    assert fetch.detail["valuation_components"]["earn"] == Decimal("300")
    assert all(fetch.detail["reconciliation"].values())
    assert fetch.liabilities == {}


def test_position_signs_in_net_and_hedge_mode():
    fetch = run(make(Recorder()))
    by_key = {p.position_key: p for p in fetch.positions}
    assert by_key["pos:1"].quantity == Decimal("-3")
    assert by_key["pos:2"].quantity == Decimal("5")
    assert by_key["pos:3"].quantity == Decimal("-2")
    assert by_key["pos:2"].instrument.symbol == by_key["pos:3"].instrument.symbol
    assert by_key["pos:2"].margin == Decimal("20") and by_key["pos:1"].margin is None
    assert by_key["pos:1"].extra["imr"] == Decimal("30")


def test_contract_specs_attached():
    fetch = run(make(Recorder()))
    by_key = {p.position_key: p for p in fetch.positions}
    assert by_key["pos:1"].extra["spec"]["ctType"] == "linear"
    assert by_key["pos:1"].extra["spec"]["ctValCcy"] == "BTC"
    assert by_key["pos:4"].extra["spec"]["ctType"] == "inverse"
    assert by_key["pos:4"].extra["spec"]["ctVal"] == "100"
    option = by_key["unsupported:4:option:BTC-USD-261225-120000-C"]
    assert option.extra == {"instType": "OPTION", "unsupported": True, "quantity_reported": True, "posId": "5"}
    assert option.quantity == Decimal(1)
    assert by_key["pos:6"].extra["balance_reflected"] is True
    assert by_key["pos:1"].extra["balance_reflected"] is False


def test_specs_are_cached_between_fetches():
    rec = Recorder()
    adapter = make(rec)
    run(adapter)
    run(adapter)
    assert sum(r.url.path == "/api/v5/public/instruments" for r in rec.requests) == 1


def test_raw_payloads_are_redacted():
    fetch = run(make(Recorder()))
    raw = next(r for r in fetch.raw if r.endpoint == "/api/v5/account/balance")
    assert "uid" not in raw.payload["data"][0] and "acctLv" not in raw.payload["data"][0]
    text = json.dumps([r.payload for r in fetch.raw])
    assert "test-key" not in text and "SECRET-ACCOUNT-1234" not in text and "999" not in text
    assert raw.payload["data"][0]["details"][0]["eq"] == "1000.5"


def test_raw_string_values_are_sanitized():
    bad = json.loads(json.dumps(FIXTURES["/api/v5/asset/balances"]))
    bad["data"][0]["availBal"] = "acct 123-45-678 holder name"
    fetch = run(make(Recorder({"/api/v5/asset/balances": lambda r: httpx.Response(200, json=bad)})))
    raw = next(r for r in fetch.raw if r.endpoint == "/api/v5/asset/balances")
    assert raw.payload["data"][0]["availBal"] == "[dropped]"


def test_nav_is_indeterminate_until_rule_confirmed():
    fetch = run(make(Recorder(), confirmed=False))
    assert fetch.status is FetchStatus.OK and fetch.nav_quality is NavQuality.INDETERMINATE
    assert fetch.detail["nav_rule_confirmed"] is False


def test_currency_row_identity_and_liabilities():
    bal = json.loads(json.dumps(FIXTURES["/api/v5/account/balance"]))
    bal["data"][0]["details"].append({"ccy": "ETH", "eq": "-1", "eqUsd": "-4000", "cashBal": "0", "upl": "0",
                                      "liab": "1"})
    bal["data"][0]["totalEq"] = "47020.5"
    fetch = run(make(Recorder({"/api/v5/account/balance": lambda r: httpx.Response(200, json=bal)})))
    assert fetch.liabilities == {"ETH": Decimal("1")}
    assert fetch.detail["reconciliation"]["currency_rows_cash_upl_liab_eq"] is True
    bal["data"][0]["details"][-1]["cashBal"] = "-1"
    fetch = run(make(Recorder({"/api/v5/account/balance": lambda r: httpx.Response(200, json=bal)})))
    assert fetch.nav_quality is NavQuality.INDETERMINATE and fetch.detail["row_mismatches"] == ["ETH"]


def test_valuation_trading_must_match_balance_total():
    bad = json.loads(json.dumps(FIXTURES["/api/v5/asset/asset-valuation"]))
    bad["data"][0]["details"].update(trading="0", funding="51700.12")
    fetch = run(make(Recorder({"/api/v5/asset/asset-valuation": lambda r: httpx.Response(200, json=bad)})))
    assert fetch.nav_quality is NavQuality.INDETERMINATE
    assert fetch.detail["reconciliation"]["trading_valuation_vs_total_eq"] is False


def test_details_must_be_a_list():
    bad = json.loads(json.dumps(FIXTURES["/api/v5/account/balance"]))
    bad["data"][0]["details"] = {}
    fetch = run(make(Recorder({"/api/v5/account/balance": lambda r: httpx.Response(200, json=bad)})))
    assert fetch.status is FetchStatus.PARSE_FAILED


def test_empty_spec_response_is_not_cached():
    rec = Recorder({"/api/v5/public/instruments": lambda r: httpx.Response(200, json=ok([]))})
    adapter = make(rec)
    fetch = run(adapter)
    assert fetch.status is FetchStatus.OK
    assert next(p for p in fetch.positions if p.position_key == "pos:1").extra["spec"]["unavailable"]
    del rec.overrides["/api/v5/public/instruments"]
    assert next(p for p in run(adapter).positions if p.position_key == "pos:1").extra["spec"]["ctType"] == "linear"


@pytest.mark.parametrize("response,status,code", [
    (lambda r: httpx.Response(200, json={"code": "50113", "msg": "Invalid Sign", "data": []}),
     FetchStatus.AUTH_FAILED, "okx_50113"),
    (lambda r: httpx.Response(200, json={"code": "50011", "msg": "Too Many Requests", "data": []}),
     FetchStatus.RATE_LIMITED, "okx_50011"),
    (lambda r: httpx.Response(429, json={}), FetchStatus.RATE_LIMITED, "http_429"),
    (lambda r: httpx.Response(401, json={}), FetchStatus.AUTH_FAILED, "http_401"),
    (lambda r: httpx.Response(500, text="oops"), FetchStatus.FAILED, "http_500"),
    (lambda r: httpx.Response(200, text="not json"), FetchStatus.PARSE_FAILED, "invalid_json"),
    (lambda r: httpx.Response(302, headers={"location": "https://example.com"}), FetchStatus.FAILED, "redirect"),
    (lambda r: httpx.Response(200, json={"code": "50004", "msg": "timeout", "data": []}),
     FetchStatus.TIMEOUT, "okx_50004"),
    (lambda r: httpx.Response(200, json={"code": "key=abc secret", "msg": "x", "data": []}),
     FetchStatus.FAILED, "okx_unexpected"),
    (lambda r: httpx.Response(200, json={"code": "51000\n", "msg": "x", "data": []}),
     FetchStatus.FAILED, "okx_unexpected"),
    (lambda r: httpx.Response(200, json=[1, 2]), FetchStatus.PARSE_FAILED, "unexpected_shape"),
    (lambda r: httpx.Response(200, json={"code": "0", "data": ["x"]}), FetchStatus.PARSE_FAILED, "unexpected_shape"),
])
def test_errors_never_produce_balances(response, status, code):
    fetch = run(make(Recorder({"/api/v5/finance/savings/balance": response})))
    assert fetch.status is status and fetch.error_code == code
    assert fetch.positions == [] and fetch.cash == {} and fetch.equity_reported is None


def test_malformed_payload_is_parse_failure():
    bad = ok([{"totalEq": "1", "details": [{"ccy": "BTC", "eq": "abc"}]}])
    fetch = run(make(Recorder({"/api/v5/account/balance": lambda r: httpx.Response(200, json=bad)})))
    assert fetch.status is FetchStatus.PARSE_FAILED


def test_timeout_is_reported():
    async def slow(request):
        await asyncio.sleep(1)
        return httpx.Response(200, json=FIXTURES["/api/v5/account/balance"])

    adapter = OkxAdapter(ACC, CREDS, transport=httpx.MockTransport(slow), clock=lambda: NOW)
    fetch = asyncio.run(guarded_fetch(ACC, 0.05, adapter.fetch, now=lambda: NOW))
    assert fetch.status is FetchStatus.TIMEOUT and fetch.positions == []


def test_read_only_client_rejects_unlisted_method():
    client = ReadOnlyClient("https://example.invalid", {("GET", "/a", None)}, ["https://example.invalid"])
    with pytest.raises(PermissionError):
        asyncio.run(client.request("POST", "/a"))
    with pytest.raises(PermissionError):
        asyncio.run(client.request("GET", "/a", api_id="x"))


def test_probe_summary_hides_values_by_default():
    from portfolio_monitor.probe import summarize

    fetch = run(make(Recorder()))
    text = json.dumps(summarize(fetch, show_values=False), default=str)
    assert "52000.12" not in text and "1000.5" not in text
    assert summarize(fetch, show_values=False)["positions_by_kind"]["swap"] == 4
    assert "52000.12" in json.dumps(summarize(fetch, show_values=True), default=str)


def test_reconciliation_mismatch_is_indeterminate():
    bad = json.loads(json.dumps(FIXTURES["/api/v5/asset/asset-valuation"]))
    bad["data"][0]["details"]["trading"] = "40000"
    fetch = run(make(Recorder({"/api/v5/asset/asset-valuation": lambda r: httpx.Response(200, json=bad)})))
    assert fetch.status is FetchStatus.OK and fetch.nav_quality is NavQuality.INDETERMINATE
    assert fetch.detail["reconciliation"]["valuation_components_sum"] is False


def test_trading_eq_must_sum_to_total_eq():
    bad = json.loads(json.dumps(FIXTURES["/api/v5/account/balance"]))
    bad["data"][0]["totalEq"] = "60000"
    fetch = run(make(Recorder({"/api/v5/account/balance": lambda r: httpx.Response(200, json=bad)})))
    assert fetch.nav_quality is NavQuality.INDETERMINATE


def test_non_finite_numbers_are_parse_failures():
    bad = json.loads(json.dumps(FIXTURES["/api/v5/asset/asset-valuation"]))
    bad["data"][0]["totalBal"] = "NaN"
    fetch = run(make(Recorder({"/api/v5/asset/asset-valuation": lambda r: httpx.Response(200, json=bad)})))
    assert fetch.status is FetchStatus.PARSE_FAILED and fetch.equity_reported is None


def test_missing_contract_spec_keeps_the_account():
    rec = Recorder({"/api/v5/public/instruments": lambda r: httpx.Response(200, json=ok([]))})
    fetch = run(make(rec))
    assert fetch.status is FetchStatus.OK
    assert all(p.extra["spec"].get("unavailable") for p in fetch.positions if p.extra.get("instType") == "SWAP")


def test_spec_cache_is_replaced_after_ttl():
    clock = {"now": NOW}
    rec = Recorder()
    adapter = make(rec, clock=lambda: clock["now"])
    run(adapter)
    changed = json.loads(json.dumps(INSTRUMENTS["SWAP"]))
    changed["data"] = [dict(i, ctVal="0.001") if i["instId"] == "BTC-USDT-SWAP" else i for i in changed["data"]]
    rec.overrides["/api/v5/public/instruments"] = lambda r: httpx.Response(
        200, json=changed if r.url.params["instType"] == "SWAP" else INSTRUMENTS[r.url.params["instType"]])
    clock["now"] = NOW + timedelta(hours=25)
    fetch = run(adapter, now=lambda: clock["now"])
    by_key = {p.position_key: p for p in fetch.positions}
    assert by_key["pos:1"].extra["spec"]["ctVal"] == "0.001"


def test_expired_specs_are_not_used_when_the_refresh_returns_nothing():
    clock = {"now": NOW}
    rec = Recorder()
    adapter = make(rec, clock=lambda: clock["now"])
    run(adapter)
    rec.overrides["/api/v5/public/instruments"] = lambda r: httpx.Response(200, json=ok([]))
    clock["now"] = NOW + timedelta(hours=25)
    fetch = run(adapter, now=lambda: clock["now"])
    assert fetch.status is FetchStatus.OK
    assert next(p for p in fetch.positions if p.position_key == "pos:1").extra["spec"]["unavailable"]


def test_a_newly_listed_swap_triggers_a_bounded_catalog_refresh():
    clock = {"now": NOW}
    rec = Recorder()
    without = json.loads(json.dumps(INSTRUMENTS["SWAP"]))
    without["data"] = [i for i in without["data"] if i["instId"] != "BTC-USDT-SWAP"]
    rec.overrides["/api/v5/public/instruments"] = lambda r: httpx.Response(
        200, json=without if r.url.params["instType"] == "SWAP" else INSTRUMENTS[r.url.params["instType"]])
    adapter = make(rec, clock=lambda: clock["now"])
    assert next(p for p in run(adapter).positions if p.position_key == "pos:1").extra["spec"]["unavailable"]
    del rec.overrides["/api/v5/public/instruments"]
    clock["now"] = NOW + timedelta(hours=1)
    fetch = run(adapter, now=lambda: clock["now"])
    assert next(p for p in fetch.positions if p.position_key == "pos:1").extra["spec"]["ctType"] == "linear"
    calls = sum(1 for r in rec.requests if r.url.path == "/api/v5/public/instruments")
    clock["now"] += timedelta(minutes=1)
    run(adapter, now=lambda: clock["now"])
    assert sum(1 for r in rec.requests if r.url.path == "/api/v5/public/instruments") == calls


def test_margin_leg_keeps_position_and_liability_currency():
    fetch = run(make(Recorder()))
    leg = next(p for p in fetch.positions if p.position_key == "pos:6")
    assert leg.currency == "BTC"
    assert (leg.extra["liab"], leg.extra["liabCcy"]) == ("-10000", "USDT")


def test_base_url_must_be_allowed_https_origin():
    for url in ("https://evil.example", "http://www.okx.com", "https://www.okx.com/proxy"):
        with pytest.raises(ValueError):
            OkxAdapter(ACC, dict(CREDS, base_url=url))
    OkxAdapter(ACC, dict(CREDS, base_url="https://my.okx.com"))


def test_api_id_header_must_match():
    client = ReadOnlyClient("https://x.example", {("POST", "/a", "kt00018")}, ["https://x.example"])
    with pytest.raises(PermissionError):
        asyncio.run(client.request("POST", "/a", api_id="kt00018", headers={"api-id": "kt99999"}))
    with pytest.raises(PermissionError):
        asyncio.run(client.request("POST", "/a", api_id="kt00018", headers={"API-ID": "kt99999"}))


def test_okx_accounts_need_distinct_keys():
    a = AccountConfig(id=ACC, provider="okx", type="main", label="Main", secret="m")
    b = AccountConfig(id="44444444-4444-4444-8444-444444444444", provider="okx", type="sub", label="Sub1",
                      secret="s1")
    check_distinct_credentials([a, b], {"m": {"api_key": "k1"}, "s1": {"api_key": "k2"}})
    with pytest.raises(ConfigError):
        check_distinct_credentials([a, b], {"m": {"api_key": "k1"}, "s1": {"api_key": "k1"}})
    same_label = AccountConfig(id=b.id, provider="okx", type="sub", label="Main", secret="s1")
    with pytest.raises(ConfigError):
        check_distinct_credentials([a, same_label], {"m": {"api_key": "k1"}, "s1": {"api_key": "k1"}})
    disabled = AccountConfig(id=b.id, provider="okx", type="sub", label="Sub1", secret="s1", enabled=False)
    with pytest.raises(ConfigError):
        check_distinct_credentials([a, disabled], {"m": {"api_key": "k1"}, "s1": {"api_key": "k1"}})


def test_valuation_components_must_be_present():
    for details in ({}, {"funding": "1251", "earn": "300", "classic": "0"}):
        bad = json.loads(json.dumps(FIXTURES["/api/v5/asset/asset-valuation"]))
        bad["data"][0]["details"] = details
        fetch = run(make(Recorder({"/api/v5/asset/asset-valuation": lambda r: httpx.Response(200, json=bad)})))
        assert fetch.nav_quality is NavQuality.INDETERMINATE
        assert fetch.detail["reconciliation"]["valuation_components_present"] is False


def test_numeric_raw_fields_drop_identifier_shaped_strings():
    bad = json.loads(json.dumps(FIXTURES["/api/v5/asset/balances"]))
    bad["data"][0]["availBal"] = "123-45-678"
    bad["data"][0]["frozenBal"] = "12.5"
    bad["data"][0]["bal"] = "001234567890"
    fetch = run(make(Recorder({"/api/v5/asset/balances": lambda r: httpx.Response(200, json=bad)})))
    raw = next(r for r in fetch.raw if r.endpoint == "/api/v5/asset/balances")
    assert raw.payload["data"][0]["availBal"] == "[dropped]"
    assert raw.payload["data"][0]["frozenBal"] == "12.5"
    assert raw.payload["data"][0]["bal"] == "[dropped]"
    assert raw.payload["data"][0]["ccy"] == "USDC"


def test_regression_balances_use_the_shared_fiat_list():
    balances = {"code": "0", "data": [{"ccy": "CNY", "bal": "10", "availBal": "10", "frozenBal": "0"},
                                      {"ccy": "NZD", "bal": "5", "availBal": "5", "frozenBal": "0"},
                                      {"ccy": "BRL", "bal": "7", "availBal": "7", "frozenBal": "0"}]}
    fetch = run(make(Recorder({"/api/v5/asset/balances": lambda r: httpx.Response(200, json=balances)})))
    assert fetch.cash.get("CNY") == Decimal("10") and fetch.cash.get("NZD") == Decimal("5")
    assert fetch.cash.get("BRL") == Decimal("7")
    assert not any(p.instrument.symbol in ("CNY", "NZD", "BRL") for p in fetch.positions)


def test_regression_stored_okx_fetches_without_the_marker_replay_as_crypto_exchange(tmp_path):
    from portfolio_monitor.storage import repo
    from portfolio_monitor.storage.db import connect, migrate
    fetch = run(make(Recorder()))
    fetch.detail.pop("crypto_exchange")
    conn = connect(tmp_path / "m.db")
    migrate(conn)
    repo.register_account(conn, AccountConfig(id=ACC, provider="okx", type="exchange", label="O", secret="okx"), NOW)
    loaded = repo.load_fetch(conn, repo.record_fetch(conn, fetch, NOW, 0, NOW))
    assert loaded.detail["crypto_exchange"] is True
    conn.close()


def test_regression_cross_margin_keeps_requirement_separate_from_assigned_margin():
    fetch = run(make(Recorder({})))
    cross = next(p for p in fetch.positions if p.position_key == "pos:4")
    isolated = next(p for p in fetch.positions if p.position_key == "pos:2")
    assert cross.margin is None and cross.extra["imr"] == Decimal("7")
    assert isolated.margin == Decimal("20")


def test_regression_only_swaps_need_specs_and_bad_specs_stay_per_position():
    seen = []

    def instruments(r):
        kind = r.url.params["instType"]
        seen.append(kind)
        if kind == "SWAP":
            bad = json.loads(json.dumps(INSTRUMENTS["SWAP"]))
            bad["data"].append({"instId": 5})
            bad["data"][0]["ctVal"] = "NaN"
            return httpx.Response(200, json=bad)
        return httpx.Response(200, json=INSTRUMENTS[kind])
    fetch = run(make(Recorder({"/api/v5/public/instruments": instruments})))
    assert fetch.status is FetchStatus.OK and set(seen) == {"SWAP"} and seen.count("SWAP") == 1
    by_type = {}
    for p in fetch.positions:
        by_type.setdefault(p.extra.get("instType"), []).append(p)
    assert by_type["OPTION"][0].extra["unsupported"] is True
    swaps = {p.instrument.symbol: p.extra["spec"] for p in by_type["SWAP"]}
    assert any(s.get("unavailable") for s in swaps.values()) and any(s.get("ctType") for s in swaps.values())


@pytest.mark.parametrize("imr, expected, invalid", [("7", Decimal("7"), False), ("", None, False),
                                                    ({"x": 1}, None, True), ("abc", None, True)])
def test_regression_imr_is_parsed_without_failing_the_fetch(imr, expected, invalid):
    positions = json.loads(json.dumps(FIXTURES["/api/v5/account/positions"]))
    positions["data"][3]["imr"] = imr
    fetch = run(make(Recorder({"/api/v5/account/positions": lambda r: httpx.Response(200, json=positions)})))
    assert fetch.status is FetchStatus.OK
    cross = next(p for p in fetch.positions if p.position_key == "pos:4")
    assert cross.margin is None and cross.extra["imr"] == expected and cross.extra.get("imr_invalid", False) is invalid


def test_regression_non_string_position_currency_is_dropped_before_persistence(tmp_path):
    from portfolio_monitor.storage import repo
    from portfolio_monitor.storage.db import connect, migrate
    positions = json.loads(json.dumps(FIXTURES["/api/v5/account/positions"]))
    positions["data"][0]["ccy"] = {"x": 1}
    fetch = run(make(Recorder({"/api/v5/account/positions": lambda r: httpx.Response(200, json=positions)})))
    assert fetch.status is FetchStatus.OK
    assert next(p for p in fetch.positions if p.position_key == "pos:1").currency is None
    conn = connect(tmp_path / "m.db")
    migrate(conn)
    repo.register_account(conn, AccountConfig(id=ACC, provider="okx", type="exchange", label="O", secret="okx"), NOW)
    run_id = repo.record_fetch(conn, fetch, NOW, 0, NOW)
    loaded = repo.load_fetch(conn, run_id)
    assert next(p for p in loaded.positions if p.position_key == "pos:1").currency is None
    conn.close()


def test_regression_unsupported_rows_keep_reported_quantity_or_mark_it_missing(tmp_path):
    from fastapi.testclient import TestClient

    from portfolio_monitor.api import create_app
    from portfolio_monitor.auth import hash_password
    from portfolio_monitor.storage import repo
    from portfolio_monitor.storage.db import connect, migrate
    positions = json.loads(json.dumps(FIXTURES["/api/v5/account/positions"]))
    option = next(p for p in positions["data"] if p["instType"] == "OPTION")
    option["pos"] = "abc"
    fetch = run(make(Recorder({"/api/v5/account/positions": lambda r: httpx.Response(200, json=positions)})))
    row = next(p for p in fetch.positions if p.extra.get("unsupported"))
    assert fetch.status is FetchStatus.OK and row.quantity == 0 and row.extra["quantity_reported"] is False
    precise = "123456789012345678901234567890.123456789"
    for side, pos, expected in (("long", "1e1000000", Decimal("1e1000000")),
                                ("short", precise, Decimal(precise).copy_negate())):
        option["posSide"], option["pos"] = side, pos
        big = run(make(Recorder({"/api/v5/account/positions": lambda r: httpx.Response(200, json=positions)})))
        assert big.status is FetchStatus.OK
        assert next(p for p in big.positions if p.extra.get("unsupported")).quantity == expected
    db = tmp_path / "m.db"
    conn = connect(db)
    migrate(conn)
    repo.register_account(conn, AccountConfig(id=ACC, provider="okx", type="exchange", label="O", secret="okx"), NOW)
    repo.record_fetch(conn, fetch, NOW, 0, NOW)
    conn.close()
    client = TestClient(create_app(db, hash_password("pw-for-test"), "k" * 48), base_url="https://testserver",
                        client=("127.0.0.1", 50000))
    assert client.post("/v1/login", json={"password": "pw-for-test"}).status_code == 200
    listed = client.get(f"/v1/accounts/{ACC}/positions").json()["positions"]
    assert next(p for p in listed if p["position_key"] == row.position_key)["quantity"] is None
    assert next(p for p in listed if p["position_key"] == "pos:1")["quantity"] is not None


def test_regression_swap_spec_edge_cases_stay_per_position():
    def instruments(r):
        bad = json.loads(json.dumps(INSTRUMENTS["SWAP"]))
        bad["data"][0]["settleCcy"] = ""
        bad["data"].append(None)
        return httpx.Response(200, json=bad)
    fetch = run(make(Recorder({"/api/v5/public/instruments": instruments})))
    assert fetch.status is FetchStatus.OK
    specs = {p.instrument.symbol: p.extra["spec"] for p in fetch.positions if p.extra.get("instType") == "SWAP"}
    assert any(s.get("unavailable") for s in specs.values()) and any(s.get("ctType") for s in specs.values())


def test_regression_unsupported_option_fields_and_slow_catalog_never_fail_the_account(monkeypatch):
    import portfolio_monitor.adapters.okx as okx_module
    positions = json.loads(json.dumps(FIXTURES["/api/v5/account/positions"]))
    positions["data"][4]["markPx"] = "NaN"
    fetch = run(make(Recorder({"/api/v5/account/positions": lambda r: httpx.Response(200, json=positions)})))
    assert fetch.status is FetchStatus.OK
    rec = Recorder({})

    async def handler(request):
        if request.url.path == "/api/v5/public/instruments":
            await asyncio.sleep(3)
        return rec(request)
    adapter = OkxAdapter(ACC, CREDS, transport=httpx.MockTransport(handler), clock=lambda: NOW, nav_confirmed=True)
    fetch = asyncio.run(guarded_fetch(ACC, 2, adapter.fetch, now=lambda: NOW))
    assert fetch.status is FetchStatus.OK
    assert all(p.extra["spec"].get("unavailable") for p in fetch.positions if p.extra.get("instType") == "SWAP")


def test_regression_malformed_unsupported_rows_never_reach_position_parsing():
    rows = [{"instType": "OPTION", "instId": "X-OPT", "posId": "9", "pos": "NaN", "posSide": "sideways",
             "ccy": {"bad": 1}},
            {"instType": "FUTURES", "posId": "10", "pos": "x"},
            {"instType": "OPTION", "instId": "X-OPT", "posId": "11", "pos": "1"},
            {"instType": {}, "posId": "12"}, {"instType": None, "posId": "13"}]

    def positions(r):
        body = json.loads(json.dumps(FIXTURES["/api/v5/account/positions"]))
        body["data"] += rows
        return httpx.Response(200, json=body)
    fetch = run(make(Recorder({"/api/v5/account/positions": positions})))
    keys = {p.position_key for p in fetch.positions}
    assert fetch.status is FetchStatus.OK and {"pos:1", "pos:4"} <= keys and len(keys) == len(fetch.positions)
    assert sum(k.endswith(":option:X-OPT") for k in keys) == 2 and any(":futures:row" in k for k in keys)
    assert sum(":unsupported:row" in k for k in keys) == 2
    from portfolio_monitor.exposure.valuation import Market, value_account
    odd = [p for p in fetch.positions if p.position_key.startswith("unsupported:")]
    market = Market({}, {"KRW": Decimal(1), "USD": Decimal(1400)})
    plain = value_account(replace(fetch, positions=[p for p in fetch.positions if p not in odd]), market,
                          lambda k: None, lambda k: None)
    full = value_account(fetch, market, lambda k: None, lambda k: None)
    assert (full.nav_krw, full.nav_quality, full.flags.count("remainder_unknown")) == \
        (plain.nav_krw, plain.nav_quality, plain.flags.count("remainder_unknown"))
    assert set(full.unvalued) - set(plain.unvalued) == {p.position_key for p in odd}
