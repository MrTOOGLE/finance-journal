'use strict';
const $ = id => document.getElementById(id);
const tf = $('transaction-form'), cf = $('category-form'), ff = $('filters');
const field = (form, key) => form.elements.namedItem(key);
const kindLabel = {income:'Доход', expense:'Расход'};
const categoriesUrl = '/api/categories', transactionsUrl = '/api/transactions';
const statuses = {200:'OK',201:'Created',204:'No Content',400:'Bad Request',403:'Forbidden',404:'Not Found',409:'Conflict',413:'Content Too Large',415:'Unsupported Media Type',500:'Internal Server Error'};
let categories = [], history = [], txId = null, catId = null, page = 1, hasMore = false, busy = false;
let applied = new URLSearchParams();
const money = new Intl.NumberFormat('ru-RU', {minimumFractionDigits:2, maximumFractionDigits:2});

function notice(text, error = false) {
  $('message').textContent = text;
  $('message').dataset.error = String(error);
}
function showExchange(e) {
  $('method').textContent = e.method;
  $('request-url').textContent = e.url;
  $('request-body').textContent = e.body ?? 'Без тела';
  $('response-body').textContent = e.raw || (e.status === 204 ? 'Без тела ответа' : 'Пустой ответ');
  $('http-status').textContent = e.status ? `${e.status} ${statuses[e.status] || e.statusText || ''}`.trim() : 'Нет HTTP-ответа';
  $('http-status').dataset.state = e.ok ? 'ok' : 'error';
}
function record(e) {
  history.unshift(e);
  history = history.slice(0, 15);
  $('history').replaceChildren(...history.map((item, index) => new Option(`${item.method} ${new URL(item.url).pathname}${new URL(item.url).search} · ${item.status || 'сеть'}`, index)));
  $('history').disabled = false;
  showExchange(e);
}
$('history').addEventListener('change', () => showExchange(history[Number($('history').value)]));

async function api(method, path, data, inspect = true, download = false) {
  const url = new URL(path, location.origin);
  const body = data === undefined ? undefined : JSON.stringify(data, null, 2);
  const headers = {};
  if (method !== 'GET') headers['X-Finance-Request'] = '1';
  if (body !== undefined) headers['Content-Type'] = 'application/json';
  let res, raw, file;
  try {
    res = await fetch(url, {method, headers, body, redirect:'error', signal:AbortSignal.timeout(12000)});
    if (download && res.ok && res.headers.get('Content-Type')?.startsWith('application/vnd.openxmlformats-officedocument.spreadsheetml.sheet')) {
      file = await res.blob();
      raw = `Файл finance-report.xlsx (${file.size} байт)`;
    } else {
      raw = await res.text();
    }
  } catch (e) {
    const msg = e.name === 'TimeoutError' ? 'Сервер не ответил вовремя. Обновите список перед повтором.' : 'Нет ответа от API. Проверьте соединение и обновите список перед повтором.';
    if (inspect) record({method,url:url.href,body,raw:msg});
    throw new Error(msg);
  }
  if (inspect) record({method,url:res.url,body,raw,status:res.status,statusText:res.statusText,ok:res.ok});
  let dataOut = null;
  if (raw && res.headers.get('Content-Type')?.includes('application/json')) dataOut = JSON.parse(raw);
  if (!res.ok) throw new Error(dataOut?.error || `Ошибка HTTP ${res.status}`);
  return {data:dataOut, more:res.headers.get('X-Has-More') === '1', file};
}
async function action(fn) {
  if (busy) return;
  busy = true;
  document.querySelector('.work').setAttribute('aria-busy', 'true');
  try { await fn(); }
  catch (e) { notice(e.message, true); }
  finally { busy = false; document.querySelector('.work').setAttribute('aria-busy', 'false'); }
}
function cell(row, value) {const c = row.insertCell(); c.textContent = value; return c;}
function button(name, fn, danger = false) {
  const el = document.createElement('button'); el.type = 'button'; el.textContent = name;
  el.className = danger ? 'plain delete' : 'plain'; el.addEventListener('click', fn); return el;
}
function buttons(row, ...items) {const div = document.createElement('div'); div.className = 'actions'; div.append(...items); row.insertCell().append(div);}
function empty(tbody, width, text) {const c = cell(tbody.insertRow(), text); c.colSpan = width; c.className = 'empty';}
function populate(form, first, kind) {
  const el = field(form, 'category_id'), current = el.value;
  const rows = categories.filter(c => !kind || c.kind === kind);
  el.replaceChildren(new Option(first, ''), ...rows.map(c => new Option(form === ff ? `${c.name} · ${kindLabel[c.kind]}` : c.name, c.id)));
  if (rows.some(c => String(c.id) === current)) el.value = current;
  if (form === tf) $('transaction-save').disabled = !rows.length;
}
function today() {
  const d = new Date(); return `${d.getFullYear()}-${String(d.getMonth()+1).padStart(2,'0')}-${String(d.getDate()).padStart(2,'0')}`;
}
function resetTx() {txId = null; tf.reset(); field(tf,'date').value = today(); populate(tf,'Выберите категорию',field(tf,'kind').value); $('transaction-save').textContent = 'Добавить операцию'; $('transaction-cancel').hidden = true;}
function resetCat() {catId = null; cf.reset(); field(cf,'kind').disabled = false; $('category-save').textContent = 'Создать категорию'; $('category-cancel').hidden = true;}
field(tf,'kind').addEventListener('change', () => populate(tf,'Выберите категорию',field(tf,'kind').value));
field(ff,'kind').addEventListener('change', () => populate(ff,'Все категории',field(ff,'kind').value));
$('transaction-cancel').addEventListener('click', resetTx);
$('category-cancel').addEventListener('click', resetCat);

async function loadCategories(inspect = false) {
  categories = (await api('GET', categoriesUrl, undefined, inspect)).data;
  const tbody = $('categories'); tbody.replaceChildren();
  for (const cat of categories) {
    const row = tbody.insertRow(); cell(row, `${cat.name} · №${cat.id}`); cell(row, kindLabel[cat.kind]);
    const path = `${categoriesUrl}/${cat.id}`;
    buttons(row, button('Изменить', () => action(async () => {
      const {data} = await api('GET', path); catId = data.id;
      field(cf,'name').value = data.name; field(cf,'kind').value = data.kind; field(cf,'kind').disabled = true;
      $('category-save').textContent = `Применить к №${catId}`; $('category-cancel').hidden = false; field(cf,'name').focus();
    })), button('Удалить', () => action(async () => {
      if (!confirm(`Удалить категорию «${cat.name}»?`)) return;
      await api('DELETE', path); if (catId === cat.id) resetCat();
      if (applied.get('category_id') === String(cat.id)) {applied.delete('category_id'); page = 1;}
      await loadCategories(); await loadTransactions(); notice('Категория удалена.');
    }), true));
  }
  if (!categories.length) empty(tbody, 3, 'Пока нет категорий. Создайте первую, чтобы добавить операцию.');
  populate(tf,'Выберите категорию',field(tf,'kind').value);
  populate(ff,'Все категории',field(ff,'kind').value);
}
async function loadTransactions(inspect = false) {
  const params = new URLSearchParams(applied);
  if (page > 1) params.set('page',page);
  const {data,more} = await api('GET', transactionsUrl + (params.size ? `?${params}` : ''), undefined, inspect);
  if (!data.length && page > 1 && !inspect) {page--; return loadTransactions(false);}
  hasMore = more;
  const tbody = $('transactions'); tbody.replaceChildren();
  for (const entry of data) {
    const row = tbody.insertRow(); cell(row, `${entry.date} · №${entry.id}`);
    const category = cell(row, entry.category_name);
    if (entry.note) {const note = document.createElement('span'); note.className = 'item-note'; note.textContent = entry.note; category.append(note);}
    const amount = cell(row, `${entry.kind === 'income' ? '+' : '−'}${money.format(Number(entry.amount))} ₽`);
    amount.className = 'amount'; amount.dataset.kind = entry.kind;
    const path = `${transactionsUrl}/${entry.id}`;
    buttons(row, button('Изменить', () => action(async () => {
      const {data} = await api('GET', path); txId = data.id;
      for (const key of ['kind','amount','date','note']) field(tf,key).value = data[key];
      populate(tf,'Выберите категорию',data.kind); field(tf,'category_id').value = data.category_id;
      $('transaction-save').textContent = `Применить к №${txId}`; $('transaction-cancel').hidden = false; field(tf,'amount').focus();
    })), button('Удалить', () => action(async () => {
      if (!confirm(`Удалить операцию №${entry.id}?`)) return;
      await api('DELETE', path); if (txId === entry.id) resetTx();
      await loadTransactions(); notice(`Операция №${entry.id} удалена.`);
    }), true));
  }
  if (!data.length) empty(tbody, 4, 'Нет операций по выбранным условиям.');
  $('page').textContent = `Стр. ${page}`;
  $('prev').disabled = page === 1; $('next').disabled = !hasMore;
}
cf.addEventListener('submit', event => {
  event.preventDefault();
  action(async () => {
    const editing = catId !== null;
    const data = {name:field(cf,'name').value.trim()};
    if (!editing) data.kind = field(cf,'kind').value;
    await api(editing ? 'PATCH' : 'POST', editing ? `${categoriesUrl}/${catId}` : categoriesUrl, data);
    resetCat(); await loadCategories(); await loadTransactions();
    notice(editing ? 'Категория обновлена.' : 'Категория создана.');
  });
});
tf.addEventListener('submit', event => {
  event.preventDefault();
  action(async () => {
    const editing = txId !== null;
    const data = Object.fromEntries(new FormData(tf));
    data.category_id = Number(data.category_id);
    data.amount = data.amount.trim().replace(',','.');
    await api(editing ? 'PATCH' : 'POST', editing ? `${transactionsUrl}/${txId}` : transactionsUrl, data);
    resetTx(); page = 1; await loadTransactions(); notice(editing ? 'Операция обновлена.' : 'Операция добавлена.');
  });
});
async function changePage(nextFilters, nextPage) {
  const before = [applied, page]; applied = nextFilters; page = nextPage;
  try {await loadTransactions(true); notice('Список обновлён.');}
  catch (e) {[applied,page] = before; throw e;}
}
const formFilters = () => new URLSearchParams([...new FormData(ff)].filter(([,v]) => v));
ff.addEventListener('submit', event => {event.preventDefault(); action(() => changePage(formFilters(),1));});
$('download-excel').addEventListener('click', () => action(async () => {
  const params = formFilters();
  const path = '/api/reports/excel' + (params.size ? `?${params}` : '');
  const {file} = await api('GET', path, undefined, true, true);
  if (!file || !file.size) throw new Error('Сервер не вернул Excel-файл.');
  const url = URL.createObjectURL(file);
  const link = document.createElement('a');
  link.href = url;
  link.download = 'finance-report.xlsx';
  document.body.append(link);
  link.click();
  link.remove();
  setTimeout(() => URL.revokeObjectURL(url), 30000);
  notice('Excel-файл передан браузеру для скачивания.');
}));
ff.addEventListener('reset', event => {event.preventDefault(); action(() => {for (const el of ff.querySelectorAll('input,select')) el.value = ''; populate(ff,'Все категории',''); return changePage(new URLSearchParams(),1);});});
$('prev').addEventListener('click', () => action(() => changePage(applied,page-1)));
$('next').addEventListener('click', () => action(() => changePage(applied,page+1)));
resetTx();
action(async () => {await loadCategories(true); await loadTransactions(true); notice(categories.length ? 'Журнал готов.' : 'Сначала создайте категорию в справочнике.');});
