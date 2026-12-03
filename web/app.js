/* TWAP Radar — фронтенд. Без сборки, чистый JS. */
"use strict";

// ------------------------------------------------------------------ утилиты
const $ = (s, el = document) => el.querySelector(s);
const $$ = (s, el = document) => [...el.querySelectorAll(s)];
const esc = s => String(s ?? "").replace(/[&<>"']/g, c => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
const css = v => getComputedStyle(document.documentElement).getPropertyValue(v).trim();

function fmtUsd(v) {
  if (v == null || !isFinite(v)) return "—";
  const a = Math.abs(v), s = v < 0 ? "-" : "";
  if (a >= 1e9) return s + "$" + (a / 1e9).toFixed(2) + "B";
  if (a >= 1e6) return s + "$" + (a / 1e6).toFixed(a >= 1e8 ? 0 : a >= 1e7 ? 1 : 2) + "M";
  if (a >= 1e3) return s + "$" + (a / 1e3).toFixed(a >= 1e5 ? 0 : 1) + "K";
  return s + "$" + a.toFixed(0);
}
function fmtPx(v) {
  if (v == null || !isFinite(v) || v === 0) return "—";
  const a = Math.abs(v);
  const dp = a >= 10000 ? 0 : a >= 1000 ? 1 : a >= 100 ? 2 : a >= 1 ? 4 : a >= 0.01 ? 5 : 8;
  return v.toLocaleString("en-US", { minimumFractionDigits: 0, maximumFractionDigits: dp });
}
function fmtSz(v) {
  if (v == null || !isFinite(v)) return "—";
  const a = Math.abs(v);
  return v.toLocaleString("en-US", { maximumFractionDigits: a >= 1000 ? 0 : a >= 1 ? 3 : 6 });
}
const fmtPct = (v, dp = 2, sign = true) => v == null || !isFinite(v) ? "—" : (sign && v > 0 ? "+" : "") + v.toFixed(dp) + "%";
function fmtDur(min) {
  if (min == null) return "—";
  min = Math.round(min);
  if (min < 60) return min + " мин";
  const h = Math.floor(min / 60), m = min % 60;
  if (h < 48) return h + " ч" + (m ? " " + m + " м" : "");
  const d = Math.floor(h / 24), hh = h % 24;
  return d + " д" + (hh ? " " + hh + " ч" : "");
}
function fmtLeft(ms) {
  if (ms <= 0) return "—";
  const s = Math.floor(ms / 1000);
  if (s < 3600) return Math.floor(s / 60) + ":" + String(s % 60).padStart(2, "0");
  return fmtDur(s / 60);
}
function ago(ms) {
  if (!ms) return "—";
  const s = (Date.now() - ms) / 1000;
  if (s < 60) return Math.max(0, Math.floor(s)) + " с назад";
  if (s < 3600) return Math.floor(s / 60) + " мин назад";
  if (s < 86400) return Math.floor(s / 3600) + " ч " + Math.floor((s % 3600) / 60) + " м назад";
  return Math.floor(s / 86400) + " д назад";
}
const tstr = ms => ms ? new Date(ms).toLocaleString("ru-RU", { day: "2-digit", month: "2-digit", hour: "2-digit", minute: "2-digit" }) : "—";
const short = a => a ? a.slice(0, 6) + "…" + a.slice(-4) : "";
const sideRu = s => s === "B" ? "ПОКУПКА" : "ПРОДАЖА";
const kindRu = { perp: "PERP", hip3: "HIP-3", spot: "SPOT" };
const statusRu = { active: "Активен", finished: "Исполнен", cancelled: "Отменён", error: "Ошибка", activated: "Активен", terminated: "Отменён" };
const heat = p => p == null ? "heat0" : p >= 5 ? "heat3" : p >= 1.5 ? "heat2" : p >= 0.3 ? "heat1" : "heat0";
const signCls = v => v == null ? "muted" : v > 0 ? "pos" : v < 0 ? "neg" : "muted";
// результат в направлении TWAP: для покупки рост — «за», для продажи падение — «за»
const dirCls = (v, sgn) => v == null ? "muted" : v * sgn > 0 ? "pos" : v * sgn < 0 ? "neg" : "muted";

async function api(path, opts) {
  const r = await fetch(path, opts);
  if (!r.ok) throw new Error(r.status + " " + (await r.text()).slice(0, 200));
  return r.json();
}
const post = (path, body) => api(path, { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(body) });

// ------------------------------------------------------------------ состояние
const S = { active: [], finished: [], coins: [], status: {}, totals: {}, labels: {}, settings: null, alerts: [], seen: new Set() };
const P = loadPrefs();
function loadPrefs() {
  const d = { tab: "active", side: "all", kind: "all", min: 100000, pct: 0, group: true, watch: false, ro: false, q: "",
              sound: true, sort: {}, readAlertId: 0, akind: "all" };
  try { return Object.assign(d, JSON.parse(localStorage.getItem("twapradar") || "{}")); } catch { return d; }
}
function savePrefs() { try { localStorage.setItem("twapradar", JSON.stringify(P)); } catch { } }

// ------------------------------------------------------------------ фильтры
function labelOf(u) { return S.labels[u]?.label || ""; }
function isWatch(u) { return !!S.labels[u]?.watch; }
function pass(d, finished) {
  if (P.side !== "all" && d.side !== P.side) return false;
  if (P.kind !== "all" && d.kind !== P.kind) return false;
  const usd = finished ? Math.max(d.exec_usd, d.plan_usd) : d.total_usd;
  if (usd < P.min && !(P.watch && isWatch(d.user))) return false;
  if (P.pct > 0 && (d.pct_vol ?? 0) < P.pct) return false;
  if (P.watch && !isWatch(d.user)) return false;
  if (P.ro && d.reduce_only) return false;
  if (P.hedge && d.hedge) return false;
  if (P.q) {
    const q = P.q.toLowerCase();
    if (!(d.coin.toLowerCase().includes(q) || d.display.toLowerCase().includes(q) || d.user.includes(q) || labelOf(d.user).toLowerCase().includes(q))) return false;
  }
  return true;
}
// объединение одинаковых TWAP (×N)
function grouped(list) {
  if (!P.group) return list.map(d => ({ ...d, n: 1, ids: [d.id] }));
  const m = new Map();
  for (const d of list) {
    const k = d.group ?? d.id;
    const g = m.get(k);
    if (!g) { m.set(k, { ...d, n: 1, ids: [d.id] }); continue; }
    g.n++; g.ids.push(d.id);
    for (const f of ["total_usd", "exec_usd", "rem_usd", "plan_usd", "pace", "sz", "exec_sz", "pct_vol", "rem_pct_vol", "flow_share"])
      g[f] = (g[f] ?? 0) + (d[f] ?? 0);
    g.exec_frac = g.sz ? g.exec_sz / g.sz : 0;
    g.est = g.est || d.est;
  }
  return [...m.values()];
}

// ------------------------------------------------------------------ таблицы
const progress = d => {
  const ex = Math.min(1, d.exec_frac || 0), sc = Math.min(1, d.sched_frac || 0);
  const diff = (ex - sc) * 100;
  const lag = d.status === "active" && Math.abs(diff) >= 3 ? ` <span class="${diff > 0 ? "pos" : "neg"}">${diff > 0 ? "опережает" : "отстаёт"} ${Math.abs(diff).toFixed(0)}%</span>` : "";
  return `<span class="prog ${d.side}"><i style="width:${(ex * 100).toFixed(1)}%"></i>${d.status === "active" ? `<u style="left:${(sc * 100).toFixed(1)}%"></u>` : ""}</span>
    <span class="progtxt">${(ex * 100).toFixed(1)}%${d.est ? " ≈" : ""}${lag}</span>`;
};
const traderCell = d => {
  const lb = labelOf(d.user);
  const star = isWatch(d.user) ? '<span class="star">★</span> ' : "";
  const acct = d.acct ? `<span class="sub">счёт ${fmtUsd(d.acct)}</span>` : "";
  return `${star}${lb ? `<b>${esc(lb)}</b> <span class="mono dim">${short(d.user)}</span>` : `<span class="mono">${short(d.user)}</span>`}${acct}`;
};
const flags = d => {
  let s = "";
  if (d.reduce_only) s += '<span class="tag ro" title="Только сокращение позиции">RO</span>';
  if (d.randomize) s += '<span class="tag" title="Случайные интервалы">RND</span>';
  if (d.stop_px) s += `<span class="tag lim" title="Ценовой лимит TWAP">лимит ${fmtPx(d.stop_px)}</span>`;
  if (d.paused) s += `<span class="tag pause" title="${d.paused_px ? "Цена за лимитом — кусочки не исполняются" : "Нет исполнений больше 2 минут"}">пауза</span>`;
  return s;
};
const intentCell = d => {
  if (d.hedge) return `<span class="intent hedge" title="Встречный TWAP этого же трейдера на ${esc(d.hedge)} — вероятно дельта-нейтральная / базисная сделка, а не ставка на направление">Хедж ⇄ ${esc(d.hedge)}</span>`;
  let s = d.intent ? `<span class="intent ${d.intent}">${esc(d.intent_ru)}</span>` : (d.kind === "spot" ? `<span class="dim">спот</span>` : '<span class="dim">—</span>');
  if (d.pos && d.pos.szi) s += `<span class="sub">поз. ${fmtUsd(d.pos.value * Math.sign(d.pos.szi))}${d.pos.lev ? " · " + d.pos.lev + "x" : ""}</span>`;
  return s;
};
const coinCell = d => `<span class="coin"><b>${esc(d.display)}</b>${d.kind !== "perp" ? `<span class="k ${d.kind}">${kindRu[d.kind]}</span>` : ""}</span>`;

const COLS = {
  active: [
    { k: "display", t: "Монета", l: 1, v: d => d.display, r: coinCell },
    { k: "side", t: "Сторона", l: 1, v: d => d.side, r: d => `<span class="pill ${d.side}">${d.side === "B" ? "BUY" : "SELL"}</span>` },
    { k: "user", t: "Трейдер", l: 1, v: d => labelOf(d.user) || d.user, r: traderCell },
    { k: "total_usd", t: "Размер", v: d => d.total_usd, r: d => `<b>${fmtUsd(d.total_usd)}</b>${d.n > 1 ? `<span class="mult">×${d.n}</span>` : ""}<span class="sub">${fmtSz(d.sz)} ${esc(d.display.split(" ")[0].split("/")[0])}</span>` },
    { k: "exec_frac", t: "Прогресс", l: 1, v: d => d.exec_frac, r: progress },
    { k: "rem_usd", t: "Осталось", v: d => d.rem_usd, r: d => `<span class="${d.side === "B" ? "pos" : "neg"}">${fmtUsd(d.rem_usd)}</span>` },
    { k: "end_sched", t: "До конца", v: d => d.end_sched, r: d => `${fmtLeft(d.end_sched - Date.now())}<span class="sub">из ${fmtDur(d.minutes)}</span>` },
    { k: "pct_vol", t: "% сут. объёма", v: d => d.pct_vol ?? -1, r: d => `<span class="${heat(d.pct_vol)}">${fmtPct(d.pct_vol, 2, false)}</span><span class="sub">ост. ${fmtPct(d.rem_pct_vol, 2, false)}</span>` },
    { k: "pace", t: "Темп", v: d => d.pace, r: d => `${fmtUsd(d.pace)}/мин<span class="sub ${heat(d.flow_share / 4)}">${d.flow_share != null ? d.flow_share.toFixed(1) + "% потока" : ""}</span>` },
    { k: "impact", t: "Цена с начала", v: d => d.impact ?? 0, r: d => `<span class="${dirCls(d.impact, d.sgn)}">${fmtPct(d.impact)}</span><span class="sub">ср. ${fmtPx(d.avg_px)}</span>` },
    { k: "intent", t: "Намерение", l: 1, v: d => d.intent, r: d => intentCell(d) + `<span class="sub">${flags(d)}</span>` },
    { k: "start_ms", t: "Старт", v: d => d.start_ms, r: d => `${ago(d.start_ms)}<span class="sub">${tstr(d.start_ms)}</span>` },
  ],
  finished: [
    { k: "display", t: "Монета", l: 1, v: d => d.display, r: coinCell },
    { k: "side", t: "Сторона", l: 1, v: d => d.side, r: d => `<span class="pill ${d.side}">${d.side === "B" ? "BUY" : "SELL"}</span>` },
    { k: "user", t: "Трейдер", l: 1, v: d => labelOf(d.user) || d.user, r: traderCell },
    { k: "exec_usd", t: "Исполнено", v: d => d.exec_usd, r: d => `<b>${fmtUsd(d.exec_usd)}</b>${d.n > 1 ? `<span class="mult">×${d.n}</span>` : ""}<span class="sub">план ${fmtUsd(d.plan_usd)}</span>` },
    { k: "exec_frac", t: "Итог", l: 1, v: d => d.exec_frac, r: d => `${progress(d)}` },
    { k: "status", t: "Статус", l: 1, v: d => d.status, r: d => `<span class="${d.status === "cancelled" ? "neg" : d.status === "finished" ? "pos" : "muted"}">${statusRu[d.status] || d.status}</span><span class="sub">${fmtDur(d.minutes)}</span>` },
    { k: "avg_px", t: "Ср. цена", v: d => d.avg_px, r: d => `${fmtPx(d.avg_px)}<span class="sub">конец ${fmtPx(d.px_end)}</span>` },
    { k: "impact", t: "Импакт", v: d => (d.px_end && d.first_px) ? (d.px_end / d.first_px - 1) * 100 : 0, r: d => { const v = (d.px_end && d.first_px) ? (d.px_end / d.first_px - 1) * 100 : null; return `<span class="${dirCls(v, d.sgn)}">${fmtPct(v)}</span><span class="sub">за время TWAP</span>`; } },
    { k: "r_now", t: "После: сейчас", v: d => (d.r_now ?? 0) * d.sgn, r: d => `<span class="${dirCls(d.r_now, d.sgn)}">${fmtPct(d.r_now)}</span>` },
    { k: "r1h", t: "+1ч", v: d => (d.r1h ?? -1e9) * d.sgn, r: d => `<span class="${dirCls(d.r1h, d.sgn)}">${fmtPct(d.r1h)}</span>` },
    { k: "r4h", t: "+4ч", v: d => (d.r4h ?? -1e9) * d.sgn, r: d => `<span class="${dirCls(d.r4h, d.sgn)}">${fmtPct(d.r4h)}</span>` },
    { k: "r24h", t: "+24ч", v: d => (d.r24h ?? -1e9) * d.sgn, r: d => `<span class="${dirCls(d.r24h, d.sgn)}">${fmtPct(d.r24h)}</span>` },
    { k: "end_ms", t: "Завершён", v: d => d.end_ms, r: d => `${ago(d.end_ms)}<span class="sub">${tstr(d.end_ms)}</span>` },
  ],
  coins: [
    { k: "display", t: "Монета", l: 1, v: d => d.display, r: coinCell },
    { k: "net_rem", t: "Чистое давление", l: 1, v: d => Math.abs(d.net_rem), r: d => pbar(d) },
    { k: "net_rem2", t: "Нетто", v: d => d.net_rem, r: d => `<b class="${signCls(d.net_rem)}">${fmtUsd(d.net_rem)}</b><span class="sub">${fmtPct(d.net_pct_vol, 2)} сут.</span>` },
    { k: "buy_rem", t: "Осталось купить", v: d => d.buy_rem, r: d => `<span class="pos">${fmtUsd(d.buy_rem)}</span><span class="sub">${d.n_buy} TWAP · ${d.n_buyers} тр.</span>` },
    { k: "sell_rem", t: "Осталось продать", v: d => d.sell_rem, r: d => `<span class="neg">${fmtUsd(d.sell_rem)}</span><span class="sub">${d.n_sell} TWAP · ${d.n_sellers} тр.</span>` },
    { k: "net_pace", t: "Нетто-темп", v: d => d.net_pace, r: d => `<span class="${signCls(d.net_pace)}">${fmtUsd(d.net_pace)}/мин</span><span class="sub">${d.net_flow_share != null ? fmtPct(d.net_flow_share, 1) + " потока" : ""}</span>` },
    { k: "twap_share_1h", t: "Доля TWAP за 1ч", v: d => d.twap_share_1h ?? -1, r: d => `${fmtPct(d.twap_share_1h, 1, false)}<span class="sub">объём ${d.win_min && d.win_min < 60 ? "за " + d.win_min + " мин" : "1ч"} ${fmtUsd(d.vol_1h)}</span>` },
    { k: "day_vol", t: "Объём 24ч", v: d => d.day_vol, r: d => fmtUsd(d.day_vol) },
    { k: "mark", t: "Цена", v: d => d.chg24, r: d => `${fmtPx(d.mark)}<span class="sub ${signCls(d.chg24)}">${fmtPct(d.chg24)}</span>` },
    { k: "funding", t: "Фандинг/ч", v: d => d.funding, r: d => d.kind === "spot" ? '<span class="dim">—</span>' : `<span class="${signCls(d.funding)}">${(d.funding * 100).toFixed(4)}%</span><span class="sub">OI ${fmtUsd(d.oi_usd)}</span>` },
  ],
  traders: [
    { k: "user", t: "Трейдер", l: 1, v: d => labelOf(d.user) || d.user, r: traderCell },
    { k: "n", t: "TWAP", v: d => d.n, r: d => d.n },
    { k: "buy", t: "Покупает (ост.)", v: d => d.buy, r: d => `<span class="pos">${fmtUsd(d.buy)}</span>` },
    { k: "sell", t: "Продаёт (ост.)", v: d => d.sell, r: d => `<span class="neg">${fmtUsd(d.sell)}</span>` },
    { k: "total", t: "Всего в TWAP", v: d => d.total, r: d => `<b>${fmtUsd(d.total)}</b>` },
    { k: "coins", t: "Монеты", l: 1, v: d => d.coins.length, r: d => d.coins.slice(0, 6).map(c => `<span class="tag">${esc(c)}</span>`).join("") + (d.coins.length > 6 ? ` <span class="dim">+${d.coins.length - 6}</span>` : "") },
    { k: "acct", t: "Счёт", v: d => d.acct || 0, r: d => fmtUsd(d.acct) },
  ],
  sigclosed: [
    { k: "ts", t: "Открыт", l: 1, v: d => d.ts, r: d => tstr(d.ts) },
    { k: "base", t: "Актив", l: 1, v: d => d.base, r: d => `<b>${esc(d.data?.target_display || d.coin)}</b> <span class="pill ${d.side}">${d.side === "B" ? "LONG" : "SHORT"}</span>` },
    { k: "stars", t: "Сила", v: d => d.score, r: d => `${"★".repeat(d.stars)}<span class="sub">${d.score.toFixed(0)}/100</span>` },
    { k: "entry", t: "Вход → выход", v: d => d.entry, r: d => `${fmtPx(d.entry)} → ${fmtPx(d.close_px)}` },
    { k: "pnl_pct", t: "Результат", v: d => d.pnl_pct, r: d => `<b class="${signCls(d.pnl_pct)}">${fmtPct(d.pnl_pct)}</b><span class="sub">${(d.r_mult >= 0 ? "+" : "") + (d.r_mult ?? 0).toFixed(2)}R</span>` },
    { k: "mfe_pct", t: "Лучшее / худшее", v: d => d.mfe_pct, r: d => `<span class="pos">${fmtPct(d.mfe_pct)}</span> / <span class="neg">${fmtPct(d.mae_pct)}</span>` },
    { k: "reason", t: "Причина", l: 1, v: d => d.reason, r: d => esc(d.reason) },
    { k: "close_ts", t: "Держали", v: d => d.close_ts - d.ts, r: d => fmtDur((d.close_ts - d.ts) / 60000) },
  ],
  history: [
    { k: "coin", t: "Монета", l: 1, v: d => d.display, r: coinCell },
    { k: "side", t: "Сторона", l: 1, v: d => d.side, r: d => `<span class="pill ${d.side}">${d.side === "B" ? "BUY" : "SELL"}</span>` },
    { k: "user", t: "Трейдер", l: 1, v: d => labelOf(d.user) || d.user, r: traderCell },
    { k: "usd", t: "Размер", v: d => d.usd, r: d => `<b>${fmtUsd(d.usd)}</b>` },
    { k: "executed_ntl", t: "Исполнено", v: d => d.executed_ntl, r: d => `${fmtUsd(d.executed_ntl)}<span class="sub">${d.sz ? (d.executed_sz / d.sz * 100).toFixed(0) : 0}%</span>` },
    { k: "status", t: "Статус", l: 1, v: d => d.status, r: d => `<span class="${d.status === "cancelled" ? "neg" : d.status === "active" ? "" : "pos"}">${statusRu[d.status] || d.status}</span>` },
    { k: "minutes", t: "Длит.", v: d => d.minutes, r: d => fmtDur(d.minutes) },
    { k: "avg_px", t: "Ср. цена", v: d => d.avg_px, r: d => fmtPx(d.avg_px) },
    { k: "r4h", t: "+4ч после", v: d => d.px_4h && d.px_end ? (d.px_4h / d.px_end - 1) : -9, r: d => { const v = d.px_4h && d.px_end ? (d.px_4h / d.px_end - 1) * 100 : null; return `<span class="${dirCls(v, d.side === "B" ? 1 : -1)}">${fmtPct(v)}</span>`; } },
    { k: "start_ms", t: "Старт", v: d => d.start_ms, r: d => tstr(d.start_ms) },
  ],
};

function pbar(c) {
  const maxv = Math.max(1, ...S.coinsView.map(x => Math.max(x.buy_rem, x.sell_rem)));
  const b = (c.buy_rem / maxv * 50).toFixed(1), a = (c.sell_rem / maxv * 50).toFixed(1);
  return `<span class="pbar"><i class="a" style="width:${a}%"></i><i class="b" style="width:${b}%"></i></span>`;
}

const DEFAULT_SORT = { sigclosed: ["ts", -1], active: ["total_usd", -1], finished: ["end_ms", -1], coins: ["net_rem", -1], traders: ["total", -1], history: ["start_ms", -1] };
function renderTable(name, rows, rowAttr) {
  const t = $("#t-" + name);
  const cols = COLS[name];
  const [sk, sd] = P.sort[name] || DEFAULT_SORT[name];
  const col = cols.find(c => c.k === sk) || cols[0];
  rows.sort((x, y) => { const a = col.v(x), b = col.v(y); return (a > b ? 1 : a < b ? -1 : 0) * sd; });
  const head = cols.map(c => `<th data-k="${c.k}" class="${c.l ? "l" : ""} ${c.k === sk ? "sorted" + (sd > 0 ? " asc" : "") : ""}">${c.t}</th>`).join("");
  if (t.tHead.dataset.h !== head) { t.tHead.innerHTML = `<tr>${head}</tr>`; t.tHead.dataset.h = head; }
  const html = rows.slice(0, 1500).map(d => {
    const a = rowAttr(d);
    return `<tr ${a}>${cols.map(c => `<td class="${c.l ? "l" : ""}">${c.r(d)}</td>`).join("")}</tr>`;
  }).join("");
  t.tBodies[0].innerHTML = html;
  return rows.length;
}
document.addEventListener("click", e => {
  const th = e.target.closest("table.grid th[data-k]");
  if (!th) return;
  const name = th.closest("table").id.slice(2);
  const [sk, sd] = P.sort[name] || DEFAULT_SORT[name];
  P.sort[name] = [th.dataset.k, th.dataset.k === sk ? -sd : -1];
  savePrefs(); renderAll();
});

// ------------------------------------------------------------------ рендер
function renderHeader() {
  const t = S.totals, st = S.status;
  $("#k-n").textContent = t.n ?? "—";
  $("#k-buy").textContent = fmtUsd(t.buy_rem);
  $("#k-sell").textContent = fmtUsd(t.sell_rem);
  const net = (t.buy_rem || 0) - (t.sell_rem || 0);
  const kn = $("#k-net"); kn.textContent = fmtUsd(net); kn.className = signCls(net);
  let fb = 0, fs = 0; for (const c of S.coins) { fb += c.twap_buy_1h || 0; fs += c.twap_sell_1h || 0; }
  $("#k-flow").innerHTML = `<span class="pos">${fmtUsd(fb)}</span> / <span class="neg">${fmtUsd(fs)}</span>`;
  const f = st.feed || {};
  $("#s-feed").textContent = `WS ${f.up ?? 0}/${f.conns ?? 0} · ${f.coins ?? 0} рынков`;
  $("#s-api").textContent = `API ${st.api_used ?? 0}/${st.api_budget ?? 0}`;
  $("#s-queue").textContent = st.queue ? `очередь ${st.queue}` : (st.warm ? "синхронно" : "прогрев…");
  $("#c-active").textContent = t.n ?? "";
  $("#c-coins").textContent = S.coins.length || "";
  $("#c-fin").textContent = S.finished.length || "";
  const unread = S.alerts.filter(a => a.id > P.readAlertId).length;
  $("#c-alerts").textContent = unread ? unread : "";
}

function renderActive() {
  const rows = grouped(S.active.filter(d => pass(d, false)));
  const n = renderTable("active", rows, d => `class="${d.side === "B" ? "b" : "a"}${S.seen.has(d.id) ? "" : " fresh"}" data-twap="${d.id}"`);
  for (const d of S.active) S.seen.add(d.id);
  $("#e-active").textContent = n ? "" : (S.status.warm ? "Нет активных TWAP под текущие фильтры." : "Собираю активные TWAP — первые появятся в течение минуты (TWAP исполняется кусочками каждые 30 секунд)…");
}
function renderCoins() {
  S.coinsView = S.coins.filter(c => (P.kind === "all" || c.kind === P.kind) &&
    (!P.q || c.display.toLowerCase().includes(P.q.toLowerCase()) || c.coin.toLowerCase().includes(P.q.toLowerCase())) &&
    (c.buy_rem + c.sell_rem) >= Math.min(P.min, 10000));
  const n = renderTable("coins", S.coinsView.slice(), c => `class="${c.net_rem >= 0 ? "b" : "a"}" data-coin="${esc(c.coin)}"`);
  $("#e-coins").textContent = n ? "" : "Нет монет с активными TWAP.";
}
function renderFinished() {
  const rows = grouped(S.finished.filter(d => pass(d, true)));
  const n = renderTable("finished", rows, d => `class="${d.side === "B" ? "b" : "a"}" data-twap="${d.id}"`);
  $("#e-finished").textContent = n ? "" : "Завершённых TWAP пока нет — они появятся здесь по мере окончания.";
}
function renderTraders() {
  const m = new Map();
  for (const d of S.active) {
    let t = m.get(d.user);
    if (!t) { t = { user: d.user, n: 0, buy: 0, sell: 0, total: 0, coins: [], acct: d.acct }; m.set(d.user, t); }
    t.n++; t.total += d.total_usd;
    if (d.side === "B") t.buy += d.rem_usd; else t.sell += d.rem_usd;
    if (!t.coins.includes(d.display)) t.coins.push(d.display);
    t.acct = t.acct || d.acct;
  }
  const rows = [...m.values()].filter(t => t.total >= Math.min(P.min, 50000) && (!P.q || t.user.includes(P.q.toLowerCase()) || labelOf(t.user).toLowerCase().includes(P.q.toLowerCase())));
  renderTable("traders", rows, t => `data-user="${t.user}"`);
  const wl = Object.values(S.labels).sort((a, b) => (b.watch - a.watch) || (a.label || "").localeCompare(b.label || ""));
  $("#w-list").innerHTML = wl.length ? wl.map(l => `<div class="w"><button data-watch="${l.user}" title="Вотчлист">${l.watch ? "★" : "☆"}</button>
    <span class="mono" data-user="${l.user}">${esc(l.label || "")} <span class="dim">${short(l.user)}</span></span>
    <button data-unlabel="${l.user}" title="Удалить">✕</button></div>`).join("") : '<div class="muted">Пусто. Добавьте адрес или отметьте трейдера звездой в его карточке.</div>';
}
function renderAlerts() {
  const list = S.alerts.filter(a => P.akind === "all" || a.kind === P.akind || (P.akind === "new" && a.kind === "grow"));
  $("#alert-list").innerHTML = list.length ? list.slice(0, 400).map(a => `<div class="al ${a.level} ${a.id > P.readAlertId ? "unread" : ""}" data-alert="${a.id}">
     <span class="ts">${tstr(a.ts)} · ${ago(a.ts)}</span><div class="t">${esc(a.title)}</div><div class="x">${esc(a.text)}</div></div>`).join("")
    : '<div class="empty">Алертов пока нет. Пороги — во вкладке «Настройки».</div>';
}
function renderAll() {
  renderHeader();
  const tab = P.tab;
  if (tab === "active") renderActive();
  else if (tab === "coins") renderCoins();
  else if (tab === "finished") renderFinished();
  else if (tab === "traders") renderTraders();
  else if (tab === "alerts") renderAlerts();
  else if (tab === "predict") renderPredict();
  if (D.kind === "coin") refreshCoinDrawerList();
}

// ------------------------------------------------------------------ вкладки и фильтры
function setTab(tab) {
  P.tab = tab; savePrefs();
  $$("#tabs button").forEach(b => b.classList.toggle("on", b.dataset.tab === tab));
  $$(".view").forEach(v => v.classList.toggle("on", v.id === "v-" + tab));
  $("#filters").classList.toggle("hide", !["active", "coins", "finished", "traders"].includes(tab));
  $("#f-export").href = "/api/export.csv?scope=" + (tab === "finished" ? "finished" : "active");
  if (tab === "settings") renderSettings();
  if (tab === "history" && !$("#t-history").tBodies[0].children.length) loadHistory();
  if (tab === "finished") loadOutcomes();
  if (tab === "signals") loadSignals();
  if (tab === "predict") loadPredict();
  renderAll();
}
$("#tabs").addEventListener("click", e => { const b = e.target.closest("button"); if (b) setTab(b.dataset.tab); });
function bindSeg(id, key) {
  const el = $(id);
  $$("button", el).forEach(b => b.classList.toggle("on", b.dataset.v === String(P[key])));
  el.addEventListener("click", e => {
    const b = e.target.closest("button"); if (!b) return;
    P[key] = b.dataset.v; savePrefs();
    $$("button", el).forEach(x => x.classList.toggle("on", x === b));
    renderAll();
  });
}
bindSeg("#f-side", "side"); bindSeg("#f-kind", "kind"); bindSeg("#a-kind", "akind");
$("#f-min").value = String(P.min);
if (!$("#f-min").value) $("#f-min").value = "100000";
$("#f-pct").value = P.pct; $("#f-group").checked = P.group; $("#f-watch").checked = P.watch; $("#f-ro").checked = P.ro; $("#f-q").value = P.q;
$("#f-min").onchange = e => { P.min = +e.target.value; savePrefs(); renderAll(); };
$("#f-pct").oninput = e => { P.pct = +e.target.value || 0; savePrefs(); renderAll(); };
$("#f-group").onchange = e => { P.group = e.target.checked; savePrefs(); renderAll(); };
$("#f-watch").onchange = e => { P.watch = e.target.checked; savePrefs(); renderAll(); };
$("#f-ro").onchange = e => { P.ro = e.target.checked; savePrefs(); renderAll(); };
$("#f-hedge").checked = !!P.hedge;
$("#f-hedge").onchange = e => { P.hedge = e.target.checked; savePrefs(); renderAll(); };
$("#f-q").oninput = e => { P.q = e.target.value.trim(); savePrefs(); renderAll(); };
$("#a-read").onclick = () => { P.readAlertId = Math.max(P.readAlertId, ...S.alerts.map(a => a.id), 0); savePrefs(); renderAll(); };

const sb = $("#btn-sound");
const syncSound = () => { sb.classList.toggle("off", !P.sound); sb.textContent = P.sound ? "🔔" : "🔕"; };
sb.onclick = () => { P.sound = !P.sound; savePrefs(); syncSound(); if (P.sound) beep("info"); };
syncSound();
const nb = $("#btn-notif");
const syncNotif = () => nb.classList.toggle("off", !("Notification" in window) || Notification.permission !== "granted");
nb.onclick = async () => { if ("Notification" in window) { await Notification.requestPermission(); syncNotif(); } };
syncNotif();

// клики по строкам
document.addEventListener("click", e => {
  if (e.target.closest("th")) return;
  const w = e.target.closest("[data-watch]");
  if (w) return toggleWatch(w.dataset.watch);
  const u = e.target.closest("[data-unlabel]");
  if (u) return post("/api/label", { user: u.dataset.unlabel, label: "", watch: false, note: "" }).then(loadLabels);
  if (e.target.closest("input, select, form, label, [data-copy]")) return;
  if (e.target.closest("a[href]:not([data-twap])")) return;   // внешние ссылки
  const tw = e.target.closest("[data-twap]");
  if (tw) { e.preventDefault(); return openTwap(+tw.dataset.twap); }
  const co = e.target.closest("[data-coin]");
  if (co) return openCoin(co.dataset.coin);
  const us = e.target.closest("[data-user]");
  if (us) return openTrader(us.dataset.user);
  const al = e.target.closest("[data-alert]");
  if (al) {
    const a = S.alerts.find(x => x.id === +al.dataset.alert);
    if (a) openAlert(a);
  }
});
function openAlert(a) {
  const ids = a.data?.twap_ids;
  if (ids && ids.length) openTwap(ids[0]);
  else if (a.coin) openCoin(a.coin);
}

// ------------------------------------------------------------------ WebSocket
let ws, wsTimer;
function connect() {
  ws = new WebSocket((location.protocol === "https:" ? "wss://" : "ws://") + location.host + "/ws");
  ws.onopen = () => $("#live").classList.remove("off");
  ws.onclose = () => { $("#live").classList.add("off"); clearTimeout(wsTimer); wsTimer = setTimeout(connect, 2000); };
  ws.onmessage = ev => {
    const m = JSON.parse(ev.data);
    if (m.type === "state") {
      S.active = m.active; S.coins = m.coins; S.status = m.status; S.totals = m.totals;
      if (m.finished) S.finished = m.finished;
      if (!S.seen.size) for (const d of S.active) S.seen.add(d.id);
      renderAll();
      if (D.kind === "twap") liveTwap();
    } else if (m.type === "alert") {
      onAlert(m.alert);
    } else if (m.type === "signal_open" || m.type === "signal_close") {
      onSignal(m.type, m.signal);
    } else if (m.type === "predictions") {
      loadPredict();
    }
  };
}

// ------------------------------------------------------------------ алерты
let actx;
function beep(level) {
  if (!P.sound) return;
  try {
    actx = actx || new (window.AudioContext || window.webkitAudioContext)();
    const t0 = actx.currentTime;
    const tones = level === "hot" ? [740, 988, 1318] : level === "warn" ? [660, 880] : [600];
    tones.forEach((f, i) => {
      const o = actx.createOscillator(), g = actx.createGain();
      o.type = "sine"; o.frequency.value = f;
      const t = t0 + i * 0.13;
      g.gain.setValueAtTime(0.0001, t); g.gain.exponentialRampToValueAtTime(0.18, t + 0.02); g.gain.exponentialRampToValueAtTime(0.0001, t + 0.12);
      o.connect(g).connect(actx.destination); o.start(t); o.stop(t + 0.13);
    });
  } catch { }
}
function onAlert(a) {
  S.alerts.unshift(a);
  if (S.alerts.length > 1000) S.alerts.length = 1000;
  beep(a.level);
  const el = document.createElement("div");
  el.className = "toast " + a.level;
  el.innerHTML = `<div class="t">${esc(a.title)}</div><div class="x">${esc(a.text)}</div>`;
  el.onclick = () => { el.remove(); openAlert(a); };
  $("#toasts").prepend(el);
  setTimeout(() => el.remove(), a.level === "hot" ? 15000 : 9000);
  while ($("#toasts").children.length > 5) $("#toasts").lastChild.remove();
  if ("Notification" in window && Notification.permission === "granted" && document.hidden) {
    try { const n = new Notification(a.title, { body: a.text, tag: "twap" + a.id }); n.onclick = () => { window.focus(); openAlert(a); }; } catch { }
  }
  renderHeader();
  if (P.tab === "alerts") renderAlerts();
}

// ------------------------------------------------------------------ drawer
const D = { kind: null, id: null, chart: null, data: null };
function openDrawer(title) {
  $("#d-title").innerHTML = title;
  $("#drawer").classList.add("on");
  $("#drawer").setAttribute("aria-hidden", "false");
}
function closeDrawer() {
  $("#drawer").classList.remove("on");
  $("#drawer").setAttribute("aria-hidden", "true");
  if (D.chart) { D.chart.remove(); D.chart = null; }
  D.kind = D.id = null;
}
$("#d-close").onclick = closeDrawer;
document.addEventListener("keydown", e => { if (e.key === "Escape") closeDrawer(); });

function mkChart(el) {
  if (D.chart) { D.chart.remove(); D.chart = null; }
  if (!window.LightweightCharts) { el.innerHTML = '<div class="loading">Библиотека графиков не загрузилась (нет доступа к unpkg.com)</div>'; return null; }
  D.chart = LightweightCharts.createChart(el, {
    autoSize: true,
    layout: { background: { type: "solid", color: "transparent" }, textColor: css("--muted"), fontSize: 11 },
    grid: { vertLines: { color: css("--grid") }, horzLines: { color: css("--grid") } },
    timeScale: { timeVisible: true, secondsVisible: false, borderColor: css("--line") },
    rightPriceScale: { borderColor: css("--line") },
    crosshair: { mode: 0 },
    localization: { priceFormatter: fmtPx },
  });
  return D.chart;
}
const TZ = -new Date().getTimezoneOffset() * 60;
function pickInterval(spanMs) {
  const h = spanMs / 3600e3;
  return h <= 3 ? "1m" : h <= 12 ? "5m" : h <= 36 ? "15m" : h <= 96 ? "1h" : h <= 24 * 14 ? "4h" : "1d";
}
const IV_SEC = { "1m": 60, "5m": 300, "15m": 900, "1h": 3600, "4h": 14400, "1d": 86400 };

async function drawChart(el, coin, startMs, endMs, opts = {}) {
  const iv = opts.interval || pickInterval(endMs - startMs);
  el.innerHTML = '<div class="loading">Загрузка графика…</div>';
  let candles;
  try { candles = await api(`/api/candles?coin=${encodeURIComponent(coin)}&interval=${iv}&start=${Math.floor(startMs)}&end=${Math.floor(endMs)}`); }
  catch (e) { el.innerHTML = `<div class="loading">Не удалось загрузить свечи: ${esc(e.message)}</div>`; return; }
  el.innerHTML = "";
  const ch = mkChart(el);
  if (!ch) return;
  const cs = ch.addCandlestickSeries({ upColor: css("--buy"), downColor: css("--sell"), borderVisible: false, wickUpColor: css("--buy"), wickDownColor: css("--sell") });
  cs.setData(candles.map(c => ({ ...c, time: c.time + TZ })));
  if (opts.fills && opts.fills.length) {
    const step = IV_SEC[iv];
    const agg = new Map();
    for (const [t, sz, px] of opts.fills) { const k = Math.floor(t / step) * step; agg.set(k, (agg.get(k) || 0) + sz * px); }
    const hs = ch.addHistogramSeries({ priceScaleId: "tw", priceFormat: { type: "volume" }, color: opts.side === "B" ? "rgba(31,209,125,.55)" : "rgba(255,92,108,.55)" });
    ch.priceScale("tw").applyOptions({ scaleMargins: { top: 0.78, bottom: 0 } });
    hs.setData([...agg.entries()].sort((a, b) => a[0] - b[0]).map(([t, v]) => ({ time: t + TZ, value: v })));
  }
  for (const l of opts.lines || []) cs.createPriceLine({ price: l.price, color: l.color, lineWidth: 1, lineStyle: l.style ?? 2, axisLabelVisible: true, title: l.title });
  if (opts.markers && opts.markers.length && candles.length) {
    const step = IV_SEC[iv];
    const first = candles[0].time, last = candles[candles.length - 1].time;
    const mk = opts.markers.map(m => ({ ...m, time: Math.min(last, Math.max(first, Math.floor(m.time / step) * step)) + TZ }))
      .sort((a, b) => a.time - b.time);
    cs.setMarkers(mk);
  }
  ch.timeScale().fitContent();
  return iv;
}

// ---------- TWAP
async function openTwap(id) {
  D.kind = "twap"; D.id = id;
  openDrawer("Загрузка…");
  $("#d-body").innerHTML = '<div class="muted">Загрузка…</div>';
  let d;
  try { d = await api("/api/twap/" + id); } catch (e) { $("#d-body").innerHTML = `<div class="neg">${esc(e.message)}</div>`; return; }
  if (D.id !== id) return;
  D.data = d;
  const group = S.active.filter(x => x.group != null && x.group === d.group && x.id !== d.id);
  openDrawer(`<span class="pill ${d.side}">${sideRu(d.side)}</span> ${esc(d.display)} · ${fmtUsd(d.total_usd)}${d.status !== "active" ? ` <small>${statusRu[d.status]}</small>` : ""}`);
  const lb = d.label || {};
  $("#d-body").innerHTML = `
    <div class="stats" id="tw-stats"></div>
    <div class="ivals"><span class="legend">Свечи + объём исполнения TWAP по барам · пунктир — средняя цена TWAP${d.stop_px ? " и лимит" : ""}</span></div>
    <div class="chart" id="tw-chart"></div>
    ${group.length ? `<div class="box"><h4>Ещё ${group.length} таких же TWAP этого трейдера (×${group.length + 1})</h4>${group.map(g => `<a href="#" data-twap="${g.id}">#${g.id}</a> ${fmtUsd(g.total_usd)} · ${(g.exec_frac * 100).toFixed(1)}%`).join("<br>")}</div>` : ""}
    <div class="box">
      <h4>Трейдер ${isWatch(d.user) ? '<span class="star">★ в вотчлисте</span>' : ""}</h4>
      <div class="addr"><span class="mono">${d.user}</span>
        <button class="ghost" data-copy="${d.user}">Копировать</button>
        <button class="ghost" data-user="${d.user}" id="tw-open-trader">Профиль →</button>
      </div>
      <div class="addr" style="margin-top:8px">
        <input id="tw-label" placeholder="Метка (например: «Кит-шортист»)" value="${esc(lb.label || "")}">
        <button class="ghost" id="tw-save-label">Сохранить</button>
        <button class="ghost" data-watch="${d.user}">${isWatch(d.user) ? "★ Убрать из вотчлиста" : "☆ В вотчлист"}</button>
      </div>
      <div class="kv" style="margin-top:10px" id="tw-pos"></div>
      <div style="margin-top:8px" class="legend">
        <a target="_blank" rel="noopener" href="https://app.hyperliquid.xyz/explorer/address/${d.user}">Hyperliquid Explorer</a> ·
        <a target="_blank" rel="noopener" href="https://hypurrscan.io/address/${d.user}">Hypurrscan</a> ·
        <a target="_blank" rel="noopener" href="https://app.hyperliquid.xyz/trade/${encodeURIComponent(d.coin)}">Торговать ${esc(d.display)}</a>
      </div>
    </div>`;
  liveTwap();
  $("#tw-save-label").onclick = async () => { await post("/api/label", { user: d.user, label: $("#tw-label").value.trim() }); await loadLabels(); toastInfo("Метка сохранена"); };
  const span = Math.max(d.end_sched, Date.now()) - d.start_ms;
  const from = d.start_ms - Math.max(span * 0.25, 3600e3);
  const to = d.status === "active" ? Date.now() : Math.min(Date.now(), (d.end_ms || d.end_sched) + Math.max(span * 0.25, 3600e3));
  const lines = [];
  if (d.avg_px) lines.push({ price: d.avg_px, color: css("--accent"), title: "ср. TWAP" });
  if (d.stop_px) lines.push({ price: d.stop_px, color: css("--warn"), title: "лимит", style: 0 });
  const markers = [{ time: d.start_ms / 1000, position: d.side === "B" ? "belowBar" : "aboveBar", color: d.side === "B" ? css("--buy") : css("--sell"), shape: d.side === "B" ? "arrowUp" : "arrowDown", text: "старт" }];
  if (d.end_ms) markers.push({ time: d.end_ms / 1000, position: "aboveBar", color: css("--muted"), shape: "square", text: statusRu[d.status] });
  drawChart($("#tw-chart"), d.coin, from, to, { fills: d.fills, side: d.side, lines, markers });
}
function liveTwap() {
  const base = D.data; if (!base) return;
  const d = S.active.find(x => x.id === base.id) || S.finished.find(x => x.id === base.id) || base;
  const el = $("#tw-stats"); if (!el) return;
  const unit = esc(d.display.split(" ")[0].split("/")[0]);
  const st = [
    ["Размер", `${fmtUsd(d.status === "active" ? d.total_usd : d.plan_usd)}`, `${fmtSz(d.sz)} ${unit}`],
    ["Исполнено", `${(d.exec_frac * 100).toFixed(1)}%${d.est ? " ≈" : ""}`, `${fmtUsd(d.exec_usd)} · график ${(d.sched_frac * 100).toFixed(0)}%`],
    ["Осталось", fmtUsd(d.rem_usd), d.status === "active" ? `${fmtLeft(d.end_sched - Date.now())} из ${fmtDur(d.minutes)}` : fmtDur(d.minutes)],
    ["Темп", d.status === "active" ? fmtUsd(d.pace) + "/мин" : "—", d.flow_share != null ? d.flow_share.toFixed(1) + "% среднего потока" : ""],
    ["Ср. цена TWAP", fmtPx(d.avg_px), `сейчас ${fmtPx(d.mark)}`],
    ["Цена с начала", `<span class="${dirCls(d.impact, d.sgn)}">${fmtPct(d.impact)}</span>`, `старт ${fmtPx(d.first_px)}`],
    ["% сут. объёма", `<span class="${heat(d.pct_vol)}">${fmtPct(d.pct_vol, 2, false)}</span>`, `остаток ${fmtPct(d.rem_pct_vol, 2, false)}`],
    ["Параметры", (d.reduce_only ? "Reduce-only " : "") + (d.randomize ? "Рандом " : "") + (d.stop_px ? "Лимит " + fmtPx(d.stop_px) : "") || "обычный", `старт ${tstr(d.start_ms)}`],
  ];
  if (d.status !== "active") st.push(["После: +1ч / +4ч / +24ч", `<span class="${dirCls(d.r1h, d.sgn)}">${fmtPct(d.r1h)}</span> / <span class="${dirCls(d.r4h, d.sgn)}">${fmtPct(d.r4h)}</span> / <span class="${dirCls(d.r24h, d.sgn)}">${fmtPct(d.r24h)}</span>`, `сейчас ${fmtPct(d.r_now)} от цены конца`]);
  el.innerHTML = st.map(([a, b, c]) => `<div class="stat"><span>${a}</span><b>${b}</b><span>${c}</span></div>`).join("");
  const pe = $("#tw-pos");
  if (pe) {
    const p = d.pos || base.pos;
    const acct = d.acct ?? base.acct;
    pe.innerHTML = `
      <div><span>Намерение</span>${d.hedge ? `<b class="intent hedge">Хедж ⇄ ${esc(d.hedge)}</b>` : d.intent ? `<b class="intent ${d.intent}">${esc(d.intent_ru)}</b>` : '<span class="dim">нет данных</span>'}</div>
      <div><span>Счёт</span><b>${fmtUsd(acct)}</b></div>
      <div><span>Позиция в ${esc(d.display)}</span><b class="${p ? signCls(p.szi) : ""}">${p ? fmtSz(p.szi) + " (" + fmtUsd(p.value) + ")" : "—"}</b></div>
      <div><span>Вход / плечо</span><b>${p ? fmtPx(p.entry) + " · " + (p.lev ?? "?") + "x " + (p.lev_type === "isolated" ? "изол." : "кросс") : "—"}</b></div>
      <div><span>uPnL</span><b class="${p ? signCls(p.upnl) : ""}">${p ? fmtUsd(p.upnl) + " (" + fmtPct(p.roe, 1) + ")" : "—"}</b></div>
      <div><span>Ликвидация</span><b>${p && p.liq ? fmtPx(p.liq) + ` <small>${fmtPct((p.liq / d.mark - 1) * 100, 1)}</small>` : "—"}</b></div>`;
  }
}

// ---------- монета
async function openCoin(coin) {
  D.kind = "coin"; D.id = coin;
  const c = S.coins.find(x => x.coin === coin) || { coin, display: coin };
  openDrawer(`${esc(c.display)} <small>давление TWAP</small>`);
  $("#d-body").innerHTML = `<div class="stats" id="co-stats"></div>
    <div class="ivals"><span class="legend">Стрелки — старты активных TWAP (▲ покупка, ▼ продажа) · 24 часа</span></div>
    <div class="chart" id="co-chart"></div>
    <div class="box"><h4>Активные TWAP по монете</h4><div class="tablewrap"><table class="grid" id="co-list"><tbody></tbody></table></div></div>
    <div class="box"><h4>Завершённые за последние часы</h4><div class="tablewrap"><table class="grid" id="co-fin"><tbody></tbody></table></div></div>`;
  refreshCoinDrawerList();
  const list = S.active.filter(d => d.coin === coin);
  const from = Math.min(Date.now() - 24 * 3600e3, ...list.map(d => d.start_ms - 3600e3));
  const markers = list.filter(d => d.total_usd >= 25000).map(d => ({
    time: d.start_ms / 1000, position: d.side === "B" ? "belowBar" : "aboveBar", color: d.side === "B" ? css("--buy") : css("--sell"),
    shape: d.side === "B" ? "arrowUp" : "arrowDown", text: fmtUsd(d.total_usd) }));
  drawChart($("#co-chart"), coin, from, Date.now(), { markers });
}
function refreshCoinDrawerList() {
  const coin = D.id;
  const c = S.coins.find(x => x.coin === coin);
  const st = $("#co-stats");
  if (st && c) {
    st.innerHTML = [
      ["Осталось купить", `<span class="pos">${fmtUsd(c.buy_rem)}</span>`, `${c.n_buy} TWAP · ${c.n_buyers} трейдеров`],
      ["Осталось продать", `<span class="neg">${fmtUsd(c.sell_rem)}</span>`, `${c.n_sell} TWAP · ${c.n_sellers} трейдеров`],
      ["Чистое давление", `<span class="${signCls(c.net_rem)}">${fmtUsd(c.net_rem)}</span>`, `${fmtPct(c.net_pct_vol)} суточного объёма`],
      ["Нетто-темп", `<span class="${signCls(c.net_pace)}">${fmtUsd(c.net_pace)}/мин</span>`, c.net_flow_share != null ? fmtPct(c.net_flow_share, 1) + " среднего потока" : ""],
      ["Цена", fmtPx(c.mark), `<span class="${signCls(c.chg24)}">${fmtPct(c.chg24)}</span> за 24ч`],
      ["Объём 24ч", fmtUsd(c.day_vol), `1ч: ${fmtUsd(c.vol_1h)}`],
      ["TWAP за 1ч", `<span class="pos">${fmtUsd(c.twap_buy_1h)}</span> / <span class="neg">${fmtUsd(c.twap_sell_1h)}</span>`, `${fmtPct(c.twap_share_1h, 1, false)} объёма часа`],
      ["Фандинг / OI", c.kind === "spot" ? "—" : `${((c.funding || 0) * 100).toFixed(4)}%`, c.kind === "spot" ? "спот" : "OI " + fmtUsd(c.oi_usd)],
    ].map(([a, b, x]) => `<div class="stat"><span>${a}</span><b>${b}</b><span>${x}</span></div>`).join("");
  }
  const t = $("#co-list");
  if (t) {
    const rows = S.active.filter(d => d.coin === coin).sort((a, b) => b.total_usd - a.total_usd);
    t.tBodies[0].innerHTML = rows.map(d => `<tr class="${d.side === "B" ? "b" : "a"}" data-twap="${d.id}"><td class="l"><span class="pill ${d.side}">${d.side === "B" ? "BUY" : "SELL"}</span></td>
      <td class="l">${traderCell(d)}</td><td><b>${fmtUsd(d.total_usd)}</b></td><td class="l">${progress(d)}</td><td>${fmtLeft(d.end_sched - Date.now())}</td><td class="l">${intentCell(d)}</td></tr>`).join("")
      || '<tr><td class="muted">нет</td></tr>';
  }
  const f = $("#co-fin");
  if (f) {
    const rows = S.finished.filter(d => d.coin === coin).slice(0, 30);
    f.tBodies[0].innerHTML = rows.map(d => `<tr data-twap="${d.id}"><td class="l"><span class="pill ${d.side}">${d.side === "B" ? "BUY" : "SELL"}</span></td>
      <td class="l">${traderCell(d)}</td><td>${fmtUsd(d.exec_usd)}</td><td>${statusRu[d.status]}</td><td>${ago(d.end_ms)}</td>
      <td class="${dirCls(d.r_now, d.sgn)}">${fmtPct(d.r_now)}</td></tr>`).join("") || '<tr><td class="muted">нет</td></tr>';
  }
}

// ---------- трейдер
async function openTrader(user) {
  D.kind = "trader"; D.id = user;
  if (D.chart) { D.chart.remove(); D.chart = null; }
  openDrawer(`${isWatch(user) ? '<span class="star">★</span> ' : ""}${esc(labelOf(user) || short(user))} <small>профиль трейдера</small>`);
  $("#d-body").innerHTML = '<div class="muted">Загрузка позиций и истории TWAP…</div>';
  let r;
  try { r = await api("/api/trader/" + user); } catch (e) { $("#d-body").innerHTML = `<div class="neg">${esc(e.message)}</div>`; return; }
  if (D.id !== user) return;
  const t = r.trader;
  const pos = Object.entries(t.positions || {}).sort((a, b) => b[1].value - a[1].value);
  const oc = r.outcomes || [];
  const ocB = oc.find(o => o.side === "B"), ocA = oc.find(o => o.side === "A");
  const ocTxt = o => o ? `${o.n} шт · +4ч <span class="${dirCls(o.r4, o.side === "B" ? 1 : -1)}">${fmtPct(o.r4)}</span> · +24ч <span class="${dirCls(o.r24, o.side === "B" ? 1 : -1)}">${fmtPct(o.r24)}</span>` : '<span class="dim">нет данных</span>';
  $("#d-body").innerHTML = `
    <div class="box">
      <div class="addr"><span class="mono">${user}</span><button class="ghost" data-copy="${user}">Копировать</button>
        <button class="ghost" data-watch="${user}">${isWatch(user) ? "★ Убрать из вотчлиста" : "☆ В вотчлист"}</button></div>
      <div class="addr" style="margin-top:8px"><input id="tr-label" placeholder="Метка" value="${esc(labelOf(user))}"><button class="ghost" id="tr-save">Сохранить метку</button></div>
      <div style="margin-top:8px" class="legend"><a target="_blank" rel="noopener" href="https://app.hyperliquid.xyz/explorer/address/${user}">Hyperliquid Explorer</a> ·
        <a target="_blank" rel="noopener" href="https://hypurrscan.io/address/${user}">Hypurrscan</a></div>
    </div>
    <div class="stats">
      <div class="stat"><span>Стоимость счёта</span><b>${fmtUsd(t.account_value)}</b><span>маржа ${fmtUsd(t.margin_used)}</span></div>
      <div class="stat"><span>Позиции (номинал)</span><b>${fmtUsd(t.ntl_pos)}</b><span>${t.account_value ? "плечо " + (t.ntl_pos / t.account_value).toFixed(1) + "x" : ""}</span></div>
      <div class="stat"><span>TWAP всего</span><b>${t.twap_count}</b><span>с ${t.twap_first_ms ? tstr(t.twap_first_ms) : "—"}</span></div>
      <div class="stat"><span>TWAP-оборот 30д</span><b>${fmtUsd(t.twap_ntl_30d)}</b><span>отмен: ${t.cancelled_30d}</span></div>
    </div>
    <div class="box"><h4>Что было с ценой после его TWAP (по локальной истории, 90д)</h4>
      <div>Покупки: ${ocTxt(ocB)}</div><div>Продажи: ${ocTxt(ocA)}</div></div>
    <div class="box"><h4>Открытые позиции</h4><div class="tablewrap"><table class="grid"><tbody>
      ${pos.map(([c, p]) => `<tr data-coin="${esc(c)}"><td class="l"><b>${esc(c)}</b></td><td class="${signCls(p.szi)}">${p.szi > 0 ? "LONG" : "SHORT"} ${fmtSz(Math.abs(p.szi))}</td>
        <td>${fmtUsd(p.value)}</td><td>вход ${fmtPx(p.entry)}</td><td>${p.lev ?? "?"}x</td><td class="${signCls(p.upnl)}">${fmtUsd(p.upnl)}</td><td>ликв. ${fmtPx(p.liq)}</td></tr>`).join("") || '<tr><td class="muted">нет открытых позиций</td></tr>'}
    </tbody></table></div></div>
    <div class="box"><h4>Активные TWAP (${r.active.length})</h4><div class="tablewrap"><table class="grid"><tbody>
      ${r.active.sort((a, b) => b.total_usd - a.total_usd).map(d => `<tr class="${d.side === "B" ? "b" : "a"}" data-twap="${d.id}"><td class="l">${coinCell(d)}</td><td class="l"><span class="pill ${d.side}">${d.side === "B" ? "BUY" : "SELL"}</span></td>
        <td><b>${fmtUsd(d.total_usd)}</b></td><td class="l">${progress(d)}</td><td>${fmtLeft(d.end_sched - Date.now())}</td><td class="l">${intentCell(d)}</td></tr>`).join("") || '<tr><td class="muted">нет</td></tr>'}
    </tbody></table></div></div>
    <div class="box"><h4>История TWAP (последние ${r.history.length})</h4><div class="tablewrap"><table class="grid"><tbody>
      ${r.history.map(h => `<tr ${h.status === "activated" ? `data-twap="${h.id}"` : ""}><td class="l">${esc(h.display)}</td><td class="l"><span class="pill ${h.side}">${h.side === "B" ? "BUY" : "SELL"}</span></td>
        <td>${h.status === "activated" ? fmtUsd(h.sz * (h.mark || 0)) : fmtUsd(h.exec_ntl)}</td><td>${h.sz ? Math.round(h.exec_sz / h.sz * 100) : 0}%</td>
        <td class="${h.status === "terminated" ? "neg" : h.status === "activated" ? "" : "pos"}">${statusRu[h.status] || h.status}</td><td>${fmtDur(h.minutes)}</td><td>${tstr(h.start_ms)}</td>
        <td>${h.reduce_only ? '<span class="tag ro">RO</span>' : ""}</td></tr>`).join("") || '<tr><td class="muted">нет</td></tr>'}
    </tbody></table></div></div>`;
  $("#tr-save").onclick = async () => { await post("/api/label", { user, label: $("#tr-label").value.trim() }); await loadLabels(); toastInfo("Метка сохранена"); };
}

document.addEventListener("click", e => {
  const c = e.target.closest("[data-copy]");
  if (c) { navigator.clipboard?.writeText(c.dataset.copy); toastInfo("Адрес скопирован"); }
});
function toastInfo(text) {
  const el = document.createElement("div");
  el.className = "toast"; el.innerHTML = `<div class="x">${esc(text)}</div>`;
  $("#toasts").prepend(el); setTimeout(() => el.remove(), 2500);
}
async function toggleWatch(user) {
  await post("/api/label", { user, watch: !isWatch(user) });
  await loadLabels();
  if (D.kind === "twap" && D.data?.user === user) openTwap(D.id);
  else if (D.kind === "trader" && D.id === user) openTrader(user);
}

// ------------------------------------------------------------------ история, итоги, метки
async function loadLabels() { try { S.labels = await api("/api/labels"); } catch { } renderAll(); }
async function loadHistory() {
  const q = new URLSearchParams({ coin: $("#h-coin").value.trim(), user: $("#h-user").value.trim().toLowerCase(), days: $("#h-days").value, min_usd: $("#h-min").value });
  try {
    const rows = await api("/api/history?" + q);
    const n = renderTable("history", rows, d => `class="${d.side === "B" ? "b" : "a"}" data-twap="${d.id}"`);
    $("#e-history").textContent = n ? "" : "Ничего не найдено. История копится локально с момента первого запуска.";
  } catch (e) { $("#e-history").textContent = e.message; }
}
$("#h-form").onsubmit = e => { e.preventDefault(); loadHistory(); };
async function loadOutcomes() {
  try {
    const rows = await api("/api/outcomes?days=30");
    const card = (side, o) => `<div class="ocard"><h4>После TWAP-${side === "B" ? "покупок" : "продаж"} ≥ $50K (30д, локально)</h4>
      ${o ? `<div class="row"><div><span>Кол-во</span><b>${o.n}</b></div><div><span>+1ч</span><b class="${dirCls(o.r1, side === "B" ? 1 : -1)}">${fmtPct(o.r1)}</b></div>
      <div><span>+4ч</span><b class="${dirCls(o.r4, side === "B" ? 1 : -1)}">${fmtPct(o.r4)}</b></div><div><span>+24ч</span><b class="${dirCls(o.r24, side === "B" ? 1 : -1)}">${fmtPct(o.r24)}</b></div></div>`
        : '<div class="muted">Статистика накапливается: цены фиксируются через 1, 4 и 24 часа после конца каждого TWAP.</div>'}</div>`;
    $("#outcomes").innerHTML = card("B", rows.find(r => r.side === "B")) + card("A", rows.find(r => r.side === "A"));
  } catch { }
}
$("#w-add").onsubmit = async e => {
  e.preventDefault();
  try { await post("/api/label", { user: $("#w-addr").value.trim(), label: $("#w-label").value.trim(), watch: true }); $("#w-addr").value = ""; $("#w-label").value = ""; await loadLabels(); }
  catch (err) { toastInfo("Ошибка: " + err.message); }
};

// ------------------------------------------------------------------ настройки
const SETTINGS = [
  ["Отслеживание", [
    ["track_min_usd", "Минимальный размер TWAP в списках, $", "Мельче — не показываются (давление по монетам считается по всем)"],
    ["bootstrap_min_usd", "Точное восстановление исполнения от, $", "Для TWAP, начатых до запуска: тянет кусочки через API"],
    ["enrich_min_usd", "Подтягивать позиции трейдера от, $", "Счёт, позиция, плечо, ликвидация, намерение"],
    ["finished_keep_hours", "Хранить завершённые в списке, ч", ""],
  ]],
  ["Сигналы LONG/SHORT", [
    ["signals.enabled", "Сигналы включены", "", "bool"],
    ["signals.min_score", "Порог силы сигнала (0–100)", "выше — реже, но сильнее"],
    ["signals.min_net_usd", "Минимальный чистый поток TWAP, $", ""],
    ["signals.min_day_vol", "Минимальный суточный объём актива, $", "отсекает неликвид"],
    ["signals.min_dominance", "Минимальный перевес стороны (0–1)", "0.65 = 65% остатка в одну сторону"],
    ["signals.min_traders", "Минимум независимых трейдеров", "1 — разрешить сигнал по одному киту"],
    ["signals.atr_stop_mult", "Стоп = ATR(1ч) ×", ""],
    ["signals.min_stop_pct", "Минимальный стоп, %", "чтобы не выбивало шумом"],
    ["signals.rr", "Тейк = стоп × (RR)", ""],
    ["signals.max_hours", "Максимальная жизнь сигнала, ч", ""],
    ["signals.cooldown_min", "Пауза по активу после закрытия, мин", ""],
  ]],
  ["Алерты", [
    ["alerts.enabled", "Алерты включены", "", "bool"],
    ["alerts.new_min_usd", "Новый TWAP от, $", "вместе с условием по доле объёма"],
    ["alerts.new_min_pct_vol", "…и не меньше % суточного объёма монеты", ""],
    ["alerts.new_any_usd", "Любой новый TWAP от, $", "без условия по доле"],
    ["alerts.cancel_min_usd", "Отмена TWAP от, $", "отменён до 95% исполнения"],
    ["alerts.pressure_min_usd", "Давление по монете: чистый остаток от, $", ""],
    ["alerts.pressure_min_pct_vol", "…и не меньше % суточного объёма", ""],
    ["alerts.cluster_traders", "Кластер: разных трейдеров в одну сторону", ""],
    ["alerts.cluster_min_usd", "Кластер: минимальный TWAP каждого, $", ""],
    ["alerts.cluster_window_min", "Кластер: окно, мин", ""],
    ["alerts.watchlist_any", "Любой TWAP адреса из вотчлиста", "", "bool"],
    ["alerts.alert_on_startup", "Алертить TWAP, уже шедшие на момент запуска", "", "bool"],
  ]],
];
async function renderSettings() {
  try { S.settings = await api("/api/settings"); } catch { return; }
  const get = k => k.split(".").reduce((o, p) => o?.[p], S.settings);
  $("#settings").innerHTML = SETTINGS.map(([g, items]) => `<fieldset><legend>${g}</legend>${items.map(([k, t, h, type]) =>
    `<label class="f"><span>${t}${h ? `<small>${h}</small>` : ""}</span>${type === "bool"
      ? `<input type="checkbox" data-set="${k}" ${get(k) ? "checked" : ""}>`
      : `<input type="number" step="any" data-set="${k}" value="${get(k)}">`}</label>`).join("")}</fieldset>`).join("") +
    `<fieldset><legend>Telegram</legend><div class="muted" id="tg-status">${SIG.telegram?.enabled ? (SIG.telegram.ok ? `Бот @${esc(SIG.telegram.bot)} работает, подписчиков: ${SIG.telegram.chats}. Напишите ему /start.` : "Бот запускается или токен неверный — смотрите лог.") : "Выключен: впишите TELEGRAM_BOT_TOKEN в файл .env рядом с run.py и перезапустите."}</div></fieldset>
     <button class="btn" id="set-save">Сохранить</button>`;
  $("#set-save").onclick = async () => {
    const patch = {};
    for (const el of $$("[data-set]")) {
      const path = el.dataset.set.split(".");
      const v = el.type === "checkbox" ? el.checked : +el.value;
      let o = patch;
      for (let i = 0; i < path.length - 1; i++) o = o[path[i]] = o[path[i]] || {};
      o[path[path.length - 1]] = v;
    }
    try { S.settings = await post("/api/settings", patch); toastInfo("Настройки сохранены"); } catch (e) { toastInfo("Ошибка: " + e.message); }
  };
}

// ------------------------------------------------------------------ сигналы
let SIG = {};
async function loadSignals() {
  try { SIG = await api("/api/signals?days=30"); } catch { return; }
  $("#c-signals").textContent = SIG.open.length || "";
  if (P.tab !== "signals") return;
  const st = SIG.stats || {};
  const stat = (a, b, c = "") => `<div class="stat"><span>${a}</span><b>${b}</b><span>${c}</span></div>`;
  $("#sig-stats").innerHTML =
    stat("Открыто", SIG.open.length, `порог силы ${SIG.min_score}`) +
    stat("Закрыто за 30д", st.n ?? 0, st.n ? `${st.wins} в плюс` : "статистика копится") +
    stat("Винрейт", st.n ? `<span class="${st.winrate >= 50 ? "pos" : "neg"}">${st.winrate.toFixed(0)}%</span>` : "—") +
    stat("Средний результат", st.n ? `<span class="${signCls(st.avg_pnl)}">${fmtPct(st.avg_pnl)}</span>` : "—", st.n ? `${st.avg_r >= 0 ? "+" : ""}${st.avg_r.toFixed(2)}R на сделку` : "") +
    stat("Сумма", st.n ? `<span class="${signCls(st.sum_r)}">${st.sum_r >= 0 ? "+" : ""}${st.sum_r.toFixed(1)}R</span>` : "—", st.n ? fmtPct(st.sum_pnl) + " без комиссий" : "") +
    stat("Telegram", SIG.telegram?.ok ? `<span class="pos">@${esc(SIG.telegram.bot)}</span>` : '<span class="dim">выкл.</span>', SIG.telegram?.ok ? `подписчиков: ${SIG.telegram.chats}` : "токен в .env");
  $("#sig-open").innerHTML = SIG.open.length ? SIG.open.map(s => {
    const d = s.data || {}, sgn = s.side === "B" ? 1 : -1;
    const lo = Math.min(s.stop, s.tp), hi = Math.max(s.stop, s.tp);
    const pos = s.mark ? Math.max(0, Math.min(100, (s.mark - lo) / (hi - lo) * 100)) : 50;
    const ent = (s.entry - lo) / (hi - lo) * 100;
    return `<div class="sigcard ${s.side}" data-sigbase="${esc(s.base)}">
      <div class="h"><span class="pill ${s.side}">${s.side === "B" ? "LONG" : "SHORT"}</span>${esc(d.target_display || s.coin)}
        <span class="dim">${"★".repeat(s.stars)}${"☆".repeat(3 - s.stars)}</span><span class="r ${signCls(s.cur_pct)}">${fmtPct(s.cur_pct)}</span></div>
      <div class="lv"><div><span>Вход</span>${fmtPx(s.entry)}</div><div><span>Стоп</span><span class="neg" style="font-size:13px">${fmtPx(s.stop)}</span></div><div><span>Тейк</span><span class="pos" style="font-size:13px">${fmtPx(s.tp)}</span></div></div>
      <div class="sigbar"><span class="${sgn > 0 ? "sl" : "tp"}" style="width:${ent.toFixed(1)}%"></span><span class="${sgn > 0 ? "tp" : "sl"}" style="width:${(100 - ent).toFixed(1)}%"></span><i style="left:calc(${pos.toFixed(1)}% - 1px)"></i></div>
      <small>Сила ${s.score.toFixed(0)} (сейчас ${d.live_score != null ? d.live_score.toFixed(0) : "—"}) · поток ${fmtUsd(d.net)} · ${d.traders} тр. · до ${new Date(s.expire_ms).toLocaleTimeString("ru-RU", { hour: "2-digit", minute: "2-digit" })} · открыт ${ago(s.ts)}</small>
    </div>`;
  }).join("") : '<div class="empty" style="padding:20px">Открытых сигналов нет. Справа видно, какие активы ближе всего к порогу.</div>';
  renderTable("sigclosed", (SIG.closed || []).slice(), d => `class="${d.side === "B" ? "b" : "a"}" data-sigbase="${esc(d.base)}"`);
  $("#sig-th").textContent = `(сигнал от ${SIG.min_score})`;
  $("#sig-board").innerHTML = (SIG.board || []).map(m => {
    const col = m.side === "B" ? "var(--buy)" : "var(--sell)";
    return `<div class="bi" data-sigbase="${esc(m.base)}"><b>${esc(m.base)}</b>
      <span class="meter"><i style="width:${Math.min(100, m.score)}%;background:${col}"></i><u style="left:${SIG.min_score}%"></u></span>
      <span class="sc" style="color:${m.score >= SIG.min_score && m.eligible ? col : "var(--muted)"}" title="${m.eligible ? "проходит фильтры сигнала" : "не проходит фильтры (мало трейдеров / поток мал / перевес слабый)"}">${m.score.toFixed(0)}${m.eligible ? "" : "*"}</span>
      <span class="det">${m.side === "B" ? "покупки" : "продажи"} · нетто ${fmtUsd(m.net)} (${m.net_pct.toFixed(1)}%) · ${m.traders} тр. · перевес ${(m.dominance * 100).toFixed(0)}% · впереди ${fmtDur(m.tmin)}${m.moved ? " · цена " + fmtPct(m.moved, 1) : ""}</span></div>`;
  }).join("") || '<div class="muted">Собираю данные…</div>';
}
document.addEventListener("click", e => {
  const b = e.target.closest("[data-sigbase]");
  if (!b) return;
  const base = b.dataset.sigbase;
  const c = S.coins.find(x => x.coin === base) || S.coins.find(x => x.display.split(" ")[0] === base);
  openCoin(c ? c.coin : base);
});
function onSignal(type, s) {
  const d = s.data || {};
  const name = d.target_display || s.coin;
  if (type === "signal_open") {
    onAlert({ id: -s.id, ts: s.ts, level: "hot", kind: "signal", coin: s.coin,
      title: `СИГНАЛ ${s.side === "B" ? "LONG" : "SHORT"} ${name} ${"★".repeat(s.stars)}`,
      text: `вход ${fmtPx(s.entry)} · стоп ${fmtPx(s.stop)} · тейк ${fmtPx(s.tp)} · сила ${s.score.toFixed(0)}`, data: {} });
  } else {
    onAlert({ id: -s.id - 1e9, ts: Date.now(), level: s.pnl_pct > 0 ? "info" : "warn", kind: "signal", coin: s.coin,
      title: `Закрыт ${s.side === "B" ? "LONG" : "SHORT"} ${name}: ${fmtPct(s.pnl_pct)}`, text: `${s.reason} · ${fmtPx(s.entry)} → ${fmtPx(s.close_px)}`, data: {} });
  }
  loadSignals();
}

// ------------------------------------------------------------------ прогноз цены
let PR = {};
const HS = [1, 4, 24];
const hRu = h => h === 1 ? "1 час" : h === 4 ? "4 часа" : "24 часа";
if (!P.prh) P.prh = "4";
const conf = p => Math.max(p, 1 - p);
function pctCls(p) { return conf(p) < 0.53 ? "weak" : p >= 0.5 ? "pos" : "neg"; }
function probTxt(p) { return p >= 0.5 ? `↑ ${(p * 100).toFixed(0)}%` : `↓ ${((1 - p) * 100).toFixed(0)}%`; }
// горизонт, где на проверке уверенные прогнозы направления не были точнее 52%, — направление не показываем
const dirOk = h => { const m = PR.model?.horizons?.[h]; return !m || m.acc_strong == null || m.acc_strong >= 0.52; };
const pDir = (r, h) => dirOk(h) ? (r.h?.[h]?.p_up ?? 0.5) : 0.5;
function predCell(r, h) {
  const x = r.h?.[h];
  if (!x) return '<span class="dim">—</span>';
  if (!dirOk(h)) {
    const pr0 = x.p_rel != null ? `<span class="sub ${conf(x.p_rel) >= 0.53 ? (x.p_rel >= 0.5 ? "pos" : "neg") : ""}">${x.p_rel >= 0.5 ? "сильнее" : "слабее"} рынка ${(conf(x.p_rel) * 100).toFixed(0)}%</span>` : "";
    return `<span class="pcell"><span class="p weak" title="На истории уверенные прогнозы направления на ${hRu(h)} сбывались не чаще монетки — поэтому направление не показываем">≈ 50/50</span>
      ${pr0}<span class="sub" title="С вероятностью ~80% цена через ${hRu(h)} будет в этом диапазоне">${fmtPx(x.lo)} – ${fmtPx(x.hi)}</span>
      <span class="sub dim">направление не предсказуемо</span></span>`;
  }
  const w = Math.min(50, Math.abs(x.p_up - 0.5) * 100 * 2.5);
  const rel = x.rel_acc != null ? `на истории сбывалось ${(x.rel_acc * 100).toFixed(0)}%` : "";
  const pr = x.p_rel != null ? `<span class="sub ${conf(x.p_rel) >= 0.53 ? (x.p_rel >= 0.5 ? "pos" : "neg") : ""}" title="Вероятность, что монета через ${hRu(h)} будет ${x.p_rel >= 0.5 ? "сильнее" : "слабее"} рынка (медианы 60 монет). На истории такие сбывались в ${x.rel2_acc != null ? (x.rel2_acc * 100).toFixed(0) + "%" : "—"}">${x.p_rel >= 0.5 ? "сильнее" : "слабее"} рынка ${(conf(x.p_rel) * 100).toFixed(0)}%</span>` : "";
  return `<span class="pcell"><span class="p ${pctCls(x.p_up)}" title="Вероятность ${x.p_up >= 0.5 ? "роста" : "падения"} цены через ${hRu(h)}">${probTxt(x.p_up)}</span>
    <span class="pmeter"><i class="${x.p_up >= 0.5 ? "up" : "dn"}" style="width:${w.toFixed(1)}%"></i></span>
    ${pr}
    <span class="sub" title="С вероятностью ~80% цена через ${hRu(h)} будет в этом диапазоне">${fmtPx(x.lo)} – ${fmtPx(x.hi)}</span>
    <span class="sub dim" title="Как часто сбывались прогнозы с такой же уверенностью на проверке (период, который модель не видела)">${rel}</span></span>`;
}
const twapCell = r => {
  const net = (r.twap_buy || 0) - (r.twap_sell || 0);
  if (!r.twap_buy && !r.twap_sell) return '<span class="dim">—</span>';
  return `<span class="${signCls(net)}">${fmtUsd(net)}</span><span class="sub">купить ${fmtUsd(r.twap_buy)} · продать ${fmtUsd(r.twap_sell)}</span>`;
};
COLS.predict = [
  { k: "display", t: "Монета", l: 1, v: d => d.display, r: d => `<b>${esc(d.display)}</b><span class="sub">объём ${fmtUsd(d.day_vol)}</span>` },
  { k: "mark", t: "Цена", v: d => d.chg_since, r: d => `${fmtPx(d.mark)}<span class="sub ${signCls(d.chg_since)}" title="Изменение с момента прогноза">${fmtPct(d.chg_since)} с прогноза</span>` },
  { k: "h1", t: "Через 1 час", v: d => conf(pDir(d, 1)), r: d => predCell(d, 1) },
  { k: "h4", t: "Через 4 часа", v: d => conf(pDir(d, 4)), r: d => predCell(d, 4) },
  { k: "h24", t: "Через 24 часа", v: d => dirOk(24) ? conf(pDir(d, 24)) : conf(d.h[24]?.p_rel ?? 0.5), r: d => predCell(d, 24) },
  { k: "twap", t: "Поток TWAP (нетто)", v: d => (d.twap_buy || 0) - (d.twap_sell || 0), r: twapCell },
  { k: "why", t: "Ситуация", l: 1, v: d => d.why.length, r: d => `<span class="why">${d.why.slice(0, 3).map(w => `<span class="tag">${esc(w)}</span>`).join("") || '<span class="dim">обычная</span>'}</span>` },
];
DEFAULT_SORT.predict = ["h4", -1];

function prStat(h) {
  const m = PR.model?.horizons?.[h], lv = PR.live?.[h];
  if (!m) return "";
  const pc = v => v == null ? "—" : (v * 100).toFixed(1) + "%";
  const live = lv && lv.n ? `живая проверка: рост/падение <b class="${lv.acc >= 0.5 ? "pos" : "neg"}">${pc(lv.acc)}</b> из ${lv.n}` +
    (lv.rel_n ? ` · рынок ${pc(lv.rel_acc)}` : "") + (lv.range_cover != null ? ` · диапазон ${(lv.range_cover * 100).toFixed(0)}%` : "")
    : `живая проверка: копится${lv?.pending ? ` (ждут ${lv.pending})` : ""}`;
  const folds = (m.acc_folds || []).map(x => (x * 100).toFixed(1)).join(" / ");
  if (!dirOk(h)) return `<div class="stat prstat"><span>Прогноз на ${hRu(+h)} · проверка на истории</span>
    <b class="muted">направление не предсказуемо</b>
    <span>уверенные прогнозы сбывались в ${pc(m.acc_strong)} — не лучше монетки, поэтому скрыты · сильнее/слабее рынка ${pc(m.rel_acc)} · диапазон 80% попал в ${(m.range_cover * 100).toFixed(0)}%</span>
    <span>${live}</span></div>`;
  return `<div class="stat prstat" title="Точность по 4 периодам истории, каждый из которых модель не видела при обучении: ${folds}%">
    <span>Прогноз на ${hRu(+h)} · проверка на истории</span>
    <b>${pc(m.acc)} <small class="muted">рост/падение · уверенные ${pc(m.acc_strong)}</small></b>
    <span>сильнее/слабее рынка ${pc(m.rel_acc)} · диапазон 80% попал в ${(m.range_cover * 100).toFixed(0)}%</span>
    <span>${live}</span></div>`;
}
async function loadPredict() {
  try { PR = await api("/api/predict"); } catch { return; }
  $("#c-predict").textContent = PR.ready ? "" : "…";
  renderPredict();
}
function renderPredict() {
  if (P.tab !== "predict" || !PR.progress) return;
  const pg = PR.progress || {};
  const md = PR.model;
  $("#pr-stats").innerHTML = md ? HS.map(prStat).join("") +
    `<div class="stat prstat"><span>Модель</span><b>${md.coins?.length || 0} монет · ${Math.round((md.data_to - md.data_from) / 86400e3)} дней истории</b>
     <span>обучена ${new Date(md.trained_at).toLocaleDateString("ru-RU")} · честный тест с ${new Date(md.test_from || md.data_to).toLocaleDateString("ru-RU")}</span></div>`
    : `<div class="stat prstat"><span>Модель</span><b class="neg">не загружена</b><span>${esc(PR.error || "")}</span></div>`;
  const hm = t => new Date(t).toLocaleTimeString("ru-RU", { hour: "2-digit", minute: "2-digit" });
  const busy = PR.progress?.stage && PR.progress.stage !== "готово";
  $("#pr-upd").innerHTML = PR.ready
    ? `прогноз по свече ${hm(PR.ts)} · ` + (busy ? `обновляю (${pg.done}/${pg.total})…` : `следующий в ${hm(PR.next)}`)
    : "";
  const q = ($("#pr-q").value || "").trim().toLowerCase();
  const h = +P.prh;
  const rows = (PR.rows || []).filter(r => (!q || r.display.toLowerCase().includes(q)) &&
    (!$("#pr-strong").checked || (r.h[h] && conf(pDir(r, h)) >= 0.55)));
  const n = renderTable("predict", rows, r => `class="${conf(pDir(r, h)) < 0.53 ? "" : (pDir(r, h) >= 0.5 ? "b" : "a")}" data-pred="${esc(r.coin)}"`);
  let empty = "";
  if (!PR.ready) {
    if (PR.error) empty = "Прогноз недоступен: " + PR.error;
    else if (!PR.enabled) empty = "Прогноз выключен в настройках.";
    else empty = `Готовлю прогноз: ${pg.stage || "загрузка"} ${pg.total ? `${pg.done}/${pg.total} монет` : ""}…
      <div class="progline" style="max-width:320px;margin:10px auto"><i style="width:${pg.total ? (pg.done / pg.total * 100).toFixed(0) : 3}%"></i></div>
      <small>Первый запуск: программа скачивает ~2 недели часовых свечей и фандинга по каждой монете (обычно 3–10 минут). Дальше — мгновенно, история сохраняется.</small>`;
  } else if (!n) empty = "Нет монет под фильтр.";
  $("#e-predict").innerHTML = empty;
  $("#pr-note").innerHTML = md ? `<b>Как читать.</b> «↑ 58%» — модель оценивает вероятность того, что цена через указанное время будет <b>выше</b>, чем на момент прогноза, в 58%.
    Ниже — вероятность, что монета будет <b>сильнее или слабее рынка</b> (медианы 60 ликвидных монет): это предсказывается заметно лучше, чем направление всего рынка.
    Затем — диапазон, в который цена попадает примерно в 80% случаев, и как часто сбывались прогнозы с такой уверенностью на истории.
    Прогноз пересчитывается раз в час по закрытой часовой свече.<br>
    <b>Как устроено.</b> Две модели градиентного бустинга на каждый горизонт, обученные на ${Math.round((md.data_to - md.data_from) / 86400e3)} днях часовых свечей и фандинга;
    признаки — импульс и откат, волатильность, объём, положение в диапазоне, фандинг, движение BTC и всего рынка. Если модель «не знает», вероятность остаётся около 50% —
    она не подстраивается под недавний тренд.<br>
    <b>Честно о точности.</b> Цена на крипторынке почти случайна на коротких горизонтах; никакая модель не угадывает направление в 80–90% случаев — кто обещает такое, обманывает.
    Реальное преимущество — несколько процентов сверх 50%, и только в уверенных прогнозах. Поэтому все цифры точности здесь посчитаны на периоде, которого модель не видела,
    а каждый прогноз программы записывается и проверяется («живая проверка»). Используйте прогноз как один из факторов вместе с потоком TWAP, а не как сигнал на вход.
    Это не инвестиционная рекомендация.` : "";
}
$("#pr-h").addEventListener("click", e => {
  const b = e.target.closest("button"); if (!b) return;
  P.prh = b.dataset.v; P.sort.predict = ["h" + b.dataset.v, -1]; savePrefs();
  $$("#pr-h button").forEach(x => x.classList.toggle("on", x === b));
  loadPredict();
});
$$("#pr-h button").forEach(b => b.classList.toggle("on", b.dataset.v === String(P.prh)));
$("#pr-strong").onchange = renderPredict;
$("#pr-q").oninput = renderPredict;
document.addEventListener("click", e => {
  const b = e.target.closest("[data-pred]");
  if (b && !e.target.closest("th")) openPredict(b.dataset.pred);
});

async function openPredict(coin) {
  const r = (PR.rows || []).find(x => x.coin === coin);
  if (!r) return;
  D.kind = "predict"; D.id = coin;
  openDrawer(`${esc(r.display)} <small>прогноз цены</small>`);
  const big = HS.map(h => {
    const x = r.h[h]; if (!x) return "";
    const lv = PR.live?.[h];
    return `<div class="stat"><span>Через ${hRu(h)} · к ${new Date(x.target_ts).toLocaleTimeString("ru-RU", { hour: "2-digit", minute: "2-digit" })}</span>
      ${dirOk(h) ? `<b class="${pctCls(x.p_up)}">${x.p_up >= 0.5 ? "Рост" : "Падение"} ${(conf(x.p_up) * 100).toFixed(0)}%</b>` : `<b class="muted">≈ 50/50</b>`}
      <span class="${conf(x.p_rel) >= 0.53 ? (x.p_rel >= 0.5 ? "pos" : "neg") : ""}">${x.p_rel >= 0.5 ? "Сильнее" : "Слабее"} рынка ${(conf(x.p_rel) * 100).toFixed(0)}%</span>
      <span class="rng">80%: ${fmtPx(x.lo)} – ${fmtPx(x.hi)}</span>
      <span>${!dirOk(h) ? "направление на этом горизонте не предсказуемо" : x.rel_acc != null ? `на истории такие сбывались в ${(x.rel_acc * 100).toFixed(0)}% (${x.rel_n})` : ""}</span>
      <span>${lv && lv.n ? `живая точность ${(lv.acc * 100).toFixed(0)}% из ${lv.n}` : ""}</span></div>`;
  }).join("");
  $("#d-body").innerHTML = `<div class="prbig">${big}</div>
    <div class="stats">
      <div class="stat"><span>Цена прогноза</span><b>${fmtPx(r.px0)}</b><span>${tstr(r.ts)}</span></div>
      <div class="stat"><span>Сейчас</span><b>${fmtPx(r.mark)}</b><span class="${signCls(r.chg_since)}">${fmtPct(r.chg_since)}</span></div>
      <div class="stat"><span>Волатильность</span><b>${r.sig_h.toFixed(2)}%/ч</b><span>типичный ход за час</span></div>
      <div class="stat"><span>Поток TWAP</span><b>${twapCell(r)}</b><span></span></div>
    </div>
    <div class="box why"><h4>Ситуация по монете</h4>${r.why.map(w => `<span class="tag">${esc(w)}</span>`).join("") || '<span class="muted">ничего необычного</span>'}</div>
    <div class="ivals"><span class="legend">Часовые свечи за 5 дней · пунктир — диапазон 80% на 4ч (синий) и 24ч (жёлтый)</span></div>
    <div class="chart" id="pr-chart"></div>
    <div class="box"><h4>Прошлые прогнозы по монете</h4><div class="tablewrap"><table class="grid" id="pr-hist"><tbody><tr><td class="muted">загрузка…</td></tr></tbody></table></div></div>`;
  const lines = [];
  if (r.h[4]) lines.push({ price: r.h[4].lo, color: css("--accent"), title: "4ч низ" }, { price: r.h[4].hi, color: css("--accent"), title: "4ч верх" });
  if (r.h[24]) lines.push({ price: r.h[24].lo, color: css("--warn"), title: "24ч низ" }, { price: r.h[24].hi, color: css("--warn"), title: "24ч верх" });
  drawChart($("#pr-chart"), coin, Date.now() - 5 * 86400e3, Date.now(), { interval: "1h", lines });
  let hist = [];
  try { hist = (await api("/api/predict/" + encodeURIComponent(coin))).history; } catch { }
  if (D.id !== coin) return;
  $("#pr-hist").tBodies[0].innerHTML = hist.length ? `<tr><th class="l">Время</th><th>Горизонт</th><th>Прогноз</th><th>Цена тогда</th><th>Цена потом</th><th>Направление</th><th>Против рынка</th><th>В диапазоне</th></tr>` +
    hist.map(x => `<tr><td class="l">${tstr(x.ts)}</td><td>${x.h} ч</td><td class="${pctCls(x.p_up)}">${probTxt(x.p_up)}</td><td>${fmtPx(x.px0)}</td>
      <td>${x.resolved ? fmtPx(x.px1) : `<span class="dim">ждём до ${new Date(x.ts + x.h * 3600e3).toLocaleTimeString("ru-RU", { hour: "2-digit", minute: "2-digit" })}</span>`}</td>
      <td>${x.resolved ? (x.hit == null ? '<span class="dim">без изм.</span>' : x.hit ? '<span class="pos">✓ сбылся</span>' : '<span class="neg">✗ нет</span>') : ""}</td>
      <td>${x.p_rel == null ? "" : `${x.p_rel >= 0.5 ? "сильнее" : "слабее"} ${(conf(x.p_rel) * 100).toFixed(0)}% ` + (x.resolved && x.hit_rel != null ? (x.hit_rel ? '<span class="pos">✓</span>' : '<span class="neg">✗</span>') : "")}</td>
      <td>${x.resolved && x.in_range != null ? (x.in_range ? '<span class="pos">да</span>' : '<span class="neg">нет</span>') : ""}</td></tr>`).join("")
    : '<tr><td class="muted">Программа ещё не делала прогнозов по этой монете — история появится через час работы.</td></tr>';
}

// ------------------------------------------------------------------ старт
(async function init() {
  setTab(P.tab);
  await loadLabels();
  try { S.alerts = await api("/api/alerts?limit=500"); } catch { }
  connect();
  setInterval(() => { if (P.tab === "active" || P.tab === "finished") renderAll(); }, 1000);
  setInterval(() => { if (P.tab === "signals") loadSignals(); }, 5000);
  setInterval(() => { if (P.tab === "predict") loadPredict(); }, 15000);
  loadSignals();
  loadPredict();
})();
