import asyncio
import json
import logging
from datetime import datetime, timezone
from pathlib import Path

import httpx
import pytest

from portfolio_monitor.adapters.common import AuthError, ParseError, ProviderError, RateLimitError
from portfolio_monitor.adapters.egress_connect import DEFAULT_HOSTS
from portfolio_monitor.config import ConfigError
from portfolio_monitor.market import etf_index
from portfolio_monitor.market.etf_index import KEY_FILE, EtfIndexClient, load_key

KEY = "a1+/" * 21 + "ab=="
NOW = datetime(2026, 12, 24, 5, tzinfo=timezone.utc)


@pytest.fixture(autouse=True)
def fast(monkeypatch):
    monkeypatch.setattr(etf_index, "MIN_INTERVAL", 0)


def item(symbol, index="SYN Index", day="20261223"):
    return {"basDt": day, "srtnCd": symbol, "itmsNm": "SYN", "bssIdxIdxNm": index}


def page(items, total, code="00"):
    return {"response": {"header": {"resultCode": code, "resultMsg": "x"},
                         "body": {"totalCount": total, "items": {"item": items} if items else ""}}}


def server(rows, seen=None, **changes):
    def handler(request):
        q = request.url.params
        if seen is not None:
            seen.append(dict(q))
        size, number = int(q["numOfRows"]), int(q["pageNo"])
        if "beginBasDt" in q:
            return httpx.Response(200, json=page(rows[:1], 99999))
        return httpx.Response(200, json=page(rows[(number - 1) * size:number * size], changes.get("total", len(rows))))
    return handler


def names(handler):
    async def run():
        client = EtfIndexClient(KEY, transport=httpx.MockTransport(handler))
        try:
            return await client.index_names(NOW)
        finally:
            await client.aclose()
    return asyncio.run(run())


ROWS = [item(f"{n:06d}") for n in range(1200)]


def test_every_page_of_the_newest_day_is_read_with_the_decoded_key():
    seen = []
    found = names(server([item("0000D0", " SYN  지수(TR) "), *ROWS], seen))
    assert len(found) == 1201 and found["0000D0"] == ("SYN", "SYN 지수(TR)")
    assert [(q.get("basDt"), q["pageNo"]) for q in seen] == [(None, "1"), ("20261223", "1"), ("20261223", "2")]
    assert seen[0]["beginBasDt"] == "20261210" and all(q["serviceKey"] == KEY for q in seen)


def test_unusable_rows_are_skipped():
    bad = [item("12345"), item("900001", ""), item("900002", "x" * 101), item("900003", None), item("900004", "a\nb"),
           item("900005", day="20261222"), item(5),
           item("900006") | {"itmsNm": None}]
    assert set(names(server(ROWS + bad))) == {r["srtnCd"] for r in ROWS}


@pytest.mark.parametrize("handler, error, code", [
    (server(ROWS[:999]), ParseError, "etf_index_short"), (server(ROWS, total=9000), ParseError, "etf_index_short"),
    (server([]), ParseError, "etf_index_date"),
    (server([item(r["srtnCd"], day="20200102") for r in ROWS]), ParseError, "etf_index_date"),
    (server([item(r["srtnCd"], day="20990102") for r in ROWS]), ParseError, "etf_index_date"),
    (server(ROWS[:1000] + ROWS[:200]), ParseError, "etf_index_short"),
    (lambda r: httpx.Response(200, text="[" * 100000), ParseError, "etf_index_shape"),
    (lambda r: httpx.Response(200, text=json.dumps(page([], 0)).replace('"totalCount": 0', '"totalCount": Infinity')),
     ParseError, "etf_index_shape"),
    (lambda r: httpx.Response(200, json=page([], 0, "22")), RateLimitError, "data_go_kr_22"),
    (lambda r: httpx.Response(200, json={"OpenAPI_ServiceResponse": {"cmmMsgHeader": {"returnReasonCode": "30"}}}),
     AuthError, "data_go_kr_30"),
    (lambda r: httpx.Response(200, json=page([], 0, "99")), ProviderError, "data_go_kr_99"),
    (lambda r: httpx.Response(200, text="<html>"), ParseError, "etf_index_shape"),
    (lambda r: httpx.Response(200, json=[]), ParseError, "etf_index_shape"),
    (lambda r: httpx.Response(302, headers={"location": "https://example.com"}), ProviderError, "redirect"),
])
def test_bad_answers_are_refused(handler, error, code):
    with pytest.raises(error) as caught:
        names(handler)
    assert caught.value.code == code


def test_key_never_reaches_logs_or_errors(caplog):
    def broken(request):
        raise httpx.ConnectError(f"failed {request.url}")
    with caplog.at_level(logging.DEBUG):
        names(server(ROWS))
        with pytest.raises(ProviderError) as caught:
            names(broken)
        logging.getLogger("httpx").info("GET %s", f"https://x/?serviceKey={KEY}&a=1")
    shown = json.dumps([r.getMessage() for r in caplog.records if r.name == "httpx"]) + str(caught.value)
    assert "a1+/" not in shown and "a1%2B" not in shown and "[redacted]" in shown


def test_a_trickling_answer_is_cut_off(monkeypatch):
    monkeypatch.setattr(etf_index, "TOTAL_TIMEOUT", 0.05)

    async def slow(request):
        await asyncio.sleep(5)
    with pytest.raises(ProviderError) as caught:
        names(slow)
    assert caught.value.code == "etf_index_timeout"


def test_the_host_and_the_key_file_are_known_to_the_deployment():
    assert etf_index.ORIGIN.removeprefix("https://") in DEFAULT_HOSTS
    setup = Path(__file__).parents[1] / "deploy/container/setup.sh"
    assert KEY_FILE in setup.read_text().split('FILES="')[1].split('"')[0].split()


def test_key_file_is_optional_and_must_be_private(tmp_path):
    assert load_key(tmp_path) is None
    path = tmp_path / KEY_FILE
    path.write_text(KEY + "\n")
    path.chmod(0o600)
    assert load_key(tmp_path) == KEY
    path.chmod(0o640)
    with pytest.raises(ConfigError, match="mode 600"):
        load_key(tmp_path)
    path.unlink()
    path.symlink_to(tmp_path / "missing")
    with pytest.raises(ConfigError, match="mode 600"):
        load_key(tmp_path)


@pytest.mark.parametrize("content", ["", "short", "a1%2B" * 20])
def test_malformed_key_is_refused_without_showing_it(tmp_path, content):
    path = tmp_path / KEY_FILE
    path.write_text(content)
    path.chmod(0o600)
    with pytest.raises(ConfigError) as caught:
        load_key(tmp_path)
    assert not content or content not in str(caught.value)
