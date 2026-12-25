"use strict";

const RISK_REASON_KO = {
  estimate_pending: "추정 대기", estimate_expired: "추정치 기한 지남", insufficient_history: "상장 이력 부족",
  missing_prices: "가격 자료 누락", no_price_history: "가격 이력 없음", missing_fx: "환율 자료 누락", benchmark_history: "현재 지수 기준 이력 부족",
  benchmark_missing: "벤치마크 자료 누락", no_variation: "변동 없음", unvalued: "평가액 없음", derivative: "파생상품 제외",
  crypto: "암호화폐 제외", fx: "외환 제외", unsupported_instrument: "지원하지 않는 상품", missing_usd_rate: "USDT 달러 환산 자료 누락",
  unsupported_contract: "지원하지 않는 파생 계약", inverse_contract: "인버스(코인 결제) 계약 미지원", missing_contract_spec: "계약 명세 없음",
  notional_mismatch: "계약 명목금액 불일치", unsupported_currency: "지원하지 않는 통화", no_estimate: "추정된 위험 자산 없음",
};
const RISK_CONVENTION_KO = {
  us_close_split_adjusted: "미국 정규장 종가 · 가격수익률(분할·큰 분배 조정, 일반 배당 제외)",
  kr_krx_nxt_close_vendor_adjusted: "한국 종가(NXT 거래 종목은 20시까지 포함) · 제공사 조정수익률(ETF 분배금 조정, 주식 배당 제외)",
  okx_usdt_price_in_usd: "OKX USDT 현물 종가 × USDT 달러 환산(BTC-USD 지수 ÷ BTC-USDT) · 매일 00:00 UTC(09:00 KST)",
  okx_mark_price_usdt_settled: "OKX 무기한 선물 마크 가격 손익(USDT 결제분만 달러 환산) · 매일 00:00 UTC · 펀딩비 제외",
  fed_h10_noon_rate: "연준 H.10 원/달러 환율",
};
const RISK_PROVIDER_KO = { toss: "토스", kiwoom: "키움", okx: "OKX", fed_h10: "연준" };
const RISK_ALIGNMENT_KO = { same_us_session: "미국 같은 날 종가", previous_us_session: "직전 미국장 종가·그날 연준 환율(미고시일은 직전 고시)",
  korean_close_common_clock: "매주·매월 마지막 한국장 종가 기준 · 미국 종목과 벤치마크는 그 직전 미국장 종가 · 그날 연준 환율(미고시일은 직전 고시)" };
const RISK_PER_MARKET = "risk-2026.1";
const RISK_SECURITIES_ONLY = new Set([RISK_PER_MARKET, "risk-2026.2"]);
const RISK_VIEW_REASON_KO = { incomplete_nav: "NAV 미확정", no_estimate: "추정된 자산 없음", no_variation: "변동 없음: 기여율 정의 안 됨",
  estimate_pending: "추정 대기", benchmark_missing: "S&P 500 비교 자료 없음" };
const RISK_SORTS = { beta: "베타", r2: "결정계수 (R²)", volatility_exposure_pct: "지수 연동 변동성 (연율)" };
const RISK_PAST_MS = 10 * 60 * 1000;
const HORIZON_KO = { monthly: "5년 월간", weekly: "2년 주간" };
const beta = (v) => (v === null || v === undefined ? "산출 불가" : Number(v).toFixed(2));
const known = (v) => v !== null && v !== undefined;
const fixed = (v, digits, unit = "") => (known(v) ? `${Number(v).toFixed(digits)}${unit}` : "—");
const riskReason = (code) => RISK_REASON_KO[code] || code;

function riskQuery() {
  return new URLSearchParams({ account: $("risk-account").value, horizon: $("risk-horizon").value });
}

function riskSorted(rows) {
  const { key, down } = state.riskSort;
  return key ? [...rows].sort((a, b) => known(b[key]) - known(a[key]) || (down ? b[key] - a[key] : a[key] - b[key])) : rows;
}

function riskHeader(key) {
  const sort = state.riskSort;
  const active = sort.key === key;
  return el("th", { "aria-sort": active ? (sort.down ? "descending" : "ascending") : "none" },
    el("button", { class: "link sort", type: "button",
      onclick: () => { state.riskSort = { key, down: active ? !sort.down : true }; refresh({ replay: true }); } },
    `${RISK_SORTS[key]}${active ? (sort.down ? " ▼" : " ▲") : ""}`));
}

const RISK_CONTRACT = " (파생)";
const riskKind = (r) => (r.contract ? "무기한 선물" : { stock: "주식·ETF", asset: "암호화폐·스테이블코인", cash: "현금" }[r.kind] || "기타");
const signed = (v, digits, unit = "") => (known(v) ? `${Number(v) > 0 ? "+" : ""}${Number(v).toFixed(digits)}${unit}` : "—");

const riskName = (r) => r.symbol + (r.contract ? RISK_CONTRACT : r.kind === "cash" ? " 현금" : "");
const RISK_LATE_MS = 10 * 60 * 1000;

function riskLeader(components) {
  return components.reduce((top, r) => (known(r.risk_pct) && r.risk_pct > 0 && (!top || r.risk_pct > top.risk_pct) ? r : top), null);
}

function riskFigures(data) {
  const p = data.portfolio;
  const market = data.market;
  if (!p) return [{ none: "기록된 리스크 자료 없음" }, { none: "기록된 리스크 자료 없음" }];
  const why = (code) => RISK_VIEW_REASON_KO[code] || riskReason(code);
  const partial = Boolean(p.coverage) && !p.coverage.complete;
  const volatility = known(p.volatility_pct) ? `연율화 변동성 ${fixed(p.volatility_pct, 2, "%")}` : "";
  const ratio = market && known(market.relative_volatility)
    ? { value: `${fixed(market.relative_volatility, 2)}×`, note: volatility, partial }
    : { none: [volatility, why(market ? market.reason : "benchmark_missing")].filter(Boolean).join(" · "), partial: partial && Boolean(volatility) };
  const top = riskLeader(p.components);
  const weight = top && (top.contract ? `명목 노출 ${signed(top.exposure_pct, 1, "%")} NAV` : `자산 비중 ${fixed(top.capital_pct, 1, "%")}`);
  const leader = top ? { value: fixed(top.risk_pct, 1, "%"), note: `${riskName(top)} · ${weight}`, partial }
    : { none: why(p.reason || "no_estimate") };
  return [ratio, leader];
}

function drawRiskSummary(figures, data, asOf) {
  const late = data && data.as_of && Date.parse(asOf) - Date.parse(data.as_of) > RISK_LATE_MS ? `기준 ${utc(data.as_of)} UTC` : "";
  const window = data ? `2년 주간${data.window_end ? ` (~${data.window_end})` : ""}` : "";
  const titles = [`${window} USD 수익률로 추정한 포트폴리오 연율화 변동성 ÷ 같은 관측일의 SPY 연율화 변동성${
    data && data.market && known(data.market.volatility_pct) ? ` ${fixed(data.market.volatility_pct, 2, "%")}` : ""}. 베타·상관계수·최대낙폭과 다른 값`,
  `${window} 추정 변동성의 오일러 위험 기여율이 가장 큰 자산. 추정된 자산끼리 합이 100%`];
  $("risk-summary").replaceChildren(...["S&P 500 대비 변동성", "최대 위험 기여"].map((label, i) => {
    const f = figures[i];
    const notes = [f.value ? f.note : f.none, f.partial ? flag("부분 추정") : "", late ? flag(late) : ""].filter(Boolean);
    return el("button", { class: "risk-metric", type: "button", title: titles[i], onclick: openPortfolioRisk }, el("span", { class: "label" }, label),
      el("span", { class: f.value ? "value" : "value none" }, f.value || "산출 불가"),
      el("span", { class: "sub" }, ...notes.flatMap((n, k) => (k ? [" · ", n] : [n]))));
  }));
}

async function riskSummary() {
  const asOf = state.latest.as_of;
  const kept = state.riskSummary;
  if (kept && kept.asOf === asOf) return drawRiskSummary(riskFigures(kept.data), kept.data, asOf);
  try {
    const data = await api("/v1/risk/portfolio?account=*&horizon=weekly");
    state.riskSummary = { asOf, data };
    drawRiskSummary(riskFigures(data), data, asOf);
  } catch (error) {
    if (!(error instanceof AuthError) && !(error instanceof Superseded) && error.name !== "AbortError") {
      drawRiskSummary([{ none: "불러오지 못함" }, { none: "불러오지 못함" }], null, asOf);
    }
    throw error;
  }
}

function openPortfolioRisk() {
  $("risk-group").value = "portfolio";
  $("risk-horizon").value = "weekly";
  $("risk-account").value = "*";
  state.benchmark = null;
  state.fetchedAt.risk = 0;
  show("risk");
}

async function riskPortfolio() {
  const data = await api(`/v1/risk/portfolio?${riskQuery()}`);
  const p = data.portfolio;
  const rate = data.usd_krw;
  const ready = p && p.reason !== "estimate_pending";
  $("risk-detail").hidden = true;
  $("risk-note").classList.toggle("flag", data.status !== "ok");
  $("risk-note").textContent = !p ? "아직 기록된 리스크 자료가 없습니다."
    : [`기준 ${utc(data.as_of)} UTC`, HORIZON_KO[data.horizon] + (data.window_end ? ` (~${data.window_end})` : ""),
      data.status === "ok" ? `NAV ${money(data.nav, rate)}` : "NAV 미확정: 포트폴리오 변동성과 기여도는 표시하지 않음",
      ready ? "" : "포트폴리오 추정 대기"].filter(Boolean).join(" · ");
  const cover = ready ? p.coverage : null;
  const partial = "부분 추정: 전체 위험이 아님";
  $("risk-cards").replaceChildren(...(ready ? [
    ["모델 포트폴리오 변동성 (연율)", fixed(p.volatility_pct, 2, "%"), [p.reason ? RISK_VIEW_REASON_KO[p.reason] : "",
      cover.complete ? "전체 구성 추정" : partial].filter(Boolean).join(" · ")],
    ["추정된 자산", fixed(cover.capital.modeled_pct, 1, "%"), `${cover.capital.modeled_count}/${cover.capital.count}개`],
    ["파생 명목금액 (총)", money(cover.contracts.gross, rate), cover.contracts.count
      ? `추정 ${fixed(cover.contracts.modeled_pct, 1, "%")} · 순 ${money(cover.contracts.net, rate)}` : "보유 없음"],
    ["미배분 차이", money(cover.unattributed, rate), "NAV − 항목 합계"],
  ] : []).map(([label, value, note]) => el("div", {}, el("dt", {}, label), el("dd", {}, value),
    el("dd", { class: "sub" }, note.includes(partial) ? flag(note) : note))));
  const rows = ready ? p.components : [];
  const shown = rows.filter((r) => known(r.risk_pct) || known(r.capital_pct) && Math.abs(r.capital_pct) >= 0.05).slice(0, 30);
  $("risk-chart").hidden = !shown.length;
  const c = shown.length && chart("risk-chart");
  if (c) {
    $("risk-chart").style.height = `${Math.max(160, shown.length * 30 + 60)}px`;
    c.resize();
    const bar = (label, key) => ({ type: "bar", name: label, barMaxWidth: 9, barGap: "15%",
      data: shown.map((r) => (known(r[key]) ? Number(r[key]) : null)) });
    c.setOption({ legend: { top: 0, left: 0 },
      tooltip: { trigger: "axis", axisPointer: { type: "shadow" }, formatter: ([{ dataIndex: i }]) => {
        const r = shown[i];
        return [echarts.format.encodeHTML(riskName(r)), r.contract ? `경제적 노출 ${signed(r.exposure_pct, 1, "%")} NAV` : `자산 비중 ${signed(r.capital_pct, 1, "%")}`,
          `위험 기여율 ${signed(r.risk_pct, 1, "%")}`, r.reason ? riskReason(r.reason) : ""].filter(Boolean).join("<br>");
      } },
      grid: { left: 6, right: 20, top: 28, bottom: 4, containLabel: true },
      xAxis: { type: "value", axisLabel: { hideOverlap: true, formatter: "{value}%" } },
      yAxis: { type: "category", inverse: true, axisLine: { onZero: false }, axisLabel: { interval: 0, width: 110, overflow: "truncate" }, data: shown.map(riskName) },
      series: [bar("자산 비중 (% NAV)", "capital_pct"), bar("위험 기여율 (%)", "risk_pct")] }, true);
  }
  const table = el("table", {}, el("tr", {}, ...["구성 자산", "자산 비중", "위험 기여율", "변동성 기여", "개별 변동성", "경제적 노출", "평가액·명목"].map((h) => el("th", {}, h))));
  for (const r of rows) {
    const why = r.reason ? riskReason(r.reason) + (r.reason === "insufficient_history" ? ` (${r.available}/${data.observations_required})` : "") : "";
    table.append(el("tr", {}, el("td", {}, riskName(r), el("span", { class: "parent" }, [riskKind(r), why].filter(Boolean).join(" · "))),
      el("td", {}, r.contract ? "해당 없음" : signed(r.capital_pct, 1, "%")), el("td", {}, signed(r.risk_pct, 1, "%")),
      el("td", {}, signed(r.contribution_pct, 2, "%p")), el("td", {}, fixed(r.volatility_pct, 1, "%")),
      el("td", {}, signed(r.exposure_pct, 1, "%")), el("td", {}, money(r.value, rate))));
  }
  $("risk-table").replaceChildren(el("div", { class: "table-wrap" }, table));
  const labels = ready && p.correlation ? p.correlation.labels.map(riskName) : [];
  $("risk-correlation").hidden = labels.length < 2;
  const matrix = el("table", {}, el("tr", {}, el("th", {}, ""), ...labels.map((l) => el("th", {}, l))));
  labels.forEach((l, i) => matrix.append(el("tr", {}, el("th", {}, l), ...p.correlation.rows[i].map((v) => el("td",
    { style: `background: color-mix(in srgb, var(--${v < 0 ? "second" : "fill"}) ${Math.round(Math.abs(v) * 50)}%, transparent)` }, v.toFixed(2))))));
  $("risk-matrix").replaceChildren(el("div", { class: "table-wrap" }, matrix));
  const used = [...new Set(rows.filter((r) => r.convention).map((r) => RISK_CONVENTION_KO[r.convention] || r.convention))];
  $("risk-methods").replaceChildren(...used.map((n) => el("p", { class: "note" }, n)));
}

async function risk() {
  if ($("risk-account").options.length <= 1) await loadAccountOptions();
  const whole = $("risk-group").value === "portfolio";
  for (const id of ["risk-cards", "risk-portfolio-help", "risk-methods"]) $(id).hidden = !whole;
  $("risk-benchmark-help").hidden = whole;
  if (whole) return riskPortfolio();
  $("risk-correlation").hidden = true;
  const data = await api(`/v1/risk?${riskQuery()}`);
  const rows = riskSorted(data.benchmarks.filter((b) => b.group === $("risk-group").value));
  const rate = data.usd_krw;
  const left = Object.entries(data.excluded).map(([k, v]) => `${riskReason(k)} ${v.count}건`
    + (Number(v.value) ? ` ${money(v.value, rate)}` : ""));
  $("risk-note").classList.toggle("flag", data.status !== "ok");
  $("risk-note").textContent = !data.benchmarks.length ? "아직 기록된 리스크 자료가 없습니다."
    : [`기준 ${utc(data.as_of)} UTC`, HORIZON_KO[data.horizon] + (data.window_end ? ` (~${data.window_end})` : ""),
      data.status === "ok" ? `NAV ${money(data.nav, rate)}` : "NAV 미확정: 포트폴리오 지표는 표시하지 않음", ...left,
      RISK_SECURITIES_ONLY.has(data.version) ? "주식·ETF만 추정한 이전 방식" : "",
      data.version === RISK_PER_MARKET ? "이전 방식의 추정치: 결정계수와 지수 연동 변동성 (연율)은 새 추정 후 표시" : ""]
      .filter(Boolean).join(" · ");
  $("risk-chart").hidden = false;
  const c = chart("risk-chart");
  if (c) {
    $("risk-chart").style.height = `${Math.max(140, rows.length * 26 + 60)}px`;
    c.resize();
    c.setOption({ title: { text: "지수 연동 변동성 (연율, % NAV)" },
      tooltip: { formatter: ({ dataIndex: i }) => `${rows[i].label}<br>지수 연동 변동성 (연율) ${fixed(rows[i].volatility_exposure_pct, 1, "%")}`
        + `<br>베타 ${beta(rows[i].beta)} · R² ${fixed(rows[i].r2, 2)}<br>벤치마크 변동성 ${fixed(rows[i].benchmark_volatility_pct, 1, "%")}` },
      grid: { left: 0, right: 48, top: 28, bottom: 4, containLabel: true },
      xAxis: { type: "value", axisLabel: { hideOverlap: true, formatter: "{value}%" } },
      yAxis: { type: "category", inverse: true, axisLabel: { interval: 0 }, data: rows.map((r) => r.label) },
      series: [{ type: "bar", name: "지수 연동 변동성 (연율)", barMaxWidth: 12, data: rows.map((r) => r.volatility_exposure_pct),
        label: { show: true, position: "right", color: token("dim"), fontSize: 11, formatter: ({ value }) => fixed(value, 1, "%") } }] }, true);
  }
  const table = el("table", {}, el("tr", {}, el("th", {}, "벤치마크"), ...Object.keys(RISK_SORTS).map(riskHeader),
    el("th", {}, "베타 조정 금액"), el("th", {}, "추정 비중"), el("th", {}, "종목")));
  for (const r of rows) {
    table.append(el("tr", {}, el("td", {}, el("button", { class: "link", type: "button",
      onclick: async () => { state.benchmark = r.id; await refresh(); $("risk-detail").scrollIntoView({ block: "start" }); } }, r.label), el("span", { class: "parent" }, `${r.index} · ${r.proxy}`)),
    el("td", {}, beta(r.beta), r.beta !== null && !r.complete ? el("span", { class: "parent flag" }, "부분") : "",
      r.reason ? el("span", { class: "parent" }, riskReason(r.reason)) : ""),
    el("td", {}, fixed(r.r2, 2)),
    el("td", {}, fixed(r.volatility_exposure_pct, 1, "%")),
    el("td", {}, r.exposure === null ? "산출 불가" : money(r.exposure, rate)),
    el("td", {}, fixed(r.coverage_pct, 1, "%"), known(r.nav_coverage_pct)
      ? el("span", { class: "parent" }, `NAV의 ${fixed(r.nav_coverage_pct, 1, "%")}`) : ""),
    el("td", {}, `${r.estimated}/${r.supported}`)));
  }
  $("risk-table").replaceChildren(el("div", { class: "table-wrap" }, table));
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
    data.summary && known(data.summary.benchmark_volatility_pct)
      ? `벤치마크 연율화 변동성 ${fixed(data.summary.benchmark_volatility_pct, 1, "%")}` : "",
    "USD 단순수익률, 절편 포함 단일 회귀"].filter(Boolean).join(" · ");
  const table = el("table", {}, el("tr", {}, ...["종목", "계좌", "평가액·명목", "베타", "베타 기여 금액", "R²", "표준오차", "관측", "추정 기간", "자료"]
    .map((h) => el("th", {}, h))));
  for (const s of data.securities) {
    const span = s.window_start ? `${s.window_start} ~ ${s.window_last}` : "—";
    const source = s.provider ? `${RISK_PROVIDER_KO[s.provider] || s.provider}` : "—";
    table.append(el("tr", {}, el("td", {}, s.symbol + (s.contract ? RISK_CONTRACT : s.kind === "cash" ? " 현금" : ""), s.reason ? el("span", { class: "parent" }, riskReason(s.reason)
      + (s.reason === "insufficient_history" ? ` (${s.available}/${data.observations_required})` : "")) : ""),
    el("td", {}, s.account_label), el("td", {}, money(s.value, rate)), el("td", {}, beta(s.beta)),
    el("td", {}, s.exposure === null ? "—" : money(s.exposure, rate)), el("td", {}, s.r2 === null || s.r2 === undefined ? "—" : Number(s.r2).toFixed(2)),
    el("td", {}, s.standard_error === undefined ? "—" : Number(s.standard_error).toFixed(3)), el("td", {}, s.observations ?? "—",
      s.early ? el("span", { class: "parent" }, `직전 체결가 ${s.early}회`) : ""),
    el("td", {}, span), el("td", {}, source)));
  }
  const used = data.securities.filter((s) => s.convention);
  const notes = [...new Set(used.map((s) => `${RISK_CONVENTION_KO[s.convention] || s.convention} · 정렬 ${RISK_ALIGNMENT_KO[s.alignment] || s.alignment}`))];
  $("risk-securities").replaceChildren(el("div", { class: "table-wrap" }, table), ...notes.map((n) => el("p", { class: "note" }, n)));
  const c = chart("risk-history-chart");
  if (!c) return;
  const points = past.points.filter((p) => p.exposure !== null);
  const runs = [];
  for (const p of points) {
    if (!runs.length || runs.at(-1)[0].version !== p.version) runs.push([]);
    runs.at(-1).push(p);
  }
  c.setOption({ title: { text: "일별 기록" }, tooltip: { trigger: "axis", valueFormatter: (v) => (known(v) ? amountText(v) : "—") },
    grid: { left: 0, right: 16, top: 30, bottom: 4, containLabel: true }, xAxis: { type: "time", axisLabel: { hideOverlap: true } },
    yAxis: { type: "value", scale: true, axisLabel: { formatter: compact } },
    series: runs.map((run, i) => ({ name: "베타 조정 금액", type: "line", showSymbol: points.length < 30 || run.length === 1, itemStyle: { color: token("fill") },
      data: run.map((p) => [p.as_of, convert(p.exposure, p.usd_krw)]),
      markLine: i ? { silent: true, symbol: "none", data: [{ xAxis: run[0].as_of }], lineStyle: { color: token("faint") }, label: { color: token("dim"), formatter: "추정 방식 변경", position: "insideEndTop" } } : undefined })) }, true);
}
