"use strict";

const NON_EQUITY = new Set(["Cryptocurrency", "Stablecoins", "Fixed Income", "Commodities", "Other", "Unknown data",
  "Index"]);
const STALE_SNAPSHOT_MS = 3 * 60 * 1000;
const state = {
  authenticated: false, view: "overview", latest: null, currency: "KRW", timer: null, charts: {},
  controller: null, account: null, etf: null, etfOffset: 0, parentClass: null, open: new Set(), period: null, seq: 0,
  events: [], generation: 0, inflight: false,
};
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

class AuthError extends Error {}
class Superseded extends Error {}

async function api(path, guarded = true) {
  const generation = state.generation;
  const response = await fetch(path, { credentials: "same-origin", cache: "no-store", signal: state.controller.signal });
  if (response.status === 401) {
    endSession();
    throw new AuthError("login required");
  }
  if (!response.ok) throw new Error(`${path} ${response.status}`);
  const body = await response.json();
  if (guarded && generation !== state.generation) throw new Superseded(path);
  return body;
}

function money(value, rate, currency = state.currency) {
  if (value === null || value === undefined) return "자료 없음";
  let n = Number(value);
  if (currency === "USD") {
    if (!rate) return "USD 환율 없음";
    n /= Number(rate);
  }
  return `${currency} ${n.toLocaleString("ko-KR", { maximumFractionDigits: currency === "USD" ? 2 : 0 })}`;
}

const pct = (v) => (v === null || v === undefined ? "정의되지 않음" : `${Number(v).toFixed(2)}%`);
const badge = (text) => el("span", { class: `badge ${text}` }, text ?? "—");
const errorBox = (error) => el("p", { class: "error" }, `불러오지 못했습니다: ${error.message}`);
const convert = (value, rate) => (value === null || value === undefined ? null
  : state.currency === "USD" ? (rate ? Number(value) / Number(rate) : null) : Number(value));

function chart(id) {
  if (!window.echarts) return null;
  const node = $(id);
  const existing = state.charts[id];
  if (existing && existing.getDom() === node) {
    existing.resize();
    return existing;
  }
  if (existing) existing.dispose();
  state.charts[id] = echarts.init(node, "dark");
  return state.charts[id];
}

function banners(offline) {
  const box = $("banners");
  box.replaceChildren();
  if (offline) box.append(el("div", { class: "banner bad" }, "오프라인 또는 서버 오류: 마지막으로 받은 값이며 최신이 아닙니다."));
  const latest = state.latest;
  if (!latest) return;
  const age = Date.now() - Date.parse(latest.as_of);
  if (age > STALE_SNAPSHOT_MS) {
    box.append(el("div", { class: "banner bad" }, `마지막 스냅샷이 ${Math.round(age / 60000)}분 전입니다. 수집기를 확인하세요.`));
  }
  if (latest.completeness === "partial") {
    box.append(el("div", { class: "banner warn" }, `NAV 품질 ${latest.quality}: 완전한 전체 자산 값이 아닙니다.`));
  }
  if (latest.missing_accounts.length) {
    box.append(el("div", { class: "banner bad" }, `누락/불확정 계좌 ${latest.missing_accounts.length}개 — 0으로 처리하지 않았습니다.`));
  }
  if (latest.stale_sources.length) box.append(el("div", { class: "banner info" }, `오래된 데이터 ${latest.stale_sources.length}건`));
}

function navSeries(points, gaps) {
  const rows = [];
  const gapStarts = new Set(gaps.map((g) => g.from_minute));
  for (const p of points) {
    if (gapStarts.has(p.as_of)) rows.push([p.as_of, null]);
    rows.push([p.as_of, convert(p.nav_krw, p.usd_krw)]);
  }
  for (const g of gaps) rows.push([g.from_minute, null]);
  rows.sort((a, b) => Date.parse(a[0]) - Date.parse(b[0]));
  return rows;
}

function drawNav(id, hist) {
  const c = chart(id);
  if (!c) return;
  const areas = hist.gaps.map((g) => [{ xAxis: g.from_minute },
    { xAxis: new Date(Date.parse(g.to_minute) + 60000).toISOString() }]);
  c.setOption({
    tooltip: { trigger: "axis" }, xAxis: { type: "time" }, yAxis: { type: "value", scale: true },
    series: [
      { name: "NAV", type: "line", showSymbol: false, connectNulls: false, data: navSeries(hist.points, hist.gaps),
        markArea: { itemStyle: { color: "rgba(239,68,68,0.25)" }, data: areas } },
      { name: "부분 NAV", type: "scatter", symbolSize: 4,
        data: hist.points.filter((p) => p.completeness === "partial").map((p) => [p.as_of, convert(p.nav_krw, p.usd_krw)]) },
    ],
  }, true);
}

function cashDetails(latest, amount, partialNote) {
  const t = latest.totals;
  const box = el("details", { class: "cash" }, el("summary", {}, `구성 · 리스크 제외 ${partialNote}`.trim()),
    el("ul", {}, el("li", {}, el("span", {}, "현금·예수금"), el("span", {}, amount(t.cash))),
      el("li", {}, el("span", {}, "스테이블코인"), el("span", {}, amount(t.stablecoins))),
      el("li", {}, el("span", {}, "MMF·RP·초단기채"), el("span", {}, amount(latest.cash_equivalents)))));
  const inner = latest.etf_internal || {};
  if (Number(inner.cash || 0) || Number(inner.unitemized || 0)) {
    box.append(el("div", { class: "muted" }, `ETF 내부 현금 ${amount(inner.cash)} · 미항목화 잔액 ${amount(inner.unitemized)}`
      + " — ETF 평가액에 이미 포함되어 현금 합계에 더하지 않음"));
  }
  return box;
}

async function overview() {
  const latest = state.latest;
  const t = latest.totals;
  const rate = t.usd_krw;
  const states = Object.values(latest.accounts || {});
  const fresh = states.filter((s) => s.status === "fresh").length;
  const card = (label, value, extra = "") => el("div", { class: "card" }, el("div", { class: "label" }, label),
    el("div", { class: "value" }, value), el("div", { class: "muted" }, extra));
  const partialNote = latest.completeness === "partial" ? "부분 값" : "";
  const noData = states.length > 0 && fresh === 0 && t.nav_krw === null;
  const unvalued = latest.coverage.unvalued_positions;
  const amount = (v) => (noData ? "자료 없음" : money(v, rate));
  const exposureNote = unvalued ? `미평가 포지션 ${unvalued}건 제외 — 실제보다 작을 수 있음` : "";
  $("overview-cards").replaceChildren(
    card("NAV", money(t.nav_krw, rate), partialNote),
    card("현금", amount(latest.cash_total), cashDetails(latest, amount, partialNote)),
    card("Long", amount(t.long), exposureNote),
    card("Short", amount(t.short), exposureNote),
    card("Gross", amount(t.gross), `${pct(latest.totals_pct.gross)} ${exposureNote}`),
    card("Net", amount(t.net), `${pct(latest.totals_pct.net)} ${exposureNote}`),
    card("계좌 커버리지", `${fresh}/${states.length}`, "최신 수집 계좌"),
    card(unvalued ? "분류 커버리지 (평가분 기준)" : "분류 커버리지", latest.coverage.ratio === null ? "—"
      : pct(Number(latest.coverage.ratio) * 100),
      `분모: 평가된 리스크 Gross · 미확인 ${amount(latest.coverage.unknown_abs)} · 미평가 ${unvalued}건`
        + (unvalued ? " — 미평가분이 빠져 전체 기준 분류율은 산출 불가" : "")));
  $("overview-meta").replaceChildren("품질 ", badge(latest.quality), " ", badge(latest.completeness),
    ` 기준 ${latest.as_of} · 계산 ${latest.retrieved_at} · rev ${latest.revision} (${latest.revision_kind})`);
  const end = new Date();
  const start = new Date(end.getTime() - 86400000);
  drawNav("nav-chart", await api(`/v1/portfolio/history?from=${start.toISOString()}&to=${end.toISOString()}&resolution=5m`));
}

async function loadAccountOptions() {
  const data = await api("/v1/accounts");
  const select = $("account");
  const current = select.value;
  select.replaceChildren(el("option", { value: "*" }, "전체 계좌"));
  for (const a of data.accounts) select.append(el("option", { value: a.account_id }, a.label));
  select.value = [...select.options].some((o) => o.value === current) ? current : "*";
  return data;
}

function assetClassOf(row, level) {
  if (level === "entity") return row.asset_class;
  const head = row.key.split(" > ")[0];
  return NON_EQUITY.has(head) ? head : "Equity";
}

function inScope(row, level) {
  if (!state.parentClass || !["category", "entity"].includes(level)) return true;
  const cls = assetClassOf(row, level);
  return cls === undefined || cls === state.parentClass;
}

function rowName(r, level, keys) {
  if (level !== "category") return ko(r.label, level);
  const residual = keys.some((k) => k !== r.key && k.startsWith(`${r.key} > `));
  return `${ko(r.label)}${residual ? " 기타" : ""}`;
}

function details(r, rate) {
  const list = el("div", { class: "details" });
  for (const [title, items] of [["세부 산업", r.sub_industries || []], ["종목", r.entities || []]]) {
    if (!items.length) continue;
    list.append(el("div", { class: "muted" }, title), el("ul", {}, ...items.slice(0, 30).map((d) =>
      el("li", {}, el("span", {}, ko(d.label, title === "종목" ? "entity" : "")), el("span", {}, money(d.gross, rate))))));
    if (items.length > 30) list.append(el("div", { class: "muted" }, `외 ${items.length - 30}개`));
  }
  return list;
}

async function period(bucket) {
  state.period = { key: bucket.key, level: $("level").value, account: $("account").value };
  await drawPeriod();
}

async function drawPeriod() {
  const p = state.period;
  if (!p) {
    $("exposure-period").hidden = true;
    return;
  }
  const end = new Date();
  const start = new Date(end.getTime() - 7 * 86400000);
  const params = new URLSearchParams({ entity: p.key, level: p.level, account: p.account, from: start.toISOString(),
    to: end.toISOString(), resolution: "1h" });
  const data = await api(`/v1/exposures/history?${params}`);
  $("exposure-period").hidden = false;
  $("exposure-period-title").textContent = `${ko(p.key, p.level)} · 7일 Gross/Net`;
  const c = chart("exposure-period-chart");
  if (!c) return;
  const pick = (field) => data.points.map((x) => [x.as_of, x.bucket ? convert(x.bucket[field], x.usd_krw) : null]);
  c.setOption({ tooltip: { trigger: "axis" }, legend: {}, xAxis: { type: "time" }, yAxis: { type: "value" },
    series: [{ name: "Gross", type: "line", showSymbol: false, data: pick("gross") },
      { name: "Net", type: "line", showSymbol: false, data: pick("net") }] }, true);
}

async function exposure() {
  if ($("account").options.length <= 1) await loadAccountOptions();
  const params = new URLSearchParams({ level: $("level").value, measure: $("measure").value, account: $("account").value });
  if ($("at").value) params.set("at", new Date($("at").value).toISOString());
  const data = await api(`/v1/exposures?${params}`);
  const rate = data.usd_krw;
  const rows = data.buckets.filter((r) => inScope(r, data.level));
  const keys = rows.map((r) => r.key);
  $("exposure-path").replaceChildren(state.parentClass ? el("button", { class: "link", type: "button",
    onclick: () => { state.parentClass = null; refresh(); } }, `필터: ${ko(state.parentClass)} ✕`) : "");
  const c = chart("exposure-chart");
  if (c) {
    const top = rows.slice(0, 20);
    c.setOption({ tooltip: {}, grid: { left: 8, right: 16, top: 8, bottom: 8, containLabel: true },
      xAxis: { type: "value", axisLabel: { formatter: (v) => v.toLocaleString("ko-KR", { notation: "compact" }) } },
      yAxis: { type: "category", inverse: true, axisLabel: { interval: 0 }, data: top.map((r) => rowName(r, data.level, keys)) },
      series: [{ type: "bar", data: top.map((r) => convert(r.value, rate)) }] }, true);
  }
  const table = el("table", {}, el("tr", {}, el("th", {}, "항목"), el("th", {}, "Long"), el("th", {}, "Short"),
    el("th", {}, "Net"), el("th", {}, "Gross"), el("th", {}, `${data.measure} % NAV`), el("th", {}, "Gross 구성비"),
    el("th", {}, "품질"), el("th", {}, "")));
  for (const r of rows) {
    const expandable = (r.sub_industries || []).length + (r.entities || []).length > 0;
    const open = expandable && state.open.has(r.key);
    const name = data.level === "asset_class" && r.key !== state.parentClass
      ? el("button", { class: "link", type: "button", onclick: () => { state.parentClass = r.key; $("level").value = "category"; refresh(); } },
        ko(r.label))
      : expandable ? el("button", { class: "link", type: "button", "aria-expanded": String(open),
        onclick: () => { state.open[open ? "delete" : "add"](r.key); refresh(); } }, `${open ? "▾" : "▸"} ${rowName(r, data.level, keys)}`)
        : el("span", {}, rowName(r, data.level, keys));
    const cell = el("td", {}, name);
    if (r.sector) cell.append(el("span", { class: "muted parent" }, ko(r.sector)));
    table.append(el("tr", {}, cell,
      el("td", {}, money(r.long, rate)), el("td", {}, money(r.short, rate)), el("td", {}, money(r.net, rate)),
      el("td", {}, money(r.gross, rate)), el("td", {}, pct(r[`${data.measure}_pct`])),
      el("td", {}, pct(r.share_of_gross_pct)), el("td", {}, badge(r.quality)),
      el("td", {}, el("button", { class: "link", type: "button", onclick: () => period(r) }, "기간"))));
    if (open) table.append(el("tr", { class: "detail-row" }, el("td", { colspan: "9" }, details(r, rate))));
  }
  const note = data.status === "missing" ? "이 계좌는 해당 시각에 누락 상태입니다."
    : `기준 ${data.as_of} · ${data.completeness} · 환율 ${rate ?? "없음"}`;
  const d = data.denominators || {};
  const denominators = `% NAV 분모: NAV ${d.nav_ratios_defined ? money(d.nav, rate) : "미확정(비율 없음)"} · `
    + `Gross 구성비 분모: 리스크 Gross ${money(d.gross, rate)} (항목 합 ${money(d.bucket_gross_sum, rate)}, `
    + `구성비 합 ${pct(d.share_sum_pct)}) · 현금·ETF 내부 현금·미항목화 잔액은 리스크 익스포져에서 제외`
    + (data.coverage && data.coverage.unvalued_positions ? ` · 미평가 ${data.coverage.unvalued_positions}건 제외` : "");
  $("exposure-table").replaceChildren(el("p", { class: "muted" }, note), el("p", { class: "muted" }, denominators),
    table);
  await drawPeriod();
}

async function accounts() {
  const data = await loadAccountOptions();
  const list = el("table", {}, el("tr", {}, el("th", {}, "계좌"), el("th", {}, "상태"), el("th", {}, "NAV 품질"),
    el("th", {}, "마지막 성공"), el("th", {}, "마지막 시도")));
  for (const a of data.accounts) {
    const s = a.state || {};
    list.append(el("tr", {},
      el("td", {}, el("button", { class: "link", type: "button", onclick: () => { state.account = a; positions(); } },
        `${a.label} (${a.provider})`)),
      el("td", {}, badge(s.status || "missing")), el("td", {}, badge(s.nav_quality)), el("td", {}, a.last_success || "—"),
      el("td", {}, a.last_attempt ? `${a.last_attempt.status} ${a.last_attempt.error_code || ""}` : "—")));
  }
  $("account-list").replaceChildren(list);
  if (state.account) await positions();
}

async function positions() {
  const account = state.account;
  const seq = ++state.seq;
  try {
    const data = await api(`/v1/accounts/${account.account_id}/positions`);
    if (seq !== state.seq || state.account !== account) return;
    const table = el("table", {}, el("tr", {}, el("th", {}, "종목"), el("th", {}, "수량"), el("th", {}, "가격"),
      el("th", {}, "평가액")));
    for (const p of data.positions) {
      table.append(el("tr", {}, el("td", {}, `${p.symbol} (${p.venue})`), el("td", {}, p.quantity),
        el("td", {}, `${p.price ?? "—"} ${p.currency ?? ""}`), el("td", {}, p.market_value ?? "—")));
    }
    const cash = Object.entries(data.cash).map(([c, v]) => `${c} ${v}`).join(", ") || "없음";
    $("positions").replaceChildren(el("h3", {}, account.label), el("p", { class: "muted" },
      `포지션 기준 ${data.positions_as_of} · NAV ${data.nav_quality} · 현금 ${cash} (${data.cash_quality})`), table);
  } catch (error) {
    if (!(error instanceof AuthError) && !(error instanceof Superseded) && seq === state.seq) {
      $("positions").replaceChildren(el("h3", {}, account.label), errorBox(error));
    }
  }
}

async function etf() {
  const [data, events] = await Promise.all([api("/v1/etfs"), api("/v1/rebalance-events")]);
  state.events = events.events;
  if (!data.etfs.length) {
    $("etf-list").replaceChildren(el("p", {}, "등록된 ETF 구성 데이터가 없습니다. 보유 ETF는 구성 확보 전까지 Unknown data로 표시됩니다."));
    $("holdings").replaceChildren();
    return;
  }
  const list = el("table", {}, el("tr", {}, el("th", {}, "ETF"), el("th", {}, "출처"), el("th", {}, "레버리지"),
    el("th", {}, "리밸런싱 규칙")));
  for (const e of data.etfs) {
    list.append(el("tr", {},
      el("td", {}, el("button", { class: "link", type: "button", onclick: () => { state.etf = e; state.etfOffset = 0; holdings(); } },
        e.symbol)),
      el("td", {}, e.source_kind || "—"), el("td", {}, e.leverage || "—"), el("td", {}, e.rebalance_rule || "—")));
  }
  $("etf-list").replaceChildren(list);
  if (state.etf) await holdings();
}

async function holdings() {
  const e = state.etf;
  const offset = state.etfOffset;
  const seq = ++state.seq;
  try {
    const data = await api(`/v1/etfs/${e.instrument_id}/holdings?limit=500&offset=${offset}`);
    if (seq !== state.seq || state.etf !== e || state.etfOffset !== offset) return;
    const v = data.version;
    const table = el("table", {}, el("tr", {}, el("th", {}, "구성"), el("th", {}, "종류"), el("th", {}, "비중"),
      el("th", {}, "수량")));
    for (const h of data.holdings) {
      table.append(el("tr", {}, el("td", {}, h.raw_name || h.component_key), el("td", {}, h.kind),
        el("td", {}, h.weight ?? "—"), el("td", {}, h.quantity ?? "—")));
    }
    const pager = el("div", { class: "filters" },
      el("button", { type: "button", onclick: () => { state.etfOffset = Math.max(0, state.etfOffset - 500); holdings(); } }, "이전"),
      el("span", { class: "muted" }, `${state.etfOffset + 1}–${state.etfOffset + data.holdings.length}`),
      el("button", { type: "button", onclick: () => { if (data.holdings.length === 500) { state.etfOffset += 500; holdings(); } } },
        "다음"));
    const related = (state.events || []).filter((ev) => [e.symbol, String(e.instrument_id)].includes(ev.subject_id));
    const eventList = el("ul", {}, ...related.map((ev) => {
      const last = ev.observations[0];
      const status = last ? `${last.kind} · 발표 ${last.announced_at ?? "—"} · 적용 ${last.effective_at ?? "미확정"} · 확인 ${last.recorded_at}`
        : "관측 없음";
      return el("li", {}, `${ev.kind} · 예정(추정) ${ev.scheduled_at_estimate ?? "—"} · ${status}`);
    }));
    $("holdings").replaceChildren(el("h3", {}, e.symbol), el("p", { class: "muted" },
      `${v.source_kind} · 기준일 ${v.as_of_date} · 적용 ${v.effective_at} (${v.effective_basis}) · 공개 ${v.published_at ?? "—"}`
      + ` · 확보 ${v.retrieved_at} · 커버리지 ${v.coverage ?? "—"} · 레버리지 ${e.leverage ?? "없음"}`),
    el("h4", {}, "리밸런싱"), related.length ? eventList : el("p", { class: "muted" }, "추적 중인 이벤트 없음"), table, pager);
  } catch (error) {
    if (!(error instanceof AuthError) && !(error instanceof Superseded) && seq === state.seq) {
      $("holdings").replaceChildren(el("h3", {}, e.symbol), errorBox(error));
    }
  }
}

const MINUTES = { "1m": 1, "5m": 5, "15m": 15, "1h": 60, "4h": 240, "1d": 1440, "1w": 10080 };
const MAX_BARS = 1500;
const MIN_SLOT_PX = 6;
const utc = (s) => (s ? `${s.slice(0, 10)} ${s.slice(11, 16)}` : "—");

function candleWindow(c, data) {
  const span = Date.parse(data.to) - Date.parse(data.from);
  const bar = data.bars.length ? Date.parse(data.bars[0].end) - Date.parse(data.bars[0].start) : span;
  const plot = c.getWidth() * 0.86;
  const visible = Math.min(span, Math.floor(plot / MIN_SLOT_PX) * bar);
  return { bar, visible, span, width: (b0, b1) => Math.min(24, Math.max(3, Math.floor(plot * (bar / (b1 - b0)) * 0.7))) };
}

const windowText = (a, b) => `화면 표시 ${utc(new Date(a).toISOString())} ~ ${utc(new Date(b).toISOString())} UTC`;
let historyZoom = null;
const selectionKey = () => `${$("range").value}|${$("interval").value}|${state.currency}`;

function currentWindow() {
  const z = chart("history-chart")?.getOption().dataZoom?.[0];
  return z ? windowText(z.startValue, z.endValue) : "";
}

function drawCandles(id, data, key) {
  const c = chart(id);
  if (!c) return null;
  const currency = state.currency;
  const usd = currency === "USD";
  const rate = usd ? "1" : null;
  const bars = data.bars.map((b) => (usd ? (b.usd ? { ...b, ...b.usd } : null) : b)).filter((b) => b);
  const value = (v) => convert(v, rate);
  const from = Date.parse(data.from);
  const to = Date.parse(data.to);
  const ohlc = bars.map((b) => {
    const mid = (Math.max(from, Date.parse(b.start)) + Math.min(to, Date.parse(b.end))) / 2;
    const item = { value: [mid, value(b.open), value(b.close), value(b.low), value(b.high)] };
    if (!b.closed) item.itemStyle = { opacity: 0.5, borderType: "dashed" };
    return item;
  });
  const w = candleWindow(c, data);
  const zoomed = w.visible < w.span;
  const anchor = bars.length ? Math.min(to, Date.parse(bars[bars.length - 1].end)) : to;
  let zs = Math.max(from, anchor - w.visible);
  let ze = Math.min(to, zs + w.visible);
  if (zoomed && historyZoom) ({ start: zs, end: ze } = historyZoom);
  const zoom = zoomed ? [{ type: "inside", startValue: zs, endValue: ze },
    { type: "slider", startValue: zs, endValue: ze, height: 16, bottom: 4, labelFormatter: () => "" }] : [];
  c.setOption({
    useUTC: true, animation: false, grid: { left: 8, right: 8, top: 12, bottom: zoomed ? 40 : 8, containLabel: true },
    tooltip: {
      trigger: "axis", axisPointer: { type: "cross" },
      formatter: (items) => {
        const b = bars[items[0].dataIndex];
        return [`${utc(b.start)} ~ ${utc(b.end)} UTC${b.closed ? "" : " (진행 중)"}`, `시가 ${money(b.open, rate, currency)}`,
          `고가 ${money(b.high, rate, currency)}`, `저가 ${money(b.low, rate, currency)}`, `종가 ${money(b.close, rate, currency)}`,
          `관측 ${b.samples}회 (${utc(b.first_at)} ~ ${utc(b.last_at)} UTC) · 품질 ${b.quality}`].join("<br>");
      },
    },
    dataZoom: zoom,
    xAxis: { type: "time", min: data.from, max: data.to },
    yAxis: { type: "value", scale: true, position: "right", splitLine: { lineStyle: { color: "#1f2a3c" } },
      axisLabel: { formatter: (v) => v.toLocaleString("ko-KR", { notation: "compact", maximumFractionDigits: 3 }) } },
    series: [{ name: "NAV", type: "candlestick", large: false, barWidth: w.width(zs, ze),
      encode: { x: 0, y: [1, 2, 3, 4] }, data: ohlc,
      itemStyle: { color: "#e5484d", color0: "#3b82f6", borderColor: "#e5484d", borderColor0: "#3b82f6" } }],
  }, true);
  c.off("datazoom");
  c.on("datazoom", () => {
    const z = c.getOption().dataZoom[0];
    if (!z || key !== selectionKey()) return;
    historyZoom = { key, start: z.startValue, end: z.endValue };
    c.setOption({ series: [{ barWidth: w.width(z.startValue, z.endValue) }] });
    const label = $("history-window");
    if (label) label.textContent = windowText(z.startValue, z.endValue);
  });
  return { shown: bars.length, open: bars.filter((b) => !b.closed).length, zoomed, currency };
}

let historyRequest = 0;
let cashFlow = null;

function cashFlowLine(key, start, end) {
  if (!cashFlow || cashFlow.key !== key || cashFlow.failed) {
    const entry = cashFlow = { key, text: null, failed: false };
    const since = new Date(Math.max(start.getTime(), end.getTime() - 365 * 86400000));
    api(`/v1/portfolio/history?from=${since.toISOString()}&to=${end.toISOString()}&resolution=1d`, false).then((hist) => {
      entry.text = hist.cash_flows_complete ? "현금흐름 조정 수익률/MDD를 계산할 수 있습니다."
        : `현금흐름 조정 수익률/MDD 미표시: ${hist.metrics_reason}`;
    }, (error) => {
      entry.failed = true;
      entry.text = error instanceof AuthError ? "" : "현금흐름 지표를 불러오지 못했습니다.";
    }).then(() => {
      const line = $("history-metrics");
      if (cashFlow === entry && line) line.textContent = entry.text;
    });
  }
  return el("p", { class: "muted", id: "history-metrics" }, cashFlow.text ?? "현금흐름 조정 수익률/MDD 확인 중");
}

async function history() {
  const request = ++historyRequest;
  const days = Number($("range").value);
  const interval = $("interval").value;
  const key = selectionKey();
  if (historyZoom && historyZoom.key !== key) historyZoom = null;
  const end = new Date();
  const start = new Date(end.getTime() - days * 86400000);
  const expected = MINUTES[interval] ? Math.ceil(days * 1440 / MINUTES[interval]) : 0;
  if (expected > MAX_BARS) {
    chart("history-chart")?.clear();
    $("history-notes").replaceChildren(el("p", { class: "error" },
      `${$("range").selectedOptions[0].text} 기간의 ${$("interval").selectedOptions[0].text} 봉은 약 ${expected.toLocaleString("ko-KR")}개로 `
      + `표시 한도 ${MAX_BARS.toLocaleString("ko-KR")}개를 넘습니다. 더 긴 봉 단위나 더 짧은 기간을 선택하세요.`));
    return;
  }
  const data = await api(`/v1/portfolio/ohlc?from=${start.toISOString()}&to=${end.toISOString()}&interval=${interval}`);
  if (request !== historyRequest) return;
  const drawn = drawCandles("history-chart", data, key);
  const open = drawn ? drawn.open : 0;
  const noRate = drawn && drawn.currency === "USD"
    ? data.bars.reduce((n, b) => n + b.samples - (b.usd ? b.usd.samples : 0), 0) : 0;
  const notes = [`${utc(data.from)} ~ ${utc(data.to)} UTC · 봉 ${drawn ? drawn.shown : 0}개`
    + (open ? ` (진행 중 ${open}개, 점선)` : "")];
  if (!data.earliest) notes.push("기록된 NAV가 없습니다");
  else if (Date.parse(data.earliest) > Date.parse(data.from)) notes.push(`기록은 ${utc(data.earliest)} UTC부터 있어 선택 기간 중 일부만 표시`);
  if (data.excluded_minutes) notes.push(`계좌 누락 등으로 전체 NAV를 확인할 수 없는 ${data.excluded_minutes.toLocaleString("ko-KR")}분 제외`);
  if (noRate) notes.push(`환율이 없는 ${noRate.toLocaleString("ko-KR")}분은 USD 봉에서 제외`);
  if (data.coarser_rows_omitted) notes.push(`5분으로 압축된 구간 ${data.coarser_rows_omitted}개는 1분 봉에서 제외`);
  $("history-notes").replaceChildren(el("p", { class: "muted" }, notes.join(" · ")),
    drawn && drawn.zoomed ? el("p", { class: "muted" }, el("span", { id: "history-window" }, currentWindow()),
      " — 봉이 많아 일부 구간만 표시, 아래 슬라이더나 드래그로 전체 기간 이동") : "",
    cashFlowLine(key, start, end));
}

const views = { overview, exposure, accounts, etf, history };

async function refresh(poll = false) {
  if (!state.authenticated || (poll === true && state.inflight)) return;
  const generation = ++state.generation;
  historyRequest += 1;
  state.inflight = true;
  try {
    state.latest = await api("/v1/portfolio/latest");
    await views[state.view]();
    if (generation === state.generation) banners(false);
  } catch (error) {
    if (generation === state.generation && !(error instanceof AuthError) && !(error instanceof Superseded)
      && error.name !== "AbortError") banners(true);
  } finally {
    if (generation === state.generation) state.inflight = false;
  }
}

function schedule() {
  clearInterval(state.timer);
  state.timer = state.authenticated && document.visibilityState === "visible" ? setInterval(() => refresh(true), 10000) : null;
}

function clearData() {
  state.latest = null;
  state.account = null;
  state.etf = null;
  state.parentClass = null;
  state.open = new Set();
  state.period = null;
  state.events = [];
  cashFlow = null;
  state.seq += 1;
  $("account").replaceChildren(el("option", { value: "*" }, "전체 계좌"));
  for (const c of Object.values(state.charts)) c.dispose();
  state.charts = {};
  for (const id of ["overview-cards", "overview-meta", "exposure-table", "exposure-path", "account-list", "positions",
    "etf-list", "holdings", "history-notes", "banners"]) $(id).replaceChildren();
  $("exposure-period").hidden = true;
}

function endSession() {
  state.authenticated = false;
  if (state.controller) state.controller.abort();
  state.controller = new AbortController();
  clearInterval(state.timer);
  clearData();
  $("app").hidden = true;
  $("login").hidden = false;
}

async function start() {
  state.authenticated = true;
  state.controller = new AbortController();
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
  if (response.ok) {
    $("login-error").textContent = "";
    start();
  } else {
    $("login-error").textContent = response.status === 429 ? "시도 횟수 초과" : "로그인 실패";
  }
});
$("logout").addEventListener("click", async () => {
  let message = "";
  try {
    const response = await fetch("/v1/logout", { method: "POST", credentials: "same-origin" });
    if (!response.ok && response.status !== 401) message = "서버 로그아웃 실패: 화면 데이터만 지웠습니다. 다시 시도하세요.";
  } catch {
    message = "서버 로그아웃 실패: 화면 데이터만 지웠습니다. 다시 시도하세요.";
  }
  endSession();
  $("login-error").textContent = message;
});
for (const button of document.querySelectorAll("nav button")) {
  button.addEventListener("click", () => {
    state.view = button.dataset.view;
    for (const b of document.querySelectorAll("nav button")) b.classList.toggle("active", b === button);
    for (const section of document.querySelectorAll(".view")) section.hidden = section.id !== state.view;
    refresh();
  });
}
$("level").addEventListener("change", () => { state.period = null; state.parentClass = null; refresh(); });
$("account").addEventListener("change", () => { state.period = null; refresh(); });
for (const id of ["measure", "at"]) $(id).addEventListener("change", () => refresh());
for (const id of ["range", "interval"]) $(id).addEventListener("change", () => { historyZoom = null; refresh(); });
$("currency").addEventListener("change", () => { state.currency = $("currency").value; historyZoom = null; refresh(); });
document.addEventListener("visibilitychange", () => { schedule(); if (document.visibilityState === "visible") refresh(); });
window.addEventListener("online", () => refresh());
window.addEventListener("offline", () => banners(true));
let resizeTimer = null;
window.addEventListener("resize", () => {
  Object.values(state.charts).forEach((c) => c.resize());
  clearTimeout(resizeTimer);
  resizeTimer = setTimeout(refresh, 300);
});
if ("serviceWorker" in navigator) navigator.serviceWorker.register("/sw.js");
state.controller = new AbortController();
start();
