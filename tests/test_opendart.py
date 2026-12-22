import asyncio
import io
import logging
import zipfile

import httpx
import pytest

from portfolio_monitor.adapters.common import AuthError, ParseError, ProviderError, RateLimitError
from portfolio_monitor.config import ConfigError
from portfolio_monitor.market import opendart
from portfolio_monitor.market.opendart import OpenDartClient, load_key, parse_corp_codes

KEY = "a1" * 20


def archive(xml: str, names=("CORPCODE.xml",)) -> bytes:
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as z:
        for name in names:
            z.writestr(name, xml)
    return out.getvalue()


def corp_xml(*rows, filler=1000) -> str:
    rows = [*rows, *((f"{n:06d}", f"{n:08d}") for n in range(filler))]
    return "<result>" + "".join(f"<list><corp_code>{c}</corp_code><corp_name>X</corp_name><stock_code>{s}</stock_code>"
                                "<modify_date>20260101</modify_date></list>" for s, c in rows) + "</result>"


def client(handler):
    return OpenDartClient(KEY, transport=httpx.MockTransport(handler))


def company(**fields):
    body = {"status": "000", "corp_code": "00000001", "stock_code": "900010", "induty_code": "21210"} | fields
    return lambda request: httpx.Response(200, json=body)


@pytest.fixture(autouse=True)
def fast(monkeypatch):
    monkeypatch.setattr(opendart, "MIN_INTERVAL", 0)


def test_key_file_is_read_only_when_private(tmp_path):
    path = tmp_path / "key"
    path.write_text(KEY + "\n")
    path.chmod(0o600)
    assert load_key({"app": {}}) is None
    assert load_key({"opendart": {"api_key_file": str(path)}}) == KEY
    path.chmod(0o640)
    with pytest.raises(ConfigError, match="mode 600"):
        load_key({"opendart": {"api_key_file": str(path)}})
    link = tmp_path / "link"
    link.symlink_to(path)
    for bad in (str(link), str(tmp_path), "~no-such-user-here/key", "a\0b", KEY):
        with pytest.raises(ConfigError, match="mode 600") as caught:
            load_key({"opendart": {"api_key_file": bad}})
        assert bad not in str(caught.value)


@pytest.mark.parametrize("content", ["", "short", KEY + "x", KEY[:-1] + "&"])
def test_malformed_key_is_refused_without_showing_it(tmp_path, content):
    path = tmp_path / "key"
    path.write_text(content)
    path.chmod(0o600)
    with pytest.raises(ConfigError) as caught:
        load_key({"opendart": {"api_key_file": str(path)}})
    assert not content or content not in str(caught.value)


@pytest.mark.parametrize("section", [{}, "text", {"api_key_file": 5}])
def test_section_without_a_key_file_is_refused(section):
    with pytest.raises(ConfigError):
        load_key({"opendart": section})


def test_corp_codes_keep_only_unambiguous_listed_companies():
    found = parse_corp_codes(archive(corp_xml(("90001K", "00900001"), (" ", "00900002"), ("900020", "00900003"),
                                              ("900020", "00900004"), ("900030", "bad"))))
    assert found["90001K"] == "00900001" and len(found) == 1001


@pytest.mark.parametrize("body, error, code", [
    (b"<result><status>020</status><message>limit</message></result>", RateLimitError, "opendart_020"),
    (b"<result><status>010</status><message>key</message></result>", AuthError, "opendart_010"),
    (b"<result><status>800</status><message>down</message></result>", ProviderError, "opendart_800"),
    (b"<html>", ParseError, "corp_codes_shape"),
    (b"PK broken", ParseError, "corp_codes_shape"),
    (archive(corp_xml(filler=1)), ParseError, "corp_codes_short"),
    (archive(corp_xml(), ("a.xml", "b.xml")), ParseError, "corp_codes_shape"),
    (archive('<!DOCTYPE r [<!ENTITY a "b">]><result/>'), ParseError, "corp_codes_shape"),
])
def test_bad_corp_code_files_are_refused(body, error, code):
    with pytest.raises(error) as caught:
        parse_corp_codes(body)
    assert caught.value.code == code


def test_corp_code_download_is_one_authenticated_request():
    calls = []

    def handler(request):
        calls.append(request)
        return httpx.Response(200, content=archive(corp_xml(("900010", "00900001"))))
    assert asyncio.run(client(handler).corp_codes())["900010"] == "00900001"
    assert [(r.url.host, r.url.path, dict(r.url.params)) for r in calls] == [
        ("opendart.fss.or.kr", "/api/corpCode.xml", {"crtfc_key": KEY})]


@pytest.mark.parametrize("fields, expected", [
    ({}, "21210"), ({"induty_code": "264"}, "264"), ({"induty_code": ""}, None), ({"induty_code": None}, None),
    ({"induty_code": "C26"}, None), ({"stock_code": "900020"}, None), ({"corp_code": "00000002"}, None),
    ({"status": "013"}, None),
])
def test_company_industry_must_belong_to_the_stock(fields, expected):
    assert asyncio.run(client(company(**fields)).industry("00000001", "900010")) == expected


@pytest.mark.parametrize("status, error", [("020", RateLimitError), ("011", AuthError), ("901", AuthError),
                                           ("800", ProviderError), ("weird", ProviderError), (None, ProviderError)])
def test_company_errors_carry_only_a_code(status, error):
    with pytest.raises(error) as caught:
        asyncio.run(client(company(status=status, message=KEY)).industry("00000001", "900010"))
    assert KEY not in str(caught.value)


def test_key_never_reaches_logs_or_errors(caplog):
    caplog.set_level(logging.DEBUG)

    def broken(request):
        raise httpx.ConnectError(f"cannot reach {request.url}")
    with pytest.raises(ProviderError) as caught:
        asyncio.run(client(broken).industry("00000001", "900010"))
    assert caught.value.code == "transport_ConnectError" and caught.value.__suppress_context__
    asyncio.run(client(company()).industry("00000001", "900010"))
    assert "company.json" in caplog.text and "[redacted]" in caplog.text
    assert KEY not in caplog.text + str(caught.value)


def test_client_refuses_other_paths():
    with pytest.raises(PermissionError):
        asyncio.run(client(company()).http.request("GET", "/api/list.json"))
