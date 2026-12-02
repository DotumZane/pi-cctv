(() => {
  'use strict';

  const METRICS = {
    cpu_temperature_c: { label: 'CPU temperature', short: 'Temperature', unit: ' °C', decimals: 1 },
    memory_used_percent: { label: 'Memory used', short: 'Memory', unit: '%', decimals: 1, min: 0, max: 100 },
  };
  const HOURS = 24;
  const GAP_MS = 3 * 60 * 1000;
  const SVG_NS = 'http://www.w3.org/2000/svg';

  const style = document.createElement('style');
  style.textContent = `
.metric-link{all:unset;cursor:pointer;color:inherit;font:inherit;border-bottom:1px dotted var(--muted);border-radius:2px}
.metric-link:hover{color:var(--accent);border-bottom-color:var(--accent)}
.metric-link:focus-visible{outline:2px solid var(--accent);outline-offset:3px}
.metric-modal{position:fixed;inset:0;z-index:1000;display:grid;place-items:center;padding:16px;background:#0008}
.metric-modal-card{width:min(920px,100%);max-height:calc(100vh - 32px);overflow:auto;background:var(--panel);color:var(--text);border:1px solid var(--line);border-radius:14px;box-shadow:var(--shadow);padding:20px 22px;box-sizing:border-box}
.metric-modal-head{display:flex;align-items:flex-start;justify-content:space-between;gap:12px;margin-bottom:14px}
.metric-modal-head h2{margin:0;font-size:1.1rem}
.metric-modal-head p{margin:3px 0 0;color:var(--muted);font-size:.85rem}
.metric-modal-tabs{display:flex;gap:6px;flex-wrap:wrap;margin-bottom:12px}
.metric-modal-tabs button[aria-pressed=true]{background:var(--accent);border-color:var(--accent);color:#fff}
.metric-stats{display:grid;grid-template-columns:repeat(4,minmax(0,1fr));gap:10px;margin-bottom:12px}
.metric-stats div{background:var(--panel2);border:1px solid var(--line);border-radius:10px;padding:9px 12px;min-width:0}
.metric-stats span{display:block;color:var(--muted);font-size:.75rem;font-weight:650}
.metric-stats strong{font-size:1.05rem}
.metric-chart{position:relative;width:100%;height:280px}
.metric-chart svg{display:block;width:100%;height:100%;overflow:visible;touch-action:none}
.metric-chart .grid line{stroke:var(--line);stroke-width:1}
.metric-chart .axis text{fill:var(--muted);font-size:11px}
.metric-chart .series{fill:none;stroke:var(--accent);stroke-width:2;stroke-linejoin:round;stroke-linecap:round}
.metric-chart .area{fill:var(--accent);opacity:.1}
.metric-chart .cross{stroke:var(--muted);stroke-width:1;stroke-dasharray:3 3}
.metric-chart .dot{fill:var(--accent);stroke:var(--panel);stroke-width:2}
.metric-tip{position:absolute;pointer-events:none;background:var(--panel);border:1px solid var(--line);border-radius:8px;box-shadow:var(--shadow);padding:6px 9px;font-size:.8rem;white-space:nowrap;transform:translate(-50%,calc(-100% - 12px))}
.metric-tip span{display:block;color:var(--muted);font-size:.72rem}
.metric-empty{display:grid;place-items:center;height:100%;color:var(--muted);text-align:center;padding:0 20px}
.metric-modal details{margin-top:12px;color:var(--muted);font-size:.85rem}
.metric-modal details table{width:100%;border-collapse:collapse;margin-top:8px;color:var(--text)}
.metric-modal details th,.metric-modal details td{text-align:left;padding:4px 8px;border-bottom:1px solid var(--line)}
@media(max-width:600px){.metric-stats{grid-template-columns:repeat(2,minmax(0,1fr))}.metric-chart{height:220px}.metric-modal-card{padding:16px}}
`;
  document.head.appendChild(style);

  const escapeHtml = value => String(value ?? '').replace(/[&<>"']/g, c => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c]));
  const svg = (name, attrs = {}) => {
    const node = document.createElementNS(SVG_NS, name);
    for (const [key, value] of Object.entries(attrs)) node.setAttribute(key, value);
    return node;
  };
  const format = (value, metric) => value == null ? '—' : `${value.toFixed(METRICS[metric].decimals)}${METRICS[metric].unit}`;
  const timeLabel = date => date.toLocaleTimeString(undefined, { hour: 'numeric', minute: '2-digit' });

  let current = null;

  function close() {
    if (!current) return;
    clearInterval(current.refresh);
    window.removeEventListener('resize', current.onResize);
    document.removeEventListener('keydown', current.onKey, true);
    current.root.remove();
    current.opener?.focus?.();
    current = null;
  }

  function points(rows, metric) {
    const column = metric === 'cpu_temperature_c' ? 1 : 2;
    return rows
      .map(row => ({ t: row[0] * 1000, v: row[column] }))
      .filter(point => Number.isFinite(point.t) && typeof point.v === 'number');
  }

  function niceRange(values, metric) {
    const spec = METRICS[metric];
    if (spec.min != null) return [spec.min, spec.max, 25];
    const min = Math.min(...values), max = Math.max(...values);
    const pad = Math.max(1, (max - min) * 0.1);
    const rough = (max - min + pad * 2) / 4;
    const step = [1, 2, 5, 10, 20, 50].find(candidate => candidate >= rough) || 100;
    return [Math.floor((min - pad) / step) * step, Math.ceil((max + pad) / step) * step, step];
  }

  function renderStats() {
    const { data, metric } = current;
    const values = data.map(point => point.v);
    const host = current.root.querySelector('.metric-stats');
    if (!values.length) { host.innerHTML = ''; return; }
    const avg = values.reduce((sum, value) => sum + value, 0) / values.length;
    host.innerHTML = [['Latest', values[values.length - 1]], ['Lowest', Math.min(...values)], ['Highest', Math.max(...values)], ['Average', avg]]
      .map(([label, value]) => `<div><span>${label}</span><strong>${escapeHtml(format(value, metric))}</strong></div>`).join('');
  }

  function renderTable() {
    const { data, metric } = current;
    const buckets = new Map();
    for (const point of data) {
      const hour = new Date(point.t); hour.setMinutes(0, 0, 0);
      const bucket = buckets.get(+hour) || { sum: 0, count: 0, max: -Infinity, min: Infinity };
      bucket.sum += point.v; bucket.count += 1; bucket.max = Math.max(bucket.max, point.v); bucket.min = Math.min(bucket.min, point.v);
      buckets.set(+hour, bucket);
    }
    const rows = [...buckets.entries()].sort((a, b) => b[0] - a[0]).map(([hour, b]) =>
      `<tr><td>${escapeHtml(timeLabel(new Date(hour)))}</td><td>${escapeHtml(format(b.sum / b.count, metric))}</td><td>${escapeHtml(format(b.min, metric))}</td><td>${escapeHtml(format(b.max, metric))}</td></tr>`).join('');
    current.root.querySelector('.metric-table').innerHTML = rows
      ? `<table><thead><tr><th>Hour</th><th>Average</th><th>Lowest</th><th>Highest</th></tr></thead><tbody>${rows}</tbody></table>`
      : '';
  }

  function renderChart() {
    const { data, metric } = current;
    const host = current.root.querySelector('.metric-chart');
    host.innerHTML = '';
    if (!current.loaded) { host.innerHTML = '<div class="metric-empty">Loading history…</div>'; return; }
    if (!data.length) {
      host.innerHTML = `<div class="metric-empty">No history yet. The server keeps every reading this Pi sends while it is online, so the graph fills in over the next 24 hours.</div>`;
      return;
    }
    const width = host.clientWidth || 600, height = host.clientHeight || 260;
    const margin = { top: 12, right: 12, bottom: 26, left: 46 };
    const plotW = Math.max(10, width - margin.left - margin.right), plotH = Math.max(10, height - margin.top - margin.bottom);
    const end = Date.now(), start = end - HOURS * 3600 * 1000;
    const [low, high, step] = niceRange(data.map(point => point.v), metric);
    const x = t => margin.left + ((t - start) / (end - start)) * plotW;
    const y = v => margin.top + (1 - (v - low) / (high - low || 1)) * plotH;

    const root = svg('svg', { viewBox: `0 0 ${width} ${height}`, role: 'img',
      'aria-label': `${METRICS[metric].label} over the last ${HOURS} hours` });
    const grid = svg('g', { class: 'grid' }), axis = svg('g', { class: 'axis' });
    for (let value = low; value <= high + step / 2; value += step) {
      const yy = y(value);
      grid.append(svg('line', { x1: margin.left, x2: margin.left + plotW, y1: yy, y2: yy }));
      const label = svg('text', { x: margin.left - 8, y: yy + 4, 'text-anchor': 'end' });
      label.textContent = `${value}${metric === 'memory_used_percent' ? '%' : '°'}`;
      axis.append(label);
    }
    const tickEvery = width < 520 ? 6 : 4;
    const firstTick = new Date(start); firstTick.setMinutes(0, 0, 0); firstTick.setHours(firstTick.getHours() + 1);
    for (let t = +firstTick; t <= end; t += 3600 * 1000) {
      if (new Date(t).getHours() % tickEvery) continue;
      const label = svg('text', { x: x(t), y: height - 6, 'text-anchor': 'middle' });
      label.textContent = new Date(t).toLocaleTimeString(undefined, { hour: 'numeric' });
      axis.append(label);
    }
    root.append(grid, axis);

    const segments = [];
    let segment = [];
    data.forEach((point, index) => {
      if (index && point.t - data[index - 1].t > GAP_MS && segment.length) { segments.push(segment); segment = []; }
      segment.push(point);
    });
    if (segment.length) segments.push(segment);
    for (const part of segments) {
      const line = part.map((point, i) => `${i ? 'L' : 'M'}${x(point.t).toFixed(1)},${y(point.v).toFixed(1)}`).join('');
      if (part.length > 1) {
        const base = margin.top + plotH;
        root.append(svg('path', { class: 'area', d: `${line}L${x(part[part.length - 1].t).toFixed(1)},${base}L${x(part[0].t).toFixed(1)},${base}Z` }));
        root.append(svg('path', { class: 'series', d: line }));
      } else {
        root.append(svg('circle', { class: 'dot', cx: x(part[0].t), cy: y(part[0].v), r: 3 }));
      }
    }

    const cross = svg('line', { class: 'cross', y1: margin.top, y2: margin.top + plotH, visibility: 'hidden' });
    const dot = svg('circle', { class: 'dot', r: 4.5, visibility: 'hidden' });
    const hit = svg('rect', { x: margin.left, y: 0, width: plotW, height, fill: 'transparent' });
    root.append(cross, dot, hit);
    host.append(root);
    const tip = document.createElement('div');
    tip.className = 'metric-tip'; tip.hidden = true;
    host.append(tip);

    const hide = () => { cross.setAttribute('visibility', 'hidden'); dot.setAttribute('visibility', 'hidden'); tip.hidden = true; };
    hit.addEventListener('pointermove', event => {
      const box = root.getBoundingClientRect();
      const px = ((event.clientX - box.left) / box.width) * width;
      const t = start + ((px - margin.left) / plotW) * (end - start);
      let lo = 0, hi = data.length - 1;
      while (lo < hi) { const mid = (lo + hi) >> 1; if (data[mid].t < t) lo = mid + 1; else hi = mid; }
      if (lo > 0 && Math.abs(data[lo - 1].t - t) < Math.abs(data[lo].t - t)) lo -= 1;
      const point = data[lo];
      if (Math.abs(point.t - t) > GAP_MS) { hide(); return; }
      const cx = x(point.t), cy = y(point.v);
      cross.setAttribute('x1', cx); cross.setAttribute('x2', cx); cross.setAttribute('visibility', 'visible');
      dot.setAttribute('cx', cx); dot.setAttribute('cy', cy); dot.setAttribute('visibility', 'visible');
      tip.innerHTML = `<span>${escapeHtml(new Date(point.t).toLocaleString(undefined, { weekday: 'short', hour: 'numeric', minute: '2-digit' }))}</span><strong>${escapeHtml(format(point.v, metric))}</strong>`;
      tip.hidden = false;
      const left = Math.min(Math.max((cx / width) * box.width, 60), box.width - 60);
      tip.style.left = `${left}px`; tip.style.top = `${(cy / height) * box.height}px`;
    });
    hit.addEventListener('pointerleave', hide);
  }

  function render() {
    if (!current) return;
    current.data = points(current.samples, current.metric);
    for (const button of current.root.querySelectorAll('[data-metric]')) button.setAttribute('aria-pressed', String(button.dataset.metric === current.metric));
    current.root.querySelector('.metric-title').textContent = `${current.name} · ${METRICS[current.metric].label}`;
    renderStats();
    renderChart();
    renderTable();
  }

  async function load() {
    if (!current) return;
    const id = current.id;
    try {
      const response = await fetch(`/api/devices/${encodeURIComponent(id)}/metrics?hours=${HOURS}`, { cache: 'no-store' });
      const body = await response.json();
      if (!response.ok) throw new Error(body.error || `HTTP ${response.status}`);
      if (!current || current.id !== id) return;
      current.samples = body.points || [];
      current.loaded = true;
      render();
    } catch (error) {
      if (!current || current.id !== id) return;
      current.root.querySelector('.metric-chart').innerHTML = `<div class="metric-empty">Unable to load history: ${escapeHtml(error.message)}</div>`;
    }
  }

  window.openMetricHistory = function openMetricHistory(id, metric = 'cpu_temperature_c') {
    close();
    const device = (window.state?.devices || (typeof state !== 'undefined' ? state.devices : []) || []).find(item => item.id === id);
    const name = device?.name || id;
    const root = document.createElement('div');
    root.className = 'metric-modal';
    root.innerHTML = `<div class="metric-modal-card" role="dialog" aria-modal="true" aria-labelledby="metric-modal-title">
      <div class="metric-modal-head"><div><h2 id="metric-modal-title" class="metric-title"></h2><p>Last ${HOURS} hours · every reading the Pi sent (about every 5 seconds) · gaps mean the Pi was offline</p></div>
      <button class="ghost" type="button" data-close>Close</button></div>
      <div class="metric-modal-tabs">${Object.entries(METRICS).map(([key, spec]) => `<button class="ghost" type="button" data-metric="${key}" aria-pressed="false">${spec.short}</button>`).join('')}</div>
      <div class="metric-stats"></div>
      <div class="metric-chart"><div class="metric-empty">Loading history…</div></div>
      <details><summary>Hourly table</summary><div class="metric-table"></div></details>
    </div>`;
    document.body.append(root);
    current = { id, name, metric: METRICS[metric] ? metric : 'cpu_temperature_c', samples: [], data: [], root, opener: document.activeElement };
    root.addEventListener('click', event => {
      if (event.target === root || event.target.closest('[data-close]')) close();
      const tab = event.target.closest('[data-metric]');
      if (tab && current) { current.metric = tab.dataset.metric; render(); }
    });
    current.onKey = event => { if (event.key === 'Escape') { event.stopPropagation(); close(); } };
    document.addEventListener('keydown', current.onKey, true);
    let resizeTimer = 0;
    current.onResize = () => { clearTimeout(resizeTimer); resizeTimer = setTimeout(() => current && renderChart(), 120); };
    window.addEventListener('resize', current.onResize);
    current.refresh = setInterval(load, 60000);
    root.querySelector('[data-close]').focus();
    render();
    load();
  };
})();
