'use strict';
const byId = id => document.getElementById(id);
const filters = byId('analytics-filters');
const statement = byId('statement-file');
const exportButton = byId('analysis-export');
const commitButton = byId('import-commit');
const previewButton = byId('import-preview');
const fmt = new Intl.NumberFormat('ru-RU', {minimumFractionDigits:2, maximumFractionDigits:2});
const rub = n => n == null ? '—' : fmt.format(n / 100);
const signed = n => n > 0 ? '+' + rub(n) : rub(n);
const models = {naive:'Последний месяц', moving_average_3:'Среднее за три месяца', linear_trend:'Линейный тренд'};
const flags = {valid:'Готова', invalid:'Ошибка', duplicate:'Возможный дубль', transfer:'Перевод'};
let applied = null;
let preview = null;
let importing = false;
let analysisController = null;

function status(id, text, error = false) {
  const target = byId(id); target.textContent = text; target.dataset.error = String(error);
}
function table(id, rows, width, blank, highlight = null) {
  const target = byId(id); target.replaceChildren();
  if (!rows.length) { const cell = target.insertRow().insertCell(); cell.colSpan = width; cell.textContent = blank; return; }
  for (const [index, values] of rows.entries()) {
    const tr = target.insertRow();
    for (const [col, value] of values.entries()) {
      const td = tr.insertCell(); td.textContent = value ?? '—';
      if (highlight && col === 3 && highlight[index] !== 0) td.classList.add(highlight[index] > 0 ? 'up' : 'down');
    }
  }
}
async function request(path, {body, binary = false, signal} = {}) {
  const options = {signal: signal || AbortSignal.timeout(15000), redirect:'error'};
  if (body !== undefined) Object.assign(options, {method:'POST', headers:{'Content-Type':'application/json','X-Finance-Request':'1'}, body:JSON.stringify(body)});
  const res = await fetch(path, options);
  const ct = res.headers.get('Content-Type') || '';
  if (binary && res.ok && ct.startsWith('application/vnd.openxmlformats-officedocument.spreadsheetml.sheet')) return res.blob();
  const payload = ct.includes('application/json') ? await res.json() : null;
  if (!res.ok) throw new Error(payload?.error || `Ошибка HTTP ${res.status}`);
  if (!payload || binary) throw new Error('Сервер вернул неожиданный формат.');
  return payload;
}
function url(path, query) { return path + (query.size ? `?${query}` : ''); }
function selectedFilters() { return new URLSearchParams([...new FormData(filters)].filter(([,v]) => v)); }
function modelLabel(model) { return models[model] || model || '—'; }
function spendChart(months) {
  const root = byId('spend-chart'); root.replaceChildren();
  const rows = months.slice(-18);
  root.hidden = rows.length < 2;
  if (root.hidden) return;
  const ns = 'http://www.w3.org/2000/svg';
  function draw(parent, tag, attrs, value) {
    const node = document.createElementNS(ns, tag);
    for (const [k,v] of Object.entries(attrs)) node.setAttribute(k, v);
    if (value) node.textContent = value;
    parent.append(node); return node;
  }
  const high = Math.max(100, ...rows.map(r => r.expense_cents));
  const svg = draw(root, 'svg', {viewBox:'0 0 760 170', role:'img', 'aria-label':'Динамика расходов по месяцам'});
  draw(svg, 'text', {x:62,y:17,class:'chart-label'}, 'Расходы по месяцам, ₽');
  for (const p of [0,.5,1]) {
    const y = 131 - 103 * p;
    draw(svg,'line',{x1:62,y1:y,x2:746,y2:y,class:'chart-rule'});
    draw(svg,'text',{x:55,y:y+4,'text-anchor':'end',class:'chart-tick'},new Intl.NumberFormat('ru-RU',{notation:'compact'}).format(high*p/100));
  }
  const span = 684 / rows.length;
  rows.forEach((r,i) => {
    const height = 103 * r.expense_cents / high;
    const x = 62 + i * span;
    const bar = draw(svg,'rect',{x:x+2,y:131-height,width:Math.max(1,span-5),height,class:'chart-bar'});
    draw(bar,'title',{},`${r.month}: ${rub(r.expense_cents)} ₽`);
    if (rows.length <= 9 || i % 2 === 0 || (i === rows.length-1 && i % 2 !== 0)) {
      draw(svg,'text',{x:x+span/2,y:149,'text-anchor':'middle',class:'chart-tick'},r.month.slice(2));
    }
  });
}
function paint(data) {
  const comparison = data.comparison;
  const rows = comparison.rows;
  byId('comparison-summary').textContent = comparison.base && comparison.comparison
    ? `${comparison.base} → ${comparison.comparison}: ${signed(comparison.delta_cents)} ₽ по расходам` + (comparison.base_partial || comparison.comparison_partial ? ' · хотя бы один месяц неполный' : '')
    : comparison.reason || 'Недостаточно данных для сравнения двух месяцев.';
  table('comparison-rows', rows.map(r => [r.category,rub(r.base_cents),rub(r.comparison_cents),signed(r.delta_cents),`${r.count_base} → ${r.count_comparison}`,signed(r.count_effect_cents),signed(r.amount_effect_cents)]), 7, 'Нет расходов для сравнения.', rows.map(r => r.delta_cents));
  table('month-rows', data.months.map(r => [r.month,rub(r.income_cents),rub(r.expense_cents),r.count]), 4, 'Нет операций.');
  spendChart(data.months);
  byId('anomaly-summary').textContent = `Отмечено: ${data.anomalies.length}${data.anomalies.length > 25 ? ' · на экране первые 25, в Excel все' : ''}`;
  table('anomaly-rows', data.anomalies.slice(0,25).map(r => [`${r.date} · №${r.id}`,r.category,rub(r.amount_cents),`${rub(r.lower_cents)} … ${rub(r.upper_cents)}`,r.sample_count,r.note]),6,'Необычных операций не найдено или в категории недостаточно данных.');
  const f = data.forecast;
  byId('forecast-summary').textContent = f.prediction_cents == null ? (f.reason || 'Недостаточно истории для прогноза.') : `Оценка на ${f.next_month}: ${rub(f.prediction_cents)} ₽ · метод «${modelLabel(f.model)}»`;
  const scores = Array.isArray(f.scores) ? f.scores.map(r => [r.model, r.mae_cents]) : Object.entries(f.scores || {}).map(([m,v]) => [m, typeof v === 'object' ? v.mae_cents : v]);
  table('forecast-rows', scores.map(([m,v]) => [modelLabel(m),rub(v)]), 2, 'Проверка пока недоступна.');
  const check = f.validation;
  byId('validation-periods').textContent = check?.count ? `Проверенных месяцев: ${check.count} · ${check.first_test_month} — ${check.last_test_month}` : 'Нет периодов проверки.';
}
async function load(params) {
  analysisController?.abort();
  const ctl = new AbortController(); analysisController = ctl;
  filters.setAttribute('aria-busy','true'); exportButton.disabled = true;
  status('analysis-status','Пересчёт…');
  try {
    const data = await request(url('/api/analytics', params), {signal:AbortSignal.any([ctl.signal,AbortSignal.timeout(15000)])});
    if (analysisController !== ctl) return;
    paint(data); applied = new URLSearchParams(params);
    status('analysis-status',`Месяцев в выборке: ${data.months.length}.`);
  } catch(e) { if (analysisController === ctl) status('analysis-status', e.message, true); }
  finally { if (analysisController === ctl) { filters.setAttribute('aria-busy','false'); exportButton.disabled = applied === null; } }
}
filters.addEventListener('submit', event => {event.preventDefault(); load(selectedFilters());});
filters.addEventListener('reset', () => setTimeout(() => load(selectedFilters()), 0));
exportButton.addEventListener('click', async () => {
  if (!applied) return; exportButton.disabled = true;
  try {
    const blob = await request(url('/api/reports/excel', applied), {binary:true});
    const href = URL.createObjectURL(blob);
    const a = document.createElement('a'); a.href = href; a.download = 'finance-report.xlsx';
    document.body.append(a); a.click(); a.remove(); setTimeout(() => URL.revokeObjectURL(href),30000);
    status('analysis-status','Скачивание книги Excel началось.');
  } catch(e) { status('analysis-status',e.message,true); }
  finally { exportButton.disabled = filters.getAttribute('aria-busy') === 'true'; }
});
function importBusy(busy) {
  importing = busy; statement.disabled = busy; previewButton.disabled = busy;
  commitButton.disabled = busy || !preview?.valid;
}
function renderPreview(data) {
  table('import-rows',data.rows.map(r => [r.line,flags[r.status] || r.status,r.date,r.amount,r.category,r.detail]),6,'Нет строк для просмотра.');
  const s = data.summary;
  return `Готово: ${s.valid} · ошибки: ${s.invalid} · возможные дубли: ${s.duplicates} · переводы: ${s.transfers}` + (data.total > data.rows.length ? ` · показано ${data.rows.length} из ${data.total}` : '');
}
statement.addEventListener('change', () => {preview = null; commitButton.disabled = true; byId('import-rows').replaceChildren(); status('import-status','Нажмите «Проверить строки».');});
byId('import-form').addEventListener('submit', async event => {
  event.preventDefault(); if (importing || !statement.files.length) return;
  preview = null; importBusy(true);
  try {
    const f = statement.files[0];
    if (f.size > 256 * 1024) throw new Error('Файл больше 256 КиБ.');
    const csv = new TextDecoder('utf-8',{fatal:true}).decode(await f.arrayBuffer());
    const data = await request('/api/import/preview',{body:{csv}});
    preview = {csv,valid:data.summary.valid}; status('import-status', renderPreview(data));
  } catch(e) {byId('import-rows').replaceChildren(); status('import-status',e.message,true);}
  finally {importBusy(false);}
});
commitButton.addEventListener('click', async () => {
  if (!preview?.valid || importing) return;
  const {csv} = preview; preview = null; importBusy(true);
  try {
    const data = await request('/api/import/commit',{body:{csv}});
    status('import-status',`Добавлено: ${data.inserted}. ${renderPreview(data)}`);
    await load(applied || selectedFilters());
  } catch(e) {status('import-status',`${e.message} Проверьте строки снова перед повтором.`,true);}
  finally {importBusy(false);}
});
load(selectedFilters());