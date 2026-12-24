"use strict";

const RISK_REASON_KO = {
  estimate_pending: "추정 대기", estimate_expired: "추정치 기한 지남", insufficient_history: "상장 이력 부족",
  missing_prices: "가격 자료 누락", no_price_history: "가격 이력 없음", missing_fx: "환율 자료 누락", benchmark_history: "현재 지수 기준 이력 부족",
  benchmark_missing: "벤치마크 자료 누락", no_variation: "변동 없음", unvalued: "평가액 없음", derivative: "파생상품 제외",
  crypto: "암호화폐 제외", fx: "외환 제외", unsupported_instrument: "지원하지 않는 상품",
};
const RISK_CONVENTION_KO = {
  us_close_split_adjusted: "미국 정규장 종가 · 가격수익률(분할·큰 분배 조정, 일반 배당 제외)",
  kr_krx_nxt_close_vendor_adjusted: "한국 종가(NXT 거래 종목은 20시까지 포함) · 제공사 조정수익률(ETF 분배금 조정, 주식 배당 제외)",
};
const RISK_PROVIDER_KO = { toss: "토스", kiwoom: "키움" };
const RISK_ALIGNMENT_KO = { same_us_session: "미국 같은 날 종가", previous_us_session: "직전 미국장 종가·그날 연준 환율(미고시일은 직전 고시)" };
const RISK_PAST_MS = 10 * 60 * 1000;
const HORIZON_KO = { monthly: "5년 월간", weekly: "2년 주간" };
const beta = (v) => (v === null || v === undefined ? "산출 불가" : Number(v).toFixed(2));
const riskReason = (code) => RISK_REASON_KO[code] || code;

function riskQuery() {
  return new URLSearchParams({ account: $("risk-account").value, horizon: $("risk-horizon").value });
}

async function risk() {
  if ($("risk-account").options.length <= 1) await loadAccountOptions();
  const data = await api(`/v1/risk?${riskQuery()}`);
  const rows = data.benchmarks.filter((b) => b.group === $("risk-group").value);
  const rate = data.usd_krw;
  const left = Object.entries(data.excluded).map(([k, v]) => `${riskReason(k)} ${v.count}건`
    + (Number(v.value) ? ` ${money(v.value, rate)}` : ""));
  $("risk-note").textContent = !data.benchmarks.length ? "아직 기록된 리스크 자료가 없습니다."
    : [`기준 ${utc(data.as_of)} UTC`, HORIZON_KO[data.horizon],
      data.status === "ok" ? `NAV ${money(data.nav, rate)}` : "NAV 미확정: 포트폴리오 베타는 표시하지 않음", ...left,
      "벤치마크마다 따로 추정한 민감도이므로 서로 더할 수 없음"].join(" · ");
  const c = chart("risk-chart");
  if (c) {
    $("risk-chart").style.height = `${Math.max(140, rows.length * 26 + 40)}px`;
    c.resize();
    c.setOption({ backgroundColor: "transparent", tooltip: {}, grid: { left: 8, right: 32, top: 8, bottom: 8, containLabel: true },
      xAxis: { type: "value", axisLabel: { hideOverlap: true, formatter: (v) => v.toLocaleString("ko-KR", { notation: "compact" }) } },
      yAxis: { type: "category", inverse: true, axisLabel: { interval: 0 }, data: rows.map((r) => r.label) },
      series: [{ type: "bar", name: "베타 조정 익스포저", data: rows.map((r) => convert(r.exposure, rate)) }] }, true);
  }
  const table = el("table", {}, el("tr", {}, el("th", {}, "벤치마크"), el("th", {}, "베타"), el("th", {}, "베타 조정 금액"),
    el("th", {}, "% NAV"), el("th", {}, "추정 비중"), el("th", { class: "opt" }, "종목")));
  for (const r of rows) {
    table.append(el("tr", {}, el("td", {}, el("button", { class: "link", type: "button",
      onclick: async () => { state.benchmark = r.id; await refresh(); $("risk-detail").scrollIntoView({ block: "start" }); } }, r.label), el("span", { class: "muted parent" }, `${r.index} · ${r.proxy}`)),
    el("td", {}, beta(r.beta), r.beta !== null && !r.complete ? el("span", { class: "muted parent" }, "부분") : "",
      r.reason ? el("span", { class: "muted parent" }, riskReason(r.reason)) : ""),
    el("td", {}, r.exposure === null ? "산출 불가" : money(r.exposure, rate)),
    el("td", {}, r.beta === null ? "정의되지 않음" : pct(Number(r.beta) * 100)),
    el("td", {}, r.coverage_pct === null ? "—" : `${Number(r.coverage_pct).toFixed(1)}%`),
    el("td", { class: "opt" }, `${r.estimated}/${r.supported}`)));
  }
  $("risk-table").replaceChildren(table);
  if (state.benchmark) await riskDetail();
  else $("risk-detail").hidden = true;
}

async function riskDetail() {
  const id = state.benchmark;
  const pastPath = `/v1/risk/${id}/history?days=366&${riskQuery()}`;
  const kept = state.riskPast && state.riskPast.path === pastPath && Date.now() - state.riskPast.at < RISK_PAST_MS;
  const [data, past] = await Promise.all([api(`/v1/risk/${id}?${riskQuery()}`), kept ? state.riskPast.past : api(pastPath)]);
  if (id !== state.benchmark) return;
  if (!kept) state.riskPast = { path: pastPath, at: Date.now(), past };
  const b = data.benchmark;
  const rate = data.usd_krw;
  $("risk-detail").hidden = false;
  $("risk-detail-title").textContent = `${b.label} · ${HORIZON_KO[data.horizon]}`;
  $("risk-detail-note").textContent = [`지수 ${b.index}`, `가격 자료 ${b.proxy}`,
    b.valid_from ? `현재 지수 적용일 ${b.valid_from}` : "", `필요 수익률 ${data.observations_required}개`,
    "USD 단순수익률, 절편 포함 단일 회귀"].filter(Boolean).join(" · ");
  const table = el("table", {}, el("tr", {}, ...["종목", "계좌", "평가액", "베타", "기여 금액", "R²", "표준오차", "관측", "추정 기간", "자료"]
    .map((h) => el("th", {}, h))));
  for (const s of data.securities) {
    const span = s.window_start ? `${s.window_start} ~ ${s.window_last}` : "—";
    const source = s.provider ? `${RISK_PROVIDER_KO[s.provider] || s.provider}` : "—";
    table.append(el("tr", {}, el("td", {}, s.symbol, s.reason ? el("span", { class: "muted parent" }, riskReason(s.reason)
      + (s.reason === "insufficient_history" ? ` (${s.available}/${data.observations_required})` : "")) : ""),
    el("td", {}, s.account_label), el("td", {}, money(s.value, rate)), el("td", {}, beta(s.beta)),
    el("td", {}, s.exposure === null ? "—" : money(s.exposure, rate)), el("td", {}, s.r2 === null || s.r2 === undefined ? "—" : Number(s.r2).toFixed(2)),
    el("td", {}, s.standard_error === undefined ? "—" : Number(s.standard_error).toFixed(3)), el("td", {}, s.observations ?? "—"),
    el("td", {}, span), el("td", {}, source)));
  }
  const used = data.securities.filter((s) => s.convention);
  const notes = [...new Set(used.map((s) => `${RISK_CONVENTION_KO[s.convention] || s.convention} · 정렬 ${RISK_ALIGNMENT_KO[s.alignment] || s.alignment}`))];
  $("risk-securities").replaceChildren(table, ...notes.map((n) => el("p", { class: "muted" }, n)));
  const c = chart("risk-history-chart");
  if (!c) return;
  const points = past.points.filter((p) => p.exposure !== null);
  c.setOption({ backgroundColor: "transparent", title: { text: "일별 기록", textStyle: { fontSize: 12 } }, tooltip: { trigger: "axis" },
    xAxis: { type: "time", axisLabel: { hideOverlap: true } },
    yAxis: { type: "value", scale: true, axisLabel: { formatter: (v) => v.toLocaleString("ko-KR", { notation: "compact", maximumSignificantDigits: 5 }) } },
    series: [{ name: "베타 조정 금액", type: "line", showSymbol: points.length < 30, data: points.map((p) => [p.as_of, convert(p.exposure, p.usd_krw)]) }] }, true);
}
