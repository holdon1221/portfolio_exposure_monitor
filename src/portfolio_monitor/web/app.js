"use strict";

const NON_EQUITY = new Set(["Cryptocurrency", "Stablecoins", "Fixed Income", "Commodities", "Other", "Unknown data",
  "FX", "Index", "Multi-Asset"]);
const STALE_SNAPSHOT_MS = 3 * 60 * 1000;
const REQUEST_TIMEOUT_MS = 20000;
const POLL_MS = 10000;
const SERVED_PATHS = 40;
const state = {
  authenticated: false, view: "overview", latest: null, currency: pref("currency"), replay: false, served: new Map(), fetchedAt: {}, riskSummary: null, timer: null, charts: {},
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

async function api(path, { guarded = true } = {}) {
  if (guarded && state.replay && state.served.has(path)) return state.served.get(path);
  const generation = state.generation;
  const { response, body } = await timedFetch(path, { credentials: "same-origin", cache: "no-store" }, REQUEST_TIMEOUT_MS,
    state.controller.signal);
  if (response.status === 401) {
    endSession("세션이 만료되었습니다. 다시 로그인하세요.");
    throw new AuthError("login required");
  }
  if (!response.ok) throw new Error(`${path} ${response.status}`);
  if (guarded && generation !== state.generation) throw new Superseded(path);
  if (guarded) {
    state.served.delete(path);
    state.served.set(path, body);
    if (state.served.size > SERVED_PATHS) state.served.delete(state.served.keys().next().value);
  }
  return body;
}

const SIGN = { USD: "$", KRW: "₩" };

function amountText(n, currency = state.currency, digits = currency === "USD" ? 2 : 0) {
  const text = Math.abs(n).toLocaleString("ko-KR", { minimumFractionDigits: digits, maximumFractionDigits: digits });
  return `${n < 0 && /[1-9]/.test(text) ? "-" : ""}${SIGN[currency]}${text}`;
}

function money(value, rate, digits) {
  if (value === null || value === undefined) return "자료 없음";
  const n = convert(value, rate);
  return n === null ? "USD 환율 없음" : amountText(n, state.currency, digits);
}

function grouped(value) {
  if (value === null || value === undefined) return "—";
  const [, sign, whole, rest] = /^(-?)(\d+)(.*)$/.exec(String(value)) || [];
  return whole === undefined ? String(value) : `${sign}${whole.replace(/\B(?=(\d{3})+$)/g, ",")}${rest}`;
}

const pct = (v) => (v === null || v === undefined ? "정의되지 않음" : `${Number(v).toFixed(2)}%`);
const badge = (code) => el("span", { class: `badge ${code}`, title: code ?? "" }, qualityName(code));
const errorBox = (error) => el("p", { class: "error" }, `불러오지 못했습니다: ${error.message}`);
const convert = (value, rate) => (value === null || value === undefined ? null
  : state.currency === "USD" ? (rate ? Number(value) / Number(rate) : null) : Number(value));
const token = (name) => getComputedStyle(document.documentElement).getPropertyValue(`--${name}`).trim();
const chosen = (id) => $(id).querySelector('[aria-pressed="true"]').value;
const compact = (v) => v.toLocaleString("ko-KR", { notation: "compact", maximumSignificantDigits: 4 });
const fact = (label, value) => el("div", {}, el("dt", {}, label), el("dd", {}, value));

function choose(id, value) {
  for (const button of $(id).children) button.setAttribute("aria-pressed", String(button.value === value));
}

function sheet(heads, rows, texts = []) {
  const cls = (i) => (texts.includes(i) ? { class: "t" } : {});
  return el("div", { class: "table-wrap" }, el("table", {}, el("tr", {}, ...heads.map((h, i) => (h instanceof Node ? h : el("th", cls(i), h)))),
    ...rows.map((row) => el("tr", {}, ...row.map((c, i) => el("td", cls(i), ...[c].flat()))))));
}

function chartTheme() {
  const { fontFamily } = getComputedStyle(document.body);
  const label = { color: token("dim"), fontSize: 11, fontFamily };
  const axis = { axisLine: { lineStyle: { color: token("edge") } }, axisTick: { show: false }, axisLabel: label,
    splitLine: { lineStyle: { color: token("line") } } };
  return { color: [token("fill"), token("second")], textStyle: { fontFamily },
    title: { textStyle: { color: token("dim"), fontSize: 12, fontWeight: 400 } }, legend: { textStyle: label, itemWidth: 10, itemHeight: 10 },
    tooltip: { backgroundColor: token("raised"), borderColor: token("edge"), textStyle: { color: token("text"), fontSize: 12 },
      axisPointer: { lineStyle: { color: token("faint") }, crossStyle: { color: token("faint") } } },
    categoryAxis: { ...axis, splitLine: { show: false } }, valueAxis: axis, timeAxis: { ...axis, splitLine: { show: false } } };
}

function chart(id) {
  if (!window.echarts) return null;
  if (state.charts[id]) state.charts[id].resize();
  else state.charts[id] = echarts.init($(id), chartTheme());
  return state.charts[id];
}

function banners(offline) {
  const box = $("banners");
  const alerts = [];
  const add = (level, text, title = "") => alerts.push(el("span", { class: `alert ${level}`, title }, text));
  const latest = state.latest;
  if (offline) add("bad", "오프라인 또는 서버 오류: 마지막으로 받은 값이며 최신이 아닙니다.");
  if (latest) {
    const day = latest.as_of.slice(0, 10) === new Date().toISOString().slice(0, 10) ? "" : `${latest.as_of.slice(5, 10)} `;
    $("as-of").replaceChildren(`${day}${latest.as_of.slice(11, 16)} UTC `, badge(latest.quality));
    $("as-of").title = `기준 ${utc(latest.as_of)} UTC`;
    const age = Date.now() - Date.parse(latest.as_of);
    if (age > STALE_SNAPSHOT_MS) add("bad", `마지막 스냅샷이 ${Math.round(age / 60000)}분 전입니다. 수집기를 확인하세요.`);
    if (latest.missing_accounts.length) add("bad", `누락/불확정 계좌 ${latest.missing_accounts.length}개 — 0으로 처리하지 않았습니다.`);
    if (latest.completeness === "partial") {
      add(latest.quality === "partial" ? "bad" : "", `NAV 품질 ${qualityName(latest.quality)}(${latest.quality}): 완전한 전체 자산 값이 아닙니다.`);
    }
    if (latest.stale_sources.length) add("", `오래된 데이터 ${latest.stale_sources.length}건`, latest.stale_sources.join("\n"));
  }
  box.className = alerts.some((a) => a.classList.contains("bad")) ? "bad" : "";
  box.replaceChildren(...alerts);
}

const ofNav = (v) => (known(v) ? `NAV의 ${pct(v)}` : "NAV 대비 산출 불가");
const flag = (text) => el("span", { class: "flag" }, text);

async function overview() {
  const latest = state.latest;
  const t = latest.totals;
  const rate = t.usd_krw;
  const states = Object.values(latest.accounts || {});
  const fresh = states.filter((s) => s.status === "fresh").length;
  const metric = (label, value, ...notes) => el("div", {}, el("dt", {}, label), el("dd", {}, value),
    el("dd", { class: "sub" }, ...notes.filter(Boolean).flatMap((n, i) => (i ? [" · ", n] : [n]))));
  const partial = latest.completeness === "partial";
  const noData = states.length > 0 && fresh === 0 && t.nav_krw === null;
  const unvalued = latest.coverage.unvalued_positions;
  const amount = (v, digits) => (noData ? "자료 없음" : money(v, rate, digits));
  const missing = (latest.missing_accounts || []).length;
  const holes = () => [missing ? flag(`누락 계좌 ${missing}개`) : "", unvalued ? flag(`미평가 ${unvalued}건 제외`) : ""];
  const [whole, cents] = money(t.nav_krw, rate).split(".");
  const other = state.currency === "USD" ? (known(t.nav_krw) ? amountText(Number(t.nav_krw), "KRW") : "")
    : known(t.nav_krw) && rate ? amountText(Number(t.nav_krw) / Number(rate), "USD") : "";
  $("nav-total").replaceChildren(el("div", { class: "label" }, "총자산 NAV"),
    el("div", { class: "value" }, whole, cents ? el("small", {}, `.${cents}`) : ""),
    el("div", { class: "muted" }, partial ? flag("부분 값") : "", partial && other ? " · " : "", other, rate ? ` · 환율 ${Number(rate).toLocaleString("ko-KR", { maximumFractionDigits: 2 })}` : ""));
  const leverage = known(latest.effective_leverage) ? `${Number(latest.effective_leverage).toFixed(2)}배` : "산출 불가";
  $("metrics").replaceChildren(
    metric("Gross 익스포저", amount(t.gross, 0), ofNav(latest.totals_pct.gross), ...holes()),
    metric("Net 익스포저", amount(t.net, 0), ofNav(latest.totals_pct.net), ...holes()),
    metric("실배율", leverage, "Gross ÷ NAV", known(latest.effective_leverage) && !latest.effective_leverage_complete ? flag("근사·부분") : ""),
    metric("현금성 자산", amount(latest.cash_total, 0), "리스크 제외", partial ? flag("부분 값") : ""));
  const futures = (latest.derivatives || []).some((d) => d.type === "SWAP");
  $("metrics-more").replaceChildren(
    metric("Long / Short", `${amount(t.long, 0)} / ${amount(t.short, 0)}`, ...holes()),
    ...(futures ? [metric("선물 명목 (Gross)", known(latest.futures_gross) ? amount(latest.futures_gross, 0) : "산출 불가",
      latest.futures_complete === false ? flag("부분 값: 미평가 선물 또는 누락 계좌") : "")] : []),
    metric("계좌 수집", `${fresh}/${states.length}`, fresh < states.length ? flag("최신이 아닌 계좌 있음") : "모두 최신"),
    metric("분류 커버리지", latest.coverage.ratio === null ? "—" : pct(Number(latest.coverage.ratio) * 100),
      latest.coverage.partial ? flag("평가분 기준") : ""));
  overviewDetail(latest, amount);
  $("overview-meta").textContent = `계산 ${utc(latest.retrieved_at)} UTC · rev ${latest.revision} (${latest.revision_kind})`
    + ` · 계산 기준 ${latest.calculation_version || "이전 기준"} · 빌드 ${latest.build ? latest.build.slice(0, 7) : "개발"}`;
  currencies(latest, rate);
  const failed = (await Promise.allSettled([assetHistory(), industries(), riskSummary()])).find((r) => r.status === "rejected");
  if (failed) throw failed.reason;
}

function overviewDetail(latest, amount) {
  const t = latest.totals;
  const c = latest.coverage;
  const inner = latest.etf_internal || {};
  const share = (v) => pct(Number(v) / Number(c.total_abs) * 100);
  const names = new Map([...$("account").options].map((o) => [o.value, o.text]));
  const rows = [["현금성 자산 구성", `현금·예수금 ${amount(t.cash)} · 스테이블코인 ${amount(t.stablecoins)} · MMF·RP·초단기채 ${amount(latest.cash_equivalents)}`]];
  if (Number(inner.cash || 0) || Number(inner.unitemized || 0)) {
    rows.push(["ETF 내부 현금", `${amount(inner.cash)} · 미항목화 잔액 ${amount(inner.unitemized)} (ETF 평가액에 이미 포함되어 현금 합계에 더하지 않음)`]);
  }
  rows.push(["분류 커버리지 분모", `평가된 리스크 Gross ${amount(c.total_abs)} · 미분류·데이터 부족 ${amount(Number(c.total_abs) - Number(c.classified_abs))}`
    + (c.unvalued_positions ? ` · 미평가 ${c.unvalued_positions}건 제외` : "") + (latest.missing_accounts.length ? " · 누락 계좌 제외" : "")]);
  if (known(c.product_level_abs) && Number(c.total_abs)) {
    rows.push(["분류 방식", `상품 단위 ${share(c.product_level_abs)} · 구성종목 분해 ${share(c.look_through_abs)} · 직접 보유 ${share(c.direct_abs)}`]);
  }
  if (latest.missing_accounts.length) rows.push(["누락/불확정 계좌", latest.missing_accounts.map((id) => names.get(id) || id).join(", ")]);
  if (latest.stale_sources.length) rows.push(["오래된 데이터", latest.stale_sources.join(", ")]);
  $("overview-detail-body").replaceChildren(...rows.flatMap(([k, v]) => [el("dt", {}, k), el("dd", {}, v)]));
}

function currencies(latest, rate) {
  const rows = Object.values(latest.currencies || {}).sort((a, b) => Math.abs(Number(b.krw)) - Math.abs(Number(a.krw)));
  const shown = state.currency === "USD" ? "USD 환산" : "원화 환산";
  const some = (partial) => (partial ? [" ", flag("(일부)")] : []);
  $("currency-note").replaceChildren("보유·표시 통화 기준, 레버리지와 선물 명목금액 미반영",
    ...(latest.currency_complete ? [] : [" · ", flag("일부 항목 누락으로 불완전")]));
  const blocks = [sheet(["통화", "구분", "NAV 대비", shown, "원 통화 금액"], rows.map((r) => [
    currencyName(r.currency, known(r.currency_kind)) + (r.peg ? ` · ${r.peg} 연동` : ""), CURRENCY_KIND_KO[r.kind] || r.kind, pct(r.pct_nav),
    [r.krw === null ? "환율 없음" : money(r.krw, rate), ...some(r.krw !== null && r.krw_partial),
      ...(r.excluded ? [" ", flag("NAV 제외(평가 불가 계좌)")] : [])],
    [grouped(r.native), ...some(r.native !== null && r.native_partial)]]), [1])];
  if ((latest.fx_legs || []).length) {
    blocks.push(el("h3", {}, "명시적 FX 포지션"), sheet(["포지션", "통화쌍", "통화", shown, "원 통화 금액"], latest.fx_legs.map((l) => [
      l.position, l.pair, currencyName(l.currency, known(l.currency_kind)), l.krw === null ? "환율 없음" : money(l.krw, rate), grouped(l.native)]), [1, 2]));
  }
  $("overview-currencies").replaceChildren(...blocks);
}

async function industries() {
  const data = await api(`/v1/exposures?level=category&measure=gross&account=*`);
  const rate = data.usd_krw;
  const keys = data.buckets.map((r) => r.key);
  const top = data.buckets.slice(0, 12);
  const max = Math.max(...top.map((r) => Math.abs(Number(r.gross))), 1);
  $("overview-industries").replaceChildren(...top.map((r) => el("li", { title: `Gross ${money(r.gross, rate)}` },
    el("span", { class: "name" }, rowName(r, "category", keys), r.sector ? el("small", {}, ko(r.sector)) : "", Number(r.net) < 0 ? el("small", {}, "순매도") : ""),
    el("span", { class: "num" }, known(r.gross_pct) ? pct(r.gross_pct) : money(r.gross, rate, 0)),
    el("span", { class: "bar" }, el("i", { class: Number(r.net) < 0 ? "neg" : "", style: `width:${Math.abs(Number(r.gross)) / max * 100}%` })))));
  if (!top.length) $("overview-industries").replaceChildren(el("li", { class: "muted" }, "리스크 익스포저 없음"));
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
  $("exposure-period").scrollIntoView({ block: "nearest" });
}

async function drawPeriod() {
  const p = state.period;
  if (!p) {
    $("exposure-period").hidden = true;
    return;
  }
  const end = new Date(state.replay && p.end || Date.now());
  p.end = end.getTime();
  const start = new Date(end.getTime() - 7 * 86400000);
  const params = new URLSearchParams({ entity: p.key, level: p.level, account: p.account, from: start.toISOString(),
    to: end.toISOString(), resolution: "1h" });
  const data = await api(`/v1/exposures/history?${params}`);
  $("exposure-period").hidden = false;
  $("exposure-period-title").textContent = `${ko(p.key, p.level)} · 7일 Gross/Net`;
  const c = chart("exposure-period-chart");
  if (!c) return;
  const pick = (field) => data.points.map((x) => [x.as_of, x.bucket ? convert(x.bucket[field], x.usd_krw) : null]);
  c.setOption({ tooltip: { trigger: "axis", valueFormatter: (v) => (known(v) ? amountText(v) : "—") }, legend: { left: 0 },
    grid: { left: 8, right: 16, top: 32, bottom: 8, containLabel: true }, xAxis: { type: "time", axisLabel: { hideOverlap: true } },
    yAxis: { type: "value", axisLabel: { formatter: compact } },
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
    $("exposure-chart").style.height = `${Math.max(120, top.length * 24 + 34)}px`;
    c.resize();
    c.setOption({ tooltip: { valueFormatter: (v) => (known(v) ? amountText(v) : "—") }, grid: { left: 4, right: 20, top: 4, bottom: 4, containLabel: true },
      xAxis: { type: "value", axisLabel: { hideOverlap: true, formatter: compact } },
      yAxis: { type: "category", inverse: true, axisLabel: { interval: 0, width: 110, overflow: "truncate" }, data: top.map((r) => rowName(r, data.level, keys)) },
      series: [{ type: "bar", barMaxWidth: 12, data: top.map((r) => {
        const v = convert(r.value, rate);
        return { value: v, itemStyle: { color: token(v < 0 ? "second" : "fill") } };
      }) }] }, true);
  }
  const cell = (r, field) => el("td", Number(r[field]) ? {} : { class: "zero" }, money(r[field], rate, 0));
  const head = (label, on) => el("th", on ? { class: "on" } : {}, label);
  const title = { gross: "Gross", net: "Net", long: "Long", short: "Short" };
  const table = el("table", {}, el("tr", {}, el("th", {}, "항목"), head(`${title[data.measure]} % NAV`, true), head("Gross 구성비"),
    ...Object.keys(title).map((f) => head(title[f], f === data.measure)), el("th", { class: "t" }, "품질"), el("th", {}, "")));
  for (const r of rows) {
    const expandable = (r.sub_industries || []).length + (r.entities || []).length + (r.indices || []).length > 0;
    const open = expandable && state.open.has(r.key);
    const name = data.level === "asset_class" && r.key !== state.parentClass
      ? el("button", { class: "link", type: "button", onclick: () => { state.parentClass = r.key; $("level").value = "category"; refresh(); } },
        ko(r.label))
      : expandable ? el("button", { class: "link", type: "button", "aria-expanded": String(open),
        onclick: () => { state.open[open ? "delete" : "add"](r.key); refresh({ replay: true }); } }, `${open ? "▾" : "▸"} ${rowName(r, data.level, keys)}`)
        : el("span", {}, rowName(r, data.level, keys));
    table.append(el("tr", {}, el("td", {}, name, r.sector ? el("span", { class: "parent" }, ko(r.sector)) : ""),
      el("td", {}, pct(r[`${data.measure}_pct`])), el("td", {}, pct(r.share_of_gross_pct)),
      ...Object.keys(title).map((f) => cell(r, f)), el("td", { class: "t" }, badge(r.quality)),
      el("td", {}, el("button", { class: "link", type: "button", onclick: () => period(r).catch(() => banners(true)) }, "7일 추이"))));
    if (open) table.append(el("tr", { class: "detail-row" }, el("td", { colspan: "9" }, details(r, rate, data.measure))));
  }
  const d = data.denominators || {};
  $("exposure-facts").replaceChildren(...(data.status === "missing" ? [flag("이 계좌는 해당 시각에 누락 상태입니다.")] : [
    fact("기준", `${utc(data.as_of)} UTC`), ...(data.completeness === "partial" ? [fact("상태", flag("부분 값"))] : []),
    fact("NAV (비율 분모)", d.nav_ratios_defined ? money(d.nav, rate, 0) : flag("미확정")),
    fact("리스크 Gross (구성비 분모)", `${money(d.gross, rate, 0)}, 현금성 자산 제외`),
    fact("실배율", [known(data.effective_leverage) ? `${Number(data.effective_leverage).toFixed(2)}배` : "산출 불가",
      known(data.effective_leverage) && !data.effective_leverage_complete ? " (근사·부분)" : ""].join("")),
    ...(data.coverage && data.coverage.unvalued_positions ? [fact("미평가", flag(`${data.coverage.unvalued_positions}건 제외`))] : [])]));
  $("exposure-table").replaceChildren(el("div", { class: "table-wrap" }, table));
  const fmt = (v, suffix = "") => (known(v) ? `${Number(v).toFixed(2)}${suffix}` : "산출 불가");
  $("exposure-derivatives").replaceChildren(...((data.derivatives || []).length ? [el("h3", {}, "선물·파생 포지션"),
    sheet(["포지션", "종류", "방향", "명목", "설정 레버리지", "배정 증거금", "개시증거금 요구액", "마진 방식", "포지션 실배율", "미실현손익"],
      data.derivatives.map((d) => [d.position, d.type || "—", d.side === "long" ? "매수" : d.side === "short" ? "매도" : "미평가",
        d.notional_krw === null ? "미평가" : money(d.notional_krw, rate), d.configured_leverage ? `${d.configured_leverage}배` : "—",
        d.margin === null ? "—" : `${grouped(d.margin)} ${d.margin_currency || ""}`,
        d.initial_margin_requirement ? `${grouped(d.initial_margin_requirement)} ${d.margin_currency || ""}` : "—",
        d.margin_mode === "isolated" ? "격리" : d.margin_mode === "cross" ? "교차" : "—", fmt(d.position_leverage, "배"),
        d.upnl === null ? "—" : `${grouped(d.upnl)} ${d.margin_currency || ""}`.trim()]), [1, 2])] : []));
  await drawPeriod();
}

async function accounts() {
  const data = await loadAccountOptions();
  $("account-list").replaceChildren(sheet(["계좌", "상태", "NAV 품질", "마지막 성공 (UTC)", "마지막 시도"], data.accounts.map((a) => {
    const s = a.state || {};
    return [[el("button", { class: "link", type: "button", onclick: () => { state.account = a; positions(); } }, a.label), el("span", { class: "parent" }, a.provider)],
      badge(s.status || "missing"), badge(s.nav_quality), utc(a.last_success), a.last_attempt ? `${a.last_attempt.status} ${a.last_attempt.error_code || ""}` : "—"];
  }), [1, 2]));
  if (state.account) await positions();
  await etf();
}

async function positions() {
  const account = state.account;
  const seq = ++state.seq;
  try {
    const data = await api(`/v1/accounts/${account.account_id}/positions`);
    if (seq !== state.seq || state.account !== account) return;
    const cash = Object.entries(data.cash).map(([c, v]) => `${c} ${grouped(v)}`).join(", ") || "없음";
    $("positions").replaceChildren(el("h3", {}, `${account.label} 보유 종목`), el("dl", { class: "facts inline" },
      fact("포지션 기준", `${utc(data.positions_as_of)} UTC`), fact("NAV", badge(data.nav_quality)), fact("현금", cash), fact("현금 품질", badge(data.cash_quality))),
    sheet(["종목", "수량", "가격", "평가액", "통화"], data.positions.map((p) => [[p.symbol, el("span", { class: "parent" }, p.venue)], grouped(p.quantity),
      grouped(p.price), grouped(p.market_value), p.currency ?? "—"])));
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
    $("etf-list").replaceChildren(el("p", { class: "note" }, "등록된 ETF 구성 데이터가 없습니다. 상품 정보로도 자산군을 확인할 수 없는 ETF는 데이터 부족으로 표시됩니다."));
    $("holdings").replaceChildren();
    return;
  }
  $("etf-list").replaceChildren(sheet(["ETF", "출처", "레버리지", "리밸런싱 규칙"], data.etfs.map((e) => [
    el("button", { class: "link", type: "button", onclick: () => { state.etf = e; state.etfOffset = 0; holdings(); } }, e.symbol),
    e.source_kind || "—", e.leverage || "—", e.rebalance_rule || "—"]), [1, 3]));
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
    const table = sheet(["구성", "종류", "비중", "수량"], data.holdings.map((h) => [h.raw_name || h.component_key, h.kind, h.weight ?? "—",
      grouped(h.quantity)]), [1]);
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
    $("holdings").replaceChildren(el("h3", {}, e.symbol), el("p", { class: "note" },
      `${v.source_kind} · 기준일 ${v.as_of_date} · 적용 ${utc(v.effective_at)} UTC (${v.effective_basis}) · 공개 ${v.published_at ?? "—"}`
      + ` · 확보 ${v.retrieved_at} · 커버리지 ${v.coverage ?? "—"} · 레버리지 ${e.leverage ?? "없음"}`),
    el("h4", {}, "리밸런싱"), related.length ? eventList : el("p", { class: "muted" }, "추적 중인 이벤트 없음"), table, pager);
  } catch (error) {
    if (!(error instanceof AuthError) && !(error instanceof Superseded) && seq === state.etfSeq) {
      $("holdings").replaceChildren(el("h3", {}, e.symbol), errorBox(error));
    }
  }
}

const views = { overview, exposure, accounts, risk };

async function refresh({ poll = false, replay = false } = {}) {
  if (!state.authenticated || (poll && state.inflight)) return;
  const generation = ++state.generation;
  const { view } = state;
  state.inflight = true;
  state.replay = replay;
  try {
    state.latest = await api("/v1/portfolio/latest");
    await views[view]();
    if (generation !== state.generation) return;
    if (!replay) state.fetchedAt[view] = Date.now();
    banners(false);
  } catch (error) {
    if (generation === state.generation && !(error instanceof AuthError) && !(error instanceof Superseded)
      && error.name !== "AbortError") banners(true);
  } finally {
    if (generation === state.generation) state.inflight = state.replay = false;
  }
}

function schedule() {
  clearInterval(state.timer);
  state.timer = state.authenticated && document.visibilityState === "visible" ? setInterval(() => refresh({ poll: true }), POLL_MS) : null;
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
  state.served.clear();
  state.fetchedAt = {};
  state.riskSummary = null;
  cashFlow = null;
  clearHistory();
  state.seq += 1;
  for (const id of ["account", "risk-account"]) $(id).replaceChildren(el("option", { value: "*" }, "전체 계좌"));
  for (const c of Object.values(state.charts)) c.dispose();
  state.charts = {};
  for (const id of ["nav-total", "metrics", "metrics-more", "risk-summary", "overview-detail-body", "overview-meta", "history-readout", "history-status",
    "history-notes", "overview-industries", "overview-currencies", "currency-note", "as-of", "banners", "exposure-facts", "exposure-table", "exposure-path",
    "exposure-derivatives", "exposure-period-title", "account-list", "positions", "etf-list", "holdings", "risk-note", "risk-cards", "risk-matrix",
    "risk-methods", "risk-table", "risk-detail-title", "risk-detail-note", "risk-securities"]) {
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
async function show(view) {
  state.view = view;
  for (const b of document.querySelectorAll("nav button")) b.classList.toggle("active", b.dataset.view === view);
  for (const section of document.querySelectorAll(".view")) section.hidden = section.id !== view;
  window.scrollTo(0, 0);
  if (state.fetchedAt[view]) await refresh({ replay: true });
  if (state.view === view && Date.now() - (state.fetchedAt[view] || 0) >= POLL_MS) await refresh();
}

function restyle() {
  for (const c of Object.values(state.charts)) c.dispose();
  state.charts = {};
  refresh({ replay: true });
}

$("home").addEventListener("click", () => show("overview"));
$("to-exposure").addEventListener("click", () => show("exposure"));
for (const button of document.querySelectorAll("nav button")) button.addEventListener("click", () => show(button.dataset.view));
$("level").addEventListener("change", () => { state.period = null; state.parentClass = null; refresh(); });
$("account").addEventListener("change", () => { state.period = null; refresh(); });
$("risk-group").addEventListener("change", () => { state.benchmark = null; refresh(); });
for (const id of ["measure", "at", "risk-horizon", "risk-account"]) $(id).addEventListener("change", () => refresh());
choose("range", "1");
choose("currency", state.currency);
$("currency").addEventListener("click", ({ target }) => {
  if (!target.value || target.value === state.currency) return;
  state.currency = target.value;
  choose("currency", target.value);
  savePref("currency", target.value);
  refresh({ replay: true });
});
$("range").addEventListener("click", ({ target }) => {
  if (!target.value) return;
  choose("range", target.value);
  refresh({ replay: true });
});
$("interval").addEventListener("change", () => refresh({ replay: true }));
$("theme").addEventListener("click", () => {
  const theme = document.documentElement.dataset.theme === "dark" ? "light" : "dark";
  savePref("theme", theme);
  applyTheme(theme);
  restyle();
});
$("history-latest").addEventListener("click", latestCandle);
$("history-scale").addEventListener("click", () => {
  past.series.priceScale().applyOptions({ autoScale: true });
  scaleState();
});
document.addEventListener("visibilitychange", () => { schedule(); if (document.visibilityState === "visible") refresh(); });
window.addEventListener("online", online);
window.addEventListener("offline", () => banners(true));
window.addEventListener("resize", () => Object.values(state.charts).forEach((c) => c.resize()));
if ("serviceWorker" in navigator) navigator.serviceWorker.register("/sw.js");
state.controller = new AbortController();
boot();
