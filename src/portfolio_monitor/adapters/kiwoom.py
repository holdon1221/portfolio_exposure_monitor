from __future__ import annotations

import json
import re
from collections.abc import Callable
from datetime import date, datetime, timedelta
from decimal import Decimal
from zoneinfo import ZoneInfo

import httpx

from portfolio_monitor.adapters.common import (
    AuthError,
    DROPPED,
    ParseError,
    ProviderError,
    RateLimitError,
    ReadOnlyClient,
    client_state,
    num,
    opt_num,
    prune,
    raise_for_status,
)
from portfolio_monitor.models import (
    AccountFetch,
    CashQuality,
    FetchStatus,
    InstrumentKey,
    NavQuality,
    Position,
    RawResponse,
    fiat_code,
    utc_now,
)

ORIGINS = ("https://api.kiwoom.com",)
TOKEN = "/oauth2/token"
DOMESTIC = "/api/dostk/acnt"
US = "/api/us/acnt"
ETF = "/api/dostk/etf"
STOCKS = "/api/dostk/stkinfo"
CHART = "/api/dostk/chart"
US_CHART = "/api/us/chart"
US_EXCHANGES = ("ND", "NY", "NA")
MARKETS = ("0", "10")
TR_PATH = {"kt00018": DOMESTIC, "kt00001": DOMESTIC, "ust21070": US, "ust21120": US, "ka40002": ETF,
           "ka10099": STOCKS, "ka10081": CHART, "usa06012": US_CHART}
ALLOW = {("POST", TOKEN, None)} | {("POST", path, tr) for tr, path in TR_PATH.items()}
KST = ZoneInfo("Asia/Seoul")
JSON_HEADERS = {"Content-Type": "application/json;charset=UTF-8"}
TOKEN_MARGIN = timedelta(seconds=120)
MAX_PAGES = 20
INTERVALS = {"AUTH": 0.25, "TR": 0.25}
RATE_LIMIT_CODES = {1700, 1701, 1702}
CREDENTIAL_CODES = {8001, 8002, 8011, 8012}
TOKEN_CODES = {8003, 8005, 8006, 8009, 8015, 8016}
TOKEN_RETRY_CODES = {8005, 8031, 8103}
DEVICE_CODES = {8010, 8030, 8031, 8040, 8050, 8103}
EMBEDDED_CODE_RE = re.compile(r"\[(\d{3,5}):")
DOMESTIC_CODE_RE = re.compile(r"A?([0-9A-Z]{6})")
US_SYMBOL_RE = re.compile(r"[A-Z0-9.\-]{1,12}")
CURRENCY_RE = re.compile(r"[A-Z]{3}")
TOLERANCE = Decimal("1")
REL_TOLERANCE = Decimal("0.0005")
DOMESTIC_LIABILITIES = ("tot_loan_amt", "tot_crd_loan_amt", "tot_crd_ls_amt")
DEPOSIT_LIABILITIES = ("ch_uncla_tot", "crd_int_npay", "etc_loan_tot")
RAW_NUMERIC = frozenset({
    "rmnd_qty", "cur_prc", "evlt_amt", "pur_amt", "sell_cmsn", "tax", "tot_evlt_amt", "tot_pur_amt",
    "prsm_dpst_aset_amt",
    "tot_loan_amt", "tot_crd_loan_amt", "tot_crd_ls_amt", "entr", "d2_entra", "ch_uncla_tot", "crd_int_npay",
    "etc_loan_tot", "poss_qty", "now_pric", "evlt_amt_krw", "exch_rate", "tot_evlt_amt_krw", "fx_entr",
    "crnc_rt", "chg_entr", "chg_evlt_amt", "won_entr", "aset_evlt_amt", "return_code",
})
RAW_KEEP = RAW_NUMERIC | {"acnt_evlt_remn_indv_tot", "result_list", "stk_cd", "crnc_code"}


def _num(value, field: str) -> Decimal:
    text = str(value).strip() if value is not None else ""
    if text in ("", "+", "-"):
        raise ParseError("bad_number", field)
    return num(text, field)


def _canonical(value, key: str | None = None):
    if isinstance(value, dict):
        return {k: _canonical(v, k) for k, v in value.items()}
    if isinstance(value, list):
        return [_canonical(v, key) for v in value]
    if key in RAW_NUMERIC and isinstance(value, (str, int)) and not isinstance(value, bool):
        try:
            return str(_num(value, key))
        except ParseError:
            return DROPPED
    return value


def _return_code(body: dict) -> int | None:
    code = body.get("return_code")
    if isinstance(code, bool):
        return None
    try:
        code = int(str(code).strip())
    except ValueError:
        return None
    if code not in RATE_LIMIT_CODES | CREDENTIAL_CODES | TOKEN_CODES | DEVICE_CODES:
        embedded = EMBEDDED_CODE_RE.search(str(body.get("return_msg") or ""))
        if embedded:
            code = int(embedded.group(1))
    return code


def _raise_code(code: int | None) -> None:
    if code is None:
        raise ParseError("missing_return_code")
    tag = f"kiwoom_{code}" if 0 <= code <= 99999 else "kiwoom_unexpected"
    if code in RATE_LIMIT_CODES:
        raise RateLimitError(tag)
    if code in CREDENTIAL_CODES | TOKEN_CODES | DEVICE_CODES:
        raise AuthError(tag)
    raise ProviderError(tag)


class KiwoomAdapter:
    provider = "kiwoom"

    def __init__(self, account_id: str, creds: dict, transport: httpx.AsyncBaseTransport | None = None,
                 clock: Callable[[], datetime] = utc_now, nav_confirmed: bool = False):
        self.account_id = account_id
        self._appkey = creds["app_key"]
        self._secretkey = creds["secret_key"]
        include_us = creds.get("include_us", True)
        if not isinstance(include_us, bool):
            raise ValueError("include_us must be a boolean")
        self.include_us = include_us
        self.client = ReadOnlyClient(ORIGINS[0], ALLOW, ORIGINS, transport=transport)
        self.clock = clock
        self.nav_confirmed = nav_confirmed
        self.state = client_state("kiwoom", self._appkey, self._secretkey, INTERVALS)

    async def _issue_token(self) -> str:
        await self.state.spacing["AUTH"].wait()
        body = json.dumps({"grant_type": "client_credentials", "appkey": self._appkey,
                           "secretkey": self._secretkey}).encode()
        response = await self.client.request("POST", TOKEN, content=body, headers=JSON_HEADERS, check_status=False)
        payload = self._json(response)
        if response.status_code >= 400 or _return_code(payload) not in (0, None):
            code = _return_code(payload)
            if code is not None and code != 0:
                _raise_code(code)
            raise_for_status(response)
        token = payload.get("token")
        expires = payload.get("expires_dt")
        if not isinstance(token, str) or not token or not isinstance(expires, str):
            raise ParseError("unexpected_shape")
        try:
            expires_at = datetime.strptime(expires, "%Y%m%d%H%M%S").replace(tzinfo=KST)
        except ValueError:
            raise ParseError("bad_expiry") from None
        self.state.token = token
        self.state.expires = expires_at
        return token

    async def _bearer(self) -> str:
        async with self.state.lock():
            state = self.state
            if state.token and state.expires and self.clock() < state.expires - TOKEN_MARGIN:
                return state.token
            return await self._issue_token()

    @staticmethod
    def _json(response: httpx.Response) -> dict:
        if response.status_code == 429:
            raise_for_status(response)
        try:
            payload = response.json()
        except ValueError:
            payload = None
        if not isinstance(payload, dict):
            raise_for_status(response)
            raise ParseError("invalid_json")
        return payload

    async def _tr(self, tr: str, body: dict, list_key: str | None,
                  enough: Callable[[list[dict]], bool] | None = None) -> tuple[dict, list[dict], list[dict]]:
        path = TR_PATH[tr]
        first, rows, pages = None, [], []
        cont, next_key = None, None
        cursors: set[str] = set()
        for _ in range(MAX_PAGES):
            for attempt in (0, 1):
                token = await self._bearer()
                headers = dict(JSON_HEADERS, **{"api-id": tr, "authorization": f"Bearer {token}"})
                if cont == "Y":
                    headers.update({"cont-yn": "Y", "next-key": next_key})
                await self.state.spacing["TR"].wait()
                response = await self.client.request("POST", path, content=json.dumps(body).encode(),
                                                     headers=headers, api_id=tr, check_status=False)
                payload = self._json(response)
                code = _return_code(payload)
                if code in TOKEN_RETRY_CODES and attempt == 0:
                    if self.state.token == token:
                        self.state.token = None
                    continue
                if response.status_code >= 400 or code != 0:
                    if code not in (0, None):
                        _raise_code(code)
                    raise_for_status(response)
                    _raise_code(code)
                break
            if list_key is None:
                return payload, [], [payload]
            page_rows = payload.get(list_key)
            if not isinstance(page_rows, list) or not all(isinstance(r, dict) for r in page_rows):
                raise ParseError("unexpected_shape")
            rows.extend(page_rows)
            pages.append(payload)
            if first is None:
                first = payload
            elif any(_canonical(first.get(k), k) != _canonical(payload.get(k), k)
                     for k in set(first) | set(payload) if k in RAW_NUMERIC and k != "return_code"):
                raise ParseError("inconsistent_pages")
            cont = response.headers.get("cont-yn")
            next_key = response.headers.get("next-key")
            if cont in (None, "", "N") or enough is not None and enough(page_rows):
                return first, rows, pages
            if cont != "Y":
                raise ParseError("bad_continuation")
            if not next_key:
                raise ParseError("missing_next_key")
            if next_key in cursors:
                raise ParseError("repeated_cursor")
            cursors.add(next_key)
        raise ParseError("too_many_pages")

    async def fund_profile(self, symbol: str) -> tuple[str | None, bool | None]:
        payload, _, _ = await self._tr("ka40002", {"stk_cd": symbol}, None)
        index, tax = (v.strip()[:100] if isinstance(v, str) else "" for v in
                      (payload.get("etfobjt_idex_nm"), payload.get("etftxon_type")))
        return index or None, tax == "비과세" if tax else None

    async def daily_bars(self, symbol: str, venue: str, last: date,
                         floor: date | None) -> tuple[list[tuple[date, Decimal, Decimal]], bool]:
        stop = f"{floor:%Y%m%d}" if floor else None
        oldest = ["99999999"]

        def enough(rows: list[dict]) -> bool:
            oldest[0] = min((str(r.get("dt")) for r in rows), default="0")
            return stop is None or oldest[0] <= stop

        common, failure, rows = {"upd_stkpc_tp": "1"}, None, []
        if venue == "XKRX":
            tr, list_key, volume = "ka10081", "stk_dt_pole_chart_qry", "trde_qty"
            bodies = [{"stk_cd": code, "base_dt": f"{last:%Y%m%d}", **common} for code in (f"{symbol}_AL", symbol)]
        else:
            tr, list_key, volume = "usa06012", "result_list", "acc_trde_qty"
            bodies = [{"stex_tp": exchange, "stk_cd": symbol, "strt_dt": f"{last:%Y%m%d}", "exrt_appl_tp": "0", **common}
                      for exchange in US_EXCHANGES]
        for body in bodies:
            try:
                _, rows, pages = await self._tr(tr, body, list_key, enough)
            except (AuthError, RateLimitError):
                raise
            except ProviderError as exc:
                failure = exc
                continue
            if rows:
                break
        if not rows and failure is not None:
            raise failure
        try:
            bars = [(datetime.strptime(r["dt"], "%Y%m%d").date(), abs(_num(r.get("cur_prc"), "cur_prc")),
                     _num(r.get(volume), volume)) for r in rows]
        except (KeyError, TypeError, ValueError):
            raise ParseError("bad_time") from None
        return bars, bool(rows) and stop is not None and oldest[0] > stop

    async def industries(self) -> dict[str, tuple[str, ...]]:
        out: dict[str, tuple[str, ...]] = {}
        for market in MARKETS:
            _, rows, _ = await self._tr("ka10099", {"mrkt_tp": market}, "list")
            for row in rows:
                symbol = row.get("code")
                if not isinstance(symbol, str) or not DOMESTIC_CODE_RE.fullmatch(symbol):
                    raise ParseError("listing_symbol")
                names = (row.get(field) for field in ("companyClassName", "marketName", "upName"))
                out[symbol] = tuple(n.strip()[:50] for n in names if isinstance(n, str) and n.strip())
        if not any(out.values()):
            raise ParseError("listings_empty")
        return out

    async def fetch(self, requested_at: datetime) -> AccountFetch:
        raws = []
        summary, holdings, pages = await self._tr("kt00018", {"qry_tp": "1", "dmst_stex_tp": "KRX"},
                                                  "acnt_evlt_remn_indv_tot")
        raws += [RawResponse(f"{DOMESTIC}#kt00018", prune(_canonical(p), RAW_KEEP)) for p in pages]
        deposit, _, pages = await self._tr("kt00001", {"qry_tp": "3"}, "stk_entr_prst")
        raws += [RawResponse(f"{DOMESTIC}#kt00001", prune(_canonical(p), RAW_KEEP)) for p in pages]
        us_summary = us_rows = us_cash = us_cash_rows = None
        if self.include_us:
            us_summary, us_rows, pages = await self._tr("ust21070", {"stex_tp": "", "stk_cd": ""}, "result_list")
            raws += [RawResponse(f"{US}#ust21070", prune(_canonical(p), RAW_KEEP)) for p in pages]
            us_cash, us_cash_rows, pages = await self._tr("ust21120", {"cmsn_incl_tp": "0", "exrt_tp": "0"},
                                                          "result_list")
            raws += [RawResponse(f"{US}#ust21120", prune(_canonical(p), RAW_KEEP)) for p in pages]
        received_at = self.clock()
        return self._build(summary, holdings, deposit, us_summary, us_rows, us_cash, us_cash_rows, raws,
                           requested_at, received_at)

    def _build(self, summary, holdings, deposit, us_summary, us_rows, us_cash, us_cash_rows, raws,
               requested_at, received_at) -> AccountFetch:
        positions: list[Position] = []
        domestic_value = selling_costs = Decimal(0)
        for row in holdings:
            match = DOMESTIC_CODE_RE.fullmatch(str(row.get("stk_cd", "")).strip())
            if not match:
                raise ParseError("unexpected_item")
            qty = _num(row.get("rmnd_qty"), "rmnd_qty")
            if qty == 0:
                continue
            value = _num(row.get("evlt_amt"), "evlt_amt")
            domestic_value += value
            selling_costs += sum(opt_num(row.get(f), f) or Decimal(0) for f in ("sell_cmsn", "tax"))
            positions.append(Position(f"KR:{match.group(1)}", InstrumentKey("stock", "XKRX", match.group(1)), qty,
                                      "KRW", abs(_num(row.get("cur_prc"), "cur_prc")), value))
        cash = {"KRW": _num(deposit.get("d2_entra"), "d2_entra")}
        cash_krw: dict[str, Decimal] = {}
        liability_fields = {f: _num(summary.get(f), f) for f in DOMESTIC_LIABILITIES}
        liability_fields |= {f: _num(deposit.get(f), f) for f in DEPOSIT_LIABILITIES}
        liabilities = {"KRW": max(liability_fields.values())}
        domestic_total = _num(summary.get("prsm_dpst_aset_amt"), "prsm_dpst_aset_amt")
        checks = {
            "domestic_holdings_total": abs(domestic_value - _num(summary.get("tot_evlt_amt"), "tot_evlt_amt"))
            <= TOLERANCE,
            "domestic_total": abs(domestic_value + cash["KRW"] - liabilities["KRW"] - selling_costs - domestic_total)
            <= TOLERANCE,
            "no_unresolved_liabilities": all(v == 0 for v in liability_fields.values()),
        }
        totals = {"domestic_prsm_dpst_aset_amt": domestic_total, "domestic_selling_costs": selling_costs}
        if us_summary is not None:
            us_value_krw = Decimal(0)
            us_rows_consistent = True
            holding_currencies: set[str] = set()
            for row in us_rows:
                symbol = str(row.get("stk_cd", "")).strip()
                currency = str(row.get("crnc_code", "")).strip()
                canonical = fiat_code(currency) or currency
                if not US_SYMBOL_RE.fullmatch(symbol) or not CURRENCY_RE.fullmatch(canonical):
                    raise ParseError("unexpected_item")
                qty = _num(row.get("poss_qty"), "poss_qty")
                if qty == 0:
                    continue
                holding_currencies.add(canonical)
                value = _num(row.get("evlt_amt"), "evlt_amt")
                value_krw = _num(row.get("evlt_amt_krw"), "evlt_amt_krw")
                rate = _num(row.get("exch_rate"), "exch_rate")
                consistent = rate > 0 and abs(value * rate - value_krw) <= max(TOLERANCE, abs(value_krw) * REL_TOLERANCE)
                us_rows_consistent &= consistent
                us_value_krw += value_krw
                positions.append(Position(f"US:{symbol}:{canonical}", InstrumentKey("stock", "US", symbol), qty,
                                          currency, abs(_num(row.get("now_pric"), "now_pric")), value,
                                          extra={"value_krw": value_krw} if consistent else {}))
            seen_currencies: set[str] = set()
            statement_krw = Decimal(0)
            statement_complete = True
            for row in us_cash_rows:
                currency = str(row.get("crnc_code", "")).strip()
                canonical = fiat_code(currency) or currency
                if not CURRENCY_RE.fullmatch(canonical) or canonical in seen_currencies:
                    raise ParseError("unexpected_item")
                seen_currencies.add(canonical)
                amount = _num(row.get("fx_entr"), "fx_entr")
                if canonical == "KRW":
                    continue
                converted_cash = opt_num(row.get("chg_entr"), "chg_entr")
                converted_securities = opt_num(row.get("chg_evlt_amt"), "chg_evlt_amt")
                if (converted_cash is None and amount != 0
                        or converted_securities is None and (
                            canonical in holding_currencies or opt_num(row.get("evlt_amt"), "evlt_amt") not in (None, 0)
                        )):
                    statement_complete = False
                statement_krw += (converted_cash or Decimal(0)) + (converted_securities or Decimal(0))
                if amount == 0:
                    continue
                rate = _num(row.get("crnc_rt"), "crnc_rt")
                if rate <= 0:
                    raise ParseError("bad_rate")
                cash[currency] = amount
                cash_krw[currency] = converted_cash if converted_cash is not None else amount * rate
            won = _num(us_cash.get("won_entr"), "won_entr")
            us_total = _num(us_cash.get("aset_evlt_amt"), "aset_evlt_amt")
            checks["krw_deposit_overlap"] = won == _num(deposit.get("entr"), "entr")
            checks["us_total"] = (statement_complete and holding_currencies <= seen_currencies
                                  and abs(won + statement_krw - us_total) <= TOLERANCE)
            checks["us_rows_consistent"] = us_rows_consistent
            checks["us_holdings_total"] = abs(
                us_value_krw - _num(us_summary.get("tot_evlt_amt_krw"), "tot_evlt_amt_krw")) <= TOLERANCE
            totals["us_aset_evlt_amt"] = us_total
            totals["us_won_entr"] = won
        keys = [p.position_key for p in positions]
        if len(keys) != len(set(keys)):
            raise ParseError("duplicate_item")
        ok = all(checks.values())
        return AccountFetch(
            account_id=self.account_id,
            status=FetchStatus.OK,
            requested_at=requested_at,
            received_at=received_at,
            cash=cash,
            cash_quality=CashQuality.EXACT,
            unsettled={"KRW": cash["KRW"] - _num(deposit.get("entr"), "entr")},
            liabilities=liabilities,
            equity_reported=None,
            nav_quality=NavQuality.EXACT if ok and self.nav_confirmed else NavQuality.INDETERMINATE,
            positions=positions,
            raw=raws,
            detail={
                "cash_krw": cash_krw,
                "reconciliation": checks,
                "reported_totals_krw": totals,
                "liability_fields": liability_fields,
                "nav_rule_confirmed": self.nav_confirmed,
                "include_us": self.include_us,
                "nav_rule": "domestic kt00018 holdings + kt00001 d+2 deposit - explicit liabilities reconciled with "
                            "prsm_dpst_aset_amt after estimated selling costs; "
                            "US ust21120 converted deposits and securities reconcile with "
                            "aset_evlt_amt; ust21070 holdings reconciled separately; KRW deposit counted once; "
                            "EXACT only after G0a confirmation",
            },
        )

    async def aclose(self) -> None:
        await self.client.aclose()
