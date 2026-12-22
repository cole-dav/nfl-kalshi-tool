// ========================================================================
// Trade Desk bet tickets (desk_tickets.py). Loaded before desk.js, which calls
// deskTicket.mount(). Step 1 picks a market and locks a probability with no price
// on screen; the server sends none until then. Step 2 shows the live book, edge
// and rule checks. "Save & copy" places nothing: it copies the order as text.
// ========================================================================
window.deskTicket = (function () {
'use strict';

const css = `
#tkMsg:empty{display:none}
.tk-cols{display:grid;grid-template-columns:minmax(0,1.15fr) minmax(0,1fr);gap:8px;padding:0 4px 12px;align-items:start}
.tk-stack{display:flex;flex-direction:column;gap:8px;min-width:0}
.tk-form{display:grid;grid-template-columns:repeat(2,minmax(0,1fr));gap:10px;padding:10px}
.tk-form label,.tk-f{display:flex;flex-direction:column;gap:4px;font-size:10.5px;color:var(--dim);min-width:0}
.tk-form .w{grid-column:1/-1}
.tk-in{background:var(--bg);border:1px solid var(--head-rule);color:var(--on);font:inherit;font-size:13px;padding:6px 8px;color-scheme:dark;width:100%;min-width:0;box-sizing:border-box}
.tk-side{display:flex;gap:6px}.tk-side button,.tk-lab button{flex:1;padding:8px;border:1px solid var(--head-rule);color:var(--muted);font-size:12px;font-weight:600;cursor:pointer}
.tk-side button.on,.tk-lab button.on{border-color:var(--amber);color:var(--amber);background:var(--amber-soft)}
.tk-lab{display:flex;gap:6px}.tk-lab button:disabled{opacity:.4;cursor:not-allowed}
.tk-go{padding:9px 14px;background:var(--amber);color:#0B0E12;font-size:12px;font-weight:700;cursor:pointer}
.tk-go:disabled{opacity:.4;cursor:not-allowed}
.tk-sub{padding:6px 10px;border:1px solid var(--head-rule);color:var(--label);font-size:11px;cursor:pointer}
.tk-grid{display:grid;grid-template-columns:repeat(4,minmax(0,1fr));gap:1px;background:var(--head-rule);border-top:1px solid var(--head-rule);border-bottom:1px solid var(--head-rule)}
.tk-grid>div{background:var(--panel,#0F1419);padding:7px 10px;min-width:0}.tk-grid .k{font-size:9.5px;color:var(--dim)}.tk-grid .v{font-size:15px;color:var(--on)}.tk-grid .s{font-size:10px;color:var(--muted)}
.tk-msg{margin:8px 10px;padding:7px 10px;font-size:11.5px;line-height:1.45;border-left:2px solid var(--orange);background:rgba(255,122,69,.08);color:var(--on)}
.tk-msg.ok{border-color:var(--blue);background:rgba(88,166,255,.08)}
.tk-pad{padding:8px 10px;font-size:11.5px;line-height:1.5;color:var(--label)}
.tk-copy{display:block;padding:8px;background:var(--bg);border:1px dashed var(--amber-ring);color:var(--on);font-size:12px;user-select:all;overflow-wrap:anywhere;margin:6px 0}
.tk-item{padding:9px 10px;border-bottom:1px solid var(--head-rule);font-size:11.5px;color:var(--label)}
.tk-item:last-child{border-bottom:0}.tk-item .h{color:var(--on);font-size:12.5px;overflow-wrap:anywhere}
.tk-line{display:flex;flex-wrap:wrap;align-items:center;gap:6px 10px;margin-top:6px}
@container desk (max-width: 900px){.tk-cols{grid-template-columns:minmax(0,1fr)}}
@container desk (max-width: 520px){.tk-in{font-size:16px;padding:9px 8px}.tk-grid{grid-template-columns:repeat(2,minmax(0,1fr))}.tk-sub{padding:9px 12px}.tk-go{width:100%;padding:12px}.tk-side button,.tk-lab button{padding:11px}}`;
document.head.appendChild(Object.assign(document.createElement('style'), { textContent: css }));

const blank = () => ({ game: '', series: '', ticker: '', side: '', prob: '' });
const tk = { root: null, games: null, series: [], markets: null, pick: blank(), id: null, q: null, label: '',
  ownQty: false, busy: false, msg: null, copied: null, list: null, seq: 0, timer: null };
const $ = id => document.getElementById(id);
const c = x => x == null ? '--' : (x * 100).toFixed(2).replace(/\.?0+$/, '') + '¢';
const d2 = x => '$' + x.toFixed(2);
const pc = x => (x * 100).toFixed(2).replace(/\.?0+$/, '') + '%';
const n0 = x => x >= 10000 ? Math.round(x / 1000).toLocaleString() + 'k' : (+x.toFixed(2)).toLocaleString();
const sg = x => x == null ? '--' : `<span class="${x > 0 ? 'rs-pos' : 'rs-neg'}">${x > 0 ? '+' : ''}${c(x)}</span>`;
const E = escapeHtml;
const panel = (t, b) => `<div class="panel"><div class="panel-head"><span class="panel-title">${t}</span></div>${b}</div>`;

async function api(path, body) {
  const r = await fetch('/api/desk/' + path, body ? { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(body) } : {});
  const j = await r.json();
  if (!r.ok) throw new Error(j.error || 'request failed');
  return j;
}
const fail = e => { tk.msg = String(e.message || e); };

function mount(root) {
  tk.root = root;
  draw();
  if (!tk.games) api('games').then(g => { tk.games = g.games; tk.series = g.series; }, fail).finally(drawForm);
  loadList();
  if (tk.id) quote();
}
async function loadList() {
  try { tk.list = await api('tickets'); } catch (e) { fail(e); drawForm(); }
  drawList();
}

// ---- step 1: no price anywhere on this screen ----
function pickHtml() {
  const p = tk.pick, opt = (v, t, on) => `<option value="${E(v)}"${on ? ' selected' : ''}>${E(t)}</option>`;
  const day = s => new Date(s + 'T12:00').toLocaleDateString('en-US', { weekday: 'short', month: 'short', day: 'numeric' });
  return panel('NEW TICKET: YOUR PROBABILITY FIRST', `<div class="tk-form">
    <label>GAME<select class="tk-in" data-desk-tk="game">${opt('', tk.games ? 'Choose a game' : 'Loading…')}${(tk.games || []).map(g => opt(g.game, `${g.away} at ${g.home}, ${day(g.date)}`, g.game === p.game)).join('')}</select></label>
    <label>MARKET TYPE<select class="tk-in" data-desk-tk="series">${opt('', 'Choose a type')}${tk.series.map(s => opt(s.series, s.name, s.series === p.series)).join('')}</select></label>
    <label class="w">LINE<select class="tk-in" data-desk-tk="ticker">${opt('', !p.game || !p.series ? 'Choose a game and type first' : !tk.markets ? 'Loading…' : tk.markets.length ? 'Choose a line' : 'No open lines')}${(tk.markets || []).map(m => opt(m.ticker, m.title, m.ticker === p.ticker)).join('')}</select></label>
    <label class="w">OR PASTE A KALSHI TICKER<input class="tk-in mono" data-desk-tk="raw" autocapitalize="characters" autocomplete="off" spellcheck="false" value="${E(p.ticker)}"></label>
    <div class="tk-f">BUYING<div class="tk-side">${['yes', 'no'].map(s => `<button type="button" data-desk-tk-side="${s}" class="${p.side === s ? 'on' : ''}">${s.toUpperCase()}</button>`).join('')}</div></div>
    <label>CHANCE YOUR SIDE WINS, %<input class="tk-in mono" data-desk-tk="prob" inputmode="decimal" autocomplete="off" value="${E(p.prob)}"></label>
    <div class="w"><button type="button" class="tk-go" data-desk-tk-do="lock"${tk.busy ? ' disabled' : ''}>LOCK MY PROBABILITY & SHOW PRICES</button></div></div>`);
}

// ---- step 2 ----
function quoteHtml() {
  const q = tk.q;
  if (!q) return `<div class="empty">${tk.msg ? '' : 'Getting prices…'}</div>`;
  const cell = (k, v, s) => `<div><div class="k mono">${k}</div><div class="v mono">${v}</div><div class="s mono">${s || ''}</div></div>`;
  const size = l => l.length ? n0(l[0][1]) + ' there' : 'nobody';
  const max = q.max_limit == null ? `No price clears ${c(q.min_edge)}` : `Highest price that clears ${c(q.min_edge)}: <b>${c(q.max_limit)}</b>${q.max_limit_taker ? ' (taker)' : ' (resting)'}`;
  const rest = q.max_resting != null && q.max_resting !== q.max_limit ? ` &middot; resting: <b>${c(q.max_resting)}</b>` : '';
  const chosen = tk.label === 'trade' ? q.trade_blocks : tk.label === 'gamble' ? q.gamble_blocks : [];
  const why = (t, bs) => bs.length ? `<div class="tk-msg"><b>${t}</b><br>${bs.map(b => E(b.why)).join('<br>')}</div>` : '';
  const depth = q.bids.length || q.asks.length ? `<div class="rs-scroll"><table class="rs-tbl mono"><thead><tr><th>SIZE</th><th>BID</th><th>ASK</th><th>SIZE</th></tr></thead><tbody>${
    Array.from({ length: Math.max(q.bids.length, q.asks.length) }, (_, i) => `<tr><td>${q.bids[i] ? n0(q.bids[i][1]) : ''}</td><td>${q.bids[i] ? c(q.bids[i][0]) : ''}</td><td>${q.asks[i] ? c(q.asks[i][0]) : ''}</td><td>${q.asks[i] ? n0(q.asks[i][1]) : ''}</td></tr>`).join('')}</tbody></table></div>` : '';
  return `<div class="tk-grid">
      ${cell('BID', c(q.bid), size(q.bids))}${cell('ASK', c(q.ask), size(q.asks))}${cell('SPREAD', c(q.spread), 'for ' + q.side.toUpperCase())}
      ${cell('EDGE', sg(q.edge), 'per contract, after fees')}
      ${cell('FEE / CONTRACT', c(q.fee_per_contract), q.taker ? 'taker' : 'maker')}${cell('TOTAL COST', d2(q.cost), 'fees included')}
      ${cell('PAYS IF RIGHT', d2(q.contracts), `on ${q.contracts} contracts`)}${cell('MARKET TYPE', `<span style="font-size:12px">${E(q.market_type)}</span>`)}</div>
    <div class="tk-pad">${max}${rest}</div>
    ${q.taker ? `<div class="tk-msg"><b>This crosses the spread.</b> At ${c(q.price)} you'd buy right away and pay the taker fee. ${n0(q.available)} contracts are offered at that price or better.</div>` : ''}
    ${why("Can't be a trade", q.trade_blocks)}${q.trade_blocks.length ? why("Can't be a gamble either", q.gamble_blocks) : ''}
    ${q.compare.length ? `<div class="tk-pad" style="padding-bottom:2px"><b>Same team, same game.</b> Keep only the best one. To switch from a resting order, cancel it on Kalshi and check "expired or canceled" on its ticket.</div><div class="rs-scroll"><table class="rs-tbl mono"><thead><tr><th class="l">LINE</th><th class="l">STATUS</th><th>MINE</th><th>BID</th><th>ASK</th><th>EDGE AT BID</th><th>EDGE AT ASK</th></tr></thead><tbody>${q.compare.map(r => `<tr><td class="l">${r.side.toUpperCase()} ${E(r.title)}${r.best ? ' <span class="dk-tag trade">BEST EDGE</span>' : ''}</td><td class="l">${r.state}${r.state === 'draft' ? ` <button type="button" class="tk-sub" data-desk-tk-open="${r.id}">OPEN</button>` : ''}</td><td>${r.prob == null ? '--' : pc(r.prob)}</td><td>${c(r.bid)}</td><td>${c(r.ask)}</td><td>${sg(r.edge_bid)}</td><td>${sg(r.edge_ask)}</td></tr>`).join('')}</tbody></table></div>` : ''}
    ${depth}
    <div class="tk-pad"><div class="tk-f">LABEL, LOCKED ONCE SAVED<div class="tk-lab">
      <button type="button" data-desk-tk-label="trade" class="${tk.label === 'trade' ? 'on' : ''}"${q.trade_blocks.length ? ' disabled' : ''}>TRADE</button>
      <button type="button" data-desk-tk-label="gamble" class="${tk.label === 'gamble' ? 'on' : ''}"${q.gamble_blocks.length ? ' disabled' : ''}>GAMBLE</button></div></div>
      <div class="tk-line"><button type="button" class="tk-go" data-desk-tk-do="save"${!tk.label || chosen.length || tk.busy || !q.active || q.contracts < 1 ? ' disabled' : ''}>SAVE & COPY ORDER</button>
      <button type="button" class="tk-sub" data-desk-tk-do="refresh">REFRESH PRICES</button><button type="button" class="tk-sub" data-desk-tk-do="discard">DISCARD</button></div></div>`;
}
function ticketHtml() {
  const q = tk.q;
  return panel(`TICKET #${tk.id}`, `<div class="tk-pad" id="tkHead"></div>
    <div class="tk-form"><label>LIMIT PRICE, ¢<input class="tk-in mono" id="tkPrice" data-desk-tk="price" inputmode="decimal" autocomplete="off" value="${q ? +(q.price * 100).toFixed(2) : ''}"></label>
    <label>CONTRACTS<input class="tk-in mono" id="tkQty" data-desk-tk="qty" inputmode="numeric" autocomplete="off" value="${q ? q.contracts : ''}"></label></div>
    <div id="tkQuote"></div>`);
}
function headHtml() {
  const q = tk.q;
  if (!q) return '';
  const at = s => new Date(s).toLocaleString('en-US', { timeZone: 'America/New_York', month: 'short', day: 'numeric', hour: 'numeric', minute: '2-digit', second: '2-digit' }) + ' ET';
  return `<div style="font-size:14px;color:var(--on)"><b>${q.side.toUpperCase()}</b> ${E(q.title)}</div><div class="mono" style="font-size:10.5px;color:var(--dim)">${E(q.ticker)}</div>
    <div class="tk-line">My probability: <b class="mono">${pc(q.prob)}</b> <button type="button" class="tk-sub" data-desk-tk-do="prob">CHANGE</button></div>
    <div class="mono" style="font-size:10.5px;color:var(--dim)">${q.prob_log.map(l => `${pc(+l.prob)} ${l.after_price ? 'after seeing a price' : 'locked blind'}, ${at(l.at)}`).join('<br>')}</div>`;
}
function draw() { if (tk.root) { tk.root.innerHTML = '<div class="tk-cols"><div class="tk-stack" id="tkForm"></div><div class="tk-stack" id="tkList"></div></div>'; drawForm(); drawList(); } }
function drawForm() {
  if (!$('tkForm')) return;
  $('tkForm').innerHTML = `<div id="tkMsg"></div>${tk.id ? ticketHtml() : pickHtml()}`;
  drawMsg(); drawQuote();
}
function drawMsg() {
  if (!$('tkMsg')) return;
  $('tkMsg').innerHTML = (tk.msg ? `<div class="tk-msg" role="alert" style="margin:0">${E(tk.msg)}</div>` : '')
    + (tk.copied ? `<div class="tk-msg ok" role="status" style="margin:0">Ticket #${tk.copied.id} saved. ${tk.copied.ok ? 'Copied' : "Your browser didn't allow copying, so select this"}; nothing has been placed on Kalshi.<code class="tk-copy mono">${E(tk.copied.text)}</code></div>` : '');
}
function drawQuote() { if ($('tkQuote')) { $('tkQuote').innerHTML = quoteHtml(); $('tkHead').innerHTML = headHtml(); } }

async function quote(fresh) {
  const seq = ++tk.seq, body = { id: tk.id };
  if (!fresh && $('tkPrice') && $('tkPrice').value) { body.price = $('tkPrice').value; if (tk.ownQty) body.contracts = $('tkQty').value; }
  try {
    const q = await api('quote', body);
    if (seq !== tk.seq) return;
    tk.q = q; tk.msg = null;
    if ((tk.label === 'trade' && q.trade_blocks.length) || (tk.label === 'gamble' && q.gamble_blocks.length)) tk.label = '';
  } catch (e) { if (seq !== tk.seq) return; fail(e); tk.q = fresh ? null : tk.q; tk.label = ''; }
  drawMsg(); drawQuote();
  if (tk.q && $('tkPrice')) {
    if (fresh) $('tkPrice').value = +(tk.q.price * 100).toFixed(2);
    if (!tk.ownQty) $('tkQty').value = tk.q.contracts;
  }
}
function open(id) { Object.assign(tk, { id, q: null, label: '', ownQty: false, msg: null, copied: null }); drawForm(); quote(true); }
function close() { tk.seq++; clearTimeout(tk.timer); Object.assign(tk, { id: null, q: null, label: '', pick: { ...blank(), game: tk.pick.game, series: tk.pick.series } }); }

async function loadMarkets() {
  const { game, series } = tk.pick;
  tk.markets = null; tk.pick.ticker = '';
  drawForm();
  if (!game || !series) return;
  let got = [];
  try { got = (await api(`markets?game=${encodeURIComponent(game)}&series=${encodeURIComponent(series)}`)).markets; tk.msg = null; } catch (e) { fail(e); }
  if (tk.pick.game === game && tk.pick.series === series) { tk.markets = got; if (!tk.id) drawForm(); }
}

const actions = {
  async lock() { const p = tk.pick; const r = await api('lock', { ticker: p.ticker, side: p.side, prob: p.prob }); open(r.id); loadList(); },
  async refresh() { await quote(); },
  async prob() {
    const v = prompt('New probability, in %. The change is logged as made after seeing the price.', +(tk.q.prob * 100).toFixed(2));
    if (v == null) return;
    await api('prob', { id: tk.id, prob: v }); await quote();
  },
  async discard() { await api('discard', { id: tk.id }); close(); drawForm(); loadList(); },
  async save() {
    clearTimeout(tk.timer);
    const q = tk.q, qty = $('tkQty').value.trim(), price = $('tkPrice').value.trim();
    if (+price !== +(q.price * 100).toFixed(2) || +qty !== q.contracts) { await quote(); throw new Error('The numbers just changed. Check them, then save again.'); }
    let r;
    try { r = await api('save', { id: tk.id, price, contracts: qty, label: tk.label, taker_ok: q.taker }); }
    catch (e) { await quote(); throw e; }
    let ok = true;
    try { await navigator.clipboard.writeText(r.copy); } catch (e) { ok = false; }
    close(); tk.copied = { id: r.id, text: r.copy, ok }; drawForm(); loadList();
  },
  async sync() { const r = await api('sync', {}); tk.msg = `Synced: ${r.new_fills} new fills, ${r.open_positions} open positions.`; drawMsg(); loadList(); },
};
async function run(name, btn) {
  if (tk.busy) return;
  tk.busy = true; if (btn) btn.disabled = true; tk.msg = null; if (name !== 'refresh') tk.copied = null;
  try { await actions[name](); } catch (e) { fail(e); }
  tk.busy = false;
  if (btn && btn.isConnected) btn.disabled = false;
  drawMsg(); if (tk.id) drawQuote();
}

// ---- saved tickets ----
function drawList() {
  const el = $('tkList'), l = tk.list;
  if (!el) return;
  if (!l) { el.innerHTML = '<div class="empty">Loading…</div>'; return; }
  const day = s => new Date(s).toLocaleString('en-US', { timeZone: 'America/New_York', month: 'short', day: 'numeric', hour: 'numeric', minute: '2-digit' });
  const item = t => `<div class="tk-item"><div class="h"><b>${t.side.toUpperCase()}</b> ${E(t.title)}</div>
    <div class="tk-line mono"><span class="dk-tag ${t.label}">${t.label.toUpperCase()}</span><span class="dk-tag">${t.status.toUpperCase()}</span><span>${t.contracts} at ${c(t.price)}</span><span>${d2(t.cost)}</span><span>mine ${pc(t.prob)}</span><span>edge ${sg(t.edge)}</span></div>
    ${t.game_over && t.resting ? '<div style="color:var(--orange);margin-top:4px">The game day has passed. Mark what filled, or that it expired.</div>' : ''}
    <div class="tk-line"><button type="button" class="tk-sub" data-desk-tk-copy="${E(t.copy)}">COPY</button>
      <label>Filled <input class="tk-in mono" style="width:72px;display:inline-block;padding:5px 6px" inputmode="decimal" aria-label="Contracts filled" data-desk-tk-filled="${t.id}" value="${t.filled}"> of ${t.contracts}</label>
      <label><input type="checkbox" data-desk-tk-expired="${t.id}"${t.expired ? ' checked' : ''}> expired or canceled</label>
      <span class="mono" style="font-size:10.5px;color:var(--dim)">#${t.id}, ${day(t.saved_at)}</span></div></div>`;
  el.innerHTML = (l.drafts.length ? panel('LOCKED, NOT SAVED', l.drafts.map(x => `<div class="tk-item"><div class="h"><b>${x.side.toUpperCase()}</b> ${E(x.title)}</div><div class="tk-line mono">mine ${pc(x.prob)}<button type="button" class="tk-sub" data-desk-tk-open="${x.id}">OPEN</button></div></div>`).join('')) : '')
    + panel('TICKETS', `<div class="tk-pad">Gambling bucket: <b class="mono">${d2(l.gamble_left)}</b> left this season.${l.can_sync ? ` <button type="button" class="tk-sub" data-desk-tk-do="sync">SYNC FILLS FROM KALSHI</button>` : ''}${l.synced_at ? `<br>Last sync ${day(l.synced_at)}.` : '<br>Positions opened without a ticket don\'t count toward the $6 game limit until a sync.'}</div>${l.tickets.map(item).join('') || '<div class="empty">No saved tickets yet.</div>'}`)
    + (l.unplanned_fills.length ? panel('UNPLANNED FILLS', l.unplanned_fills.map(f => `<div class="tk-item mono">${f.side.toUpperCase()} ${E(f.ticker)}<br>${f.contracts} at ${c(f.price)}, ${day(f.at)}</div>`).join('')) : '');
}
async function status(id, change) {
  try { await api('status', { id, ...change }); tk.msg = null; } catch (e) { fail(e); }
  drawMsg(); await loadList(); if (tk.id) quote();
}

const view = document.getElementById('deskView');
view.addEventListener('click', e => {
  const b = e.target.closest('button');
  if (!b) return;
  const s = b.dataset;
  if (s.deskTkDo) run(s.deskTkDo, b);
  else if (s.deskTkSide) { tk.pick.side = s.deskTkSide; drawForm(); }
  else if (s.deskTkLabel) { tk.label = s.deskTkLabel; drawQuote(); }
  else if (s.deskTkOpen) open(+s.deskTkOpen);
  else if (s.deskTkCopy) navigator.clipboard.writeText(s.deskTkCopy).then(() => { b.textContent = 'COPIED'; }, () => { prompt('Copy this order:', s.deskTkCopy); });
});
view.addEventListener('input', e => {
  const k = e.target.dataset.deskTk;
  if (k === 'prob') tk.pick.prob = e.target.value;
  else if (k === 'raw') tk.pick.ticker = e.target.value.trim();
  else if (k === 'price' || k === 'qty') {
    if (k === 'qty') tk.ownQty = e.target.value.trim() !== '';
    clearTimeout(tk.timer); tk.timer = setTimeout(() => quote(), 450);
  }
});
view.addEventListener('change', e => {
  const s = e.target.dataset;
  if (s.deskTk === 'game' || s.deskTk === 'series') { tk.pick[s.deskTk] = e.target.value; loadMarkets(); }
  else if (s.deskTk === 'ticker') { tk.pick.ticker = e.target.value; drawForm(); }
  else if (s.deskTkFilled) status(+s.deskTkFilled, { filled: e.target.value });
  else if (s.deskTkExpired) status(+s.deskTkExpired, { expired: e.target.checked });
});
return { mount };
})();
