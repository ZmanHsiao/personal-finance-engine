// Shared helpers for the generated dashboards (inlined at render time). Expects `D` to be defined.
const $ = id => document.getElementById(id);
const el = (tag, attrs={}, text) => { const e = document.createElement(tag); for (const k in attrs) e.setAttribute(k, attrs[k]); if (text != null) e.textContent = text; return e; };
const svgEl = (tag, attrs={}) => { const e = document.createElementNS('http://www.w3.org/2000/svg', tag); for (const k in attrs) e.setAttribute(k, attrs[k]); return e; };
const money = (v, compact) => { if (v == null || isNaN(v)) return '—'; const s = v < 0 ? '-' : ''; const a = Math.abs(v);
  if (compact && a >= 1e6) return s + '$' + (a/1e6).toFixed(a >= 1e7 ? 0 : 2) + 'M';
  if (compact && a >= 1e4) return s + '$' + Math.round(a/1e3) + 'K';
  if (compact && a >= 1e3) return s + '$' + (a/1e3).toFixed(1) + 'K';
  return s + '$' + a.toLocaleString(undefined, {maximumFractionDigits: a >= 100 ? 0 : 2}); };
const whole = v => v == null ? '—' : (v < 0 ? '-$' : '$') + Math.round(Math.abs(v)).toLocaleString();
const pct = v => v == null || isNaN(v) ? '—' : Math.round(v * 100) + '%';
const monthLabel = m => { const [y, mo] = m.split('-'); return new Date(+y, +mo - 1, 1).toLocaleString(undefined, {month: 'short'}) + (mo === '01' ? " '" + y.slice(2) : ''); };
const dayLabel = d => new Date(d + 'T12:00').toLocaleDateString(undefined, {month: 'short', day: 'numeric'});
const niceMax = v => { if (v <= 0) return 1; const p = Math.pow(10, Math.floor(Math.log10(v))); const n = v / p; return (n <= 1 ? 1 : n <= 2 ? 2 : n <= 2.5 ? 2.5 : n <= 5 ? 5 : 10) * p; };
const css = v => getComputedStyle(document.querySelector('.viz-root')).getPropertyValue(v).trim();
const CUR = D.month;

const tip = $('tip');
function showTip(evt, title, rows) {
  tip.replaceChildren(el('div', {class: 't'}, title));
  for (const [name, val, color] of rows) { const r = el('div', {class: 'r'}); const l = el('span');
    if (color) { const k = el('i', {class: 'k'}); k.style.background = color; l.append(k); }
    l.append(document.createTextNode(name)); r.append(l, el('span', {class: 'v'}, val)); tip.append(r); }
  const b = evt.target.getBoundingClientRect(); const x = evt.clientX || b.left, y = evt.clientY || b.top;
  tip.style.opacity = 1; const w = tip.offsetWidth;
  tip.style.left = Math.min(window.innerWidth - w - 8, x + 14) + 'px'; tip.style.top = (y + 14) + 'px';
}
const hideTip = () => tip.style.opacity = 0;
function hover(node, title, rows) {
  node.setAttribute('tabindex', '0'); node.classList.add('hit');
  const h = e => showTip(e, title, typeof rows === 'function' ? rows() : rows);
  node.addEventListener('pointermove', h); node.addEventListener('focus', h);
  node.addEventListener('pointerleave', hideTip); node.addEventListener('blur', hideTip);
}
function table(cols, rows, cls) {
  const t = el('table', cls ? {class: cls} : {}); const hr = el('tr');
  for (const c of cols) hr.append(el('th', c.num ? {class: 'num'} : {}, c.label));
  t.append(el('thead')); t.tHead.append(hr); const tb = el('tbody'); t.append(tb);
  for (const r of rows) { const tr = el('tr'); if (r._cls) tr.className = r._cls;
    for (const c of cols) { const td = el('td', c.num ? {class: 'num'} : {});
      const v = c.get(r); if (v instanceof Node) td.append(v); else td.textContent = v ?? ''; tr.append(td); } tb.append(tr); }
  return t;
}
const tiles = (host, items) => { for (const [l, v, d] of items) { const t = el('div', {class: 'tile'});
  t.append(el('div', {class: 'lab'}, l), el('div', {class: 'val'}, v)); if (d) t.append(el('div', {class: 'delta'}, d)); host.append(t); } };
const legend = (host, items) => { for (const [n, c, dashed] of items) { const s = el('span'); const i = el('i');
  if (dashed) { i.style.background = 'none'; i.style.height = '0'; i.style.borderTop = '2px dashed ' + css(c); } else i.style.background = css(c);
  s.append(i, document.createTextNode(n)); host.append(s); } };
const signed = (v, goodWhenUp = true) => { if (v == null) return '—'; const span = el('span', {class: v === 0 ? '' : (v > 0) === goodWhenUp ? 'down' : 'up'}, (v > 0 ? '+' : '') + whole(v)); return span; };
function progress(value, target, opts = {}) {
  const tr = el('div', {class: 'track'}); const f = el('div', {class: 'fill' + (opts.cls ? ' ' + opts.cls : '')});
  f.style.width = Math.max(0, Math.min(100, target ? value / target * 100 : 0)) + '%'; if (value <= 0) f.style.display = 'none';
  tr.append(f); if (opts.mark != null) { const m = el('div', {class: 'mark'}); m.style.left = 'calc(' + Math.min(100, opts.mark * 100) + '% - 1px)'; tr.append(m); }
  return tr;
}
function axisY(s, lo, hi, L, R, W, y, fmt = v => money(v, true)) {
  const step = niceMax((hi - lo) / 4 || 1);
  for (let v = Math.ceil(lo / step - 1e-9) * step; v <= hi + 1e-6; v += step) {
    s.append(svgEl('line', {x1: L, x2: W - R, y1: y(v), y2: y(v), stroke: Math.abs(v) < 1e-6 ? css('--axis') : css('--grid')}));
    const t = svgEl('text', {x: L - 6, y: y(v) + 4, 'text-anchor': 'end'}); t.textContent = fmt(v); s.append(t); }
}
const range = (vals, floor0 = true) => { let lo = Math.min(...vals), hi = Math.max(...vals); if (floor0) lo = Math.min(0, lo);
  const step = niceMax((hi - lo) / 4 || 1); return [Math.floor(lo / step) * step, Math.ceil(hi / step) * step || step]; };
function colPath(x, y0, y1, w) { const h = y0 - y1; if (h <= 0) return ''; const r = Math.min(4, h, w / 2);
  return `M${x},${y0} V${y1 + r} Q${x},${y1} ${x + r},${y1} H${x + w - r} Q${x + w},${y1} ${x + w},${y1 + r} V${y0} Z`; }

// generic line chart over dates: one y-axis, crosshair tooltip, direct end labels
function lineChart(host, series, aria, opts = {}) {
  const dates = [...new Set(series.flatMap(sr => sr.points.map(p => p[0])))].sort();
  const t0 = Date.parse(dates[0]), t1 = Date.parse(dates[dates.length - 1]) || t0 + 1;
  const W = opts.w || 560, H = opts.h || 210, L = opts.w ? 40 : 52, R = opts.w ? 44 : 70, T = 10, B = 22;
  const [lo, hi] = range(series.flatMap(sr => sr.points.map(p => p[1])), opts.floor0 !== false);
  const x = d => L + (W - L - R) * (Date.parse(d) - t0) / Math.max(1, t1 - t0), y = v => T + (H - T - B) * (1 - (v - lo) / (hi - lo));
  const fmt = opts.fmt || (v => money(v, true)), tipFmt = opts.fmt || money;
  const s = svgEl('svg', {viewBox: `0 0 ${W} ${H}`, role: 'img', 'aria-label': aria});
  axisY(s, lo, hi, L, R, W, y, fmt);
  const ends = [];
  for (const sr of series) { if (!sr.points.length) continue;
    s.append(svgEl('path', {d: sr.points.map((p, i) => (i ? 'L' : 'M') + x(p[0]) + ',' + y(p[1])).join(' '), fill: 'none', stroke: css(sr.color), 'stroke-width': 2, 'stroke-linejoin': 'round'}));
    const lp = sr.points[sr.points.length - 1]; s.append(svgEl('circle', {cx: x(lp[0]), cy: y(lp[1]), r: 4, fill: css(sr.color), stroke: css('--surface-1'), 'stroke-width': 2}));
    ends.push([y(lp[1]), fmt(lp[1])]); }
  ends.sort((p, q) => p[0] - q[0]); for (let i = 1; i < ends.length; i++) ends[i][0] = Math.max(ends[i][0], ends[i - 1][0] + 14);
  for (const [yy, txt] of ends) { const t = svgEl('text', {x: W - R + 8, y: yy + 4}); t.textContent = txt; t.style.fill = css('--text-primary'); t.style.fontWeight = 600; s.append(t); }
  const yrs = [...new Set(dates.map(d => d.slice(0, 4)))];
  const ticks = yrs.length > 1 ? yrs.slice(1).map(yv => yv + '-01-01') : [dates[0], dates[dates.length - 1]];
  for (const d of ticks) { const t = svgEl('text', {x: x(d), y: H - 6, 'text-anchor': 'middle'}); t.textContent = yrs.length > 1 ? d.slice(0, 4) : dayLabel(d); s.append(t); }
  const cross = svgEl('line', {y1: T, y2: H - B, stroke: css('--axis'), opacity: 0}); s.append(cross);
  const ov = svgEl('rect', {x: L, y: T, width: W - L - R, height: H - T - B, fill: 'transparent', tabindex: 0});
  const valAt = (sr, d) => { let v = null; for (const p of sr.points) { if (p[0] <= d) v = p[1]; else break; } return v; };
  ov.addEventListener('pointermove', e => { const r = s.getBoundingClientRect(); const px = (e.clientX - r.left) / r.width * W;
    const tt = t0 + (px - L) / (W - L - R) * (t1 - t0); let d = dates[0]; for (const dd of dates) { if (Date.parse(dd) <= tt) d = dd; else break; }
    cross.setAttribute('x1', x(d)); cross.setAttribute('x2', x(d)); cross.setAttribute('opacity', 1);
    const rows = series.map(sr => [sr.name, tipFmt(valAt(sr, d)), css(sr.color)]); if (opts.extra) rows.push(...opts.extra(d, valAt));
    showTip(e, opts.monthly ? monthLabel(d.slice(0, 7)) + ' ' + d.slice(0, 4) : d, rows); });
  ov.addEventListener('pointerleave', () => { cross.setAttribute('opacity', 0); hideTip(); });
  s.append(ov); host.append(s);
}

if (D.demo) document.querySelector('h1').after(el('div', {class: 'demo'}, 'Demo: every number here is made up'));

// "Hide numbers" button (not on demo pages), for showing the pages to someone. Masks every number in the visible text, including anything
// drawn later (tooltips, tables), except dates, time spans and names like S&P 500. Display only: the data is still in the file.
if (!D.demo) {
  const KEEP = /S&P 500|401\([kK]\)|\b(?:Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec)[a-z]* \d{1,2}(?![\d,.]*\d)|(?<![$\d.,·•])20\d\d(?:-\d\d){0,2}(?![\d%KM]|[.,]\d)|'\d\d\b|\b\d{1,2}:\d\d\b|(?<![$\d.,])\d{1,2}[- ](?:day|week|month|mo)s?\b/;
  const RE = new RegExp('(' + KEEP.source + ')|\\d[\\d,.]*(?<=\\d)[KM]?', 'g');
  const real = new Map(), btn = el('button', {type: 'button', class: 'hidenums'});
  const saved = () => { try { return localStorage.getItem('hideNumbers') === '1'; } catch { return false; } };
  const save = on => { try { localStorage.setItem('hideNumbers', on ? '1' : '0'); } catch { /* links still carry it */ } };
  const mask = root => { const w = document.createTreeWalker(root, NodeFilter.SHOW_TEXT);
    for (let n = root.nodeType === 3 ? root : w.nextNode(); n; n = w.nextNode()) {
      if (n.parentElement?.closest('script,style')) continue;
      const t = n.nodeValue.replace(RE, (m, keep) => keep || '•••');
      if (t !== n.nodeValue) { real.set(n, n.nodeValue); n.nodeValue = t; } } };
  const seen = new MutationObserver(ms => { for (const m of ms) for (const n of m.addedNodes) mask(n); });
  const apply = on => {
    btn.textContent = on ? 'Show numbers' : 'Hide numbers'; btn.setAttribute('aria-pressed', on);
    document.body.classList.toggle('nums-hidden', on); seen.disconnect();
    // links between the pages carry the choice, since some browsers don't share storage between local files
    for (const a of document.querySelectorAll('a[href]')) { const h = a.getAttribute('href');
      if (/^\w+\.html/.test(h)) a.setAttribute('href', h.replace(/\?hide=\d/, '').replace(/^\w+\.html/, '$&?hide=' + +on)); }
    if (on) { mask(document.body); seen.observe(document.body, {childList: true, subtree: true}); }
    else { for (const [n, t] of real) n.nodeValue = t; real.clear(); } };
  btn.addEventListener('click', () => { const on = btn.getAttribute('aria-pressed') !== 'true'; save(on); apply(on); });
  document.querySelector('nav').append(btn);
  const carried = new URLSearchParams(location.search).get('hide');
  if (carried != null) { save(carried === '1'); try { history.replaceState(null, '', location.pathname + location.hash); } catch { /* keep it */ } }
  apply(carried != null ? carried === '1' : saved());
  addEventListener('pageshow', e => { if (e.persisted) apply(saved()); });   // back button
  addEventListener('storage', e => { if (e.key === 'hideNumbers') apply(saved()); });   // other open tabs
}
