import asyncio
import copy
import json
from datetime import datetime, timezone
from decimal import Decimal

import httpx
import pytest

from portfolio_monitor.adapters import check_distinct_credentials
from portfolio_monitor.adapters import common as common_module
from portfolio_monitor.adapters.common import guarded_fetch
from portfolio_monitor.adapters.kiwoom import KiwoomAdapter
from portfolio_monitor.config import AccountConfig, ConfigError
from portfolio_monitor.models import FetchStatus, NavQuality

ACC = "77777777-7777-4777-8777-777777777777"
NOW = datetime(2026, 12, 1, 0, 0, tzinfo=timezone.utc)
CREDS = {"app_key": "test-app-key", "secret_key": "test-secret-key"}
OK = {"return_code": 0, "return_msg": "정상적으로 처리되었습니다"}

KT00018_P1 = dict(OK, tot_evlt_amt="000000895000", prsm_dpst_aset_amt="000001000000", tot_loan_amt="0",
                  tot_crd_loan_amt="000000000000", acnt_evlt_remn_indv_tot=[
                      {"stk_cd": "A005930", "stk_nm": "x", "rmnd_qty": "000000000010", "cur_prc": "-00072000",
                       "evlt_amt": "000000720000"}])
KT00018_P2 = dict(OK, tot_evlt_amt="000000895000", prsm_dpst_aset_amt="000001000000", tot_loan_amt="0",
                  tot_crd_loan_amt="0", acnt_evlt_remn_indv_tot=[
                      {"stk_cd": "A069500", "stk_nm": "y", "rmnd_qty": "000000000005", "cur_prc": "+00035000",
                       "evlt_amt": "000000175000"},
                      {"stk_cd": "A000660", "stk_nm": "z", "rmnd_qty": "000000000000", "cur_prc": "+1",
                       "evlt_amt": "0"}])
KT00001 = dict(OK, entr="000000100000", d2_entra="000000105000", ch_uncla_tot="0", crd_int_npay="0",
               etc_loan_tot="0", stk_entr_prst=[])
UST21070 = dict(OK, tot_evlt_amt_krw="2387000", result_list=[
    {"stk_cd": "AAPL", "crnc_code": "USD", "poss_qty": "10", "now_pric": "+170.50", "evlt_amt": "1705.00",
     "evlt_amt_krw": "2387000", "frgn_stk_nm": "APPLE"}])
UST21120 = dict(OK, won_entr="100000", aset_evlt_amt="2627000", result_list=[
    {"crnc_code": "USD", "fx_entr": "100.00", "crnc_rt": "1400.00"},
    {"crnc_code": "JPY", "fx_entr": "0", "crnc_rt": "9.1"}])


class Fake:
    def __init__(self):
        self.requests = []
        self.tokens = 0
        self.overrides = {}
        self.reject_tokens = set()

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        if request.url.path == "/oauth2/token":
            if "token" in self.overrides:
                return self.overrides["token"](request)
            self.tokens += 1
            return httpx.Response(200, json=dict(OK, token=f"tok{self.tokens}", token_type="bearer",
                                                 expires_dt="20261201180000"))
        tr = request.headers["api-id"]
        if tr in self.overrides:
            return self.overrides[tr](request)
        if request.headers["authorization"].removeprefix("Bearer ") in self.reject_tokens:
            return httpx.Response(200, json={"return_code": 3, "return_msg": "[8005:Token이 유효하지 않습니다]"})
        if tr == "kt00018":
            if request.headers.get("cont-yn") == "Y":
                assert request.headers["next-key"] == "page2"
                return httpx.Response(200, json=KT00018_P2, headers={"cont-yn": "N", "next-key": ""})
            return httpx.Response(200, json=KT00018_P1, headers={"cont-yn": "Y", "next-key": "page2"})
        return httpx.Response(200, json={"kt00001": KT00001, "ust21070": UST21070, "ust21120": UST21120}[tr])


@pytest.fixture(autouse=True)
def fresh_state():
    common_module._STATES.clear()
    yield
    common_module._STATES.clear()


def make(fake, confirmed=True, creds=CREDS):
    adapter = KiwoomAdapter(ACC, creds, transport=httpx.MockTransport(fake), clock=lambda: NOW,
                            nav_confirmed=confirmed)
    for spacing in adapter.state.spacing.values():
        spacing.min_interval = 0
    return adapter


def run(adapter):
    return asyncio.run(guarded_fetch(ACC, 10, adapter.fetch, now=lambda: NOW))


def test_domestic_and_us_holdings_with_paging():
    fetch = run(make(Fake()))
    assert fetch.status is FetchStatus.OK
    by_key = {p.position_key: p for p in fetch.positions}
    assert set(by_key) == {"KR:005930", "KR:069500", "US:AAPL"}
    assert by_key["KR:005930"].quantity == Decimal("10")
    assert by_key["KR:005930"].price == Decimal("72000")
    assert by_key["KR:069500"].market_value == Decimal("175000")
    assert by_key["US:AAPL"].currency == "USD" and by_key["US:AAPL"].price == Decimal("170.50")
    assert fetch.cash == {"KRW": Decimal("105000"), "USD": Decimal("100.00")}
    assert fetch.liabilities == {"KRW": Decimal("0")}
    assert fetch.unsettled == {"KRW": Decimal("5000")}
    assert fetch.detail["reconciliation"] == {"domestic_total": True, "krw_deposit_overlap": True,
                                              "us_total": True, "us_holdings_total": True}
    assert fetch.nav_quality is NavQuality.EXACT


def test_nav_indeterminate_until_confirmed():
    assert run(make(Fake(), confirmed=False)).nav_quality is NavQuality.INDETERMINATE


def test_requests_use_allowlisted_tr_and_headers():
    fake = Fake()
    adapter = make(fake)
    run(adapter)
    calls = [(r.method, r.url.path, r.headers.get("api-id")) for r in fake.requests]
    assert set(calls) == {("POST", "/oauth2/token", None), ("POST", "/api/dostk/acnt", "kt00018"),
                          ("POST", "/api/dostk/acnt", "kt00001"), ("POST", "/api/us/acnt", "ust21070"),
                          ("POST", "/api/us/acnt", "ust21120")}
    token_body = json.loads(fake.requests[0].content)
    assert token_body == {"grant_type": "client_credentials", "appkey": "test-app-key",
                          "secretkey": "test-secret-key"}
    tr = [r for r in fake.requests if r.url.path != "/oauth2/token"]
    assert all(r.headers["authorization"] == "Bearer tok1" for r in tr)
    assert json.loads(tr[0].content) == {"qry_tp": "1", "dmst_stex_tp": "KRX"}
    with pytest.raises(PermissionError):
        adapter.client.check("POST", "/api/dostk/ordr", "kt10000")
    with pytest.raises(PermissionError):
        adapter.client.check("POST", "/api/dostk/acnt", "kt10000")


def test_domestic_only_account():
    fake = Fake()
    fetch = run(make(fake, creds=dict(CREDS, include_us=False)))
    assert fetch.status is FetchStatus.OK
    assert {p.position_key for p in fetch.positions} == {"KR:005930", "KR:069500"}
    assert not any(r.url.path == "/api/us/acnt" for r in fake.requests)
    assert fetch.detail["reconciliation"] == {"domestic_total": True}


def test_token_reused_and_kst_expiry():
    fake = Fake()
    adapter = make(fake)
    run(adapter)
    run(adapter)
    assert fake.tokens == 1
    assert adapter.state.expires == datetime(2026, 12, 1, 9, 0, tzinfo=timezone.utc)


def test_embedded_token_error_reissues_once():
    fake = Fake()
    adapter = make(fake)
    run(adapter)
    fake.reject_tokens.add("tok1")
    fetch = run(adapter)
    assert fetch.status is FetchStatus.OK and fake.tokens == 2


@pytest.mark.parametrize("body,status,code", [
    ({"return_code": 1700, "return_msg": "limit"}, FetchStatus.RATE_LIMITED, "kiwoom_1700"),
    ({"return_code": 8001, "return_msg": "bad key"}, FetchStatus.AUTH_FAILED, "kiwoom_8001"),
    ({"return_code": 3, "return_msg": "[8010:단말기 인증]"}, FetchStatus.AUTH_FAILED, "kiwoom_8010"),
    ({"return_code": 1999, "return_msg": "unexpected"}, FetchStatus.FAILED, "kiwoom_1999"),
    ({"return_msg": "no code"}, FetchStatus.PARSE_FAILED, "missing_return_code"),
    ({"return_code": "abc"}, FetchStatus.PARSE_FAILED, "missing_return_code"),
])
def test_return_codes_are_classified(body, status, code):
    fake = Fake()
    fake.overrides["kt00001"] = lambda r: httpx.Response(200, json=body)
    fetch = run(make(fake))
    assert (fetch.status, fetch.error_code) == (status, code)
    assert fetch.positions == [] and fetch.cash == {}


def test_persistent_token_error_is_auth_failure():
    fake = Fake()
    fake.overrides["kt00018"] = lambda r: httpx.Response(200, json={"return_code": 8005, "return_msg": "x"})
    fetch = run(make(fake))
    assert fetch.status is FetchStatus.AUTH_FAILED and fake.tokens == 2


def test_token_endpoint_errors():
    fake = Fake()
    fake.overrides["token"] = lambda r: httpx.Response(200, json={"return_code": 8002, "return_msg": "x"})
    assert run(make(fake)).status is FetchStatus.AUTH_FAILED
    fake.overrides["token"] = lambda r: httpx.Response(200, json=dict(OK, token="t", expires_dt="bad"))
    assert run(make(fake)).error_code == "bad_expiry"
    fake.overrides["token"] = lambda r: httpx.Response(500, text="down")
    assert run(make(fake)).error_code == "http_500"


@pytest.mark.parametrize("tr,mutate,check", [
    ("kt00018", lambda b: b.update(prsm_dpst_aset_amt="000002000000"), "domestic_total"),
    ("ust21120", lambda b: b.update(won_entr="99999"), "krw_deposit_overlap"),
    ("ust21120", lambda b: b.update(aset_evlt_amt="9"), "us_total"),
    ("ust21070", lambda b: b.update(tot_evlt_amt_krw="1"), "us_holdings_total"),
])
def test_reconciliation_failures_are_indeterminate(tr, mutate, check):
    fake = Fake()
    source = {"kt00018": KT00018_P1, "ust21120": UST21120, "ust21070": UST21070}[tr]
    body = copy.deepcopy(source)
    mutate(body)
    fake.overrides[tr] = lambda r: httpx.Response(200, json=body)
    fetch = run(make(fake))
    assert fetch.status is FetchStatus.OK and fetch.nav_quality is NavQuality.INDETERMINATE
    assert fetch.detail["reconciliation"][check] is False


def test_liabilities_are_explicit_and_reconciled():
    fake = Fake()
    p1 = copy.deepcopy(KT00018_P1)
    p1.update(tot_loan_amt="000000050000", prsm_dpst_aset_amt="000000950000")
    p2 = dict(KT00018_P2, tot_loan_amt="000000050000")
    pages = iter([p1, p2])
    fake.overrides["kt00018"] = lambda r: httpx.Response(
        200, json=next(pages), headers={"cont-yn": "Y" if r.headers.get("cont-yn") != "Y" else "N",
                                        "next-key": "page2"})
    fetch = run(make(fake, creds=dict(CREDS, include_us=False)))
    assert fetch.liabilities == {"KRW": Decimal("50000")}
    assert fetch.detail["reconciliation"]["domestic_total"] is True


@pytest.mark.parametrize("row", [
    {"stk_cd": "A0059", "rmnd_qty": "1", "cur_prc": "1", "evlt_amt": "1"},
    {"stk_cd": "A005930", "rmnd_qty": "abc", "cur_prc": "1", "evlt_amt": "1"},
    {"stk_cd": "A005930", "rmnd_qty": "", "cur_prc": "1", "evlt_amt": "1"},
    {"stk_cd": "A005930", "rmnd_qty": "NaN", "cur_prc": "1", "evlt_amt": "1"},
])
def test_malformed_rows_fail_whole_fetch(row):
    fake = Fake()
    fake.overrides["kt00018"] = lambda r: httpx.Response(200, json=dict(KT00018_P1, acnt_evlt_remn_indv_tot=[row]))
    fetch = run(make(fake))
    assert fetch.status is FetchStatus.PARSE_FAILED and fetch.positions == []


def test_paging_requires_next_key():
    fake = Fake()
    fake.overrides["kt00018"] = lambda r: httpx.Response(200, json=KT00018_P1, headers={"cont-yn": "Y"})
    assert run(make(fake)).error_code == "missing_next_key"


def test_endless_paging_is_bounded():
    fake = Fake()
    fake.overrides["kt00018"] = lambda r: httpx.Response(200, json=KT00018_P1,
                                                         headers={"cont-yn": "Y", "next-key": "page2"})
    assert run(make(fake)).error_code == "too_many_pages"


def test_raw_is_canonical_and_sanitized():
    fetch = run(make(Fake()))
    text = json.dumps([r.payload for r in fetch.raw], ensure_ascii=False)
    assert '"rmnd_qty": "10"' in text and '"cur_prc": "-72000"' in text
    assert "stk_nm" not in text and "APPLE" not in text and "tok1" not in text and "test-secret-key" not in text
    assert "return_msg" not in text


def test_kiwoom_accounts_need_distinct_app_keys():
    a = AccountConfig(id=ACC, provider="kiwoom", type="general", label="K1", secret="k1")
    b = AccountConfig(id="88888888-8888-4888-8888-888888888888", provider="kiwoom", type="isa", label="K2",
                      secret="k2")
    check_distinct_credentials([a, b], {"k1": {"app_key": "a", "secret_key": "s"},
                                        "k2": {"app_key": "b", "secret_key": "s"}})
    with pytest.raises(ConfigError):
        check_distinct_credentials([a, b], {"k1": {"app_key": "a", "secret_key": "s"},
                                            "k2": {"app_key": "a", "secret_key": "s"}})
