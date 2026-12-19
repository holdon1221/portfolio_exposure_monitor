import asyncio
import json
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from urllib.parse import parse_qs

import httpx
import pytest

from portfolio_monitor.adapters import check_distinct_credentials
from portfolio_monitor.adapters.common import guarded_fetch
from portfolio_monitor.adapters import common as common_module
from portfolio_monitor.adapters.toss import TossAdapter
from portfolio_monitor.config import AccountConfig, ConfigError
from portfolio_monitor.models import CashQuality, FetchStatus, NavQuality

ACC = "55555555-5555-4555-8555-555555555555"
NOW = datetime(2026, 12, 1, 0, 0, tzinfo=timezone.utc)
CREDS = {"client_id": "tsck_test_client", "client_secret": "test-secret-value"}

ACCOUNTS = {"result": [{"accountNo": "99988877766", "accountSeq": 7, "accountType": "BROKERAGE"}]}
HOLDINGS = {"result": {
    "totalPurchaseAmount": {"krw": "6500000", "usd": "1553"},
    "marketValue": {"amount": {"krw": "7200000", "usd": "1785"}, "amountAfterCost": {"krw": "7050000", "usd": "1771"}},
    "items": [
        {"symbol": "005930", "name": "삼성전자", "marketCountry": "KR", "currency": "KRW", "quantity": "100",
         "lastPrice": "72000", "averagePurchasePrice": "65000",
         "marketValue": {"purchaseAmount": "6500000", "amount": "7200000", "amountAfterCost": "7050000"},
         "profitLoss": {"amount": "700000"}},
        {"symbol": "AAPL", "name": "Apple Inc.", "marketCountry": "US", "currency": "USD", "quantity": "10.5",
         "lastPrice": "170", "averagePurchasePrice": "148",
         "marketValue": {"purchaseAmount": "1553", "amount": "1785", "amountAfterCost": "1771"},
         "profitLoss": {"amount": "232"}},
    ],
}}


def buying(currency, amount):
    return {"result": {"currency": currency, "cashBuyingPower": amount}}


class Fake:
    def __init__(self):
        self.requests = []
        self.tokens = 0
        self.revoke_next = False
        self.overrides = {}

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        path = request.url.path
        if path in self.overrides:
            return self.overrides[path](request)
        if path == "/oauth2/token":
            self.tokens += 1
            return httpx.Response(200, json={"access_token": f"tok{self.tokens}", "token_type": "Bearer",
                                             "expires_in": 3600})
        if self.revoke_next:
            self.revoke_next = False
            return httpx.Response(401, json={"error": {"code": "token-revoked"}})
        token = request.headers["Authorization"].removeprefix("Bearer ")
        if token != f"tok{self.tokens}":
            return httpx.Response(401, json={"error": {"code": "token-revoked"}})
        if path == "/api/v1/accounts":
            return httpx.Response(200, json=ACCOUNTS)
        if path == "/api/v1/holdings":
            return httpx.Response(200, json=HOLDINGS)
        if path == "/api/v1/buying-power":
            cur = request.url.params["currency"]
            return httpx.Response(200, json=buying(cur, "5000000" if cur == "KRW" else "350.5"))
        return httpx.Response(404)


@pytest.fixture(autouse=True)
def fresh_client_state():
    common_module._STATES.clear()
    yield
    common_module._STATES.clear()


def make(fake, clock=lambda: NOW, confirmed=True, creds=CREDS):
    adapter = TossAdapter(ACC, creds, transport=httpx.MockTransport(fake), clock=clock, nav_confirmed=confirmed)
    for spacing in adapter.state.spacing.values():
        spacing.min_interval = 0
    return adapter


def run(adapter, now=NOW):
    return asyncio.run(guarded_fetch(ACC, 10, adapter.fetch, now=lambda: now))


def test_holdings_and_cash():
    fetch = run(make(Fake()))
    assert fetch.status is FetchStatus.OK
    assert fetch.cash == {"KRW": Decimal("5000000"), "USD": Decimal("350.5")}
    assert fetch.cash_quality is CashQuality.PROXY
    assert fetch.unsettled is None and fetch.equity_reported is None
    by_key = {p.position_key: p for p in fetch.positions}
    assert by_key["KR:005930"].instrument.venue == "XKRX"
    assert by_key["KR:005930"].quantity == Decimal("100")
    assert by_key["US:AAPL"].quantity == Decimal("10.5")
    assert by_key["US:AAPL"].market_value == Decimal("1785")
    assert all(fetch.detail["reconciliation"].values())


def test_account_header_uses_selected_seq():
    fake = Fake()
    run(make(fake))
    scoped = [r for r in fake.requests if r.url.path in ("/api/v1/holdings", "/api/v1/buying-power")]
    assert scoped and all(r.headers["X-Tossinvest-Account"] == "7" for r in scoped)
    assert all("X-Tossinvest-Account" not in r.headers for r in fake.requests if r.url.path == "/api/v1/accounts")


def test_nav_quality_is_never_exact():
    assert run(make(Fake())).nav_quality is NavQuality.PROXY
    assert run(make(Fake(), confirmed=False)).nav_quality is NavQuality.INDETERMINATE


def test_token_form_request_and_reuse():
    fake = Fake()
    adapter = make(fake)
    run(adapter)
    run(adapter)
    token_req = [r for r in fake.requests if r.url.path == "/oauth2/token"]
    assert len(token_req) == 1
    form = parse_qs(token_req[0].content.decode())
    assert form == {"grant_type": ["client_credentials"], "client_id": ["tsck_test_client"],
                    "client_secret": ["test-secret-value"]}
    api = [r for r in fake.requests if r.url.path != "/oauth2/token"]
    assert all(r.headers["Authorization"] == "Bearer tok1" for r in api)


def test_token_renewed_before_expiry():
    fake = Fake()
    clock = {"now": NOW}
    adapter = make(fake, clock=lambda: clock["now"])
    run(adapter)
    clock["now"] = NOW + timedelta(seconds=3550)
    run(adapter, clock["now"])
    assert fake.tokens == 2


def test_revoked_token_reissued_once():
    fake = Fake()
    adapter = make(fake)
    run(adapter)
    fake.revoke_next = True
    fetch = run(adapter)
    assert fetch.status is FetchStatus.OK and fake.tokens == 2


def test_repeated_401_is_auth_failure():
    fake = Fake()
    fake.overrides["/api/v1/holdings"] = lambda r: httpx.Response(401, json={})
    fetch = run(make(fake))
    assert fetch.status is FetchStatus.AUTH_FAILED and fetch.positions == [] and fetch.cash == {}


@pytest.mark.parametrize("response,code", [
    (httpx.Response(401, json={"error": "invalid_client"}), "toss_invalid_client"),
    (httpx.Response(400, json={"error": "invalid_client"}), "toss_invalid_client"),
    (httpx.Response(400, text="bad"), "toss_token_rejected"),
    (httpx.Response(200, json={"error": "invalid_client"}), "toss_invalid_client"),
    (httpx.Response(200, json={"error": "weird thing 123"}), "toss_token_rejected"),
    (httpx.Response(403, json={"error": "access_denied"}), "toss_access_denied"),
])
def test_token_errors_are_auth_failures(response, code):
    fake = Fake()
    fake.overrides["/oauth2/token"] = lambda r: response
    fetch = run(make(fake))
    assert fetch.status is FetchStatus.AUTH_FAILED and fetch.error_code == code


def test_only_allowlisted_requests():
    fake = Fake()
    adapter = make(fake)
    run(adapter)
    assert {(r.method, r.url.path) for r in fake.requests} <= {
        ("POST", "/oauth2/token"), ("GET", "/api/v1/accounts"), ("GET", "/api/v1/holdings"),
        ("GET", "/api/v1/buying-power")}
    with pytest.raises(PermissionError):
        adapter.client.check("POST", "/api/v1/orders")
    with pytest.raises(PermissionError):
        adapter.client.check("DELETE", "/api/v1/conditional-orders/1")


def test_account_selection():
    fake = Fake()
    fake.overrides["/api/v1/accounts"] = lambda r: httpx.Response(200, json={"result": [
        {"accountSeq": 7, "accountType": "BROKERAGE"}, {"accountSeq": 8, "accountType": "BROKERAGE"}]})
    assert run(make(fake)).error_code == "account_ambiguous"
    assert run(make(fake, creds=dict(CREDS, account_seq=7))).status is FetchStatus.OK
    assert run(make(fake, creds=dict(CREDS, account_seq=9))).error_code == "account_not_found"


def test_holdings_total_mismatch_is_indeterminate():
    bad = json.loads(json.dumps(HOLDINGS))
    bad["result"]["marketValue"]["amount"]["krw"] = "9999999"
    fake = Fake()
    fake.overrides["/api/v1/holdings"] = lambda r: httpx.Response(200, json=bad)
    fetch = run(make(fake))
    assert fetch.status is FetchStatus.OK and fetch.nav_quality is NavQuality.INDETERMINATE
    assert fetch.detail["reconciliation"]["holdings_sum_KRW"] is False


def test_empty_holdings_and_null_usd():
    fake = Fake()
    fake.overrides["/api/v1/holdings"] = lambda r: httpx.Response(200, json={"result": {
        "marketValue": {"amount": {"krw": "0", "usd": None}}, "items": []}})
    fetch = run(make(fake))
    assert fetch.status is FetchStatus.OK and fetch.positions == []
    assert fetch.nav_quality is NavQuality.PROXY


@pytest.mark.parametrize("mutate", [
    lambda h: h["result"]["items"][0].update(symbol="00 59"),
    lambda h: h["result"]["items"][0].update(marketCountry="JP"),
    lambda h: h["result"]["items"][0].update(quantity="NaN"),
    lambda h: h["result"].update(items={}),
    lambda h: h["result"]["items"].append(dict(h["result"]["items"][0])),
])
def test_malformed_holdings_are_parse_failures(mutate):
    bad = json.loads(json.dumps(HOLDINGS))
    mutate(bad)
    fake = Fake()
    fake.overrides["/api/v1/holdings"] = lambda r: httpx.Response(200, json=bad)
    fetch = run(make(fake))
    assert fetch.status is FetchStatus.PARSE_FAILED and fetch.positions == []


def test_buying_power_currency_must_match():
    fake = Fake()
    fake.overrides["/api/v1/buying-power"] = lambda r: httpx.Response(200, json=buying("KRW", "1"))
    assert run(make(fake)).status is FetchStatus.PARSE_FAILED


def test_raw_drops_account_number_and_names():
    fetch = run(make(Fake()))
    text = json.dumps([r.payload for r in fetch.raw], ensure_ascii=False)
    assert "99988877766" not in text and "삼성전자" not in text and "test-secret-value" not in text
    assert "tok1" not in text


def test_toss_duplicate_account_detection():
    a = AccountConfig(id=ACC, provider="toss", type="brokerage", label="T1", secret="t1")
    b = AccountConfig(id="66666666-6666-4666-8666-666666666666", provider="toss", type="brokerage", label="T2",
                      secret="t2")
    check_distinct_credentials([a, b], {"t1": {"client_id": "c", "client_secret": "s", "account_seq": 1},
                                        "t2": {"client_id": "c", "client_secret": "s", "account_seq": 2}})
    with pytest.raises(ConfigError):
        check_distinct_credentials([a, b], {"t1": {"client_id": "c", "client_secret": "s"},
                                            "t2": {"client_id": "c", "client_secret": "s"}})
    with pytest.raises(ConfigError):
        check_distinct_credentials([a, b], {"t1": {"client_id": "c", "client_secret": "s", "account_seq": 1},
                                            "t2": {"client_id": "c", "client_secret": "x", "account_seq": 2}})


def test_concurrent_adapters_share_one_token():
    fake = Fake()
    a = make(fake, creds=dict(CREDS, account_seq=7))
    b = make(fake, creds=dict(CREDS, account_seq=7))

    async def both():
        return await asyncio.gather(guarded_fetch(ACC, 10, a.fetch, now=lambda: NOW),
                                    guarded_fetch(ACC, 10, b.fetch, now=lambda: NOW))

    results = asyncio.run(both())
    assert [r.status for r in results] == [FetchStatus.OK, FetchStatus.OK]
    assert fake.tokens == 1
    assert a.state is b.state


def test_limiters_are_shared_per_client_and_group():
    a = TossAdapter(ACC, CREDS)
    b = TossAdapter(ACC, dict(CREDS, account_seq=3))
    c = TossAdapter(ACC, dict(CREDS, client_id="other"))
    assert a.state.spacing["ORDER_INFO"] is b.state.spacing["ORDER_INFO"]
    assert a.state is not c.state
    assert a.state.spacing["ORDER_INFO"].min_interval >= 1 / 3


def test_non_token_401_is_not_retried():
    fake = Fake()
    fake.overrides["/api/v1/holdings"] = lambda r: httpx.Response(401, json={"error": {"code": "edge-blocked"}})
    fetch = run(make(fake))
    assert fetch.status is FetchStatus.AUTH_FAILED and fetch.error_code == "toss_edge-blocked"
    assert fake.tokens == 1


def test_provider_error_codes_are_sanitized():
    fake = Fake()
    fake.overrides["/api/v1/holdings"] = lambda r: httpx.Response(
        429, json={"error": {"code": "rate-limit-exceeded"}})
    assert run(make(fake)).error_code == "toss_rate-limit-exceeded"
    fake.overrides["/api/v1/holdings"] = lambda r: httpx.Response(500, json={"error": {"code": "Acct 123 x"}})
    assert run(make(fake)).error_code == "http_500"


@pytest.mark.parametrize("rows,code", [
    ([{"accountSeq": "7", "accountType": "BROKERAGE"}], "unexpected_account"),
    ([{"accountSeq": 7, "accountType": "BROKERAGE"}, {"accountSeq": 7, "accountType": "BROKERAGE"}],
     "duplicate_account"),
])
def test_account_rows_are_validated(rows, code):
    fake = Fake()
    fake.overrides["/api/v1/accounts"] = lambda r: httpx.Response(200, json={"result": rows})
    fetch = run(make(fake))
    assert fetch.status is FetchStatus.PARSE_FAILED and fetch.error_code == code
    assert "99988877766" not in json.dumps(fetch.detail)


def test_toss_selectors_are_canonicalized():
    a = AccountConfig(id=ACC, provider="toss", type="brokerage", label="T1", secret="t1")
    b = AccountConfig(id="66666666-6666-4666-8666-666666666666", provider="toss", type="brokerage", label="T2",
                      secret="t2")
    with pytest.raises(ConfigError):
        check_distinct_credentials([a, b], {"t1": {"client_id": "c", "client_secret": "s", "account_seq": "007"},
                                            "t2": {"client_id": "c", "client_secret": "s", "account_seq": 7}})
    with pytest.raises(ConfigError):
        check_distinct_credentials([a, b], {"t1": {"client_id": "c", "client_secret": "s"},
                                            "t2": {"client_id": "c", "client_secret": "s", "account_seq": 7}})


def test_unknown_account_types_are_tolerated_and_sanitized():
    fake = Fake()
    fake.overrides["/api/v1/accounts"] = lambda r: httpx.Response(200, json={"result": [
        {"accountSeq": 7, "accountType": "BROKERAGE"},
        {"accountSeq": 8, "accountType": "NEW_TYPE_2027"},
        {"accountSeq": 9, "accountType": {"no": "99988877766"}}]})
    fetch = run(make(fake))
    assert fetch.status is FetchStatus.OK and fetch.detail["account_type"] == "BROKERAGE"
    fetch = run(make(fake, creds=dict(CREDS, account_seq=9)))
    assert fetch.detail["account_type"] == "OTHER"
    assert fetch.nav_quality is NavQuality.INDETERMINATE
    assert "99988877766" not in json.dumps(fetch.detail)


def test_state_is_keyed_by_client_secret():
    a = TossAdapter(ACC, CREDS)
    b = TossAdapter(ACC, dict(CREDS, client_secret="wrong"))
    assert a.state is not b.state


def test_token_endpoint_rate_limit_code_kept():
    fake = Fake()
    fake.overrides["/oauth2/token"] = lambda r: httpx.Response(
        429, json={"error": {"code": "edge-rate-limit-exceeded"}})
    fetch = run(make(fake))
    assert fetch.status is FetchStatus.RATE_LIMITED and fetch.error_code == "toss_edge-rate-limit-exceeded"


def test_spacing_rechecks_after_event_loop_stall():
    import time

    from portfolio_monitor.adapters.common import Spacing

    spacing = Spacing(0.05)
    stamps = []

    async def worker():
        await spacing.wait()
        stamps.append(time.monotonic())

    async def scenario():
        spacing._next = time.monotonic() + 0.01
        tasks = [asyncio.create_task(worker()), asyncio.create_task(worker())]
        await asyncio.sleep(0)
        time.sleep(0.1)
        await asyncio.gather(*tasks)

    asyncio.run(scenario())
    assert stamps[1] - stamps[0] >= 0.049


def test_probe_skips_disabled_accounts_unless_named():
    from portfolio_monitor.probe import select_accounts

    on = AccountConfig(id=ACC, provider="toss", type="brokerage", label="T1", secret="t1")
    off = AccountConfig(id="66666666-6666-4666-8666-666666666666", provider="okx", type="sub", label="Off",
                        secret="missing", enabled=False)
    chosen = select_accounts([on, off], [])
    assert chosen == [on]
    check_distinct_credentials(chosen, {"t1": {"client_id": "c", "client_secret": "s"}})
    assert select_accounts([on, off], [off.id]) == [off]
