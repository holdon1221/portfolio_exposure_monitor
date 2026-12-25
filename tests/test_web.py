import json
import re
import shutil
import subprocess
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from portfolio_monitor.api import create_app
from portfolio_monitor.auth import hash_password
from portfolio_monitor.storage.db import connect, migrate

WEB = Path(__file__).resolve().parents[1] / "src/portfolio_monitor/web"


@pytest.fixture
def client(tmp_path):
    db = tmp_path / "m.db"
    migrate(connect(db))
    return TestClient(create_app(db, hash_password("long enough password"), "k" * 48, WEB),
                      base_url="https://testserver", client=("127.0.0.1", 1))


def test_static_files_served_with_security_headers(client):
    for path, kind in (("/", "text/html"), ("/app.js", "javascript"), ("/sw.js", "javascript"),
                       ("/manifest.webmanifest", ""), ("/vendor/echarts.min.js", "javascript"),
                       ("/vendor/lightweight-charts.min.js", "javascript"), ("/prefs.js", "javascript"),
                       ("/history.js", "javascript")):
        r = client.get(path)
        assert r.status_code == 200 and kind in r.headers["content-type"]
        assert r.headers["cache-control"] == "no-cache" and r.headers["etag"]
        csp = r.headers["content-security-policy"]
        assert "script-src 'self'" in csp and "frame-ancestors 'none'" in csp and "unsafe-eval" not in csp


def test_html_has_no_inline_scripts_or_handlers():
    html = (WEB / "index.html").read_text()
    assert not re.search(r"<script(?![^>]*\bsrc=)[^>]*>", html)
    assert not re.search(r"\son[a-z]+=", html)
    assert not re.search(r"https?://", "".join(re.findall(r'<(?:script|link|img)[^>]*(?:src|href)="([^"]*)"', html)))
    css = (WEB / "app.css").read_text()
    assert "http" not in css and "@import" not in css


def test_scripts_load_in_order_and_are_all_cached():
    html, sw = (WEB / "index.html").read_text(), (WEB / "sw.js").read_text()
    scripts = re.findall(r'<script[^>]*src="([^"]+)"', html)
    assert scripts[0] == "/prefs.js" and "<script src=\"/prefs.js\"></script>" in html.split("<body", 1)[0]
    assert html.index("/prefs.js") < html.index("/app.css")
    assets = set(re.findall(r'"([^"]+)"', re.search(r"const ASSETS = \[(.*?)\];", sw, re.S).group(1)))
    assert {*scripts, "/", "/app.css", "/icon.svg"} <= assets
    for asset in assets - {"/"}:
        assert (WEB / asset[1:]).is_file()


def test_manifest_is_valid():
    manifest = json.loads((WEB / "manifest.webmanifest").read_text())
    assert manifest["display"] == "standalone" and manifest["start_url"] == "/" and manifest["icons"]


def test_service_worker_never_caches_api():
    sw = (WEB / "sw.js").read_text()
    assert 'url.pathname.startsWith("/v1/")' in sw
    assets = re.search(r"const ASSETS = \[(.*?)\];", sw, re.S).group(1)
    assert "/v1/" not in assets
    assert 'event.request.method !== "GET"' in sw


def test_app_uses_no_storage_or_innerhtml():
    for name in ("app.js", "history.js", "risk.js", "labels.js"):
        js = (WEB / name).read_text()
        for forbidden in ("localStorage", "sessionStorage", "indexedDB", "innerHTML", "eval(", "new Function"):
            assert forbidden not in js
    js = (WEB / "app.js").read_text()
    assert 'cache: "no-store"' in js and "setInterval(() => refresh({ poll: true }), POLL_MS)" in js
    assert re.search(r"^const POLL_MS = 10_?000;", js, re.M)


@pytest.mark.skipif(shutil.which("node") is None, reason="node not installed")
def test_preferences_default_to_dollars_and_dark_and_keep_a_valid_choice():
    script = """
const nodes = { meta: {}, root: { dataset: {} } };
globalThis.document = { documentElement: nodes.root, querySelector: () => nodes.meta };
let saved = {};
globalThis.localStorage = { getItem: (k) => saved[k] ?? null, setItem: (k, v) => { saved[k] = v; } };
""" + (WEB / "prefs.js").read_text() + """
const out = [nodes.root.dataset.theme, pref("currency")];
savePref("currency", "KRW"); savePref("theme", "light"); applyTheme(pref("theme"));
out.push(pref("currency"), nodes.root.dataset.theme, nodes.meta.content, Object.keys(saved).sort().join());
saved["pem-currency"] = "EUR";
out.push(pref("currency"));
globalThis.localStorage = { getItem() { throw new Error("blocked"); }, setItem() { throw new Error("blocked"); } };
savePref("theme", "light");
out.push(pref("theme"));
console.log(JSON.stringify(out));"""
    out = subprocess.run(["node", "-e", script], check=True, capture_output=True, text=True)
    assert json.loads(out.stdout) == ["dark", "USD", "KRW", "light", "#ffffff", "pem-currency,pem-theme", "USD", "dark"]


def test_index_view_opens_grouped_and_keeps_the_exact_indices():
    html, js = (WEB / "index.html").read_text(), (WEB / "app.js").read_text()
    assert html.index('value="index_group"') < html.index('value="index"')
    assert "r.indices.map(" in js and "money(d[measure], rate)" in js


def test_vendor_license_present():
    assert "Apache License" in (WEB / "vendor/ECHARTS_LICENSE").read_text()
    assert "Apache" in (WEB / "vendor/ECHARTS_NOTICE").read_text()
    assert "Apache License" in (WEB / "vendor/LIGHTWEIGHT_CHARTS_LICENSE").read_text()
    assert "TradingView" in (WEB / "vendor/LIGHTWEIGHT_CHARTS_NOTICE").read_text()
    library = (WEB / "vendor/lightweight-charts.min.js").read_bytes()
    assert b"Lightweight Charts" in library[:300] and b"v5.4.0" in library[:300]
    assert "https://www.tradingview.com/" in (WEB / "index.html").read_text()


@pytest.mark.skipif(shutil.which("node") is None, reason="node not installed")
def test_scripts_parse():
    for name in ("app.js", "history.js", "prefs.js", "risk.js", "sw.js", "labels.js"):
        subprocess.run(["node", "--check", str(WEB / name)], check=True)


@pytest.mark.skipif(shutil.which("node") is None, reason="node not installed")
def test_status_only_auth_responses_cancel_without_waiting():
    script = "const pref = () => null;" + (WEB / "app.js").read_text().split("async function api(", 1)[0] + """
let canceled = 0;
globalThis.fetch = async (path) => path === "/data" ? Response.json({ value: 42 }) :
  new Response(new ReadableStream({
    cancel() {
      canceled += 1;
      return new Promise(() => {});
    }
  }), { status: path === "/v1/login" ? 401 : 200 });
(async () => {
  const login = await timedFetch("/v1/login", {}, 500, null, false);
  const logout = await timedFetch("/v1/logout", {}, 500, null, false);
  const data = await timedFetch("/data", {}, 500);
  console.log(JSON.stringify([login.response.status, logout.response.status, canceled, data.body.value]));
})().catch(error => { console.error(error); process.exitCode = 1; });
"""
    out = subprocess.run(["node", "-e", script], check=True, capture_output=True, text=True, timeout=5)
    assert json.loads(out.stdout) == [401, 200, 2, 42]


def test_korean_labels_cover_taxonomy_and_load_before_app():
    taxonomy = json.loads((WEB.parent / "classification/taxonomy.json").read_text())
    names = set()
    for sector, groups in taxonomy["sectors"].items():
        names.add(sector)
        for group, industries in groups.items():
            names.add(group)
            for industry, subs in industries.items():
                names.update([industry, *subs])
    labels = (WEB / "labels.js").read_text()
    keys = set(re.findall(r'^  "([^"]+)":', labels, re.M))
    assert names <= keys
    assert {"Unknown data", "Stablecoins", "Cryptocurrency", "Cash", "Other", "unspecified"} <= keys
    html = (WEB / "index.html").read_text()
    assert html.index("/labels.js") < html.index("/app.js")
    assert '"/labels.js"' in re.search(r"const ASSETS = \[(.*?)\];", (WEB / "sw.js").read_text(), re.S).group(1)
    for forbidden in ("innerHTML", "eval(", "localStorage"):
        assert forbidden not in labels


@pytest.mark.skipif(shutil.which("node") is None, reason="node not installed")
def test_korean_labels_skip_entities_and_inherited_names():
    script = (WEB / "labels.js").read_text() + """
const out = [ko("Health Care > unspecified"), ko("Cash", "entity"), ko("Example > Equity", "entity"),
             ko("constructor"), ko("toString > Health Care"), ko(null)];
console.log(JSON.stringify(out));"""
    result = subprocess.run(["node", "-e", script], check=True, capture_output=True, text=True)
    assert json.loads(result.stdout) == ["헬스케어 > 세부 미확인", "Cash", "Example > Equity", "constructor",
                                         "toString > 헬스케어", None]
    js = (WEB / "app.js").read_text()
    assert "ko(r.label, level)" in js and "ko(p.key, p.level)" in js


def test_cash_and_leverage_cards_flag_partial_values():
    js = (WEB / "app.js").read_text()
    assert re.search(r'metric\("현금성 자산", amount\(latest.cash_total, 0\),.*partial \? flag\("부분 값"\)', js)
    assert "effective_leverage_complete" in js
    assert '(latest.derivatives || []).some((d) => d.type === "SWAP")' in js


def test_currency_tables_label_the_selected_display_currency():
    js = (WEB / "app.js").read_text()
    assert 'state.currency === "USD" ? "USD 환산" : "원화 환산"' in js and "원화 환산\"]" not in js


def test_unknown_currencies_are_labelled_in_korean():
    script = (WEB / "labels.js").read_text() + """
console.log(JSON.stringify([currencyName("unknown"), currencyName("XCG", false), currencyName("USD"),
                            CURRENCY_KIND_KO.unknown]));"""
    result = subprocess.run(["node", "-e", script], check=True, capture_output=True, text=True)
    assert json.loads(result.stdout) == ["통화 미확인", "XCG · 미확인 통화", "미국 달러 (USD)", "통화 미확인"]


@pytest.mark.skipif(shutil.which("node") is None, reason="node not installed")
@pytest.mark.parametrize("password", [True, False])
def test_password_controls_follow_the_login_mode(password):
    source = (WEB / "app.js").read_text()
    boot = "async function boot(" + source.split("async function boot(", 1)[1].split("\nfunction online(", 1)[0]
    script = boot + f"""
const nodes = {{ logout: {{}}, password: {{}}, submit: {{}} }};
const $ = (id) => id === "login" ? {{ querySelector: () => nodes.submit }} : nodes[id];
const state = {{ probe: 0, reconnects: 0, authenticated: false }};
let shown = null;
const showLogin = (message) => {{ shown = message; }};
const timedFetch = async () => ({{ response: {{ ok: true }}, body: {{ authenticated: false, password: {json.dumps(password)} }} }});
boot("expired").then(() => console.log(JSON.stringify([nodes.logout.hidden, nodes.password.hidden, nodes.submit.hidden, shown])));
"""
    out = json.loads(subprocess.run(["node", "-e", script], check=True, capture_output=True, text=True, timeout=5).stdout)
    assert out[:3] == [not password] * 3
    assert (out[3] == "expired") is password and out[3]


def test_risk_tab_replaces_etf_and_keeps_holdings_under_accounts():
    html = (WEB / "index.html").read_text()
    assert re.findall(r'data-view="(\w+)"', html) == ["overview", "exposure", "accounts", "risk"]
    accounts = html.split('<section id="accounts"', 1)[1].split("</section>", 1)[0]
    assert 'id="etf-list"' in accounts and 'id="holdings"' in accounts
    assert html.index("/labels.js") < html.index("/risk.js") < html.index("/app.js")
    assert '"/risk.js"' in re.search(r"const ASSETS = \[(.*?)\];", (WEB / "sw.js").read_text(), re.S).group(1)
    assert "innerHTML" not in (WEB / "risk.js").read_text()
