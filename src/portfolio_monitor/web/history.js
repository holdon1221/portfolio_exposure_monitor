"use strict";

const MAX_CANDLES = 10000;
const CHUNK_SLOTS = 2000;
const MINUTE_MS = 60000;
const LATE_MS = 15 * MINUTE_MS;
const TAIL_MS = 2 * 60 * MINUTE_MS;
const RELOAD_MS = 30 * MINUTE_MS;
const MIN_FIT_PX = 3;
const SLOT_PX = 7;
const MIN_SLOTS = 40;
const RIGHT_SLOTS = 4;
const STEP_MS = Object.fromEntries(Object.entries({ "3m": 3, "5m": 5, "15m": 15, "1h": 60, "4h": 240, "1d": 1440 })
  .map(([k, v]) => [k, v * MINUTE_MS]));
const utc = (s) => (s ? `${s.slice(0, 10)} ${s.slice(11, 16)}` : "—");
const utcMs = (ms) => utc(new Date(ms).toISOString());

function barStart(ms, interval) {
  const step = STEP_MS[interval];
  if (step) return ms - ms % step;
  const d = new Date(ms);
  if (interval === "1w") return Date.UTC(d.getUTCFullYear(), d.getUTCMonth(), d.getUTCDate() - (d.getUTCDay() + 6) % 7);
  return Date.UTC(d.getUTCFullYear(), interval === "1M" ? d.getUTCMonth() : 0, 1);
}

function barNext(ms, interval) {
  if (STEP_MS[interval]) return ms + STEP_MS[interval];
  const d = new Date(ms);
  if (interval === "1w") return ms + 7 * 1440 * MINUTE_MS;
  return interval === "1M" ? Date.UTC(d.getUTCFullYear(), d.getUTCMonth() + 1, 1) : Date.UTC(d.getUTCFullYear() + 1, 0, 1);
}

function slotsOf(segments, interval, currency) {
  const slots = [];
  if (!segments.length) return slots;
  const found = new Map();
  let first = Infinity;
  for (const s of segments) {
    for (const b of s.bars) {
      const at = Date.parse(b.start);
      first = Math.min(first, at);
      const own = currency === "USD" ? b.usd && { ...b, ...b.usd } : b;
      if (own) found.set(at, own);
    }
  }
  const earliest = segments[0].earliest ? barStart(Date.parse(segments[0].earliest), interval) : Infinity;
  const end = segments.at(-1).to;
  for (let at = Math.min(first, Math.max(segments[0].from, earliest)); at < end; at = barNext(at, interval)) {
    slots.push({ at, bar: found.get(at) || null });
  }
  return slots;
}

function slotOf(slots, ms, interval) {
  if (!slots.length) return 0;
  if (ms <= slots[0].at) return -0.5;
  let low = 0;
  let high = slots.length - 1;
  while (low < high) {
    const mid = (low + high + 1) >> 1;
    if (slots[mid].at <= ms) low = mid;
    else high = mid - 1;
  }
  const { at } = slots[low];
  return low - 0.5 + Math.min(1, (ms - at) / (barNext(at, interval) - at));
}

function trimmed(segments, side) {
  const kept = [...segments];
  const candles = () => kept.reduce((n, s) => n + s.bars.length, 0);
  while (kept.length > 1 && candles() > MAX_CANDLES) kept[side === "newest" ? "pop" : "shift"]();
  return kept;
}

const past = { key: null, segments: [], slots: [], byTime: new Map(), live: true, capped: false, pressed: false, token: 0, chart: null, series: null,
  currency: null, theme: null, touched: false, busy: null, loadedAt: 0, gaps: [], drawn: "" };

async function segment(from, to, interval) {
  const body = await api(`/v1/portfolio/ohlc?from=${new Date(from).toISOString()}&to=${new Date(to).toISOString()}&interval=${interval}`,
    { guarded: false });
  return { from, to, bars: body.bars, gaps: body.gaps, earliest: body.earliest, excluded: body.excluded_minutes,
    compacted: body.compacted_minutes_omitted || 0 };
}

const reachesStart = (s) => !s.earliest || s.from <= Date.parse(s.earliest);
const chunkMs = (interval) => (STEP_MS[interval] || Infinity) * CHUNK_SLOTS;
const priceText = (v) => v.toLocaleString("ko-KR", { maximumFractionDigits: Math.abs(v) < 1000 ? 2 : 0 });

function gapPainter() {
  const renderer = { draw: (target) => target.useBitmapCoordinateSpace(({ context, bitmapSize, horizontalPixelRatio }) => {
    const scale = past.chart.timeScale();
    const zero = scale.logicalToCoordinate(0);
    const spacing = scale.logicalToCoordinate(1) - zero;
    const place = (slot) => (zero + slot * spacing) * horizontalPixelRatio;
    context.fillStyle = token("gap");
    for (const [a, b] of past.gaps) {
      const x = place(a);
      const width = Math.max(1, place(b) - x);
      if (x < bitmapSize.width && x + width > 0) context.fillRect(x, 0, width, bitmapSize.height);
    }
  }) };
  const view = { zOrder: () => "bottom", renderer: () => renderer };
  return { paneViews: () => [view] };
}

function chartColors() {
  const line = token("line");
  return { layout: { background: { color: token("bg") }, textColor: token("dim"), fontSize: 11,
    fontFamily: getComputedStyle(document.body).fontFamily },
  grid: { vertLines: { color: "transparent" }, horzLines: { color: line } },
  crosshair: { vertLine: { color: token("faint"), labelBackgroundColor: token("dim") },
    horzLine: { color: token("faint"), labelBackgroundColor: token("dim") } },
  rightPriceScale: { borderColor: line }, timeScale: { borderColor: line } };
}

function openChart() {
  if (past.chart) return true;
  if (!window.LightweightCharts) return false;
  const node = $("history-chart");
  const { createChart, CandlestickSeries, CrosshairMode, TrackingModeExitMode } = window.LightweightCharts;
  past.chart = createChart(node, { width: node.clientWidth, height: node.clientHeight,
    localization: { locale: "ko-KR", priceFormatter: priceText, timeFormatter: (t) => `${utcMs(t * 1000)} UTC` },
    crosshair: { mode: CrosshairMode.Normal }, handleScroll: { vertTouchDrag: false },
    trackingMode: { exitMode: TrackingModeExitMode.OnTouchEnd },
    timeScale: { minBarSpacing: 0.02, secondsVisible: false }, rightPriceScale: { scaleMargins: { top: 0.06, bottom: 0.06 } } });
  past.series = past.chart.addSeries(CandlestickSeries, { priceLineVisible: false,
    priceFormat: { type: "custom", formatter: priceText, minMove: 0.01 } });
  past.series.attachPrimitive(gapPainter());
  past.chart.subscribeCrosshairMove((p) => {
    past.hover = p.time ? p.time * 1000 : null;
    readout(past.byTime.get(past.hover));
  });
  past.chart.timeScale().subscribeVisibleLogicalRangeChange((range) => {
    if (!range || !past.slots.length) return;
    const last = past.slots.length - 1;
    $("history-latest").hidden = past.live && range.to >= last - 0.5;
    if (!past.touched) return;
    if (range.from < -1) extend("older");
    else if (!past.live && range.to > last + 1) extend("newer");
  });
  if (!past.wired) wireChart(node);
  past.wired = true;
  return true;
}

function wireChart(node) {
  node.addEventListener("touchstart", (event) => {
    const onAxis = event.touches[0].clientX - node.getBoundingClientRect().left > past.chart.timeScale().width();
    if (past.chart.options().handleScroll.vertTouchDrag !== onAxis) past.chart.applyOptions({ handleScroll: { vertTouchDrag: onAxis } });
  }, { passive: true, capture: true });
  for (const kind of ["pointerdown", "wheel"]) node.addEventListener(kind, () => {
    past.touched = true;
    past.pressed = kind === "pointerdown";
  }, { passive: true, capture: true });
  for (const kind of ["pointerup", "pointercancel"]) window.addEventListener(kind, () => { past.pressed = false; });
  for (const kind of ["pointerup", "touchend", "dblclick"]) node.addEventListener(kind, () => requestAnimationFrame(scaleState), { passive: true });
  new ResizeObserver(() => {
    if (node.clientWidth && node.clientHeight && past.chart) past.chart.resize(node.clientWidth, node.clientHeight);
  }).observe(node);
}

function scaleState() {
  if (past.series) $("history-scale").hidden = past.series.priceScale().options().autoScale;
}

function readout(bar) {
  const shown = bar || past.slots.findLast((s) => s.bar)?.bar;
  if (!shown) {
    $("history-readout").replaceChildren(past.segments.length ? "이 구간에 기록된 NAV가 없습니다" : "");
    return;
  }
  const price = (v) => amountText(Number(v), past.currency).replace(/[$₩]/, "");
  const change = (Number(shown.close) / Number(shown.open) - 1) * 100;
  $("history-readout").replaceChildren(
    el("span", {}, el("b", {}, `${utc(shown.start)} UTC${shown.closed ? "" : " 진행 중"}`),
      `관측 ${shown.samples}회 ${shown.first_at.slice(11, 16)}–${shown.last_at.slice(11, 16)} · 품질 ${qualityName(shown.quality)}`),
    el("span", { class: "ohlc" }, ...[["시", shown.open], ["고", shown.high], ["저", shown.low]].map(([name, v]) =>
      el("span", { class: "pair" }, `${name} `, el("b", {}, price(v)))),
    el("span", { class: "pair" }, "종 ", el("b", { class: change >= 0 ? "up" : "down" }, `${price(shown.close)} ${change >= 0 ? "+" : ""}${change.toFixed(2)}%`))));
}

function draw(fit = false) {
  if (!openChart()) return;
  const scale = past.chart.timeScale();
  const before = scale.getVisibleLogicalRange();
  const old = past.slots;
  past.slots = slotsOf(past.segments, past.interval, past.currency);
  past.byTime = new Map(past.slots.filter((s) => s.bar).map((s) => [s.at, s.bar]));
  past.gaps = [...new Map(past.segments.flatMap((s) => s.gaps).map((g) => [g.from_minute, g])).values()].map((g) =>
    [slotOf(past.slots, Date.parse(g.from_minute), past.interval), slotOf(past.slots, Date.parse(g.to_minute) + MINUTE_MS, past.interval)]);
  const [up, down] = [token("up"), token("down")];
  past.chart.applyOptions({ ...chartColors(), timeScale: { ...chartColors().timeScale, timeVisible: (STEP_MS[past.interval] || Infinity) < 1440 * MINUTE_MS } });
  past.series.applyOptions({ upColor: up, downColor: down, borderUpColor: up, borderDownColor: down, wickUpColor: up, wickDownColor: down });
  past.series.setData(past.slots.map(({ at, bar }) => {
    if (!bar) return { time: at / 1000 };
    const candle = { time: at / 1000, open: Number(bar.open), high: Number(bar.high), low: Number(bar.low), close: Number(bar.close) };
    return bar.closed ? candle : { ...candle, color: token("bg") };
  }));
  const last = past.slots.length - 1;
  if (last >= 0 && (fit || !old.length || !before)) fitRange();
  else if (last >= 0) {
    const following = past.live && before.to >= old.length - 1.5;
    const anchor = old[Math.min(old.length - 1, Math.max(0, Math.round(before.from)))].at;
    const shift = following ? last - (old.length - 1)
      : Math.round(slotOf(past.slots, anchor, past.interval) + 0.5) - old.findIndex((s) => s.at === anchor);
    scale.setVisibleLogicalRange({ from: before.from + shift, to: before.to + shift });
  }
  readout(past.byTime.get(past.hover));
  historyNotes();
}

function fitRange() {
  const last = past.slots.length - 1;
  const plot = Math.max(100, $("history-chart").clientWidth - 80);
  const first = slotOf(past.slots, past.since, past.interval) + 0.5;
  const count = last - first + 1;
  const shown = plot / count >= MIN_FIT_PX ? Math.max(count, MIN_SLOTS) : Math.floor(plot / SLOT_PX);
  past.chart.timeScale().setVisibleLogicalRange({ from: last - shown + 0.5, to: last + Math.max(1, Math.min(RIGHT_SLOTS, shown * 0.03)) });
}

function historyNotes() {
  const all = past.segments;
  if (!all.length) return;
  const candles = past.byTime.size;
  const open = past.slots.filter((s) => s.bar && !s.bar.closed).length;
  const total = (f) => all.reduce((n, s) => n + f(s), 0);
  const count = (n) => n.toLocaleString("ko-KR");
  const compacted = total((s) => s.compacted);
  const partial = total((s) => s.excluded) - compacted;
  const noRate = past.currency === "USD" ? total((s) => s.bars.reduce((n, b) => n + b.samples - (b.usd ? b.usd.samples : 0), 0)) : 0;
  const start = !all[0].earliest ? "기록된 NAV가 없습니다" : reachesStart(all[0]) ? `기록 시작 ${utc(all[0].earliest)}` : "";
  const status = [`${utcMs(past.slots[0]?.at ?? all[0].from)} – ${utcMs(all.at(-1).to)} UTC · ${count(candles)}봉`, start,
    past.gaps.length ? `수집 공백 ${past.gaps.length}구간` : "", partial > 0 ? `NAV 미확정 ${count(partial)}분 제외` : "",
    noRate ? `환율 없는 ${count(noRate)}분 제외` : "", compacted ? `5분 압축 기록 ${count(compacted)}분 제외` : ""].filter(Boolean).join(" · ");
  $("history-status").replaceChildren(status, ...(past.capped ? [el("span", { class: "flag" },
    ` · 한 번에 최대 ${count(MAX_CANDLES)}봉까지 불러옵니다. 차트를 끌면 다른 기간을 이어서 불러옵니다.`)] : []));
  const gaps = [...new Map(all.flatMap((s) => s.gaps).map((g) => [g.from_minute, g])).values()];
  const lines = [open ? `속이 빈 봉 ${open}개는 진행 중` : "", partial > 0 ? `계좌 누락 등으로 전체 NAV를 확인할 수 없는 ${count(partial)}분은 봉에 넣지 않았습니다.` : "",
    noRate ? `환율이 없는 ${count(noRate)}분은 USD 봉에서 제외했습니다.` : "",
    compacted ? `90일이 지나 5분으로 압축된 기록 ${count(compacted)}분은 3분 봉이나 구간 경계에서 제외했습니다.` : "",
    gaps.length ? `수집 공백 (음영, UTC): ${gaps.slice(-20).map((g) => `${utc(g.from_minute)} ~ ${utc(g.to_minute)}`).join(", ")}${
      gaps.length > 20 ? ` 외 ${gaps.length - 20}구간` : ""}` : ""].filter(Boolean);
  $("history-notes").replaceChildren(...lines.map((t) => el("p", { class: "note" }, t)), cashFlowLine());
}

async function settled() {
  for (;;) {
    const from = JSON.stringify(past.chart?.timeScale().getVisibleLogicalRange());
    await new Promise((resolve) => { setTimeout(resolve, 120); });
    if (!past.pressed && from === JSON.stringify(past.chart?.timeScale().getVisibleLogicalRange())) return;
  }
}

async function loading(work) {
  const mine = past.token;
  const busy = past.busy = work(() => mine === past.token);
  try {
    await busy;
  } catch (error) {
    if (mine === past.token) throw error;
  } finally {
    if (past.busy === busy) past.busy = null;
  }
}

function extend(side) {
  if (past.busy || !past.segments.length) return;
  const { interval } = past;
  const older = side === "older";
  if (older && reachesStart(past.segments[0])) return;
  loading(async (current) => {
    let added;
    if (older) {
      const [head] = past.segments;
      const start = barStart(Date.parse(head.earliest), interval);
      added = await segment(barStart(Math.max(start, head.from - chunkMs(interval)), interval), head.from, interval);
    } else {
      const from = past.segments.at(-1).to;
      const tail = barStart(Date.now() - LATE_MS, interval);
      added = await segment(from, from < tail ? Math.min(tail, from + chunkMs(interval)) : Date.now(), interval);
      if (current()) past.live = from >= tail;
    }
    if (!current()) return;
    const joined = older ? [added, ...past.segments] : [...past.segments, added];
    const kept = trimmed(joined, older ? "newest" : "oldest");
    if (kept.length < joined.length) await settled();
    if (!current()) return;
    past.segments = kept;
    if (kept.length < joined.length) {
      past.capped = true;
      if (older) past.live = false;
    }
    draw();
  }).catch(historyFailed);
}

function historyFailed(error) {
  if (error instanceof AuthError || error.name === "AbortError") return;
  past.drawn = "";
  $("history-status").replaceChildren(el("span", { class: "error" }, "차트 자료를 불러오지 못했습니다."));
}

async function openHistory(key, days) {
  past.token += 1;
  Object.assign(past, { key, interval: $("interval").value, live: true, capped: false, touched: false, drawn: "", loadedAt: Date.now(),
    segments: [], slots: [], byTime: new Map(), gaps: [], filled: false });
  if (past.series) past.series.setData([]);
  readout(null);
  $("history-latest").hidden = true;
  $("history-status").replaceChildren();
  $("history-notes").replaceChildren();
  const { interval } = past;
  const now = Date.now();
  past.since = barStart(now - days * 1440 * MINUTE_MS, interval);
  const limit = STEP_MS[interval] ? barStart(now, interval) - (MAX_CANDLES - 1) * STEP_MS[interval] : 0;
  past.oldest = Math.max(past.since, limit);
  const tail = barStart(now - LATE_MS, interval);
  await loading(async (current) => {
    const loaded = await Promise.all([...(past.oldest < tail ? [olderChunk(tail)] : []), segment(tail, now, interval)]);
    if (!current()) return;
    past.segments = loaded;
    past.capped = limit > past.since && !reachesStart({ ...loaded[0], from: limit });
    draw(true);
    await fillHistory(current);
  });
}

function olderChunk(to) {
  const { interval, oldest } = past;
  return segment(Math.max(oldest, barStart(to - Math.min(chunkMs(interval), to), interval)), to, interval);
}

async function fillHistory(current) {
  while (past.segments[0].from > past.oldest && !reachesStart(past.segments[0])) {
    const added = await olderChunk(past.segments[0].from);
    if (!current()) return;
    past.segments = trimmed([added, ...past.segments], "oldest");
    if (past.segments[0] !== added) break;
    draw();
  }
  past.filled = true;
}

async function followHistory() {
  if (!past.live || past.busy || !past.segments.length) return;
  await loading(async (current) => {
    const { interval } = past;
    const now = Date.now();
    const tail = past.segments.at(-1);
    const next = barStart(now - LATE_MS, interval);
    const split = next > tail.from && now - tail.from > LATE_MS + TAIL_MS;
    const all = now - past.loadedAt > RELOAD_MS;
    const kept = [];
    if (all) for (const s of past.segments.slice(0, -1)) kept.push(await segment(s.from, s.to, interval));
    const fresh = await Promise.all(split ? [segment(tail.from, next, interval), segment(next, now, interval)] : [segment(tail.from, now, interval)]);
    await settled();
    if (!current()) return;
    if (all) past.loadedAt = now;
    const segments = [...(all ? kept : past.segments.slice(0, -1)), ...fresh];
    const joined = trimmed(segments, "oldest");
    if (joined.length < segments.length) past.capped = true;
    const seen = JSON.stringify([joined.length, barStart(now, interval), fresh.map((s) => s.bars)]);
    past.segments = joined;
    if (all || seen !== past.drawn) draw();
    past.drawn = seen;
    if (!past.filled) await fillHistory(current);
  });
}

async function assetHistory() {
  const days = Number(chosen("range"));
  const key = `${days}|${$("interval").value}`;
  const [currency, theme] = [state.currency, document.documentElement.dataset.theme];
  const restyled = past.currency !== currency || past.theme !== theme;
  Object.assign(past, { currency, theme });
  if (past.key !== key || !past.segments.length && !past.busy || past.segments.length && Date.now() - past.segments.at(-1).to > chunkMs(past.interval) && past.live && !state.replay) {
    return openHistory(key, days).catch((error) => { historyFailed(error); throw error; });
  }
  if (restyled && past.segments.length) draw();
  if (!state.replay) await followHistory();
}

function clearHistory() {
  past.token += 1;
  if (past.chart) past.chart.remove();
  Object.assign(past, { key: null, segments: [], slots: [], byTime: new Map(), gaps: [], chart: null, series: null, busy: null, drawn: "" });
}

function latestCandle() {
  if (!past.live) {
    past.key = null;
    assetHistory().catch(historyFailed);
    return;
  }
  const scale = past.chart.timeScale();
  const range = scale.getVisibleLogicalRange();
  const to = past.slots.length - 1 + RIGHT_SLOTS;
  scale.setVisibleLogicalRange({ from: to - (range.to - range.from), to });
}

let cashFlow = null;

function cashFlowLine() {
  const key = past.key;
  if (!cashFlow || cashFlow.key !== key) {
    const entry = cashFlow = { key, text: "현금흐름 조정 수익률/MDD 확인 중" };
    const end = Date.now();
    const since = new Date(end - Math.min(365, Number(chosen("range"))) * 1440 * MINUTE_MS);
    api(`/v1/portfolio/history?from=${since.toISOString()}&to=${new Date(end).toISOString()}&resolution=1d`, { guarded: false }).then((hist) => {
      entry.text = hist.cash_flows_complete ? "현금흐름 조정 수익률/MDD를 계산할 수 있습니다."
        : `현금흐름 조정 수익률/MDD 미표시: ${CASH_FLOW_KO[hist.metrics_reason] || hist.metrics_reason}`;
    }, (error) => {
      entry.text = error instanceof AuthError ? "" : "현금흐름 지표를 불러오지 못했습니다.";
      if (cashFlow === entry) cashFlow = null;
    }).then(() => {
      const line = $("history-metrics");
      if (line && key === past.key) line.textContent = entry.text;
    });
  }
  return el("p", { class: "note", id: "history-metrics" }, cashFlow.text);
}
