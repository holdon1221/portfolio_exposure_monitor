import asyncio
import json
import zlib
from datetime import timedelta

import pytest

from portfolio_monitor.adapters.common import AuthError, ParseError, ProviderError, RateLimitError
from portfolio_monitor.classification.krx import load_krx_mapping
from portfolio_monitor.classification.ksic import DISAGREES, ksic_paths, ksic_rows, load_ksic_mapping
from portfolio_monitor.classification.resolver import equity_row
from portfolio_monitor.classification.taxonomy import TaxonomyError, load_taxonomy
from portfolio_monitor.models import InstrumentKey as K
from portfolio_monitor.storage import repo
from test_krx import A, LATER, NOW, PREFERRED, Harness, levels, upname

TAX = load_taxonomy()
MAPPING = load_ksic_mapping(TAX)
KRX = load_krx_mapping(TAX)
CHEMICALS = ("Materials", "Materials", "Chemicals")
SEMIS = ("Information Technology", "Semiconductors & Equipment")


def decide(code, toss=None, candidates=(), listed=None, krx=None):
    rows = {A: equity_row(TAX, toss, "toss", NOW, 1, {})} if toss else {}
    filled = {A: equity_row(TAX, krx, "krx_industry", NOW, 1, {})} if krx else {}
    found, refused = ksic_rows(TAX, rows, {A: set(candidates)} if candidates else {}, filled,
                               {A: KRX[listed]} if listed else {}, {A: (code, "00000001")}, MAPPING, NOW)
    return levels(found[A]) if A in found else "refused" if refused else None


@pytest.mark.parametrize("code, expected", [
    ("26110", SEMIS), ("261", SEMIS), ("64992", None), ("71531", None), ("99999", None)])
def test_longest_mapped_prefix_decides_and_holding_companies_have_no_industry(code, expected):
    paths = ksic_paths(MAPPING, code)
    assert (paths[0] if paths else None) == expected


@pytest.mark.parametrize("code, given, expected", [
    ("201", {}, CHEMICALS),
    ("201", {"krx": "Materials"}, CHEMICALS),
    ("201", {"toss": "Steel"}, None),
    ("201", {"toss": "Shipbuilding", "listed": "화학"}, "refused"),
    ("201", {"toss": "Specialty Chemicals", "listed": "금속"}, None),
    ("201", {"toss": "Steel", "listed": "금속"}, None),
    ("201", {"listed": "제약"}, None),
    ("201", {"toss": "Specialty Chemicals"}, None),
    ("212", {"toss": "Health Care"}, ("Health Care", "Pharmaceuticals & Biotechnology")),
    ("192", {"candidates": ("Batteries & Energy Storage", "Specialty Chemicals", "Refining & Marketing"),
             "listed": "화학"}, ("Energy", "Energy", "Oil, Gas & Fuels", "Refining & Marketing")),
    ("264", {"candidates": ("Auto Parts", "Computers & Storage", "Home Appliances & Consumer Electronics")}, None),
    ("204", {}, None),
    ("63120", {"toss": "Movies & Music"}, None),
    ("58221", {"toss": "Medical Devices", "listed": "IT 서비스"}, None),
    ("64992", {"toss": "Refining & Marketing"}, None)])
def test_industry_code_fills_deepens_settles_or_refuses(code, given, expected):
    assert decide(code, **given) == expected


@pytest.mark.parametrize("entry", [
    'target = "Steel"', '[industry.codes]\n24 = "x"', 'target = "Nowhere"\n[industry.codes]\n24 = "x"',
    'target = "Steel"\n[industry.codes]\nabc = "x"', 'target = "Steel"\n[industry.codes]\n24 = ""',
    'sectors = ["Materials"]\n[industry.codes]\n24 = "x"',
    'target = "Steel"\n[industry.codes]\n24 = "x"\n[[industry]]\ntarget = "Steel"\n[industry.codes]\n24 = "x"'])
def test_ksic_mapping_is_validated(tmp_path, entry):
    path = tmp_path / "m.toml"
    path.write_text(f"[[industry]]\n{entry}\n", encoding="utf-8")
    with pytest.raises(TaxonomyError):
        load_ksic_mapping(TAX, path)


class Dart:
    def __init__(self, codes, listed=("900010", "900020")):
        self.codes, self.listed, self.calls, self.error = codes, {s: f"corp{s}" for s in listed}, [], None
        self.broken = {}

    async def corp_codes(self):
        self.calls.append("corp_codes")
        if self.error:
            raise self.error
        return dict(self.listed)

    async def industry(self, corp, symbol):
        self.calls.append(symbol)
        if error := self.error or self.broken.get(symbol):
            raise error
        return self.codes.get(symbol) if corp == self.listed.get(symbol) else None


class DartHarness(Harness):
    def __init__(self, tmp_path, dart, industries=None):
        self.dart = dart
        super().__init__(tmp_path, industries or upname(k900010="전기/전자", k900015="전기/전자"))

    def start(self, tmp_path, industries):
        c = super().start(tmp_path, industries)
        c.dart = self.dart
        return c

    def tick(self, **later):
        self.now += timedelta(**later)

        async def run():
            for _ in range(3):
                await self.collector.refresh_market()
                for task in (self.collector.sectors_task, self.collector.dart_task):
                    if task is not None and not task.done():
                        await task
        asyncio.run(run())

    def source(self, key):
        rows = repo.classifications_at(self.conn, self.now, self.now)
        return rows.get((key.kind, key.venue, key.symbol), {}).get("source")


def test_industry_codes_are_asked_weekly_for_common_shares_only_and_survive_a_restart(tmp_path):
    dart = Dart({"900020": "20119"})
    h = DartHarness(tmp_path, dart)
    h.hold(A, PREFERRED, LATER)
    h.tick()
    assert dart.calls == ["corp_codes", "900010", "900020"]
    h.tick(minutes=1)
    h.tick(days=6)
    assert dart.calls == ["corp_codes", "900010", "900020"]
    h.tick(days=1, hours=1)
    assert dart.calls.count("900020") == 2
    dart.calls.clear()
    h.start(tmp_path, upname(k900010="전기/전자"))
    dart.error = ProviderError("opendart_limit")
    before = h.classify(LATER)
    h.tick(minutes=5)
    assert h.classify(LATER) == before and "classification:opendart" in h.alerts()


def test_an_outage_keeps_the_class_and_is_retried_hourly(tmp_path):
    dart = Dart({"900010": "26110"})
    dart.error = ProviderError("opendart_unavailable")
    h = DartHarness(tmp_path, dart)
    h.hold(A)
    h.tick()
    assert h.classify(A) is not None and "classification:opendart" in h.alerts()
    asked = len(dart.calls)
    h.tick(minutes=30)
    assert len(dart.calls) == asked
    dart.error = None
    h.tick(minutes=31)
    assert "900010" in dart.calls and "classification:opendart" not in h.alerts()


@pytest.mark.parametrize("error", [ParseError("corp_codes_short"), zlib.error("bad"), RuntimeError("encrypted"),
                                   RecursionError(), TypeError("unhashable")])
def test_any_failure_stops_the_round_for_an_hour(tmp_path, error):
    dart = Dart({})
    dart.error = error
    h = DartHarness(tmp_path, dart)
    h.hold(A, LATER)
    for _ in range(3):
        h.tick(minutes=1)
    assert dart.calls == ["corp_codes"] and "classification:opendart" in h.alerts()


def test_one_failing_company_does_not_hold_back_the_others(tmp_path):
    dart = Dart({"900020": "20119"})
    dart.broken = {"900010": ProviderError("opendart_100")}
    h = DartHarness(tmp_path, dart)
    h.hold(A, LATER)
    h.tick()
    assert dart.calls == ["corp_codes", "900010", "900020"]
    h.tick(minutes=30)
    assert len(dart.calls) == 3 and "classification:opendart" in h.alerts()
    h.tick(minutes=30)
    assert dart.calls[3:] == ["900010"] and "classification:opendart" in h.alerts()
    h.hold(LATER)
    h.tick(minutes=1)
    assert len(dart.calls) == 4 and "classification:opendart" not in h.alerts()


@pytest.mark.parametrize("error", [ProviderError("opendart_800"), RateLimitError("opendart_020"),
                                   AuthError("opendart_901"), ParseError("invalid_json"), RuntimeError()])
@pytest.mark.parametrize("broken", [1, 4])
def test_companies_that_recover_are_asked_although_others_keep_failing(tmp_path, error, broken):
    symbols = [f"9100{n}0" for n in range(1, 7)]
    dart = Dart(dict.fromkeys(symbols, "26110"), symbols)
    h = DartHarness(tmp_path, dart, upname(**{f"k{s}": "전기/전자" for s in symbols}))
    h.hold(*(K("stock", "XKRX", s) for s in symbols))
    dart.broken = dict.fromkeys(symbols, error)
    for _ in range(3):
        h.tick(hours=1)
    assert not h.collector.dart_codes
    dart.broken = dict.fromkeys(symbols[:broken], error)
    for _ in range(broken + 1):
        before = len(dart.calls)
        h.tick(hours=1)
        h.tick(minutes=1)
        assert len(set(dart.calls[before:])) == len(dart.calls[before:])
    assert {k.symbol for k in h.collector.dart_codes} == set(symbols[broken:])
    assert "classification:opendart" in h.alerts()
    dart.broken = {}
    h.tick(hours=1)
    h.tick(hours=1)
    assert len(h.collector.dart_codes) == 6 and "classification:opendart" not in h.alerts()


def test_an_outage_stops_the_round_after_three_failures(tmp_path):
    symbols = [f"9100{n}0" for n in range(1, 7)]
    dart = Dart({}, symbols)
    dart.broken = dict.fromkeys(symbols, ProviderError("opendart_800"))
    h = DartHarness(tmp_path, dart)
    h.hold(*(K("stock", "XKRX", s) for s in symbols))
    for _ in range(30):
        h.tick(minutes=1)
    assert dart.calls == ["corp_codes", *symbols[:3]]
    h.tick(minutes=31)
    assert dart.calls[4:] == symbols[3:]


def test_an_outage_pauses_companies_that_are_due_at_different_times(tmp_path):
    symbols = [f"9100{n}0" for n in range(10)]
    dart = Dart(dict.fromkeys(symbols, "26110"), symbols)
    h = DartHarness(tmp_path, dart)
    for n in range(len(symbols)):
        h.hold(*(K("stock", "XKRX", s) for s in symbols[:n + 1]))
        h.tick(minutes=5)
    dart.error, outage = ProviderError("opendart_800"), len(dart.calls)
    h.tick(days=6, hours=23)
    for _ in range(36):
        h.tick(minutes=10)
    assert 0 < len(dart.calls) - outage <= 3 * 6
    dart.error = None
    for _ in range(12):
        h.tick(minutes=10)
    assert not h.collector.dart_failed and "classification:opendart" not in h.alerts()


def test_one_failing_company_never_pauses_a_new_holding(tmp_path):
    dart = Dart({"900020": "20119"})
    dart.broken = {"900010": ProviderError("opendart_800")}
    h = DartHarness(tmp_path, dart)
    h.hold(A)
    for _ in range(6):
        h.tick(hours=1)
    h.hold(A, LATER)
    h.tick(minutes=1)
    assert dart.calls[-1] == "900020"


def test_code_never_withdraws_a_class_that_only_krx_gives(tmp_path):
    dart = Dart({"900030": "201"}, listed=("900030",))
    h = DartHarness(tmp_path, dart, upname(k900030="제약"))
    h.hold(K("stock", "XKRX", "900030"))
    h.tick()
    assert dart.calls == ["corp_codes", "900030"]
    assert h.source(K("stock", "XKRX", "900030")) == "krx_industry"


def test_refused_class_is_withdrawn_and_returns_when_the_code_changes(tmp_path):
    dart = Dart({"900020": "241"})
    h = DartHarness(tmp_path, dart, upname(k900020="금속"))
    h.hold(LATER)
    h.tick()
    assert h.classify(LATER) is None
    state = json.loads(repo.latest_by_source(h.conn, "toss")[("stock", "XKRX", "900020")]["evidence"])
    assert state["reason"] == DISAGREES
    dart.codes["900020"] = "26110"
    h.tick(days=7, hours=1)
    assert h.classify(LATER).sector == "Information Technology"
    dart.codes.clear()
    h.tick(days=7, hours=1)
    assert h.source(LATER) == "toss"
    assert "ksic" not in json.loads(repo.latest_by_source(h.conn, "opendart")[("stock", "XKRX", "900020")]["evidence"])
