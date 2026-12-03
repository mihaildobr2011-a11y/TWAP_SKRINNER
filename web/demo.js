/* Демо-терминал TWAP Radar: реальные данные Hyperliquid, виртуальный счёт. */
"use strict";

const $ = (s, el = document) => el.querySelector(s);
const $$ = (s, el = document) => [...el.querySelectorAll(s)];
const esc = s => String(s ?? "").replace(/[&<>"']/g, c => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
const css = v => getComputedStyle(document.documentElement).getPropertyValue(v).trim();
const store = { get(k, d) { try { const v = localStorage.getItem("demo." + k); return v == null ? d : JSON.parse(v); } catch { return d; } },
                set(k, v) { try { localStorage.setItem("demo." + k, JSON.stringify(v)); } catch { } } };

function fmtUsd(v, dp) {
  if (v == null || !isFinite(v)) return "—";
  const a = Math.abs(v), s = v < 0 ? "-" : "";
  if (dp != null) return s + "$" + a.toLocaleString("en-US", { minimumFractionDigits: dp, maximumFractionDigits: dp });
  if (a >= 1e9) return s + "$" + (a / 1e9).toFixed(2) + "B";
  if (a >= 1e6) return s + "$" + (a / 1e6).toFixed(2) + "M";
  if (a >= 1e4) return s + "$" + (a / 1e3).toFixed(1) + "K";
  return s + "$" + a.toLocaleString("en-US", { minimumFractionDigits: 2, maximumFractionDigits: 2 });
}
const usdc = v => v == null || !isFinite(v) ? "—" : v.toLocaleString("en-US", { minimumFractionDigits: 2, maximumFractionDigits: 2 });
function pxDec(px, szDec) {
  if (!px) return 2;
  const sig = 5 - Math.floor(Math.log10(Math.abs(px))) - 1;
  return Math.max(0, Math.min(6 - (szDec ?? 4), sig));
}
function fmtPx(v, szDec) {
  if (v == null || !isFinite(v) || v === 0) return "—";
  const d = pxDec(v, szDec ?? S.mk?.sz_dec ?? 4);
  return v.toLocaleString("en-US", { minimumFractionDigits: d, maximumFractionDigits: d });
}
const fmtSz = (v, d) => v == null || !isFinite(v) ? "—" : Number(v).toLocaleString("en-US", { maximumFractionDigits: d ?? 6 });
const fmtPct = (v, dp = 2) => v == null || !isFinite(v) ? "—" : (v > 0 ? "+" : "") + v.toFixed(dp) + "%";
const sgnCls = v => v > 0 ? "pos" : v < 0 ? "neg" : "muted";
const tstr = ms => ms ? new Date(ms).toLocaleString("ru-RU", { day: "2-digit", month: "2-digit", hour: "2-digit", minute: "2-digit", second: "2-digit" }) : "—";
const hms = ms => new Date(ms).toLocaleTimeString("ru-RU", { hour: "2-digit", minute: "2-digit", second: "2-digit" });
async function api(path, body) {
  const r = await fetch(path, body ? { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(body) } : undefined);
  const d = await r.json().catch(() => ({}));
  if (!r.ok) throw new Error(d.error || ("HTTP " + r.status));
  return d;
}
function toast(text, kind = "") {
  const el = document.createElement("div");
  el.className = "toast " + (kind === "err" ? "warn" : kind === "hot" ? "hot" : "");
  el.innerHTML = `<div class="${kind === "err" ? "neg" : ""}">${esc(text)}</div>`;
  el.onclick = () => el.remove();
  $("#toasts").prepend(el);
  setTimeout(() => el.remove(), kind === "err" ? 6000 : 4000);
  while ($("#toasts").children.length > 5) $("#toasts").lastChild.remove();
}

// ------------------------------------------------------------------ состояние
const S = {
  markets: [], byCoin: {}, coin: store.get("coin", "BTC"), mk: null, acct: store.get("acct", "manual"),
  side: "B", otype: "market", unitUsd: store.get("unitUsd", false), iv: store.get("iv", "15m"),
  bt: store.get("bt", "positions"), bookTab: "book", group: null, md: null, account: null, autoOn: false,
  lastBar: null, priceLines: [], plKey: "",
};

// ------------------------------------------------------------------ рынки
async function loadMarkets() {
  S.markets = await api("/api/demo/markets");
  S.byCoin = Object.fromEntries(S.markets.map(m => [m.coin, m]));
  if (!S.byCoin[S.coin]) S.coin = "BTC";
  renderCoinList();
}
function renderCoinList() {
  const q = $("#coin-q").value.trim().toLowerCase();
  const rows = S.markets.filter(m => !q || m.coin.toLowerCase().includes(q) || m.display.toLowerCase().includes(q)).slice(0, 200);
  $("#coin-list").innerHTML = rows.map(m => `<div class="coin-row ${m.coin === S.coin ? "sel" : ""}" data-coin="${esc(m.coin)}">
    <span><b>${esc(m.display)}</b> <span class="lev-badge">${m.max_lev}x</span></span><span>${fmtPx(m.mark, m.sz_dec)}</span>
    <span class="${sgnCls(m.chg24)}">${fmtPct(m.chg24)}</span><span>${fmtUsd(m.day_vol)}</span><span>${(m.funding * 100).toFixed(4)}%</span></div>`).join("");
}
$("#coin-btn").onclick = e => { e.stopPropagation(); $("#coin-drop").classList.toggle("on"); $("#coin-q").focus(); renderCoinList(); };
$("#coin-q").oninput = renderCoinList;
$("#coin-q").onkeydown = e => { if (e.key === "Enter") { const r = $("#coin-list .coin-row"); if (r) selectCoin(r.dataset.coin); } };
$("#coin-list").onclick = e => { const r = e.target.closest("[data-coin]"); if (r) selectCoin(r.dataset.coin); };
document.addEventListener("click", e => { if (!e.target.closest(".coinsel")) $("#coin-drop").classList.remove("on"); });

function selectCoin(coin) {
  if (!S.byCoin[coin]) return;
  S.coin = coin; S.mk = S.byCoin[coin]; store.set("coin", coin);
  $("#coin-drop").classList.remove("on");
  $("#coin-name").textContent = S.mk.display;
  $("#coin-maxlev").textContent = S.mk.max_lev + "x";
  $$(".unit").forEach(el => el.textContent = baseName());
  $("#o-unit").textContent = S.unitUsd ? "USDC" : baseName();
  document.title = `${S.mk.display} · Демо-биржа`;
  S.md = null; S.group = null;
  $("#asks").innerHTML = $("#bids").innerHTML = $("#trade-rows").innerHTML = "";
  $("#o-px").value = "";
  wsSend({ watch: coin });
  buildGroups();
  loadChart();
  updateForm();
}
const baseName = () => (S.mk?.display || S.coin).split(" ")[0];

// ------------------------------------------------------------------ WebSocket
let ws;
function wsSend(o) { if (ws && ws.readyState === 1) ws.send(JSON.stringify(o)); }
function connect() {
  ws = new WebSocket((location.protocol === "https:" ? "wss://" : "ws://") + location.host + "/ws/demo");
  ws.onopen = () => wsSend({ watch: S.coin, acct: S.acct });
  ws.onclose = () => { $("#feed-dot").classList.add("off"); setTimeout(connect, 1500); };
  ws.onmessage = ev => {
    const m = JSON.parse(ev.data);
    if (m.type === "md" && m.coin === S.coin) onMd(m);
    else if (m.type === "acct") onAcct(m);
    else if (m.type === "event") onEvent(m.event);
    else if (m.type === "signal_open") toast(`Сигнал ${m.signal.side === "B" ? "LONG" : "SHORT"} ${(m.signal.data || {}).target_display || m.signal.coin}${S.autoOn ? " — автотрейдер входит" : ""}`, "hot");
  };
}
function onEvent(ev) {
  if (ev.acct !== S.acct && ev.acct === "auto") { toast("Автотрейдер: " + ev.text, ev.level === "liq" ? "err" : ""); return; }
  toast(ev.text, ev.level === "liq" || ev.level === "warn" ? "err" : "");
  if (["fills", "ohist", "funding"].includes(S.bt)) loadBottom();
}

// ------------------------------------------------------------------ рыночные данные
function onMd(m) {
  S.md = m;
  const mk = S.mk;
  $("#m-mark").textContent = fmtPx(m.mark);
  $("#m-oracle").textContent = fmtPx(m.ctx.oracle);
  const chg = m.ctx.prev ? (m.mark / m.ctx.prev - 1) * 100 : null;
  const ce = $("#m-chg"); ce.textContent = (m.ctx.prev ? fmtPx(m.mark - m.ctx.prev) + " / " : "") + fmtPct(chg); ce.className = sgnCls(chg);
  $("#m-vol").textContent = fmtUsd(m.ctx.vol);
  $("#m-oi").textContent = m.ctx.oi ? fmtUsd(m.ctx.oi * m.mark) : "—";
  const left = 3600 - Math.floor(Date.now() / 1000) % 3600;
  const fe = $("#m-fund");
  fe.innerHTML = `<span class="${sgnCls(m.ctx.funding)}">${((m.ctx.funding || 0) * 100).toFixed(4)}%</span> <span class="muted">${String(Math.floor(left / 60)).padStart(2, "0")}:${String(left % 60).padStart(2, "0")}</span>`;
  if (mk) mk.mark = m.mark;
  if (!S.group) buildGroups();
  renderBook(m.book);
  renderTrades(m.trades);
  chartLive(m);
  updateForm();
}
function buildGroups() {
  const mark = S.md?.mark || S.mk?.mark;
  if (!mark) return;
  const minTick = Math.pow(10, -pxDec(mark, S.mk?.sz_dec ?? 4));
  const opts = [1, 2, 5, 10, 100, 1000].map(k => minTick * k).filter(t => t < mark / 20);
  S.group = opts[0] || minTick;
  $("#book-group").innerHTML = opts.map(t => `<option value="${t}">${+t.toPrecision(6)}</option>`).join("");
}
$("#book-group").onchange = e => { S.group = +e.target.value; if (S.md) renderBook(S.md.book); };
function group(levels, g, up) {
  const out = [];
  for (const [px, sz] of levels) {
    const k = up ? Math.ceil(px / g - 1e-9) * g : Math.floor(px / g + 1e-9) * g;
    const last = out[out.length - 1];
    if (last && Math.abs(last[0] - k) < g / 2) last[1] += sz; else out.push([k, sz]);
  }
  return out;
}
function renderBook(b) {
  if (!b || !b.asks) return;
  const g = S.group || 0.0001;
  const n = 12;
  const asks = group(b.asks, g, true).slice(0, n), bids = group(b.bids, g, false).slice(0, n);
  let ca = 0, cb = 0;
  const ac = asks.map(([p, s]) => [p, s, ca += s]), bc = bids.map(([p, s]) => [p, s, cb += s]);
  const mx = Math.max(ca, cb) || 1;
  const d = S.mk?.sz_dec ?? 4;
  const row = ([p, s, c]) => `<div class="brow" data-px="${p}"><i style="width:${(c / mx * 100).toFixed(1)}%"></i><span>${fmtPx(p)}</span><span>${fmtSz(s, d)}</span><span>${fmtSz(c, d)}</span></div>`;
  $("#asks").innerHTML = ac.slice().reverse().map(row).join("");
  $("#bids").innerHTML = bc.map(row).join("");
  if (b.asks[0] && b.bids[0]) {
    const sp = b.asks[0][0] - b.bids[0][0];
    $("#spread").innerHTML = `<span>Спред</span><b>${fmtPx(sp)}</b><span>${(sp / b.asks[0][0] * 100).toFixed(3)}%</span>`;
  }
}
$("#book").onclick = e => {
  const r = e.target.closest("[data-px]");
  if (!r) return;
  setOtype("limit");
  $("#o-px").value = r.dataset.px;
  updateForm();
};
function renderTrades(list) {
  if (!list || !list.length) return;
  const box = $("#trade-rows");
  const d = S.mk?.sz_dec ?? 4;
  const html = list.slice().reverse().map(([t, px, sz, side]) => `<div class="brow ${side}"><span>${fmtPx(px)}</span><span>${fmtSz(sz, d)}</span><span>${hms(t)}</span></div>`).join("");
  box.insertAdjacentHTML("afterbegin", html);
  while (box.children.length > 80) box.lastChild.remove();
}
$("#book-tabs").onclick = e => {
  const b = e.target.closest("[data-bt]"); if (!b) return;
  S.bookTab = b.dataset.bt;
  $$("#book-tabs [data-bt]").forEach(x => x.classList.toggle("on", x === b));
  $("#book").classList.toggle("hide", S.bookTab !== "book");
  $("#trades").classList.toggle("hide", S.bookTab !== "trades");
};

// ------------------------------------------------------------------ график
let chart, candles;
const IV = { "1m": 60, "5m": 300, "15m": 900, "1h": 3600, "4h": 14400, "1d": 86400 };
const TZ = -new Date().getTimezoneOffset() * 60;
function initChart() {
  if (!window.LightweightCharts) { $("#chart").innerHTML = '<div class="empty">Библиотека графиков не загрузилась (нет доступа к unpkg.com)</div>'; return; }
  chart = LightweightCharts.createChart($("#chart"), {
    autoSize: true,
    layout: { background: { type: "solid", color: "transparent" }, textColor: css("--muted"), fontSize: 11 },
    grid: { vertLines: { color: css("--grid") }, horzLines: { color: css("--grid") } },
    timeScale: { timeVisible: true, secondsVisible: false, borderColor: css("--line"), rightOffset: 6 },
    rightPriceScale: { borderColor: css("--line") }, crosshair: { mode: 0 },
    localization: { priceFormatter: p => fmtPx(p) },
  });
  candles = chart.addCandlestickSeries({ upColor: css("--buy"), downColor: css("--sell"), borderVisible: false, wickUpColor: css("--buy"), wickDownColor: css("--sell") });
}
let chartReq = 0;
async function loadChart() {
  if (!chart) return;
  const id = ++chartReq;
  const step = IV[S.iv] * 1000;
  const end = Date.now(), start = end - step * 400;
  try {
    const rows = await fetch(`/api/candles?coin=${encodeURIComponent(S.coin)}&interval=${S.iv}&start=${start}&end=${end}`).then(r => r.json());
    if (id !== chartReq) return;
    if (!Array.isArray(rows) || !rows.length) { setTimeout(() => { if (id === chartReq) loadChart(); }, 3000); return; }
    const data = rows.map(c => ({ time: c.time + TZ, open: c.open, high: c.high, low: c.low, close: c.close }));
    candles.setData(data);
    candles.applyOptions({ priceFormat: { type: "price", precision: pxDec(data.at(-1)?.close || 1, S.mk?.sz_dec), minMove: Math.pow(10, -pxDec(data.at(-1)?.close || 1, S.mk?.sz_dec)) } });
    S.lastBar = data.at(-1) || null;
    chart.timeScale().scrollToRealTime();
    S.plKey = "";
    drawPriceLines();
  } catch { }
}
function chartLive(m) {
  if (!candles || !S.lastBar) return;
  const step = IV[S.iv];
  const pts = (m.trades || []).map(t => [Math.floor(t[0] / 1000), t[1]]);
  if (!pts.length && m.mid) pts.push([Math.floor(Date.now() / 1000), m.mid]);
  for (const [ts, px] of pts) {
    const bt = Math.floor(ts / step) * step + TZ;
    if (bt < S.lastBar.time) continue;
    if (bt > S.lastBar.time) S.lastBar = { time: bt, open: S.lastBar.close, high: px, low: px, close: px };
    else S.lastBar = { ...S.lastBar, high: Math.max(S.lastBar.high, px), low: Math.min(S.lastBar.low, px), close: px };
    candles.update(S.lastBar);
  }
}
$("#ivals").onclick = e => {
  const b = e.target.closest("[data-iv]"); if (!b) return;
  S.iv = b.dataset.iv; store.set("iv", S.iv);
  $$("#ivals [data-iv]").forEach(x => x.classList.toggle("on", x === b));
  loadChart();
};
function drawPriceLines() {
  if (!candles || !S.account) return;
  const lines = [];
  const p = S.account.positions.find(x => x.coin === S.coin);
  if (p) {
    lines.push({ price: p.entry, color: css("--accent"), title: `Вход ${p.szi > 0 ? "лонг" : "шорт"}`, style: 0 });
    if (p.liq) lines.push({ price: p.liq, color: css("--hot"), title: "Ликвидация", style: 2 });
  }
  for (const o of S.account.orders.filter(o => o.coin === S.coin)) {
    if (o.kind === "limit") lines.push({ price: o.px, color: o.side === "B" ? css("--buy") : css("--sell"), title: `Лимит ${fmtSz(o.sz - o.filled)}`, style: 1 });
    else lines.push({ price: o.trigger_px, color: o.kind === "tp" ? css("--buy") : css("--sell"), title: o.kind === "tp" ? "TP" : "SL", style: 2 });
  }
  const key = JSON.stringify(lines.map(l => [l.price, l.title]));
  if (key === S.plKey) return;
  S.plKey = key;
  for (const pl of S.priceLines) candles.removePriceLine(pl);
  S.priceLines = lines.map(l => candles.createPriceLine({ price: l.price, color: l.color, lineWidth: 1, lineStyle: l.style, axisLabelVisible: true, title: l.title }));
}

// ------------------------------------------------------------------ счёт
function onAcct(m) {
  $("#feed-dot").classList.toggle("off", !m.feed);
  S.autoOn = m.auto;
  $("#auto-dot").classList.toggle("on", m.auto);
  if (m.acct.id !== S.acct) return;
  S.account = m.acct;
  const s = m.acct.summary;
  $("#h-eq").textContent = usdc(s.account_value) + " USDC";
  $("#a-name").textContent = m.acct.name;
  $("#a-eq").textContent = usdc(s.account_value);
  $("#a-bal").textContent = usdc(s.balance);
  const u = $("#a-upnl"); u.textContent = (s.upnl >= 0 ? "+" : "") + usdc(s.upnl); u.className = sgnCls(s.upnl);
  $("#a-mu").textContent = usdc(s.margin_used);
  $("#a-lev").textContent = s.leverage.toFixed(2) + "x";
  const r = $("#a-ret"); r.textContent = `${s.pnl_total >= 0 ? "+" : ""}${usdc(s.pnl_total)} (${fmtPct(s.ret_pct)})`; r.className = sgnCls(s.pnl_total);
  $("#n-pos").textContent = m.acct.positions.length || "";
  $("#n-ord").textContent = m.acct.orders.length || "";
  const lv = m.acct.lev[S.coin];
  const maxLev = S.mk?.max_lev || 20;
  S.lev = lv ? Math.min(lv[0], maxLev) : Math.min(20, maxLev);
  S.cross = lv ? !!lv[1] : !(S.mk?.only_isolated);
  $("#btn-lev").textContent = S.lev + "x";
  $("#btn-margin").textContent = S.cross ? "Кросс" : "Изолированная";
  if (S.bt === "positions") renderPositions();
  if (S.bt === "orders") renderOrders();
  drawPriceLines();
  updateForm();
}
function renderPositions() {
  const a = S.account; if (!a) return;
  const rows = a.positions;
  $("#e-pos").style.display = rows.length ? "none" : "";
  $("#t-pos tbody").innerHTML = rows.map(p => {
    const d = p.sz_dec;
    return `<tr class="${p.szi > 0 ? "b" : "a"}">
      <td class="l"><span class="coinlink" data-coin="${esc(p.coin)}">${esc(p.display)}</span> <span class="lev-badge">${p.lev}x</span>${p.tag && p.tag.startsWith("sig:") ? ' <span class="tag">сигнал</span>' : ""}</td>
      <td class="${p.szi > 0 ? "pos" : "neg"}">${fmtSz(p.szi, d)}</td><td>${fmtUsd(p.value, 2)}</td><td>${fmtPx(p.entry, d)}</td><td>${fmtPx(p.mark, d)}</td>
      <td class="${sgnCls(p.upnl)}">${p.upnl >= 0 ? "+" : ""}${usdc(p.upnl)} (${fmtPct(p.roe, 1)})</td>
      <td>${p.liq ? fmtPx(p.liq, d) : "—"}</td><td>${usdc(p.margin)} <small>${p.cross ? "кросс" : "изол."}</small></td>
      <td class="${sgnCls(p.funding)}">${usdc(p.funding)}</td>
      <td class="l">${p.tp ? fmtPx(p.tp, d) : "—"} / ${p.sl ? fmtPx(p.sl, d) : "—"} <button class="mini" data-tpsl="${esc(p.coin)}">✎</button></td>
      <td class="l"><button class="mini" data-close="${esc(p.coin)}">Рынок</button> <button class="mini" data-closelim="${esc(p.coin)}">Лимит</button> <button class="mini" data-close50="${esc(p.coin)}">50%</button></td></tr>`;
  }).join("");
}
function renderOrders() {
  const a = S.account; if (!a) return;
  const rows = a.orders;
  $("#e-ord").style.display = rows.length ? "none" : "";
  $("#cancel-all").hidden = !(S.bt === "orders" && rows.length);
  const kind = { limit: "Лимит", tp: "Тейк-профит", sl: "Стоп-лосс", market: "Рынок" };
  $("#t-ord tbody").innerHTML = rows.map(o => `<tr><td class="l">${tstr(o.ts)}</td><td class="l">${kind[o.kind] || o.kind}${o.tif && o.kind === "limit" && o.tif !== "Gtc" ? " " + o.tif : ""}</td>
    <td class="l"><span class="coinlink" data-coin="${esc(o.coin)}">${esc(o.display)}</span></td>
    <td class="l ${o.side === "B" ? "pos" : "neg"}">${o.side === "B" ? "Покупка" : "Продажа"}</td>
    <td>${o.whole ? "вся позиция" : fmtSz(o.sz)}</td><td>${fmtSz(o.filled)}</td><td>${o.px ? fmtPx(o.px) : "Рынок"}</td>
    <td>${o.trigger_px ? "mark " + (o.kind === "tp" ? (o.side === "A" ? "≥ " : "≤ ") : (o.side === "A" ? "≤ " : "≥ ")) + fmtPx(o.trigger_px) : "—"}</td>
    <td>${fmtUsd(o.value, 2)}</td><td class="l">${o.reduce_only ? "Да" : "Нет"}</td><td><button class="mini danger" data-cancel="${o.oid}">Отменить</button></td></tr>`).join("");
}
document.addEventListener("click", async e => {
  const t = e.target;
  const coinEl = t.closest(".coinlink[data-coin]");
  if (coinEl) return selectCoin(coinEl.dataset.coin);
  try {
    if (t.dataset.close) { const r = await api("/api/demo/close", { acct: S.acct, coin: t.dataset.close }); toast(`Позиция закрыта по ${fmtPx(r.avg_px)}, PnL ${usdc(r.closed_pnl)}`); }
    else if (t.dataset.close50) { await api("/api/demo/close", { acct: S.acct, coin: t.dataset.close50, frac: 0.5 }); toast("Закрыто 50% позиции"); }
    else if (t.dataset.closelim) {
      const p = S.account.positions.find(x => x.coin === t.dataset.closelim);
      const v = prompt(`Лимитное закрытие ${p.display}: цена`, fmtPx(p.mark).replace(/,/g, ""));
      if (v) { const r = await api("/api/demo/close", { acct: S.acct, coin: p.coin, limit_px: +v }); toast(r.resting ? `Ордер на закрытие выставлен по ${v}` : "Позиция закрыта"); }
    }
    else if (t.dataset.cancel) { await api("/api/demo/cancel", { acct: S.acct, oid: +t.dataset.cancel }); toast("Ордер отменён"); }
    else if (t.dataset.tpsl) openTpsl(t.dataset.tpsl);
  } catch (err) { toast(err.message, "err"); }
});
$("#cancel-all").onclick = async () => { try { const r = await api("/api/demo/cancel", { acct: S.acct, all: true }); toast(`Отменено: ${r.n}`); } catch (e) { toast(e.message, "err"); } };

// ------------------------------------------------------------------ форма ордера
function setOtype(t) {
  S.otype = t;
  $$("#otype [data-ot]").forEach(x => x.classList.toggle("on", x.dataset.ot === t));
  $("#px-wrap").hidden = t !== "limit";
  $("#tif-wrap").hidden = t !== "limit";
  if (t === "limit" && !$("#o-px").value && S.md) $("#o-px").value = stripPx(S.md.mid || S.md.mark);
  updateForm();
}
const stripPx = v => fmtPx(v).replace(/,/g, "");
$("#otype").onclick = e => { const b = e.target.closest("[data-ot]"); if (b) setOtype(b.dataset.ot); };
$("#oside").onclick = e => {
  const b = e.target.closest("[data-side]"); if (!b) return;
  S.side = b.dataset.side;
  $$("#oside [data-side]").forEach(x => x.classList.toggle("on", x === b));
  const sub = $("#o-submit");
  sub.className = "submit " + (S.side === "B" ? "buy" : "sell");
  sub.textContent = S.side === "B" ? "Купить / Лонг" : "Продать / Шорт";
  updateForm();
};
$("#o-unit").onclick = () => {
  const px = refPx(); const v = +$("#o-sz").value;
  S.unitUsd = !S.unitUsd; store.set("unitUsd", S.unitUsd);
  if (v && px) $("#o-sz").value = S.unitUsd ? (v * px).toFixed(2) : +(v / px).toFixed(S.mk?.sz_dec ?? 4);
  $("#o-unit").textContent = S.unitUsd ? "USDC" : baseName();
  updateForm();
};
$("#o-mid").onclick = () => { if (S.md) { $("#o-px").value = stripPx(S.md.mid || S.md.mark); updateForm(); } };
$("#o-tpsl").onchange = e => { $("#tpsl-box").hidden = !e.target.checked; updateForm(); };
["#o-sz", "#o-px", "#o-tp", "#o-sl"].forEach(id => $(id).addEventListener("input", () => { if (id === "#o-sz") { $("#o-pct").value = 0; $("#o-pct-l").textContent = "—"; } updateForm(); }));
$("#o-ro").onchange = updateForm;
$("#o-pct").oninput = e => {
  const pct = +e.target.value; $("#o-pct-l").textContent = pct + "%";
  const mx = maxSize();
  const sz = mx * pct / 100;
  $("#o-sz").value = sz ? (S.unitUsd ? (sz * refPx()).toFixed(2) : +sz.toFixed(S.mk?.sz_dec ?? 4)) : "";
  updateForm();
};
function refPx() {
  if (S.otype === "limit" && +$("#o-px").value) return +$("#o-px").value;
  const b = S.md?.book;
  if (b) { const lv = S.side === "B" ? b.asks : b.bids; if (lv && lv[0]) return lv[0][0]; }
  return S.md?.mark || S.mk?.mark || 0;
}
function curPos() { return S.account?.positions.find(p => p.coin === S.coin); }
function maxSize() {
  const px = refPx(); if (!px || !S.account) return 0;
  const s = S.account.summary;
  const pos = curPos();
  const reducing = pos && ((pos.szi > 0) !== (S.side === "B"));
  if ($("#o-ro").checked) return reducing ? Math.abs(pos.szi) : 0;
  const avail = S.cross ? s.withdrawable : s.balance - s.order_margin;
  return Math.max(0, avail * S.lev / px / (1 + 0.00045 * S.lev)) + (reducing ? Math.abs(pos.szi) : 0);
}
function sizeCoin() {
  const v = +$("#o-sz").value; if (!v) return 0;
  return S.unitUsd ? v / (refPx() || 1) : v;
}
function estMarket(sz) {
  const b = S.md?.book; if (!b) return null;
  const lv = S.side === "B" ? b.asks : b.bids;
  let f = 0, n = 0;
  for (const [px, s] of lv) { const t = Math.min(s, sz - f); f += t; n += t * px; if (f >= sz) break; }
  return f ? { avg: n / f, filled: f, full: f >= sz - 1e-12 } : null;
}
function updateForm() {
  const a = S.account, mk = S.mk;
  if (!a || !mk) return;
  const s = a.summary;
  $("#o-avail").textContent = usdc(S.cross ? s.withdrawable : s.balance - s.order_margin) + " USDC";
  const pos = curPos();
  $("#o-pos").innerHTML = pos ? `<span class="${pos.szi > 0 ? "pos" : "neg"}">${fmtSz(pos.szi, mk.sz_dec)} ${esc(baseName())}</span>` : "0";
  const sz = sizeCoin();
  const mid = S.md?.mark || mk.mark;
  let px = S.otype === "limit" ? +$("#o-px").value : mid;
  let slip = null;
  if (S.otype === "market" && sz) {
    const e = estMarket(sz);
    if (e) { px = e.avg; slip = (e.avg / mid - 1) * 100 * (S.side === "B" ? 1 : -1); if (!e.full) slip = null; }
  }
  const val = sz * (px || 0);
  $("#i-val").textContent = sz ? fmtUsd(val, 2) : "—";
  $("#i-margin").textContent = sz ? fmtUsd(val / S.lev, 2) : "—";
  $("#i-slip").textContent = S.otype === "market" ? (sz ? (slip == null ? "глубины стакана мало" : slip.toFixed(3) + "%") : "—") : "—";
  // оценка ликвидации (кросс): как на бирже, с учётом других позиций
  let liq = null;
  if (sz && px && !$("#o-ro").checked) {
    const sgn = S.side === "B" ? 1 : -1;
    const mmr = 1 / (2 * mk.max_lev);
    const cur = pos ? pos.szi : 0;
    const newSz = cur + sgn * sz;
    const entry = pos && Math.sign(cur) === sgn ? (Math.abs(cur) * pos.entry + sz * px) / Math.abs(newSz) : px;
    if (Math.abs(newSz) > 1e-12) {
      if (S.cross) {
        const othersMm = (s.cross_mm || 0) - (pos && pos.cross ? Math.abs(pos.szi) * pos.mark * mmr : 0);
        const cv = s.cross_value - (pos && pos.cross ? pos.upnl : 0) - val * 0.00045;
        const den = mmr * Math.abs(newSz) - newSz;
        liq = den ? (cv - newSz * entry - othersMm) / den : null;
      } else {
        const margin = Math.abs(newSz) * entry / S.lev;
        const den = newSz - mmr * Math.abs(newSz);
        liq = den ? (newSz * entry - margin) / den : null;
      }
      if (liq != null && liq <= 0) liq = null;
    }
  }
  $("#i-liq").textContent = liq ? fmtPx(liq) : (sz ? "нет риска" : "—");
  const tp = +$("#o-tp").value, sl = +$("#o-sl").value, ep = px || mid;
  const sg = S.side === "B" ? 1 : -1;
  $("#o-tp-pct").textContent = tp && ep ? fmtPct((tp / ep - 1) * 100 * sg * S.lev, 1) : "";
  $("#o-sl-pct").textContent = sl && ep ? fmtPct((sl / ep - 1) * 100 * sg * S.lev, 1) : "";
}
$("#o-submit").onclick = async () => {
  const sz = sizeCoin();
  if (!sz) return toast("Укажите размер", "err");
  const body = { acct: S.acct, coin: S.coin, side: S.side, sz, type: S.otype, reduce_only: $("#o-ro").checked };
  if (S.otype === "limit") { body.px = +$("#o-px").value; body.tif = $("#o-tif").value; if (!body.px) return toast("Укажите цену", "err"); }
  if ($("#o-tpsl").checked) { body.tp = +$("#o-tp").value || 0; body.sl = +$("#o-sl").value || 0; }
  const btn = $("#o-submit"); btn.disabled = true;
  try {
    const r = await api("/api/demo/order", body);
    if (S.otype === "market") toast(`${S.side === "B" ? "Куплено" : "Продано"} ${fmtSz(r.filled, S.mk.sz_dec)} ${baseName()} по ${fmtPx(r.avg_px)}${r.filled < r.requested - 1e-12 ? " (частично — не хватило глубины)" : ""}`);
    else toast(r.filled ? `Исполнено ${fmtSz(r.filled)} по ${fmtPx(r.avg_px)}${r.resting ? `, в стакане ${fmtSz(r.resting)}` : ""}` : `Лимитный ордер выставлен: ${fmtSz(r.resting)} по ${fmtPx(body.px)}`);
    if (r.tp_error || r.sl_error) toast((r.tp_error || "") + " " + (r.sl_error || ""), "err");
    $("#o-sz").value = ""; $("#o-pct").value = 0; $("#o-pct-l").textContent = "0%";
    updateForm();
  } catch (e) { toast(e.message, "err"); }
  btn.disabled = false;
};

// ------------------------------------------------------------------ плечо, TP/SL, пополнение
function openModal(id) { $(id).hidden = false; }
$$(".modal").forEach(m => m.addEventListener("click", e => { if (e.target === m || e.target.closest("[data-close]")) m.hidden = true; }));
document.addEventListener("keydown", e => { if (e.key === "Escape") $$(".modal").forEach(m => m.hidden = true); });
function openLev() {
  const mx = S.mk.max_lev;
  $("#lm-coin").textContent = S.mk.display; $("#lm-max").textContent = mx + "x";
  $("#lm-range").max = mx; $("#lm-val").max = mx;
  $("#lm-range").value = $("#lm-val").value = S.lev;
  S.lmCross = S.cross;
  $$("#lm-mode [data-m]").forEach(b => b.classList.toggle("on", (b.dataset.m === "cross") === S.lmCross));
  $("#lm-mode").style.display = S.mk.only_isolated ? "none" : "";
  openModal("#lev-modal");
}
$("#btn-lev").onclick = openLev;
$("#btn-margin").onclick = openLev;
$("#lm-range").oninput = e => $("#lm-val").value = e.target.value;
$("#lm-val").oninput = e => $("#lm-range").value = e.target.value;
$("#lm-mode").onclick = e => { const b = e.target.closest("[data-m]"); if (!b) return; S.lmCross = b.dataset.m === "cross"; $$("#lm-mode [data-m]").forEach(x => x.classList.toggle("on", x === b)); };
$("#lm-ok").onclick = async () => {
  try { const r = await api("/api/demo/leverage", { acct: S.acct, coin: S.coin, lev: +$("#lm-val").value, cross: S.lmCross }); toast(r.msg); $("#lev-modal").hidden = true; }
  catch (e) { toast(e.message, "err"); }
};
function openTpsl(coin) {
  const p = S.account.positions.find(x => x.coin === coin); if (!p) return;
  S.tmCoin = coin;
  $("#tm-coin").textContent = p.display;
  $("#tm-info").textContent = `${p.szi > 0 ? "Лонг" : "Шорт"} ${fmtSz(Math.abs(p.szi), p.sz_dec)}, вход ${fmtPx(p.entry, p.sz_dec)}, mark ${fmtPx(p.mark, p.sz_dec)}. Срабатывают по mark-цене рыночным ордером на всю позицию.`;
  $("#tm-tp").value = p.tp || ""; $("#tm-sl").value = p.sl || "";
  openModal("#tpsl-modal");
}
$("#tm-ok").onclick = async () => {
  try { await api("/api/demo/tpsl", { acct: S.acct, coin: S.tmCoin, tp: $("#tm-tp").value || 0, sl: $("#tm-sl").value || 0 }); toast("TP/SL сохранены"); $("#tpsl-modal").hidden = true; }
  catch (e) { toast(e.message, "err"); }
};
$("#btn-deposit").onclick = () => openModal("#dep-modal");
$("#dep-quick").onclick = e => { const b = e.target.closest("[data-v]"); if (b) $("#dep-amt").value = b.dataset.v; };
$("#dep-ok").onclick = async () => {
  const r = await api("/api/demo/console", { acct: S.acct, line: "пополнить " + (+$("#dep-amt").value) });
  toast(r.out, r.error ? "err" : ""); if (!r.error) $("#dep-modal").hidden = true;
};
$("#dep-reset").onclick = async () => {
  if (!confirm(`Сбросить счёт «${S.account?.name}»? Позиции, ордера и вся история будут удалены.`)) return;
  const r = await api("/api/demo/console", { acct: S.acct, line: "сброс " + (+$("#dep-amt").value || 10000) });
  toast(r.out); $("#dep-modal").hidden = true; loadBottom();
};

// ------------------------------------------------------------------ счёт: переключение
$("#acct-seg").onclick = e => {
  const b = e.target.closest("[data-acct]"); if (!b) return;
  setAcct(b.dataset.acct);
};
function setAcct(acct) {
  S.acct = acct; store.set("acct", acct); S.account = null;
  $$("#acct-seg [data-acct]").forEach(x => x.classList.toggle("on", x.dataset.acct === acct));
  $("#con-acct").textContent = acct + ">";
  wsSend({ acct });
  loadBottom();
}

// ------------------------------------------------------------------ нижние вкладки
$("#btabs").onclick = e => { const b = e.target.closest("[data-bt]"); if (b) setBt(b.dataset.bt); };
function setBt(bt) {
  S.bt = bt; store.set("bt", bt);
  $$("#btabs [data-bt]").forEach(x => x.classList.toggle("on", x.dataset.bt === bt));
  $$(".bview").forEach(v => v.classList.toggle("on", v.id === "bv-" + bt));
  $("#cancel-all").hidden = !(bt === "orders" && S.account?.orders.length);
  if (bt === "console") setTimeout(() => $("#con-line").focus(), 0);
  loadBottom();
}
async function loadBottom() {
  const bt = S.bt, acct = S.acct;
  try {
    if (bt === "positions") renderPositions();
    else if (bt === "orders") renderOrders();
    else if (bt === "fills") {
      const rows = await api(`/api/demo/history/${acct}/fills`);
      $("#e-fills").style.display = rows.length ? "none" : "";
      $("#t-fills tbody").innerHTML = rows.map(f => `<tr><td class="l">${tstr(f.ts)}</td><td class="l"><span class="coinlink" data-coin="${esc(f.coin)}">${esc(f.display)}</span>${f.liq ? ' <span class="tag pause">ликвидация</span>' : ""}</td>
        <td class="l ${f.side === "B" ? "pos" : "neg"}">${dirRu(f.dir)}</td><td>${fmtPx(f.px)}</td><td>${fmtSz(f.sz)}</td><td>${fmtUsd(f.px * f.sz, 2)}</td>
        <td>${usdc(f.fee)} <small>${f.crossed ? "тейкер" : "мейкер"}</small></td><td class="${sgnCls(f.closed_pnl)}">${f.closed_pnl ? usdc(f.closed_pnl) : "—"}</td></tr>`).join("");
    } else if (bt === "funding") {
      const rows = (await api(`/api/demo/history/${acct}/ledger`)).filter(r => r.kind !== "auto");
      const kind = { funding: "Фандинг", deposit: "Пополнение", withdraw: "Вывод" };
      $("#e-fund").style.display = rows.length ? "none" : "";
      $("#t-fund tbody").innerHTML = rows.map(r => `<tr><td class="l">${tstr(r.ts)}</td><td class="l">${kind[r.kind] || r.kind}</td><td class="l">${esc(r.display || "—")}</td>
        <td class="${sgnCls(r.amount)}">${r.amount >= 0 ? "+" : ""}${usdc(r.amount)}</td><td class="l">${esc(r.note || "")}</td></tr>`).join("");
    } else if (bt === "ohist") {
      const rows = await api(`/api/demo/history/${acct}/orders`);
      const st = { filled: "Исполнен", canceled: "Отменён", open: "Открыт", partial: "Частично" };
      const kind = { limit: "Лимит", tp: "Тейк-профит", sl: "Стоп-лосс", market: "Рынок" };
      $("#e-oh").style.display = rows.length ? "none" : "";
      $("#t-oh tbody").innerHTML = rows.map(o => `<tr><td class="l">${tstr(o.ts)}</td><td class="l">${kind[o.kind] || o.kind}</td><td class="l">${esc(o.display)}</td>
        <td class="l ${o.side === "B" ? "pos" : "neg"}">${o.side === "B" ? "Покупка" : "Продажа"}</td><td>${o.sz ? fmtSz(o.sz) : "вся"}</td><td>${fmtSz(o.filled)}</td>
        <td>${o.px ? fmtPx(o.px) : o.trigger_px ? "триггер " + fmtPx(o.trigger_px) : "Рынок"}</td><td>${o.avg_px ? fmtPx(o.avg_px) : "—"}</td>
        <td class="l">${st[o.status] || o.status}</td><td class="l">${esc(o.note || "")}</td></tr>`).join("");
    } else if (bt === "auto") await loadAuto();
  } catch (e) { toast(e.message, "err"); }
}
const dirRu = d => ({ "Open Long": "Открытие лонга", "Open Short": "Открытие шорта", "Close Long": "Закрытие лонга", "Close Short": "Закрытие шорта", "Long > Short": "Лонг → шорт", "Short > Long": "Шорт → лонг" }[d] || d);

// ------------------------------------------------------------------ автотрейдер
let eqChart, eqSeries;
async function loadAuto() {
  const st = await api("/api/demo/auto");
  const p = st.perf, s = st.settings;
  $("#auto-on").checked = st.enabled;
  $("#auto-state").textContent = st.enabled ? "Автотрейдер включён — входит по новым TWAP-сигналам" : "Автотрейдер выключен";
  if (document.activeElement?.closest?.(".autobar") == null) {
    $("#as-risk").value = s.risk_pct; $("#as-lev").value = s.max_leverage; $("#as-pos").value = s.max_positions; $("#as-stars").value = s.min_stars;
  }
  const card = (a, b, c = "") => `<div class="stat"><span>${a}</span><b>${b}</b><span>${c}</span></div>`;
  $("#auto-stats").innerHTML =
    card("Капитал", usdc(p.equity) + " USDC", `внесено ${usdc(p.deposits)}`) +
    card("Доходность", `<span class="${sgnCls(p.ret_pct)}">${fmtPct(p.ret_pct)}</span>`, `${p.pnl >= 0 ? "+" : ""}${usdc(p.pnl)} USDC`) +
    card("Сделок", p.trades, p.trades ? `в плюс: ${p.wins}` : "ждём сигналов") +
    card("Винрейт", p.winrate == null ? "—" : p.winrate.toFixed(0) + "%", p.profit_factor ? "PF " + p.profit_factor.toFixed(2) : "") +
    card("Макс. просадка", p.max_dd ? "-" + p.max_dd.toFixed(2) + "%" : "—", `комиссии ${usdc(p.fees)} · фандинг ${usdc(p.funding)}`);
  if (!eqChart && window.LightweightCharts) {
    eqChart = LightweightCharts.createChart($("#eq-chart"), { autoSize: true, layout: { background: { type: "solid", color: "transparent" }, textColor: css("--muted"), fontSize: 11 },
      grid: { vertLines: { visible: false }, horzLines: { color: css("--grid") } }, timeScale: { timeVisible: true, borderColor: css("--line") }, rightPriceScale: { borderColor: css("--line") } });
    eqSeries = eqChart.addAreaSeries({ lineColor: css("--teal"), topColor: "rgba(80,210,193,.25)", bottomColor: "rgba(80,210,193,0)", lineWidth: 2 });
  }
  if (eqSeries) eqSeries.setData(p.curve.map(([t, v]) => ({ time: Math.floor(t / 1000) + TZ, value: v })));
  const trades = await api("/api/demo/history/auto/trades");
  $("#t-atrades tbody").innerHTML = trades.map(t => `<tr><td class="l">${tstr(t.closed_ms)}</td><td class="l">${esc(t.display)}</td>
    <td class="l"><span class="pill ${t.side}">${t.side === "B" ? "LONG" : "SHORT"}</span></td><td>${fmtPx(t.entry)} → ${fmtPx(t.exit)}</td>
    <td class="${sgnCls(t.pnl)}">${usdc(t.pnl)}</td><td>-${usdc(t.fees)}</td><td class="${sgnCls(t.funding)}">${usdc(t.funding)}</td>
    <td class="${sgnCls(t.net)}"><b>${t.net >= 0 ? "+" : ""}${usdc(t.net)}</b></td><td class="l">${esc(t.reason || "")}</td></tr>`).join("")
    || '<tr><td class="muted l" colspan="9">Сделок пока нет. Сигналы приходят, когда по активу идёт сильный односторонний поток TWAP — бывает несколько раз в день.</td></tr>';
  $("#auto-journal").innerHTML = st.journal.map(j => `<div><time>${tstr(j.ts)}</time>${esc(j.text)}</div>`).join("") || '<div class="muted">Пусто</div>';
}
$("#auto-on").onchange = async e => { try { await api("/api/demo/auto", { enabled: e.target.checked }); toast(e.target.checked ? "Автотрейдер включён" : "Автотрейдер выключен"); loadAuto(); } catch (er) { toast(er.message, "err"); } };
$("#as-save").onclick = async () => {
  try {
    await api("/api/demo/auto", { settings: { risk_pct: +$("#as-risk").value, max_leverage: +$("#as-lev").value, max_positions: +$("#as-pos").value, min_stars: +$("#as-stars").value } });
    toast("Настройки автотрейдера сохранены"); loadAuto();
  } catch (e) { toast(e.message, "err"); }
};
$("#as-enter").onclick = async () => { try { const r = await api("/api/demo/auto", { enter_open: true }); toast(r.msg); loadAuto(); } catch (e) { toast(e.message, "err"); } };
$("#as-view").onclick = () => { setAcct("auto"); setBt("positions"); };

// ------------------------------------------------------------------ консоль
const conHist = store.get("conHist", []);
let conIdx = conHist.length;
let conAcct = null;
$("#con-form").onsubmit = async e => {
  e.preventDefault();
  const line = $("#con-line").value.trim(); if (!line) return;
  $("#con-line").value = "";
  conHist.push(line); if (conHist.length > 100) conHist.shift(); store.set("conHist", conHist); conIdx = conHist.length;
  const out = $("#con-out");
  out.insertAdjacentHTML("beforeend", `<span class="cmd">${esc((conAcct || S.acct) + "> " + line)}</span>\n`);
  try {
    const r = await api("/api/demo/console", { acct: conAcct || S.acct, line });
    if (r.acct !== (conAcct || S.acct)) { conAcct = r.acct; $("#con-acct").textContent = r.acct + ">"; }
    out.insertAdjacentHTML("beforeend", `<span class="${r.error ? "err" : ""}">${esc(r.out)}</span>\n\n`);
  } catch (err) { out.insertAdjacentHTML("beforeend", `<span class="err">${esc(err.message)}</span>\n\n`); }
  $("#bv-console").scrollTop = 1e9;
};
$("#con-line").onkeydown = e => {
  if (e.key === "ArrowUp" && conIdx > 0) { conIdx--; $("#con-line").value = conHist[conIdx]; e.preventDefault(); }
  else if (e.key === "ArrowDown") { conIdx = Math.min(conHist.length, conIdx + 1); $("#con-line").value = conHist[conIdx] || ""; e.preventDefault(); }
};

// ------------------------------------------------------------------ старт
(async function init() {
  initChart();
  $$("#ivals [data-iv]").forEach(x => x.classList.toggle("on", x.dataset.iv === S.iv));
  $$("#acct-seg [data-acct]").forEach(x => x.classList.toggle("on", x.dataset.acct === S.acct));
  $("#con-acct").textContent = S.acct + ">";
  // сразу после запуска сервера список рынков ещё грузится — ждём
  for (let i = 0; i < 60; i++) {
    try { await loadMarkets(); if (S.markets.length) break; } catch { }
    if (i === 0) toast("Сервер загружает рынки Hyperliquid…");
    await new Promise(r => setTimeout(r, 2000));
  }
  connect();
  selectCoin(S.coin);
  setBt(S.bt);
  setInterval(() => { if (["fills", "funding", "ohist", "auto"].includes(S.bt)) loadBottom(); }, 6000);
  setInterval(async () => { try { S.markets = await api("/api/demo/markets"); S.byCoin = Object.fromEntries(S.markets.map(m => [m.coin, m])); S.mk = S.byCoin[S.coin] || S.mk; } catch { } }, 60000);
})();
