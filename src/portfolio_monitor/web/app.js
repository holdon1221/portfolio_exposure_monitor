"use strict";

const state = { view: "overview", latest: null, currency: "KRW", timer: null, charts: {} };
const $ = (id) => document.getElementById(id);

function el(tag, attrs = {}, ...children) {
  const node = document.createElement(tag);
  for (const [k, v] of Object.entries(attrs)) {
    if (k === "class") node.className = v;
    else if (k === "onclick") node.addEventListener("click", v);
    else node.setAttribute(k, v);
  }
  for (const child of children) node.append(child instanceof Node ? child : document.createTextNode(String(child ?? "")));
  return node;
}

async function api(path) {
  const response = await fetch(path, { credentials: "same-origin", cache: "no-store" });
  if (response.status === 401) {
    showLogin();
    throw new Error("login required");
  }
  if (!response.ok) throw new Error(`${response.status}`);
  return response.json();
}

function money(value, rate) {
  if (value === null || value === undefined) return "—";
  let n = Number(value);
  if (state.currency === "USD") {
    if (!rate) return "USD 환율 없음";
    n = n / Number(rate);
  }
  const digits = state.currency === "USD" ? 2 : 0;
  return `${state.currency} ${n.toLocaleString("ko-KR", { maximumFractionDigits: digits })}`;
}

const pct = (v) => (v === null || v === undefined ? "정의되지 않음" : `${Number(v).toFixed(2)}%`);
const badge = (text) => el("span", { class: `badge ${text}` }, text);

function banners(latest, offline) {
  const box = $("banners");
  box.replaceChildren();
  if (offline) box.append(el("div", { class: "banner bad" }, "오프라인: 마지막으로 받은 값을 표시 중이며 최신이 아닙니다."));
  if (!latest) return;
  if (latest.completeness === "partial") {
    box.append(el("div", { class: "banner warn" },
      `부분 NAV (${latest.quality}): 전체 자산으로 해석하지 마세요.`));
  }
  if (latest.missing_accounts.length) {
    box.append(el("div", { class: "banner bad" }, `누락/불확정 계좌 ${latest.missing_accounts.length}개 — 0으로 처리하지 않았습니다.`));
  }
  if (latest.stale_sources.length) {
    box.append(el("div", { class: "banner info" }, `오래된 데이터 ${latest.stale_sources.length}건`));
  }
}

function chart(id) {
  if (!window.echarts) return null;
  if (!state.charts[id]) state.charts[id] = echarts.init($(id), "dark");
  return state.charts[id];
}

async function overview() {
  const latest = await api("/v1/portfolio/latest");
  state.latest = latest;
  const t = latest.totals;
  const rate = t.usd_krw;
  const card = (label, value, extra = "") => el("div", { class: "card" }, el("div", { class: "label" }, label),
    el("div", { class: "value" }, value), el("div", { class: "muted" }, extra));
  $("overview").replaceChildren(
    el("div", { class: "cards" },
      card("NAV", money(t.nav_krw, rate), latest.completeness === "partial" ? "부분 합계" : ""),
      card("현금", money(t.cash, rate)),
      card("스테이블코인", money(t.stablecoins, rate)),
      card("Gross", money(t.gross, rate), pct(latest.totals_pct.gross)),
      card("Net", money(t.net, rate), pct(latest.totals_pct.net)),
      card("분류 커버리지", latest.coverage.ratio === null ? "—" : pct(Number(latest.coverage.ratio) * 100),
        `미확인 ${money(latest.coverage.unknown_abs, rate)}`)),
    el("p", {}, "품질 ", badge(latest.quality), " ", badge(latest.completeness), " 기준 ", latest.as_of,
      " (계산 ", latest.retrieved_at, ", rev ", latest.revision, ")"),
    el("div", { id: "nav-chart", class: "chart" }));
  const end = new Date();
  const start = new Date(end.getTime() - 86400000);
  const hist = await api(`/v1/portfolio/history?from=${start.toISOString()}&to=${end.toISOString()}&resolution=5m`);
  drawNav("nav-chart", hist);
  return latest;
}

function drawNav(id, hist) {
  const c = chart(id);
  if (!c) return;
  const conv = (p) => {
    if (p.nav_krw === null) return null;
    if (state.currency === "USD") return p.usd_krw ? Number(p.nav_krw) / Number(p.usd_krw) : null;
    return Number(p.nav_krw);
  };
  c.setOption({
    tooltip: { trigger: "axis" }, xAxis: { type: "time" }, yAxis: { type: "value", scale: true },
    series: [
      { name: "NAV", type: "line", showSymbol: false, data: hist.points.map((p) => [p.as_of, conv(p)]),
        markArea: { data: hist.gaps.map((g) => [{ xAxis: g.from_minute }, { xAxis: g.to_minute }]) } },
      { name: "부분 NAV", type: "scatter", symbolSize: 4,
        data: hist.points.filter((p) => p.completeness === "partial").map((p) => [p.as_of, conv(p)]) },
    ],
  }, true);
}

async function exposure() {
  const params = new URLSearchParams({ level: $("level").value, measure: $("measure").value, account: $("account").value });
  if ($("at").value) params.set("at", new Date($("at").value).toISOString());
  const data = await api(`/v1/exposures?${params}`);
  const rate = state.latest?.totals?.usd_krw;
  const rows = data.buckets;
  const c = chart("exposure-chart");
  if (c) {
    c.setOption({ tooltip: {}, grid: { left: 140 }, xAxis: { type: "value" },
      yAxis: { type: "category", inverse: true, data: rows.slice(0, 20).map((r) => r.label) },
      series: [{ type: "bar", data: rows.slice(0, 20).map((r) => Number(r.value)) }] }, true);
  }
  const table = el("table", {}, el("tr", {}, el("th", {}, "항목"), el("th", {}, "Long"), el("th", {}, "Short"),
    el("th", {}, "Net"), el("th", {}, "Gross"), el("th", {}, "% NAV"), el("th", {}, "품질")));
  for (const r of rows) {
    table.append(el("tr", {}, el("td", {}, r.label), el("td", {}, money(r.long, rate)), el("td", {}, money(r.short, rate)),
      el("td", {}, money(r.net, rate)), el("td", {}, money(r.gross, rate)), el("td", {}, pct(r[`${data.measure}_pct`])),
      el("td", {}, badge(r.quality))));
  }
  const note = data.status === "missing" ? "이 계좌는 현재 누락 상태입니다." : `기준 ${data.as_of} · ${data.completeness}`;
  $("exposure-table").replaceChildren(el("p", { class: "muted" }, note), table);
}

async function accounts() {
  const data = await api("/v1/accounts");
  const list = el("table", {}, el("tr", {}, el("th", {}, "계좌"), el("th", {}, "상태"), el("th", {}, "NAV 품질"),
    el("th", {}, "마지막 성공"), el("th", {}, "마지막 시도")));
  const select = $("account");
  const current = select.value;
  select.replaceChildren(el("option", { value: "*" }, "전체 계좌"));
  for (const a of data.accounts) {
    select.append(el("option", { value: a.account_id }, a.label));
    const s = a.state || {};
    list.append(el("tr", { class: "row-button", onclick: () => positions(a) },
      el("td", {}, `${a.label} (${a.provider})`), el("td", {}, badge(s.status || "missing")),
      el("td", {}, badge(s.nav_quality || "—")), el("td", {}, a.last_success || "—"),
      el("td", {}, a.last_attempt ? `${a.last_attempt.status} ${a.last_attempt.error_code || ""}` : "—")));
  }
  select.value = current;
  $("accounts").replaceChildren(list, el("div", { id: "positions" }));
}

async function positions(account) {
  const data = await api(`/v1/accounts/${account.account_id}/positions`);
  const table = el("table", {}, el("tr", {}, el("th", {}, "종목"), el("th", {}, "수량"), el("th", {}, "가격"),
    el("th", {}, "평가액")));
  for (const p of data.positions) {
    table.append(el("tr", {}, el("td", {}, p.symbol), el("td", {}, p.quantity), el("td", {}, `${p.price ?? "—"} ${p.currency ?? ""}`),
      el("td", {}, p.market_value ?? "—")));
  }
  $("positions").replaceChildren(el("h3", {}, account.label), el("p", { class: "muted" },
    `포지션 기준 ${data.positions_as_of} · NAV ${data.nav_quality} · 현금 ${JSON.stringify(data.cash)} (${data.cash_quality})`), table);
}

async function etf() {
  const data = await api("/v1/etfs");
  if (!data.etfs.length) {
    $("etf").replaceChildren(el("p", {}, "등록된 ETF 구성 데이터가 없습니다. 보유 ETF는 구성 확보 전까지 Unknown data로 표시됩니다."));
    return;
  }
  const list = el("table", {}, el("tr", {}, el("th", {}, "ETF"), el("th", {}, "출처"), el("th", {}, "레버리지")));
  for (const e of data.etfs) {
    list.append(el("tr", { class: "row-button", onclick: () => holdings(e) }, el("td", {}, e.symbol),
      el("td", {}, e.source_kind || "—"), el("td", {}, e.leverage || "—")));
  }
  $("etf").replaceChildren(list, el("div", { id: "holdings" }));
}

async function holdings(e) {
  const data = await api(`/v1/etfs/${e.instrument_id}/holdings`);
  const v = data.version;
  const table = el("table", {}, el("tr", {}, el("th", {}, "구성"), el("th", {}, "종류"), el("th", {}, "비중"),
    el("th", {}, "수량")));
  for (const h of data.holdings) {
    table.append(el("tr", {}, el("td", {}, h.raw_name || h.component_key), el("td", {}, h.kind), el("td", {}, h.weight ?? "—"),
      el("td", {}, h.quantity ?? "—")));
  }
  $("holdings").replaceChildren(el("p", { class: "muted" },
    `${v.source_kind} · 기준일 ${v.as_of_date} · 적용 ${v.effective_at} (${v.effective_basis}) · 확보 ${v.retrieved_at} · 커버리지 ${v.coverage ?? "—"}`),
    table);
}

async function history() {
  const days = Number($("range").value);
  const end = new Date();
  const start = new Date(end.getTime() - days * 86400000);
  const resolution = days <= 1 ? "1m" : days <= 7 ? "15m" : days <= 30 ? "1h" : "1d";
  const hist = await api(`/v1/portfolio/history?from=${start.toISOString()}&to=${end.toISOString()}&resolution=${resolution}`);
  drawNav("history-chart", hist);
  $("history-notes").replaceChildren(
    el("p", { class: "muted" }, `공백 구간 ${hist.gaps.length}개 · 부분 NAV 점 ${hist.points.filter((p) => p.completeness === "partial").length}개`),
    el("p", { class: "muted" }, "현금흐름 조정 수익률/MDD: 모든 계좌의 입출금 데이터가 완전하지 않아 표시하지 않습니다."));
}

const views = { overview, exposure, accounts, etf, history };

async function refresh() {
  try {
    if (state.view !== "overview") state.latest = await api("/v1/portfolio/latest");
    await views[state.view]();
    banners(state.latest, false);
  } catch (error) {
    if (error.message !== "login required") banners(state.latest, true);
  }
}

function schedule() {
  clearInterval(state.timer);
  state.timer = document.visibilityState === "visible" ? setInterval(refresh, 10000) : null;
}

function showLogin() {
  $("app").hidden = true;
  $("login").hidden = false;
  clearInterval(state.timer);
}

async function start() {
  $("login").hidden = true;
  $("app").hidden = false;
  await refresh();
  schedule();
}

$("login").addEventListener("submit", async (event) => {
  event.preventDefault();
  const response = await fetch("/v1/login", { method: "POST", credentials: "same-origin",
    headers: { "Content-Type": "application/json" }, body: JSON.stringify({ password: $("password").value }) });
  $("password").value = "";
  if (response.ok) start();
  else $("login-error").textContent = response.status === 429 ? "시도 횟수 초과" : "로그인 실패";
});
$("logout").addEventListener("click", async () => {
  await fetch("/v1/logout", { method: "POST", credentials: "same-origin" });
  state.latest = null;
  showLogin();
});
for (const button of document.querySelectorAll("nav button")) {
  button.addEventListener("click", () => {
    state.view = button.dataset.view;
    for (const b of document.querySelectorAll("nav button")) b.classList.toggle("active", b === button);
    for (const section of document.querySelectorAll(".view")) section.hidden = section.id !== state.view;
    refresh();
  });
}
for (const id of ["level", "measure", "account", "at", "range"]) $(id).addEventListener("change", refresh);
$("currency").addEventListener("change", () => { state.currency = $("currency").value; refresh(); });
document.addEventListener("visibilitychange", () => { schedule(); if (document.visibilityState === "visible") refresh(); });
window.addEventListener("online", refresh);
window.addEventListener("offline", () => banners(state.latest, true));
window.addEventListener("resize", () => Object.values(state.charts).forEach((c) => c.resize()));
if ("serviceWorker" in navigator) navigator.serviceWorker.register("/sw.js");
start();
