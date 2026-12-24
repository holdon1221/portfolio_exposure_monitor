"use strict";

const NON_EQUITY = new Set(["Cryptocurrency", "Stablecoins", "Fixed Income", "Commodities", "Other", "Unknown data",
  "FX", "Index", "Multi-Asset"]);
const STALE_SNAPSHOT_MS = 3 * 60 * 1000;
const REQUEST_TIMEOUT_MS = 20000;
const state = {
  authenticated: false, view: "overview", latest: null, currency: "KRW", timer: null, charts: {},
  controller: null, account: null, etf: null, etfOffset: 0, parentClass: null, open: new Set(), period: null, benchmark: null, riskPast: null, riskSort: { key: null, down: true }, seq: 0, etfSeq: 0,
  events: [], probe: 0, startupFailed: false, probing: false, reconnects: 0, logout: null, generation: 0, inflight: false,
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

function deadline(ms, parent = null) {
  const controller = new AbortController();
  const timer = setTimeout(() => controller.abort(new DOMException("request timed out", "TimeoutError")), ms);
  const stop = () => controller.abort(parent.reason);
  if (parent) {
    if (parent.aborted) stop();
    else parent.addEventListener("abort", stop, { once: true });
  }
  return { signal: controller.signal, done: () => { clearTimeout(timer); if (parent) parent.removeEventListener("abort", stop); } };
}

async function timedFetch(path, options, ms, parent = null, parse = true) {
  const limit = deadline(ms, parent);
  try {
    const response = await fetch(path, { ...options, signal: limit.signal });
    if (parse && response.ok) return { response, body: await response.json() };
    response.body?.cancel().catch(() => {});
    return { response, body: null };
  } finally {
    limit.done();
  }
}

async function api(path, guarded = true) {
  const generation = state.generation;
  const { response, body } = await timedFetch(path, { credentials: "same-origin", cache: "no-store" }, REQUEST_TIMEOUT_MS,
    state.controller.signal);
  if (response.status === 401) {
    endSession("세션이 만료되었습니다. 다시 로그인하세요.");
    throw new AuthError("login required");
  }
  if (!response.ok) throw new Error(`${path} ${response.status}`);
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
  $("as-of").replaceChildren(`기준 ${utc(latest.as_of)} UTC `, badge(latest.quality));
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
  const card = (label, value, extra = "", cls = "card") => el("div", { class: cls }, el("div", { class: "label" }, label),
    el("div", { class: "value" }, value), el("div", { class: "muted" }, extra));
  const partialNote = latest.completeness === "partial" ? "부분 값" : "";
  const noData = states.length > 0 && fresh === 0 && t.nav_krw === null;
  const unvalued = latest.coverage.unvalued_positions;
  const amount = (v) => (noData ? "자료 없음" : money(v, rate));
  const missing = (latest.missing_accounts || []).length;
  const exposureNote = [missing ? `누락 계좌 ${missing}개 — 부분 값` : "", unvalued ? `미평가 ${unvalued}건 제외` : ""]
    .filter(Boolean).join(" · ");
  $("overview-cards").replaceChildren(
    card("NAV", money(t.nav_krw, rate), partialNote, "card primary"),
    card("현금", amount(latest.cash_total), cashDetails(latest, amount, partialNote)),
    card("Gross", amount(t.gross), `${pct(latest.totals_pct.gross)} NAV ${exposureNote}`.trim()),
    card("Net", amount(t.net), `${pct(latest.totals_pct.net)} NAV ${exposureNote}`.trim()),
    card("Long / Short", `${amount(t.long)}`, `Short ${amount(t.short)}`),
    card("실배율", latest.effective_leverage === null || latest.effective_leverage === undefined ? "산출 불가"
      : `${Number(latest.effective_leverage).toFixed(2)}배${latest.effective_leverage_complete ? "" : " (근사·부분)"}`,
      "Gross ÷ NAV · 현금성 자산 제외"),
    card("계좌", `${fresh}/${states.length}`, "최신 수집"),
    card(latest.coverage.partial ? "분류 커버리지 (평가분 기준)" : "분류 커버리지",
      latest.coverage.ratio === null ? "—" : pct(Number(latest.coverage.ratio) * 100),
      `분모: 평가된 리스크 Gross ${amount(latest.coverage.total_abs)} · 미분류·데이터 부족 `
        + amount(Number(latest.coverage.total_abs) - Number(latest.coverage.classified_abs))
        + (latest.coverage.product_level_abs === undefined || !Number(latest.coverage.total_abs) ? "" : ` · 상품 단위 분류 ${
          pct(Number(latest.coverage.product_level_abs) / Number(latest.coverage.total_abs) * 100)}, 구성종목 분해 ${
          pct(Number(latest.coverage.look_through_abs) / Number(latest.coverage.total_abs) * 100)}, 직접 보유 ${
          pct(Number(latest.coverage.direct_abs) / Number(latest.coverage.total_abs) * 100)}`)
        + (unvalued ? ` · 미평가 ${unvalued}건 제외` : "") + (latest.missing_accounts.length ? " · 누락 계좌 제외" : "")));
  if ((latest.derivatives || []).some((d) => d.type === "SWAP")) {
    const futures = latest.futures_gross === null || latest.futures_gross === undefined ? "산출 불가"
      : amount(latest.futures_gross);
    $("overview-cards").append(card("선물 Gross", futures, latest.futures_complete === false
      ? "부분 값 — 미평가 선물 또는 누락 계좌" : "명목금액 기준"));
  }
  $("overview-meta").textContent = `계산 ${utc(latest.retrieved_at)} UTC · rev ${latest.revision} (${latest.revision_kind})`
    + ` · 계산 기준 ${latest.calculation_version || "이전 기준"}`;
  currencies(latest, rate);
  const failed = (await Promise.allSettled([history(), industries()])).find((r) => r.status === "rejected");
  if (failed) throw failed.reason;
}

function currencies(latest, rate) {
  const rows = Object.values(latest.currencies || {}).sort((a, b) => Math.abs(Number(b.krw)) - Math.abs(Number(a.krw)));
  const shown = state.currency === "USD" ? "USD 환산" : "원화 환산";
  const ct = el("table", {}, el("tr", {}, ...["통화", "구분", "원 통화 금액", shown, "NAV 대비"].map((h) => el("th", {}, h))));
  for (const r of rows) {
    ct.append(el("tr", {}, el("td", {}, currencyName(r.currency, r.currency_kind !== null && r.currency_kind !== undefined)
      + (r.peg ? ` · ${r.peg} 연동` : "")),
      el("td", {}, CURRENCY_KIND_KO[r.kind] || r.kind),
      el("td", {}, (r.native === null ? "—" : `${r.native}`) + (r.native !== null && r.native_partial ? " (일부)" : "")),
      el("td", {}, (r.krw === null ? "환율 없음" : money(r.krw, rate)) + (r.krw !== null && r.krw_partial ? " (일부)" : "")
        + (r.excluded ? " · NAV 제외(평가 불가 계좌)" : "")),
      el("td", {}, pct(r.pct_nav))));
  }
  const blocks = [el("h2", {}, "통화별 자산 구성"), el("p", { class: "muted" },
    "보유·표시 통화 기준(레버리지 배수와 선물 명목금액 미반영)"
    + (latest.currency_complete ? "" : " · 일부 항목 누락으로 불완전")), ct];
  if ((latest.fx_legs || []).length) {
    const ft = el("table", {}, el("tr", {}, ...["포지션", "통화쌍", "통화", "원 통화 금액", shown].map((h) => el("th", {}, h))));
    for (const l of latest.fx_legs) {
      ft.append(el("tr", {}, el("td", {}, l.position), el("td", {}, l.pair), el("td", {}, currencyName(l.currency, l.currency_kind !== null && l.currency_kind !== undefined)),
        el("td", {}, `${l.native}`), el("td", {}, l.krw === null ? "환율 없음" : money(l.krw, rate))));
    }
    blocks.push(el("h3", {}, "명시적 FX 포지션"), ft);
  }
  $("overview-currencies").replaceChildren(...blocks);
}

async function industries() {
  const data = await api(`/v1/exposures?level=category&measure=gross&account=*`);
  const rate = data.usd_krw;
  const keys = data.buckets.map((r) => r.key);
  const top = data.buckets.slice(0, 12);
  const max = Math.max(...top.map((r) => Math.abs(Number(r.gross))), 1);
  $("overview-industries").replaceChildren(...top.map((r) => el("li", { title: money(r.gross, rate) },
    el("span", { class: "name" }, rowName(r, "category", keys), r.sector ? el("small", {}, ko(r.sector)) : ""),
    el("span", { class: "bar" }, el("i", { class: Number(r.net) < 0 ? "neg" : "", style: `width:${Math.abs(Number(r.gross)) / max * 100}%` })),
    el("span", { class: "num" }, r.gross_pct === null || r.gross_pct === undefined ? money(r.gross, rate) : pct(r.gross_pct)))));
  if (!top.length) $("overview-industries").replaceChildren(el("li", { class: "muted" }, "리스크 익스포져 없음"));
}

async function loadAccountOptions() {
  const data = await api("/v1/accounts");
  for (const select of [$("account"), $("risk-account")]) {
    const current = select.value;
    select.replaceChildren(el("option", { value: "*" }, "전체 계좌"));
    for (const a of data.accounts) select.append(el("option", { value: a.account_id }, a.label));
    select.value = [...select.options].some((o) => o.value === current) ? current : "*";
  }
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

function details(r, rate, measure) {
  const list = el("div", { class: "details" });
  for (const [title, items] of [["세부 산업", r.sub_industries || []], ["종목", r.entities || []]]) {
    if (!items.length) continue;
    list.append(el("div", { class: "muted" }, title), el("ul", {}, ...items.slice(0, 30).map((d) =>
      el("li", {}, el("span", {}, ko(d.label, title === "종목" ? "entity" : "")), el("span", {}, money(d.gross, rate))))));
    if (items.length > 30) list.append(el("div", { class: "muted" }, `외 ${items.length - 30}개`));
  }
  if ((r.indices || []).length) {
    list.append(el("div", { class: "muted" }, "개별 지수"), el("ul", {}, ...r.indices.map((d) => el("li", {},
      el("span", {}, d.label, d.reason ? el("span", { class: "muted" }, ` · ${GROUP_REASON_KO[d.reason] || d.reason}`) : ""),
      el("span", {}, money(d[measure], rate))))));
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
  c.setOption({ backgroundColor: "transparent", tooltip: { trigger: "axis" }, legend: {}, xAxis: { type: "time" }, yAxis: { type: "value" },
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
    $("exposure-chart").style.height = `${Math.max(180, top.length * 26 + 40)}px`;
    c.resize();
    c.setOption({ backgroundColor: "transparent", tooltip: {}, grid: { left: 8, right: 16, top: 8, bottom: 8, containLabel: true },
      xAxis: { type: "value", axisLabel: { formatter: (v) => v.toLocaleString("ko-KR", { notation: "compact" }) } },
      yAxis: { type: "category", inverse: true, axisLabel: { interval: 0 }, data: top.map((r) => rowName(r, data.level, keys)) },
      series: [{ type: "bar", data: top.map((r) => convert(r.value, rate)) }] }, true);
  }
  const opt = (measure) => ({ class: data.measure === measure ? "" : "opt" });
  const table = el("table", {}, el("tr", {}, el("th", {}, "항목"), el("th", opt("long"), "Long"),
    el("th", opt("short"), "Short"), el("th", opt("net"), "Net"), el("th", {}, "Gross"), el("th", {}, `${data.measure} % NAV`),
    el("th", { class: "opt" }, "Gross 구성비"), el("th", { class: "opt" }, "품질"), el("th", {}, "")));
  for (const r of rows) {
    const expandable = (r.sub_industries || []).length + (r.entities || []).length + (r.indices || []).length > 0;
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
      el("td", opt("long"), money(r.long, rate)), el("td", opt("short"), money(r.short, rate)),
      el("td", opt("net"), money(r.net, rate)), el("td", {}, money(r.gross, rate)), el("td", {}, pct(r[`${data.measure}_pct`])),
      el("td", { class: "opt" }, pct(r.share_of_gross_pct)), el("td", { class: "opt" }, badge(r.quality)),
      el("td", {}, el("button", { class: "link", type: "button", onclick: () => period(r) }, "기간"))));
    if (open) table.append(el("tr", { class: "detail-row" }, el("td", { colspan: "9" }, details(r, rate, data.measure))));
  }
  const d = data.denominators || {};
  const lev = data.effective_leverage === null || data.effective_leverage === undefined ? "산출 불가"
    : `${Number(data.effective_leverage).toFixed(2)}배${data.effective_leverage_complete ? "" : " (근사·부분)"}`;
  const note = data.status === "missing" ? "이 계좌는 해당 시각에 누락 상태입니다."
    : [`기준 ${utc(data.as_of)} UTC`, data.completeness === "partial" ? "부분 값" : "",
      `% NAV 분모 ${d.nav_ratios_defined ? money(d.nav, rate) : "미확정"}`, `구성비 분모 리스크 Gross ${money(d.gross, rate)}`,
      "현금성 자산 제외", `실배율 ${lev}`,
      data.coverage && data.coverage.unvalued_positions ? `미평가 ${data.coverage.unvalued_positions}건 제외` : ""]
      .filter(Boolean).join(" · ");
  const parts = [el("p", { class: "muted" }, note), table];
  if ((data.derivatives || []).length) {
    const fmt = (v, suffix = "") => (v === null || v === undefined ? "산출 불가" : `${Number(v).toFixed(2)}${suffix}`);
    const dt = el("table", {}, el("tr", {}, ...["포지션", "종류", "방향", "명목", "설정 레버리지", "배정 증거금",
      "개시증거금 요구액", "마진 방식", "포지션 실배율", "미실현손익"].map((h) => el("th", {}, h))));
    for (const d of data.derivatives) {
      dt.append(el("tr", {}, el("td", {}, d.position), el("td", {}, d.type || "—"),
        el("td", {}, d.side === "long" ? "매수" : d.side === "short" ? "매도" : "미평가"),
        el("td", {}, d.notional_krw === null ? "미평가" : money(d.notional_krw, rate)),
        el("td", {}, d.configured_leverage ? `${d.configured_leverage}배` : "—"),
        el("td", {}, d.margin === null ? "—" : `${d.margin} ${d.margin_currency || ""}`),
        el("td", {}, d.initial_margin_requirement ? `${d.initial_margin_requirement} ${d.margin_currency || ""}` : "—"),
        el("td", {}, d.margin_mode === "isolated" ? "격리" : d.margin_mode === "cross" ? "교차" : "—"),
        el("td", {}, fmt(d.position_leverage, "배")), el("td", {}, d.upnl === null ? "—" : `${d.upnl} ${d.margin_currency || ""}`.trim())));
    }
    parts.push(el("h3", {}, "선물·파생 포지션"), dt);
  }
  $("exposure-table").replaceChildren(...parts);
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
  await etf();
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
    $("etf-list").replaceChildren(el("p", {}, "등록된 ETF 구성 데이터가 없습니다. 상품 정보로도 자산군을 확인할 수 없는 ETF는 데이터 부족으로 표시됩니다."));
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
  const seq = ++state.etfSeq;
  try {
    const data = await api(`/v1/etfs/${e.instrument_id}/holdings?limit=500&offset=${offset}`);
    if (seq !== state.etfSeq || state.etf !== e || state.etfOffset !== offset) return;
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
    if (!(error instanceof AuthError) && !(error instanceof Superseded) && seq === state.etfSeq) {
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

function drawCandles(id, data, key, gaps = []) {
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
    backgroundColor: "transparent", useUTC: true, animation: false, grid: { left: 8, right: 8, top: 12, bottom: zoomed ? 40 : 8, containLabel: true },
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
      markArea: { silent: true, itemStyle: { color: "rgba(239,68,68,0.15)" },
        data: gaps.map((g) => [{ xAxis: Date.parse(g.from_minute) }, { xAxis: Date.parse(g.to_minute) + 60000 }]) },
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
  const drawn = drawCandles("history-chart", data, key, data.gaps);
  const open = drawn ? drawn.open : 0;
  const noRate = drawn && drawn.currency === "USD"
    ? data.bars.reduce((n, b) => n + b.samples - (b.usd ? b.usd.samples : 0), 0) : 0;
  const notes = [`${utc(data.from)} ~ ${utc(data.to)} UTC · 봉 ${drawn ? drawn.shown : 0}개`
    + (open ? ` (진행 중 ${open}개, 점선)` : "")];
  if (!data.earliest) notes.push("기록된 NAV가 없습니다");
  else if (Date.parse(data.earliest) > Date.parse(data.from)) notes.push(`기록은 ${utc(data.earliest)} UTC부터 있어 선택 기간 중 일부만 표시`);
  const compacted = data.compacted_minutes_omitted || 0;
  const partial = data.excluded_minutes - compacted;
  if (partial > 0) notes.push(`계좌 누락 등으로 전체 NAV를 확인할 수 없는 ${partial.toLocaleString("ko-KR")}분 제외`);
  if (data.gaps.length) {
    const listed = data.gaps.slice(0, 10).map((g) => `${utc(g.from_minute)} ~ ${utc(g.to_minute)}`).join(", ");
    notes.push(`수집 공백 ${data.gaps.length}구간 (빨간 음영, UTC): ${listed}${data.gaps.length > 10 ? ` 외 ${data.gaps.length - 10}구간` : ""}`);
  }
  if (noRate) notes.push(`환율이 없는 ${noRate.toLocaleString("ko-KR")}분은 USD 봉에서 제외`);
  if (compacted) notes.push(`5분으로 압축된 기록 ${compacted.toLocaleString("ko-KR")}분은 1분 봉이나 기간 경계에서 제외`);
  $("history-notes").replaceChildren(el("p", { class: "muted" }, notes.join(" · ")),
    drawn && drawn.zoomed ? el("p", { class: "muted" }, el("span", { id: "history-window" }, currentWindow()),
      " — 봉이 많아 일부 구간만 표시, 아래 슬라이더나 드래그로 전체 기간 이동") : "",
    cashFlowLine(key, start, end));
}

const views = { overview, exposure, accounts, risk };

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
  state.benchmark = null;
  state.riskPast = null;
  state.etfSeq += 1;
  state.events = [];
  cashFlow = null;
  state.seq += 1;
  for (const id of ["account", "risk-account"]) $(id).replaceChildren(el("option", { value: "*" }, "전체 계좌"));
  for (const c of Object.values(state.charts)) c.dispose();
  state.charts = {};
  for (const id of ["overview-cards", "overview-meta", "exposure-table", "exposure-path", "account-list", "positions",
    "etf-list", "holdings", "history-notes", "overview-industries", "overview-currencies", "as-of", "banners",
    "exposure-period-title", "risk-note", "risk-cards", "risk-matrix", "risk-methods", "risk-table", "risk-detail-title", "risk-detail-note", "risk-securities"]) {
    $(id).replaceChildren();
  }
  $("exposure-period").hidden = true;
  $("risk-detail").hidden = true;
  $("risk-correlation").hidden = true;
}

function showLogin(message = "") {
  $("app").hidden = true;
  $("auth").hidden = false;
  $("login-error").textContent = message;
  $("password").focus();
}

function endSession(message = "") {
  state.authenticated = false;
  state.probe += 1;
  state.probing = false;
  state.startupFailed = false;
  if (state.controller) state.controller.abort();
  state.controller = new AbortController();
  clearInterval(state.timer);
  clearData();
  showLogin(message);
}

async function start() {
  state.authenticated = true;
  state.controller = new AbortController();
  $("auth").hidden = true;
  $("app").hidden = false;
  schedule();
  await refresh();
}

async function boot(message = "") {
  const probe = ++state.probe;
  state.probing = true;
  for (;;) {
    const seen = state.reconnects;
    try {
      const { response, body } = await timedFetch("/v1/session", { credentials: "same-origin", cache: "no-store" }, 8000);
      if (!response.ok) throw new Error(`session ${response.status}`);
      const authenticated = body.authenticated;
      if (probe !== state.probe || state.authenticated) return;
      state.probing = false;
      state.startupFailed = false;
      for (const node of [$("logout"), $("password"), $("login").querySelector("button")]) node.hidden = body.password === false;
      return authenticated ? start() : showLogin(body.password === false ? "Tailscale로 연결된 기기에서 Tailscale 주소로 여세요." : message);
    } catch {
      if (probe !== state.probe || state.authenticated) return;
      if (state.reconnects === seen) break;
    }
  }
  state.probing = false;
  state.startupFailed = true;
  showLogin("서버에 연결할 수 없습니다.");
}

function online() {
  state.reconnects += 1;
  if (state.authenticated) refresh();
  else if (state.startupFailed || state.probing) boot();
}

$("login").addEventListener("submit", async (event) => {
  event.preventDefault();
  const recovering = state.startupFailed || state.probing;
  const seen = state.reconnects;
  state.probe += 1;
  state.probing = false;
  state.startupFailed = false;
  const button = $("login").querySelector("button");
  button.disabled = true;
  try {
    if (state.logout) await state.logout;
    const { response } = await timedFetch("/v1/login", { method: "POST", credentials: "same-origin",
      headers: { "Content-Type": "application/json" }, body: JSON.stringify({ password: $("password").value }) }, 10000,
      null, false);
    $("password").value = "";
    if (response.ok) {
      $("login-error").textContent = "";
      start();
    } else {
      $("login-error").textContent = response.status === 429 ? "시도 횟수 초과" : "로그인 실패";
      if (recovering) boot($("login-error").textContent);
    }
  } catch {
    $("login-error").textContent = "서버에 연결할 수 없습니다.";
    state.startupFailed = true;
    if (state.reconnects !== seen) boot();
  } finally {
    button.disabled = false;
  }
});
$("logout").addEventListener("click", () => {
  document.cookie = "pem_logout=1; path=/; max-age=43200; Secure; SameSite=Strict";
  endSession();
  state.logout = timedFetch("/v1/logout", { method: "POST", credentials: "same-origin" }, 5000, null, false)
    .catch(() => {}).finally(() => { state.logout = null; });
});
function show(view) {
  state.view = view;
  for (const b of document.querySelectorAll("nav button")) b.classList.toggle("active", b.dataset.view === view);
  for (const section of document.querySelectorAll(".view")) section.hidden = section.id !== view;
  refresh();
}
$("to-exposure").addEventListener("click", () => show("exposure"));
for (const button of document.querySelectorAll("nav button")) button.addEventListener("click", () => show(button.dataset.view));
$("level").addEventListener("change", () => { state.period = null; state.parentClass = null; refresh(); });
$("account").addEventListener("change", () => { state.period = null; refresh(); });
$("risk-group").addEventListener("change", () => { state.benchmark = null; refresh(); });
for (const id of ["measure", "at", "risk-horizon", "risk-account"]) $(id).addEventListener("change", () => refresh());
function selectionChanged() {
  state.currency = $("currency").value;
  historyZoom = null;
  cashFlow = null;
  refresh();
}
for (const id of ["range", "interval", "currency"]) $(id).addEventListener("change", selectionChanged);
document.addEventListener("visibilitychange", () => { schedule(); if (document.visibilityState === "visible") refresh(); });
window.addEventListener("online", online);
window.addEventListener("offline", () => banners(true));
let resizeTimer = null;
window.addEventListener("resize", () => {
  Object.values(state.charts).forEach((c) => c.resize());
  clearTimeout(resizeTimer);
  resizeTimer = setTimeout(refresh, 300);
});
if ("serviceWorker" in navigator) navigator.serviceWorker.register("/sw.js");
state.controller = new AbortController();
boot();
