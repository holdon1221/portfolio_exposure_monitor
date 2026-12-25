import json
import random
import shutil
import subprocess
from datetime import datetime, timedelta, timezone
from decimal import Decimal as D
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

import portfolio_monitor.api as api
from portfolio_monitor.auth import hash_password
from portfolio_monitor.models import iso
from portfolio_monitor.storage.db import connect, migrate

WEB = Path(__file__).resolve().parents[1] / "src/portfolio_monitor/web"
START = datetime(2026, 11, 2, tzinfo=timezone.utc)
NOW = datetime(2026, 12, 2, 0, 1, 30, tzinfo=timezone.utc)
COLUMNS = ("bucket", "span_minutes", "open", "high", "low", "close", "first_at", "last_at", "samples", "quality", "usd_krw")


def store(conn, at, value, rate="1400", quality="exact"):
    v = str(value)
    conn.execute(f"INSERT OR REPLACE INTO nav_history ({', '.join(COLUMNS)}) VALUES ({', '.join('?' * len(COLUMNS))})",
                 (iso(at), 1, v, v, v, v, iso(at), iso(at), 1, quality, rate))


@pytest.fixture
def chart(tmp_path, monkeypatch):
    path = tmp_path / "m.db"
    conn = connect(path)
    migrate(conn)
    monkeypatch.setattr(api, "utc_now", lambda: NOW)
    client = TestClient(api.create_app(path, hash_password("long enough password"), "k" * 48),
                        base_url="https://testserver", client=("127.0.0.1", 1))
    client.post("/v1/login", json={"password": "long enough password"})

    def ask(start, end, interval):
        return client.get("/v1/portfolio/ohlc", params={"from": iso(start), "to": iso(end), "interval": interval})

    yield conn, ask
    conn.close()


def test_three_minute_candles_come_from_the_recorded_minutes(chart):
    conn, ask = chart
    for minute, value, rate, quality in ((0, 100, "1000", "exact"), (1, 130, "2000", "proxy"), (2, 90, "1000", "exact"),
                                         (4, 110, None, "exact"), (9, 120, "1000", "stale")):
        store(conn, START + timedelta(minutes=minute), value * 1000, rate, quality)
    body = ask(START, START + timedelta(minutes=12), "3m").json()
    first, second, last = body["bars"]
    assert [b["start"][11:16] for b in body["bars"]] == ["00:00", "00:03", "00:09"]
    assert [D(first[k]) for k in ("open", "high", "low", "close")] == [100000, 130000, 90000, 90000]
    assert (first["samples"], first["quality"], first["end"][11:16], first["closed"]) == (3, "proxy", "00:03", True)
    assert [D(first["usd"][k]) for k in ("open", "high", "low", "close")] == [100, 100, 65, 90]
    assert second["samples"] == 1 and second["usd"] is None and second["first_at"][11:16] == "00:04"
    assert last["quality"] == "stale"


def test_an_unfinished_candle_is_open_and_a_late_revision_replaces_its_minute(chart):
    conn, ask = chart
    now = NOW.replace(second=0)
    store(conn, now - timedelta(minutes=1), 100)
    body = ask(now - timedelta(minutes=10), now, "3m").json()
    assert [b["closed"] for b in body["bars"]] == [False]
    store(conn, now - timedelta(minutes=5), 100)
    before = ask(now - timedelta(minutes=10), now, "3m").json()["bars"][0]
    store(conn, now - timedelta(minutes=5), 250)
    after = ask(now - timedelta(minutes=10), now, "3m").json()["bars"][0]
    assert before["closed"] and before["start"] == after["start"] and (D(before["close"]), D(after["close"])) == (100, 250)


def test_ten_thousand_candles_in_one_answer_and_one_more_is_refused(chart):
    conn, ask = chart
    rng = random.Random(1)
    minutes = [START + timedelta(minutes=n) for n in range(30000)]
    values = [1_000_000 + rng.randrange(1000) for _ in minutes]
    conn.executemany(f"INSERT INTO nav_history ({', '.join(COLUMNS)}) VALUES ({', '.join('?' * len(COLUMNS))})",
                     [(iso(m), 1, *[str(v)] * 4, iso(m), iso(m), 1, "exact", "1400") for m, v in zip(minutes, values)])
    end = START + timedelta(minutes=30000)
    bars = ask(START, end, "3m").json()["bars"]
    assert len(bars) == 10000 == len({b["start"] for b in bars})
    for n in (0, 4999, 9999):
        own = values[n * 3:n * 3 + 3]
        assert [D(bars[n][k]) for k in ("open", "high", "low", "close")] == [own[0], max(own), min(own), own[2]]
    refused = ask(START, end + timedelta(minutes=1), "3m")
    assert refused.status_code == 400 and "10000" in refused.json()["detail"]
    assert len(ask(START, START + timedelta(minutes=10000), "1m").json()["bars"]) == 10000
    middle = START + timedelta(minutes=12345)
    assert ask(START, middle, "3m").json()["bars"] + ask(middle, end, "3m").json()["bars"] == bars


def node(names, expression):
    source = "".join((WEB / name).read_text() for name in names)
    script = "const pref = () => 'USD'; globalThis.window = globalThis; globalThis.document = {};\n" + source \
        + f"\nconsole.log(JSON.stringify({expression}));"
    return json.loads(subprocess.run(["node", "-e", script], check=True, capture_output=True, text=True).stdout)


needs_node = pytest.mark.skipif(shutil.which("node") is None, reason="node not installed")


@needs_node
def test_the_page_uses_the_server_bar_boundaries():
    from portfolio_monitor.ohlc import INTERVALS, bucket_end, bucket_start

    moments = [datetime(2026, 12, 2, 5, 7, 30, tzinfo=timezone.utc), datetime(2026, 11, 29, 23, 59, tzinfo=timezone.utc),
               datetime(2024, 2, 29, 12, tzinfo=timezone.utc), datetime(2027, 1, 1, tzinfo=timezone.utc)]
    cases = [[int(m.timestamp() * 1000), i] for m in moments for i in INTERVALS if i != "1m"]
    out = node(["history.js"], f"{json.dumps(cases)}.map(([ms, i]) => [barStart(ms, i), barNext(barStart(ms, i), i)])")
    expected = [[int(t.timestamp() * 1000) for t in (bucket_start(m, i), bucket_end(bucket_start(m, i), i))]
                for m in moments for i in INTERVALS if i != "1m"]
    assert out == expected


@needs_node
def test_missing_candles_stay_empty_slots_and_the_oldest_candles_leave_first():
    at = "Date.UTC(2026, 11, 1)"
    bar = lambda n, usd="null": f"{{start: new Date({at} + {n} * 180000).toISOString(), close: '{n}', usd: {usd}}}"
    segments = (f"[{{from: {at}, to: {at} + 540000, earliest: null, bars: [{bar(0, '{close: 7}')}, {bar(2)}]}},"
                f"{{from: {at} + 540000, to: {at} + 900000, bars: [{bar(4, '{close: 9}')}]}}]")
    assert node(["history.js"], f"slotsOf({segments}, '3m', 'KRW').map(s => s.bar && s.bar.close)") == ["0", None, "2", None, "4"]
    assert node(["history.js"], f"slotsOf({segments}, '3m', 'USD').map(s => s.bar && s.bar.close)") == [7, None, None, None, 9]
    many = "[4000, 4000, 4000].map((n, i) => ({ id: i, bars: Array(n) }))"
    assert node(["history.js"], f"[trimmed({many}, 'oldest').map(s => s.id), trimmed({many}, 'newest').map(s => s.id)]") \
        == [[1, 2], [0, 1]]


@needs_node
def test_overview_risk_metrics_name_the_largest_positive_share_and_every_gap():
    source = (WEB / "risk.js").read_text()
    row = {"symbol": "A", "contract": False, "kind": "stock", "capital_pct": 20.0, "exposure_pct": 20.0}
    parts = [{**row, "risk_pct": 30.0}, {**row, "symbol": "HEDGE", "risk_pct": -90.0},
             {**row, "symbol": "SWAP", "contract": True, "capital_pct": None, "exposure_pct": 45.0, "risk_pct": 160.0},
             {**row, "symbol": "NEW", "risk_pct": None}]
    whole = {"portfolio": {"volatility_pct": 12.0, "reason": None, "coverage": {"complete": False, "modeled_pct": 100.0},
                           "components": parts}, "market": {"relative_volatility": 0.8, "volatility_pct": 15.0, "reason": None}}
    none = {"portfolio": {"volatility_pct": None, "reason": "incomplete_nav", "coverage": None, "components": []},
            "market": {"relative_volatility": None, "volatility_pct": None, "reason": "incomplete_nav"}}
    hedged = {**whole, "portfolio": {**whole["portfolio"], "components": [parts[1], parts[3]]}}
    script = source + f"\nconst el = () => null; console.log(JSON.stringify({json.dumps([whole, none, hedged, {'portfolio': None}])}.map(riskFigures)));"
    out = subprocess.run(["node", "-e", script], capture_output=True, text=True)
    assert out.returncode == 0, out.stderr
    (ratio, leader), missing, (_, hedge), empty = json.loads(out.stdout)
    assert ratio["value"].startswith("0.80") and ratio["partial"] and leader["value"].startswith("160.0") and leader["partial"]
    assert "SWAP" in leader["note"] and "명목 노출" in leader["note"] and "45.0%" in leader["note"]
    assert all("value" not in f and f["none"] for f in (*missing, hedge, *empty))


@needs_node
def test_a_failed_selection_change_keeps_no_old_candles_and_is_loaded_again():
    script = """
globalThis.window = globalThis;
globalThis.document = { documentElement: { dataset: { theme: "dark" } } };
const nodes = { interval: { value: "5m" } };
const $ = (id) => nodes[id] ??= { replaceChildren() {} };
const el = () => ({});
const chosen = () => "1";
class AuthError extends Error {}
const state = { currency: "KRW", replay: false };
let failAt = 0;
let calls = 0;
const asked = [];
const api = async (path) => {
  const q = new URL(path, "http://x").searchParams;
  asked.push(q.get("interval"));
  calls += 1;
  if (calls === failAt) throw new Error("timeout");
  return { bars: [{ start: q.get("from"), close: "1" }], gaps: [], earliest: "2020-01-01T00:00:00Z", excluded_minutes: 0 };
};
""" + (WEB / "history.js").read_text() + """
(async () => {
  await assetHistory();
  const first = past.segments.length;
  nodes.interval.value = "3m";
  failAt = calls + 1;
  const failed = await assetHistory().then(() => false, () => true);
  const left = past.segments.length;
  state.replay = true;
  state.currency = "USD";
  await assetHistory();
  state.replay = false;
  asked.length = 0;
  await assetHistory();
  const again = past.segments.length;
  nodes.interval.value = "5m";
  past.key = null;
  await assetHistory();
  past.oldest -= 30 * 86400000;
  past.filled = false;
  await assetHistory();
  console.log(JSON.stringify([first > 0, failed, left, again > 0, asked[0], past.filled, past.segments[0].from <= past.oldest]));
})();"""
    out = subprocess.run(["node", "-e", script], capture_output=True, text=True, timeout=10)
    assert out.returncode == 0, out.stderr
    assert json.loads(out.stdout) == [True, True, 0, True, "3m", True, True]
