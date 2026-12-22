// ========================================================================
// DESK module (Trade Desk): bet tickets (desk_ticket.js), and a performance page
// and journal of real bets from Kalshi's realized P&L export (trade_desk.py). Loaded after index.html's main
// script; uses its globals (state, render, escapeHtml, fmtPnl). Every hook is
// data-desk-* so the app's global click handler never claims a Desk click.
//
// The rail button stays hidden until this browser has opened /desk once (or is
// on localhost), so the page isn't advertised to other visitors. That hides the
// button only: it is not access control.
// ========================================================================
(function () {
'use strict';

const css = `
#deskBtn[hidden]{display:none}
#deskView{display:none;flex-direction:column;flex-grow:1;min-height:0;overflow:auto;container:desk / inline-size;padding:0 4px}
.dk-bar{display:flex;align-items:center;flex-wrap:wrap;gap:8px 12px;padding:8px 4px}
.dk-bar .t{font-size:15px;font-weight:600}
.dk-bar .n{font-size:10.5px;color:var(--dim)}
.dk-btn{font-size:11px;padding:4px 10px;border:1px solid var(--amber-ring);color:var(--amber);cursor:pointer}
.dk-btn:focus-within{outline:1px solid var(--amber)}
.dk-filters{display:flex;flex-wrap:wrap;align-items:center;gap:8px;padding:0 4px 8px}
.dk-bar .seg button,.dk-filters .seg button{font-size:11px;padding:4px 10px}
.dk-filters select,.dk-filters input{background:var(--bg);border:1px solid var(--head-rule);color:var(--on);font:inherit;font-size:11.5px;padding:3px 6px;color-scheme:dark;min-width:0}
.dk-filters label{display:flex;align-items:center;gap:5px;font-size:10.5px;color:var(--dim)}
.dk-allin{display:flex;flex-wrap:wrap;gap:2px 14px;margin:0 4px 8px;padding:7px 10px;border:1px solid var(--amber-ring);background:var(--amber-soft);font-size:11.5px;color:var(--label)}
.dk-allin b{color:var(--on)}
.dk-tiles{display:grid;grid-template-columns:repeat(4,minmax(0,1fr));gap:8px;padding:0 4px 8px}
.dk-tiles .rs-tile .s{white-space:normal}
.dk-cols{display:grid;grid-template-columns:repeat(2,minmax(0,1fr));gap:8px;padding:0 4px 8px;align-items:start}
.dk-pad{padding:8px 10px;font-size:11.5px;line-height:1.5;color:var(--label)}
.dk-meter{height:6px;background:#161B22;margin:3px 0 8px}
.dk-meter i{display:block;height:100%;background:var(--amber)}
.dk-row{display:flex;justify-content:space-between;gap:10px}
.dk-tag{font-size:9px;font-weight:600;letter-spacing:.05em;padding:1px 5px;border:1px solid var(--head-rule);color:var(--muted);white-space:nowrap}
.dk-tag.trade{color:var(--blue);border-color:var(--blue-bar)}
.dk-tag.gamble{color:var(--orange);border-color:var(--orange)}
.dk-miss{color:var(--dim);font-style:italic}
#deskView .panel{flex-shrink:0}
@container desk (max-width: 1000px){ .dk-cols{grid-template-columns:minmax(0,1fr)} }
@container desk (max-width: 520px){
  .dk-tiles{grid-template-columns:repeat(2,minmax(0,1fr))}
  .dk-bar .seg button{padding:9px 14px}
  .dk-filters .seg{width:100%} .dk-filters .seg button{flex:1;padding:9px 0;font-size:12px}
  .dk-filters select,.dk-filters input{font-size:16px;padding:6px} .dk-filters select{width:100%}
  .dk-btn{padding:9px 14px;font-size:12px}
}`;
document.head.appendChild(Object.assign(document.createElement('style'), { textContent: css }));

const PAGE = 50;
const dk = { data: null, loading: false, error: null, note: null, seq: 0, all: false, tab: 'ticket',
  f: { label: 'all', type: '', from: '', to: '' } };

const cls = x => x > 0 ? 'rs-pos' : x < 0 ? 'rs-neg' : '';
const usd = x => x == null ? '--' : `<span class="${cls(x)}">${x > 0 ? '+' : x < 0 ? '-' : ''}$${Math.abs(x).toFixed(2)}</span>`;
const pct = x => x == null ? '--' : `<span class="${cls(x)}">${x > 0 ? '+' : ''}${(x * 100).toFixed(1)}%</span>`;
const num = (x, d = 2) => x == null ? '--' : x.toFixed(d);
const cents = x => (x * 100).toFixed(1).replace(/\.0$/, '') + '¢';
const rec = p => `${p.wins}-${p.losses}${p.pushes ? '-' + p.pushes : ''}`;
const tile = (k, v, s) => `<div class="rs-tile"><div class="k mono">${k}</div><div class="v mono">${v}</div><div class="s mono">${s}</div></div>`;
const panel = (title, body) => `<div class="panel"><div class="panel-head"><span class="panel-title">${title}</span></div>${body}</div>`;

async function load() {
  const seq = ++dk.seq;
  dk.loading = true; dk.error = null;
  renderDesk();
  try {
    const q = new URLSearchParams(Object.entries(dk.f).filter(([, v]) => v));
    const r = await fetch('/api/desk/performance?' + q);
    const d = await r.json();
    if (!r.ok) throw new Error(d.error || 'request failed');
    if (seq === dk.seq) dk.data = d;
    clearTimeout(dk.timer);     // closing prices arrive in the background after an import
    if (d.closes_pending) dk.timer = setTimeout(() => {
      if (state.module === 'desk' && dk.tab === 'perf' && !document.hidden && !document.activeElement.closest('.dk-filters')) load();
    }, 20000);
  } catch (e) {
    if (seq === dk.seq) dk.error = String(e.message || e);
  } finally {
    if (seq === dk.seq) { dk.loading = false; renderDesk(); }
  }
}

async function importFile(file) {
  dk.note = 'Importing…'; renderDesk();
  try {
    const r = await fetch('/api/desk/import', { method: 'POST', headers: { 'Content-Type': 'application/octet-stream' }, body: await file.arrayBuffer() });
    const d = await r.json();
    if (!r.ok) throw new Error(d.error || 'import failed');
    dk.note = `Imported ${d.added} new row${d.added === 1 ? '' : 's'}${d.already_had ? `, ${d.already_had} already here` : ''}.`;
  } catch (e) {
    dk.note = 'Import failed: ' + (e.message || e);
  }
  load();
}

function filtersHtml(d) {
  const f = dk.f;
  return `<div class="dk-filters">
    <span class="seg">${['all', 'trade', 'gamble', 'unplanned'].map(l => `<button type="button" class="${f.label === l ? 'on' : ''}" data-desk-label="${l}">${l.toUpperCase()}</button>`).join('')}</span>
    <select data-desk-f="type" aria-label="Market type"><option value="">All market types</option>${d.market_types.map(t => `<option${f.type === t ? ' selected' : ''}>${escapeHtml(t)}</option>`).join('')}</select>
    <label>FROM <input type="date" data-desk-f="from" value="${escapeHtml(f.from)}" min="${d.tracking_start}"></label>
    <label>TO <input type="date" data-desk-f="to" value="${escapeHtml(f.to)}" min="${d.tracking_start}"></label>
    ${d.filtered ? '<button type="button" class="dk-btn" data-desk-clear>CLEAR</button>' : ''}</div>`;
}

function tilesHtml(d) {
  const p = d.performance, c = d.closing_line, m = p.equal_roi_margin;
  const closeNote = `${c.with_close} bets · ${c.missing} missing${c.in_game ? ` · ${c.in_game} bought after kickoff` : ''}`;
  const seasons = d.ir_by_season.map(s => `${s.season}: ${num(s.ir)}`).join(' · ');
  return `<div class="dk-tiles">
    ${tile('RECORD', p.positions ? rec(p) : '--', `${p.positions} positions`)}
    ${tile('NET', usd(p.net), `$${p.staked.toFixed(2)} staked · $${p.fees.toFixed(2)} fees`)}
    ${tile('DOLLAR ROI', pct(p.dollar_roi), 'net / staked')}
    ${tile('EQUAL-STAKES ROI', pct(p.equal_roi), m == null ? 'needs 2 bets' : `&plusmn; ${(m * 100).toFixed(1)}% (95%)`)}
    ${tile('IR, CUMULATIVE', num(p.ir), `IC ${num(p.ic, 3)}${seasons ? ' · ' + seasons : ''}`)}
    ${tile('SIZING CHECK', num(p.ir_dollars), `IR on actual dollars vs ${num(p.ir)} at equal stakes`)}
    ${tile('CLOSE VS ENTRY', c.avg_cents == null ? '--' : `${c.avg_cents > 0 ? '+' : ''}${c.avg_cents.toFixed(1)}¢`, c.with_close ? closeNote : 'no closing prices yet')}
    ${tile('BEAT THE CLOSE', c.beat_pct == null ? '--' : `${(c.beat_pct * 100).toFixed(0)}%`, c.with_close ? `of ${c.with_close} bets` : 'no closing prices yet')}
  </div>`;
}

function breakdownHtml(d) {
  const rows = d.breakdown.map(b => `<tr><td>${escapeHtml(b.market_type)}${b.small_sample ? ' <span class="dk-tag">SMALL SAMPLE</span>' : ''}</td><td>${b.positions}</td><td>${rec(b)}</td><td>$${b.staked.toFixed(2)}</td><td>${usd(b.net)}</td><td>${pct(b.dollar_roi)}</td><td>${pct(b.equal_roi)}</td><td>${num(b.ir)}</td></tr>`).join('');
  return panel('BY MARKET TYPE', `<div class="rs-scroll"><table class="rs-tbl mono"><thead><tr><th>MARKET</th><th>BETS</th><th>W-L</th><th>STAKED</th><th>NET</th><th>ROI</th><th>EQ ROI</th><th>IR</th></tr></thead><tbody>${rows || '<tr><td colspan="8">No bets.</td></tr>'}</tbody></table></div>`);
}

function calibrationHtml(d) {
  const rows = d.calibration.map(c => `<tr><td>${c.from}-${c.to}%</td><td>${c.positions}</td><td>${(c.avg_prob * 100).toFixed(1)}%</td><td>${(c.win_rate * 100).toFixed(1)}%</td></tr>`).join('');
  return panel('CALIBRATION', rows
    ? `<div class="rs-scroll"><table class="rs-tbl mono"><thead><tr><th>MY PROBABILITY</th><th>BETS</th><th>AVERAGE</th><th>WON</th></tr></thead><tbody>${rows}</tbody></table></div>`
    : '<div class="dk-pad">No bets here have a locked probability. This fills in once you bet through tickets.</div>');
}

function progressHtml(d) {
  const p = d.progress, g = d.gamble;
  const bar = (label, v, max, txt) => `<div class="dk-row"><span>${label}</span><span class="mono">${txt}</span></div><div class="dk-meter"><i style="width:${Math.max(0, Math.min(100, 100 * (v || 0) / max))}%"></i></div>`;
  const ok = (b, t) => `<div class="dk-row"><span>${t}</span><b class="mono ${b ? 'rs-pos' : 'rs-neg'}">${b ? 'PASS' : 'FAIL'}</b></div>`;
  return panel('PROGRESS', `<div class="dk-pad">
      ${bar('Trades', p.bets, p.target_bets, `${p.bets} / ${p.target_bets}`)}
      ${bar('IR, trades only', p.ir, p.target_ir, `${num(p.ir)} / ${p.target_ir.toFixed(1)}`)}
      ${bar(`Gambling bucket used, ${g.season} season`, g.used, g.bucket, `$${g.used.toFixed(2)} of $${g.bucket.toFixed(0)}${g.left ? '' : ' · EMPTY'}`)}
    </div>`) + panel('STEP-UP CHECK', `<div class="dk-pad">${d.step_up.map(s => `
      <div class="dk-row" style="margin-bottom:2px"><b>$${s.stake.toFixed(0)} stake</b><b class="mono ${s.pass ? 'rs-pos' : 'rs-neg'}">${s.pass ? 'PASS' : 'FAIL'}</b></div>
      ${ok(s.enough, `${s.trades} of ${s.needed} new trades`)}
      ${ok(s.beating_close, `Beating the close on average${s.missing_close ? ` (${s.missing_close} missing a close)` : ''}`)}
      ${ok(s.profitable, 'Profitable after fees')}`).join('<div style="height:10px"></div>')}
      <div class="n" style="margin-top:8px;color:var(--dim);font-size:10.5px">Only trades made through tickets count. Your stake stays $${d.stake.toFixed(0)} until you change it in desk_config.py.</div></div>`);
}

function journalHtml(d) {
  const list = dk.all ? d.positions : d.positions.slice(0, PAGE);
  const day = iso => new Date(iso).toLocaleDateString('en-US', { timeZone: 'America/New_York', month: 'short', day: 'numeric' });
  const rows = list.map(p => `<tr><td>${day(p.opened)}</td><td class="l">${p.side.toUpperCase()} ${escapeHtml(p.ticker)}</td><td class="l">${escapeHtml(p.market_type)}</td>
    <td class="l"><span class="dk-tag ${p.label}"${p.after_fact ? ' title="Labeled after the fact"' : ''}>${p.label.toUpperCase()}</span>${p.after_fact ? ' <span class="dk-miss">after the fact</span>' : ''}</td>
    <td>${+p.contracts.toFixed(2)}</td><td>${cents(p.entry)}</td><td>${p.prob == null ? '<span class="dk-miss">none</span>' : (p.prob * 100).toFixed(1) + '%'}</td>
    <td>${p.close == null ? `<span class="dk-miss">${p.in_game ? 'in-game' : 'missing'}</span>` : cents(p.close)}</td><td>$${p.fees.toFixed(2)}</td><td>${usd(p.net)}</td></tr>`).join('');
  return `<div style="padding:0 4px 12px">${panel(`JOURNAL<span class="mono" style="margin-left:8px;font-size:9.5px;color:var(--dim)">${d.positions.length}</span>`,
    `<div class="rs-scroll"><table class="rs-tbl mono"><thead><tr><th>OPENED</th><th class="l">MARKET</th><th class="l">TYPE</th><th class="l">LABEL</th><th>QTY</th><th>ENTRY</th><th>MY PROB</th><th>CLOSE</th><th>FEES</th><th>NET</th></tr></thead><tbody>${rows || '<tr><td colspan="10">No bets.</td></tr>'}</tbody></table></div>
    ${d.positions.length > list.length ? `<div class="dk-pad"><button type="button" class="dk-btn" data-desk-all>SHOW ALL ${d.positions.length}</button></div>` : ''}`)}</div>`;
}

window.renderDesk = function renderDesk() {
  if (state.module !== 'desk') return;
  const el = document.getElementById('deskView'), d = dk.data;
  const tabs = `<span class="seg">${[['ticket', 'TICKETS'], ['perf', 'PERFORMANCE']].map(([k, n]) => `<button type="button" class="${dk.tab === k ? 'on' : ''}" data-desk-tab="${k}">${n}</button>`).join('')}</span>`;
  if (dk.tab === 'ticket') {
    // The ticket redraws itself; the app's own render() must not wipe a half-typed one.
    if (document.getElementById('dkTicket')) return;
    el.innerHTML = `<div class="dk-bar"><span class="t">TRADE DESK</span>${tabs}</div><div id="dkTicket"></div>`;
    deskTicket.mount(document.getElementById('dkTicket'));
    return;
  }
  if (!d && !dk.loading && !dk.error) { load(); return; }
  let body = '';
  if (dk.error) body = `<div class="empty" style="color:var(--orange)">${escapeHtml(dk.error)}</div>`;
  else if (!d) body = '<div class="empty">Loading…</div>';
  else if (!d.imported.rows) body = '<div class="empty">No bets yet. Import your Kalshi realized P&amp;L export (.csv or .zip) to start.</div>';
  else body = filtersHtml(d) + `<div class="dk-allin mono">
      <span><b>REAL ALL-IN</b> since ${d.tracking_start}: <b>${usd(d.all_in.net)}</b> on ${d.all_in.positions} positions, every label</span>
      <span>Whole import: <b>${usd(d.imported.net)}</b></span></div>`
    + tilesHtml(d) + `<div class="dk-cols"><div class="rs-stack">${breakdownHtml(d)}${calibrationHtml(d)}</div><div class="rs-stack">${progressHtml(d)}</div></div>` + journalHtml(d);
  const top = el.scrollTop;
  el.innerHTML = `<div class="dk-bar"><span class="t">TRADE DESK</span>${tabs}
      <label class="dk-btn">IMPORT P&amp;L<input type="file" class="sr" accept=".csv,.zip" data-desk-file></label>
      ${dk.note ? `<span class="n mono" role="status">${escapeHtml(dk.note)}</span>` : ''}${d && d.closes_pending ? `<span class="n mono">Looking up ${d.closes_pending} closing prices…</span>` : ''}${dk.loading && d ? '<span class="n mono">LOADING…</span>' : ''}</div>${body}`;
  el.scrollTop = top;
};

const view = document.getElementById('deskView');
view.addEventListener('click', e => {
  const l = e.target.closest('[data-desk-label]'), t = e.target.closest('[data-desk-tab]');
  if (t && t.dataset.deskTab !== dk.tab) { dk.tab = t.dataset.deskTab; dk.tab === 'perf' ? load() : renderDesk(); return; }
  if (l) { dk.f.label = l.dataset.deskLabel; dk.all = false; load(); }
  else if (e.target.closest('[data-desk-clear]')) { dk.f = { label: 'all', type: '', from: '', to: '' }; dk.all = false; load(); }
  else if (e.target.closest('[data-desk-all]')) { dk.all = true; renderDesk(); }
});
view.addEventListener('change', e => {
  const t = e.target;
  if (t.matches('[data-desk-file]')) { if (t.files[0]) importFile(t.files[0]); }
  else if (t.dataset.deskF) { dk.f[t.dataset.deskF] = t.value; dk.all = false; load(); }
});

const here = location.pathname === '/desk';
let known = here || ['localhost', '127.0.0.1'].includes(location.hostname);
try { if (here) localStorage.setItem('desk.on', '1'); known = known || localStorage.getItem('desk.on') === '1'; } catch (e) {}
document.getElementById('deskBtn').hidden = !known;
if (here) { state.module = 'desk'; render(); }
})();
