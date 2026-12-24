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
                  tot_crd_loan_amt="000000000000", tot_crd_ls_amt="0", acnt_evlt_remn_indv_tot=[
                      {"stk_cd": "A005930", "stk_nm": "x", "rmnd_qty": "000000000010", "cur_prc": "-00072000",
                       "evlt_amt": "000000720000"}])
KT00018_P2 = dict(OK, tot_evlt_amt="000000895000", prsm_dpst_aset_amt="000001000000", tot_loan_amt="0",
                  tot_crd_loan_amt="0", tot_crd_ls_amt="0", acnt_evlt_remn_indv_tot=[
                      {"stk_cd": "A069500", "stk_nm": "y", "rmnd_qty": "000000000005", "cur_prc": "+00035000",
                       "evlt_amt": "000000175000"},
                      {"stk_cd": "A000660", "stk_nm": "z", "rmnd_qty": "000000000000", "cur_prc": "+1",
                       "evlt_amt": "0"}])
KT00001 = dict(OK, entr="000000100000", d2_entra="000000105000", ch_uncla_tot="0", crd_int_npay="0",
               etc_loan_tot="0", stk_entr_prst=[])
UST21070 = dict(OK, tot_evlt_amt_krw="2387000", result_list=[
    {"stk_cd": "AAPL", "crnc_code": "USD", "poss_qty": "10", "now_pric": "+170.50", "evlt_amt": "1705.00",
     "evlt_amt_krw": "2387000", "exch_rate": "1400.00", "frgn_stk_nm": "APPLE", "stex_nm": "NASDAQ"}])
UST21120 = dict(OK, won_entr="100000", aset_evlt_amt="2627000", result_list=[
    {"crnc_code": "USD", "fx_entr": "100.00", "crnc_rt": "1400.00",
     "evlt_amt": "1705.00", "chg_entr": "140000", "chg_evlt_amt": "2387000"},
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
    assert set(by_key) == {"KR:005930", "KR:069500", "US:AAPL:USD"}
    assert by_key["KR:005930"].quantity == Decimal("10")
    assert by_key["KR:005930"].price == Decimal("72000")
    assert by_key["KR:069500"].market_value == Decimal("175000")
    assert by_key["US:AAPL:USD"].currency == "USD" and by_key["US:AAPL:USD"].price == Decimal("170.50")
    assert fetch.cash == {"KRW": Decimal("105000"), "USD": Decimal("100.00")}
    assert fetch.liabilities == {"KRW": Decimal("0")}
    assert fetch.unsettled == {"KRW": Decimal("5000")}
    assert all(fetch.detail["reconciliation"].values()) and len(fetch.detail["reconciliation"]) == 7
    assert fetch.nav_quality is NavQuality.EXACT


def test_currency_values_fall_back_to_reconciled_krw_and_use_current_fx():
    from portfolio_monitor.classification.resolver import Classifier
    from portfolio_monitor.exposure.valuation import Market, Quote, value_account

    fetch = run(make(Fake()))
    aapl = next(p.instrument for p in fetch.positions if p.currency == "USD")
    prices = {aapl: Quote(Decimal(130), "GBP", "live")}
    for rate, cash_krw, stock_krw in [({}, 140000, 2387000), ({"USD": Decimal(1500)}, 150000, 2557500)]:
        result = value_account(fetch, Market(prices, {"KRW": Decimal(1), **rate}), Classifier({}), lambda k: None)
        cash, stock = (result.currencies[k] for k in ("USD|fiat", "USD|security"))
        assert (cash["native"], cash["krw"]) == (Decimal(100), Decimal(cash_krw))
        assert (stock["native"], stock["krw"]) == (Decimal(1705), Decimal(stock_krw))
        assert result.nav_krw == Decimal(1000000 + cash_krw + stock_krw)


def test_nav_indeterminate_until_confirmed():
    assert run(make(Fake(), confirmed=False)).nav_quality is NavQuality.INDETERMINATE


@pytest.mark.parametrize(("offset", "matches"), [(0, True), (1, True), (-1, True), (2, False), (-2, False)])
def test_us_total_uses_the_statement_components_and_one_won_tolerance(offset, matches):
    fake = Fake()
    statement = copy.deepcopy(UST21120)
    statement["aset_evlt_amt"] = str(2627025 + offset)
    statement["result_list"][0].update(fx_entr="100.01", crnc_rt="1400.15",
                                       chg_entr="140029", chg_evlt_amt="2386996")
    fake.overrides["ust21120"] = lambda request: httpx.Response(200, json=statement)
    fetch = run(make(fake))
    checks = fetch.detail["reconciliation"]
    assert checks["us_total"] is matches
    assert checks["us_holdings_total"] and checks["us_rows_consistent"]
    assert fetch.nav_quality is (NavQuality.EXACT if matches else NavQuality.INDETERMINATE)
    assert fetch.cash["USD"] == Decimal("100.01") and fetch.detail["cash_krw"]["USD"] == Decimal(140029)
    assert next(p for p in fetch.positions if p.currency == "USD").extra["value_krw"] == Decimal(2387000)


@pytest.mark.parametrize("missing", ["chg_entr", "chg_evlt_amt", "currency_row"])
def test_us_total_is_indeterminate_without_required_statement_values(missing):
    fake = Fake()
    statement = copy.deepcopy(UST21120)
    if missing == "currency_row":
        statement["result_list"].pop(0)
        statement["aset_evlt_amt"] = statement["won_entr"]
    else:
        del statement["result_list"][0][missing]
    fake.overrides["ust21120"] = lambda request: httpx.Response(200, json=statement)
    fetch = run(make(fake))
    assert fetch.status is FetchStatus.OK and fetch.nav_quality is NavQuality.INDETERMINATE
    assert not fetch.detail["reconciliation"]["us_total"]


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
    assert set(fetch.detail["reconciliation"]) == {"domestic_holdings_total", "domestic_total",
                                                   "no_unresolved_liabilities"}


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


def same_day_purchase(prsm):
    fake = Fake()
    rows = [{"stk_cd": "A005930", "rmnd_qty": "10", "cur_prc": "+72000", "pur_amt": "700000", "evlt_amt": "720000",
             "pur_cmsn": "100", "sell_cmsn": "110", "tax": "1080", "tdy_buyq": "10"},
            {"stk_cd": "A069500", "rmnd_qty": "5", "cur_prc": "+35000", "pur_amt": "175000", "evlt_amt": "175000",
             "pur_cmsn": "20", "sell_cmsn": "20", "tax": "0", "tdy_buyq": "5"}]
    fake.overrides["kt00018"] = lambda r: httpx.Response(200, json=dict(
        KT00018_P1, tot_evlt_amt="895000", prsm_dpst_aset_amt=prsm, acnt_evlt_remn_indv_tot=rows))
    fake.overrides["kt00001"] = lambda r: httpx.Response(200, json=dict(
        KT00001, entr="1000000", d1_entra="1000000", d2_buy_exct_amt="875120", d2_entra="124880"))
    return run(make(fake, creds=dict(CREDS, include_us=False)))


def test_same_day_purchase_reconciles_net_of_selling_costs_without_reducing_nav():
    from portfolio_monitor.classification.resolver import Classifier
    from portfolio_monitor.exposure.valuation import Market, value_account

    fetch = same_day_purchase("1018670")
    assert fetch.nav_quality is NavQuality.EXACT and all(fetch.detail["reconciliation"].values())
    assert fetch.cash == {"KRW": Decimal("124880")} and fetch.unsettled == {"KRW": Decimal("-875120")}
    assert fetch.detail["reported_totals_krw"]["domestic_selling_costs"] == Decimal("1210")
    assert value_account(fetch, Market({}, {"KRW": Decimal(1)}), Classifier({}), lambda k: None).nav_krw \
        == Decimal("1019880")
    rows = fetch.raw[0].payload["acnt_evlt_remn_indv_tot"]
    assert [(r["sell_cmsn"], r["tax"]) for r in rows] == [("110", "1080"), ("20", "0")]


@pytest.mark.parametrize("prsm", ["1019880", "1018760", "1018668"])
def test_difference_not_explained_by_selling_costs_is_indeterminate(prsm):
    fetch = same_day_purchase(prsm)
    assert fetch.status is FetchStatus.OK and fetch.nav_quality is NavQuality.INDETERMINATE
    assert [k for k, ok in fetch.detail["reconciliation"].items() if not ok] == ["domestic_total"]


def test_liabilities_are_explicit_and_reconciled():
    fake = Fake()
    p1 = copy.deepcopy(KT00018_P1)
    p1.update(tot_loan_amt="000000050000", prsm_dpst_aset_amt="000000950000")
    p2 = dict(KT00018_P2, **{k: v for k, v in p1.items() if k != "acnt_evlt_remn_indv_tot"})
    pages = iter([p1, p2])
    fake.overrides["kt00018"] = lambda r: httpx.Response(
        200, json=next(pages), headers={"cont-yn": "Y" if r.headers.get("cont-yn") != "Y" else "N",
                                        "next-key": "page2"})
    fetch = run(make(fake, creds=dict(CREDS, include_us=False)))
    assert fetch.liabilities == {"KRW": Decimal("50000")}
    assert fetch.detail["reconciliation"]["domestic_total"] is True
    assert fetch.detail["reconciliation"]["no_unresolved_liabilities"] is False
    assert fetch.nav_quality is NavQuality.INDETERMINATE


def test_overlapping_liability_fields_are_not_double_counted():
    fake = Fake()
    p1 = dict(KT00018_P1, tot_loan_amt="50000", tot_crd_loan_amt="50000", prsm_dpst_aset_amt="950000")
    p2 = dict(KT00018_P2, **{k: v for k, v in p1.items() if k != "acnt_evlt_remn_indv_tot"})
    pages = iter([p1, p2])
    fake.overrides["kt00018"] = lambda r: httpx.Response(
        200, json=next(pages), headers={"cont-yn": "Y" if r.headers.get("cont-yn") != "Y" else "N",
                                        "next-key": "page2"})
    fetch = run(make(fake, creds=dict(CREDS, include_us=False)))
    assert fetch.liabilities == {"KRW": Decimal("50000")}
    assert fetch.nav_quality is NavQuality.INDETERMINATE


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
    counter = iter(range(1000))
    fake.overrides["kt00018"] = lambda r: httpx.Response(200, json=KT00018_P1,
                                                         headers={"cont-yn": "Y", "next-key": f"k{next(counter)}"})
    assert run(make(fake)).error_code == "too_many_pages"


def test_repeated_cursor_and_bad_flag_rejected():
    fake = Fake()
    fake.overrides["kt00018"] = lambda r: httpx.Response(200, json=KT00018_P1,
                                                         headers={"cont-yn": "Y", "next-key": "same"})
    assert run(make(fake)).error_code == "repeated_cursor"
    fake.overrides["kt00018"] = lambda r: httpx.Response(200, json=KT00018_P1, headers={"cont-yn": "maybe"})
    assert run(make(fake)).error_code == "bad_continuation"


def test_missing_holdings_list_is_parse_failure():
    fake = Fake()
    body = {k: v for k, v in KT00018_P1.items() if k != "acnt_evlt_remn_indv_tot"}
    fake.overrides["kt00018"] = lambda r: httpx.Response(200, json=body)
    assert run(make(fake)).status is FetchStatus.PARSE_FAILED


def test_domestic_holdings_must_match_summary():
    fake = Fake()
    fake.overrides["kt00018"] = lambda r: httpx.Response(200, json=dict(KT00018_P1, acnt_evlt_remn_indv_tot=[]))
    fetch = run(make(fake))
    assert fetch.nav_quality is NavQuality.INDETERMINATE
    assert fetch.detail["reconciliation"]["domestic_holdings_total"] is False


def test_us_rows_must_be_self_consistent():
    fake = Fake()
    bad = copy.deepcopy(UST21070)
    bad["result_list"][0]["evlt_amt"] = "170500.00"
    fake.overrides["ust21070"] = lambda r: httpx.Response(200, json=bad)
    fetch = run(make(fake))
    assert fetch.nav_quality is NavQuality.INDETERMINATE
    assert fetch.detail["reconciliation"]["us_rows_consistent"] is False


@pytest.mark.parametrize("rows", [
    [{"crnc_code": "USD", "fx_entr": "100", "crnc_rt": "0"}],
    [{"crnc_code": "USD", "fx_entr": "100", "crnc_rt": "1400"}, {"crnc_code": "USD", "fx_entr": "100",
                                                                  "crnc_rt": "1400"}],
])
def test_us_cash_rows_validated(rows):
    fake = Fake()
    fake.overrides["ust21120"] = lambda r: httpx.Response(200, json=dict(UST21120, result_list=rows))
    assert run(make(fake)).status is FetchStatus.PARSE_FAILED


def test_regression_krw_alias_rows_are_not_counted_twice():
    from portfolio_monitor.models import CURRENCIES, configure_currencies
    saved = (tuple(CURRENCIES["fiat"]), dict(CURRENCIES["aliases"]))
    try:
        base = run(make(Fake()))
        configure_currencies(saved[0], {"WON": "KRW"})
        fake = Fake()
        rows = list(UST21120["result_list"]) + [{"crnc_code": "WON", "fx_entr": "100000", "crnc_rt": "1"}]
        fake.overrides["ust21120"] = lambda r: httpx.Response(200, json=dict(UST21120, result_list=rows))
        fetch = run(make(fake))
        assert fetch.status is FetchStatus.OK and "WON" not in fetch.cash and fetch.cash == base.cash
        assert fetch.nav_quality is base.nav_quality
    finally:
        configure_currencies(*saved)


def test_regression_holding_currency_aliases_resolve_before_validation():
    from portfolio_monitor.models import CURRENCIES, configure_currencies
    from portfolio_monitor.classification.resolver import Classifier
    from portfolio_monitor.exposure.valuation import Market, value_account

    saved = (tuple(CURRENCIES["fiat"]), dict(CURRENCIES["aliases"]))
    try:
        configure_currencies(saved[0], {"CNH": "CNY", "USD2": "USD"})
        fake = Fake()
        rows = json.loads(json.dumps(UST21070))
        for row in rows["result_list"]:
            row["crnc_code"] = "USD2"
        fake.overrides["ust21070"] = lambda r: httpx.Response(200, json=rows)
        fetch = run(make(fake))
        assert fetch.status is FetchStatus.OK
        assert {p.currency for p in fetch.positions if p.instrument.venue == "US"} == {"USD2"}

        fake = Fake()
        positions = dict(UST21070, tot_evlt_amt_krw="20000", result_list=[
            dict(UST21070["result_list"][0], crnc_code="CNH", now_pric="10", evlt_amt="100",
                 evlt_amt_krw="20000", exch_rate="200"),
        ])
        deposits = dict(UST21120, aset_evlt_amt="140000", result_list=[
            {"crnc_code": "CNH", "fx_entr": "100", "crnc_rt": "200", "chg_entr": "20000", "chg_evlt_amt": "20000"},
        ])
        fake.overrides["ust21070"] = lambda r: httpx.Response(200, json=positions)
        fake.overrides["ust21120"] = lambda r: httpx.Response(200, json=deposits)
        fetch = run(make(fake))
        valuation = value_account(fetch, Market({}, {"KRW": Decimal(1), "CNH": Decimal(210), "CNY": Decimal(200)}),
                                  Classifier({}), lambda k: None)
        assert valuation.nav_krw == Decimal(1042000)
        for key in ("CNH|security", "CNH|fiat"):
            assert valuation.currencies[key]["iso"] == "CNY" and valuation.currencies[key]["krw"] == Decimal(21000)
    finally:
        configure_currencies(*saved)


def test_http_429_is_rate_limited_and_retry_codes_documented():
    fake = Fake()
    fake.overrides["kt00001"] = lambda r: httpx.Response(429, json={"return_code": 1999, "return_msg": "x"})
    assert run(make(fake)).status is FetchStatus.RATE_LIMITED
    fake.overrides["kt00001"] = lambda r: httpx.Response(429, json=[1])
    assert run(make(fake)).status is FetchStatus.RATE_LIMITED
    fake.overrides["kt00001"] = lambda r: httpx.Response(500, json=[1])
    assert run(make(fake)).error_code == "http_500"
    fake.overrides["kt00001"] = lambda r: httpx.Response(200, json={"return_code": 8003, "return_msg": "x"})
    fake.tokens = 0
    common_module._STATES.clear()
    fetch = run(make(fake))
    assert fetch.status is FetchStatus.AUTH_FAILED and fake.tokens == 1


def test_raw_is_canonical_and_sanitized():
    fetch = run(make(Fake()))
    text = json.dumps([r.payload for r in fetch.raw], ensure_ascii=False)
    assert '"rmnd_qty": "10"' in text and '"cur_prc": "-72000"' in text
    assert "stk_nm" not in text and "APPLE" not in text and "NASDAQ" not in text and "tok1" not in text and "test-secret-key" not in text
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


def test_summary_fields_must_match_across_pages():
    fake = Fake()
    pages = iter([KT00018_P1, dict(KT00018_P2, tot_crd_ls_amt="50000")])
    fake.overrides["kt00018"] = lambda r: httpx.Response(
        200, json=next(pages), headers={"cont-yn": "Y" if r.headers.get("cont-yn") != "Y" else "N",
                                        "next-key": "page2"})
    assert run(make(fake)).error_code == "inconsistent_pages"


def test_us_row_tolerance_follows_architecture():
    fake = Fake()
    bad = copy.deepcopy(UST21070)
    bad["result_list"][0]["evlt_amt_krw"] = "2398200"
    fake.overrides["ust21070"] = lambda r: httpx.Response(200, json=dict(bad, tot_evlt_amt_krw="2398200"))
    statement = copy.deepcopy(UST21120)
    statement["aset_evlt_amt"] = "2638200"
    statement["result_list"][0]["chg_evlt_amt"] = "2398200"
    fake.overrides["ust21120"] = lambda r: httpx.Response(200, json=statement)
    fetch = run(make(fake))
    assert fetch.detail["reconciliation"]["us_rows_consistent"] is False
    assert fetch.nav_quality is NavQuality.INDETERMINATE
