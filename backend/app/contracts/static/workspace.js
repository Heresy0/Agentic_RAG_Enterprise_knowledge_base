import { AuthSession } from './auth.js';

const $ = id => document.getElementById(id);
const workspace = new URL('../../', import.meta.url);
const pageSize = 20;
const filterNames = ['party', 'minimum_amount', 'currency', 'expires_from', 'expires_to'];
const fieldNames = ['party_a', 'party_b', 'amount', 'currency', 'signed_on', 'expires_on'];
const contractKinds = { procurement: '采购合同', service: '服务合同' };
const states = {
  pending: '待处理', queued: '排队中', running: '处理中', ready: '可检索', succeeded: '已完成', failed: '处理失败',
  current: '当前版本', evidence: '已定位证据', insufficient_evidence: '证据不足', not_ready: '无可检索版本',
};
const stageNames = { parse: '解析', index: '索引', ready: '发布' };

const selected = new Map();
let libraries = new Map();
let auth;
let authEpoch = 0;
let catalogRequest = 0;
let detailRequest = 0;
let searchRequest = 0;
let sourceRequest = 0;
let offset = 0;
let total = 0;
let rows = [];
let activeFilters = {};
let contractId = null;
let detail = null;
let detailPoll;
let searchScope = null;
let recordEditing = false;
let editingVersion = null;
let sourceUrl = null;

function element(tag, className, text) {
  const result = document.createElement(tag);
  if (className) result.className = className;
  if (text != null) result.textContent = text;
  return result;
}

function button(text, onClick, className = 'button button-quiet') {
  const control = element('button', className, text);
  control.type = 'button';
  control.addEventListener('click', onClick);
  return control;
}

function showNotice(id, message, tone = 'info') {
  const box = $(id);
  box.textContent = message || '';
  box.hidden = !message;
  box.dataset.tone = tone;
}

function presentError(error, id = 'notice') {
  if (error.name === 'AbortError') return;
  const message = error.name === 'TimeoutError' ? '请求超时，请稍后刷新查看结果。' : error.message;
  showNotice(id, message || '请求失败，请稍后重试。', 'error');
}

function assertSession(epoch) {
  if (epoch !== authEpoch) throw new DOMException('本次登录已结束。', 'AbortError');
}

async function api(path, { method = 'GET', body, download = false } = {}) {
  const epoch = authEpoch;
  let token;
  try {
    token = await auth.token();
  } catch (error) {
    assertSession(epoch);
    if (!auth.authenticated) {
      resetWorkspace();
      showNotice('notice', '登录已过期，请重新登录。', 'error');
    }
    throw error;
  }
  assertSession(epoch);
  const headers = { Authorization: `Bearer ${token}` };
  if (body && !(body instanceof FormData)) {
    headers['Content-Type'] = 'application/json';
    body = JSON.stringify(body);
  }
  const response = await fetch(new URL(path, workspace), {
    method, body, headers, credentials: 'same-origin', cache: 'no-store',
    signal: AbortSignal.timeout(download || method === 'POST' ? 60000 : 20000),
  });
  assertSession(epoch);
  if (!response.ok) {
    const error = await response.json().catch(() => ({}));
    assertSession(epoch);
    if (response.status === 401) {
      auth.clear();
      resetWorkspace();
      showNotice('notice', '登录已过期，请重新登录。', 'error');
      throw new DOMException('本次登录已结束。', 'AbortError');
    }
    const message = typeof error.detail === 'string' ? error.detail : null;
    throw new Error(message || (response.status === 422 ? '提交的条件或字段格式有误。' : `请求失败（${response.status}）。`));
  }
  const result = download ? await response.blob() : await response.json();
  assertSession(epoch);
  return result;
}

function canWrite(libraryId) {
  return ['editor', 'admin'].includes(libraries.get(libraryId)?.permission);
}

function activateTab(name, focus = false) {
  for (const key of ['archive', 'search']) {
    const active = key === name;
    $(`${key}-tab`).setAttribute('aria-selected', String(active));
    $(`${key}-tab`).tabIndex = active ? 0 : -1;
    $(`${key}-panel`).hidden = !active;
  }
  if (focus) $(`${name}-tab`).focus();
}

function resetWorkspace() {
  authEpoch += 1;
  clearTimeout(detailPoll);
  contractId = detail = null;
  offset = total = 0;
  rows = [];
  activeFilters = {};
  libraries.clear();
  selected.clear();
  for (const id of ['source-dialog', 'version-dialog', 'record-dialog', 'detail-dialog']) {
    if ($(id).open) $(id).close();
  }
  clearSource();
  for (const id of ['contract-rows', 'version-rows', 'result-rows']) $(id).replaceChildren();
  for (const id of ['record-form', 'version-form', 'archive-filters', 'search-form']) $(id).reset();
  $('account-name').textContent = '';
  $('detail-title').textContent = '合同详情';
  $('detail-number').textContent = '';
  for (const id of ['notice', 'detail-notice', 'record-notice', 'version-notice', 'source-notice']) showNotice(id);
  $('archive-filters').removeAttribute('aria-busy');
  $('archive-table').removeAttribute('aria-busy');
  $('run-search').disabled = false;
  $('workspace-tabs').hidden = $('account-name').hidden = $('logout').hidden = true;
  $('archive-panel').hidden = $('search-panel').hidden = true;
  $('sign-in').hidden = false;
  updateSelection();
  setSearchScope(null);
}

function parseFilters(form) {
  const fields = new FormData(form);
  const values = {};
  for (const name of filterNames) {
    const value = String(fields.get(name) || '').trim();
    if (value) values[name] = name === 'currency' ? value.toUpperCase() : value;
  }
  if (values.minimum_amount) {
    if (!validAmount(values.minimum_amount)) throw new Error('最低金额需为非负数，最多两位小数。');
    if (!values.currency) throw new Error('按金额筛选时须选择币种。');
  }
  if (values.expires_from && values.expires_to && values.expires_from > values.expires_to) {
    throw new Error('到期起日须早于或等于到期止日。');
  }
  return values;
}

function validAmount(value) {
  return /^\d{1,16}(?:\.\d{1,2})?$/.test(value);
}

function money(amount, currency) {
  if (amount == null || amount === '') return '—';
  const text = String(amount);
  const formatted = text.replace(/\B(?=(\d{3})+(?:\.|$))/g, ',');
  return currency ? `${currency} ${formatted}` : formatted;
}

function tag(status, text) {
  const badge = element('span', 'status-tag', text || states[status] || status);
  badge.dataset.status = status;
  return badge;
}

function appendTextCell(row, value, className) {
  row.append(element('td', className, value));
}

function renderArchive() {
  const contents = document.createDocumentFragment();
  for (const entry of rows) {
    const row = element('tr');
    const check = document.createElement('input');
    check.type = 'checkbox';
    check.checked = selected.has(entry.id);
    check.setAttribute('aria-label', `选择 ${entry.number} ${entry.title}`);
    check.addEventListener('change', () => {
      if (check.checked) selected.set(entry.id, entry.title);
      else selected.delete(entry.id);
      updateSelection();
    });
    const checkCell = element('td', 'select-cell');
    checkCell.append(check);
    row.append(checkCell);
    const title = element('td');
    title.append(button(entry.title, () => openDetail(entry.id), 'button-link'));
    const library = libraries.get(entry.library_id)?.name;
    title.append(element('span', 'cell-meta', [entry.number, contractKinds[entry.kind] || entry.kind, library].filter(Boolean).join(' · ')));
    row.append(title);
    appendTextCell(row, [entry.party_a, entry.party_b].filter(Boolean).join(' / ') || '—');
    appendTextCell(row, money(entry.amount, entry.currency), 'nowrap');
    appendTextCell(row, entry.expires_on || '—', 'nowrap');
    const version = element('td');
    version.append(entry.current_version_id ? tag('current', `V${entry.current_version_no}`) : element('span', 'cell-meta', '尚未发布'));
    if (entry.latest_version_no > entry.current_version_no) {
      version.append(element('span', 'cell-meta', `最新提交 V${entry.latest_version_no}`));
    }
    row.append(version);
    const open = element('td');
    open.append(button('查看', () => openDetail(entry.id)));
    row.append(open);
    contents.append(row);
  }
  $('contract-rows').replaceChildren(contents);
  $('archive-count').textContent = `共 ${total} 份合同`;
  $('archive-empty').hidden = rows.length > 0;
  $('page-range').textContent = rows.length ? `${offset + 1}–${offset + rows.length} / ${total}` : '0 / 0';
  $('prev-page').disabled = offset === 0;
  $('next-page').disabled = offset + rows.length >= total || rows.length === 0;
  updateSelection();
}

function updateSelection() {
  const countOnPage = rows.filter(entry => selected.has(entry.id)).length;
  $('select-page').checked = rows.length > 0 && countOnPage === rows.length;
  $('select-page').indeterminate = countOnPage > 0 && countOnPage < rows.length;
  $('select-page').disabled = rows.length === 0;
  $('selection-label').textContent = selected.size ? `已选择 ${selected.size} 份合同` : '选择合同后可比较付款条款';
  $('compare-selected').disabled = selected.size === 0;
}

async function loadArchive(requestedOffset = offset) {
  const request = ++catalogRequest;
  const params = new URLSearchParams({ ...activeFilters, offset: String(requestedOffset), limit: String(pageSize) });
  $('archive-table').setAttribute('aria-busy', 'true');
  try {
    const page = await api(`api/contracts?${params}`);
    if (request !== catalogRequest) return;
    if (requestedOffset > 0 && requestedOffset >= page.total) {
      await loadArchive(0);
      return;
    }
    offset = requestedOffset;
    rows = page.items;
    total = page.total;
    renderArchive();
  } catch (error) {
    if (request === catalogRequest) presentError(error);
  } finally {
    if (request === catalogRequest) $('archive-table').removeAttribute('aria-busy');
  }
}

function applyFilters(values) {
  selected.clear();
  rows = [];
  total = 0;
  offset = 0;
  activeFilters = values;
  renderArchive();
  $('archive-count').textContent = '读取合同列表…';
  showNotice('notice');
  void loadArchive();
}

function isActiveTask(version) {
  return version.task && ['running', 'queued'].includes(version.task.status);
}

function openDetail(id, uploadAfterOpen = false) {
  contractId = id;
  detail = null;
  showNotice('detail-notice');
  $('detail-title').textContent = '合同详情';
  $('detail-number').textContent = '';
  $('detail-actions').hidden = true;
  $('version-rows').replaceChildren(element('p', 'empty', '读取合同…'));
  if (!$('detail-dialog').open) $('detail-dialog').showModal();
  return loadDetail(id).then(() => {
    if (uploadAfterOpen && contractId === id && detail && canWrite(detail.library_id)) openVersionForm();
  });
}

async function loadDetail(id) {
  const request = ++detailRequest;
  clearTimeout(detailPoll);
  try {
    const data = await api(`api/contracts/${id}`);
    if (request !== detailRequest || id !== contractId || !$('detail-dialog').open) return;
    const previousVersion = detail?.current_version_id;
    const hadActive = detail?.versions.some(isActiveTask);
    const currentChanged = detail && previousVersion !== data.current_version_id;
    detail = data;
    renderDetail(data);
    const pending = data.versions.some(isActiveTask);
    if (pending) detailPoll = setTimeout(() => void loadDetail(id), 2500);
    if (currentChanged || (hadActive && !pending)) void loadArchive();
  } catch (error) {
    if (request !== detailRequest || id !== contractId || !$('detail-dialog').open) return;
    detail = null;
    $('detail-actions').hidden = true;
    $('detail-title').textContent = '合同详情';
    $('detail-number').textContent = '';
    $('version-rows').replaceChildren();
    presentError(error, 'detail-notice');
  }
}

function addField(list, label, value) {
  const item = element('div');
  item.append(element('dt', '', label), element('dd', '', value || '—'));
  list.append(item);
}

function sourceClues(evidence) {
  const lines = [];
  for (const [field, stored] of Object.entries(evidence || {})) {
    const label = { party_a: '甲方', party_b: '乙方', amount: '金额', currency: '币种', signed_on: '签署日期', expires_on: '到期日' }[field] || field;
    for (const item of Array.isArray(stored) ? stored : [stored]) {
      if (typeof item === 'string') lines.push(`${label} · ${item}`);
      else if (item && (item.text || item.excerpt || item.quote || item.value)) {
        const page = item.page ? ` · 第 ${item.page} 页` : '';
        lines.push(`${label}${page} · ${item.text || item.excerpt || item.quote || item.value}`);
      }
    }
  }
  return lines;
}

function renderVersion(data, version, writable) {
  const card = element('article', 'version-card');
  const top = element('div', 'version-top');
  const name = element('div');
  name.append(element('h4', '', `V${version.number}`), element('p', 'subtitle', version.filename));
  const badges = element('div', 'version-badges');
  if (version.id === data.current_version_id) badges.append(tag('current'));
  badges.append(tag(version.task?.status === 'running' ? 'running' : version.state));
  top.append(name, badges);
  card.append(top);
  const fields = element('dl', 'version-fields');
  addField(fields, '甲方', version.party_a);
  addField(fields, '乙方', version.party_b);
  addField(fields, '金额', money(version.amount, version.currency));
  addField(fields, '签署日', version.signed_on);
  addField(fields, '到期日', version.expires_on);
  card.append(fields);
  if (version.task) {
    const task = version.task;
    const label = `任务 ${states[task.status] || task.status} · ${stageNames[task.stage] || task.stage} · ${task.attempts} 次尝试`;
    card.append(element('p', 'version-task', task.last_error ? `${label} · ${task.last_error}` : label));
  }
  const clues = sourceClues(version.field_evidence);
  if (clues.length) {
    const evidence = element('details', 'version-sources');
    const list = element('ul');
    for (const line of clues) list.append(element('li', '', line));
    evidence.append(element('summary', '', '字段原文线索'), list);
    card.append(evidence);
  }
  const actions = element('div', 'version-actions');
  if (version.state === 'ready' || writable) {
    actions.append(button('查看原文', () => openSource(data.id, version.id, `V${version.number} · ${version.filename}`), 'button button-secondary'));
  }
  if (version.state === 'ready') {
    actions.append(button('检索此版本', () => askFromDetail(data, version)));
  }
  if (writable) {
    actions.append(button('核验字段', () => openVersionForm(version)));
    if (version.task?.status === 'failed') actions.append(button('重试任务', event => retryTask(data.id, version.task.id, event.currentTarget)));
  }
  if (actions.childElementCount) card.append(actions);
  return card;
}

function renderDetail(data) {
  const writable = canWrite(data.library_id);
  $('detail-number').textContent = `${data.number} · ${contractKinds[data.kind] || data.kind}`;
  $('detail-title').textContent = data.title;
  $('detail-actions').hidden = false;
  $('upload-version').hidden = $('edit-contract').hidden = !writable;
  $('ask-contract').disabled = !data.current_version_id;
  const cards = data.versions.map(version => renderVersion(data, version, writable));
  $('version-rows').replaceChildren(...(cards.length ? cards : [element('p', 'empty', '尚未上传合同原件。')]));
}

async function retryTask(id, taskId, control) {
  control.disabled = true;
  showNotice('detail-notice');
  try {
    await api(`api/contract-tasks/${taskId}/retry`, { method: 'POST' });
    if (contractId === id) {
      showNotice('detail-notice', '任务已安排重试。');
      await loadDetail(id);
    }
  } catch (error) {
    if (contractId === id) presentError(error, 'detail-notice');
  } finally {
    control.disabled = false;
  }
}

function openRecordForm(data = null) {
  const form = $('record-form');
  form.reset();
  recordEditing = Boolean(data);
  showNotice('record-notice');
  $('record-title').textContent = data ? '编辑档案' : '新建档案';
  const library = form.elements.library_id;
  library.replaceChildren(...Array.from(libraries.values())
    .filter(item => canWrite(item.id))
    .map(item => new Option(item.name, item.id)));
  for (const name of ['library_id', 'number']) form.elements[name].disabled = recordEditing;
  $('record-library-field').hidden = $('record-number-field').hidden = recordEditing;
  if (data) {
    form.elements.title.value = data.title;
    form.elements.kind.value = data.kind;
  }
  $('record-dialog').showModal();
}

async function saveRecord(event) {
  event.preventDefault();
  const record = Object.fromEntries(new FormData(event.currentTarget));
  for (const key of Object.keys(record)) record[key] = String(record[key]).trim();
  if (!record.title || (!recordEditing && !record.number)) {
    showNotice('record-notice', '请输入合同编号和合同名称。', 'error');
    return;
  }
  const updating = recordEditing;
  const id = contractId;
  const control = $('save-record');
  control.disabled = true;
  showNotice('record-notice');
  try {
    const result = await api(updating ? `api/contracts/${id}` : 'api/contracts', { method: updating ? 'PATCH' : 'POST', body: record });
    $('record-dialog').close();
    void loadArchive();
    if (updating && contractId === id) await loadDetail(id);
    else if (!updating) await openDetail(result.id, true);
  } catch (error) {
    presentError(error, $('record-dialog').open ? 'record-notice' : 'notice');
  } finally {
    control.disabled = false;
  }
}

function openVersionForm(version = null) {
  const form = $('version-form');
  form.reset();
  editingVersion = version;
  $('version-dialog-title').textContent = version ? `核验 V${version.number} 字段` : '上传版本';
  $('save-version').textContent = version ? '保存字段' : '上传并处理';
  $('version-file-field').hidden = form.elements.file.disabled = Boolean(version);
  showNotice('version-notice');
  for (const name of fieldNames) form.elements[name].value = version?.[name] ?? '';
  $('version-dialog').showModal();
}

async function saveVersion(event) {
  event.preventDefault();
  const form = event.currentTarget;
  const id = contractId;
  const existing = editingVersion;
  const values = {};
  for (const name of fieldNames) {
    const value = form.elements[name].value.trim();
    if (value || existing) values[name] = name === 'currency' ? value.toUpperCase() || null : value || null;
  }
  showNotice('version-notice');
  if (values.amount && (!values.currency || !validAmount(values.amount))) {
    showNotice('version-notice', '合同金额需为非负数且最多两位小数，同时选择币种。', 'error');
    return;
  }
  if (values.signed_on && values.expires_on && values.expires_on < values.signed_on) {
    showNotice('version-notice', '到期日期须晚于或等于签署日期。', 'error');
    return;
  }
  let path = `api/contracts/${id}/versions`;
  let body = values;
  if (existing) path += `/${existing.id}/fields`;
  else {
    const file = form.elements.file.files[0];
    if (!file || !file.name.toLowerCase().endsWith('.pdf') || file.size === 0) {
      showNotice('version-notice', '请选择有效的 PDF 合同原件。', 'error');
      return;
    }
    if (auth.config.max_upload_bytes && file.size > auth.config.max_upload_bytes) {
      showNotice('version-notice', $('upload-limit').textContent, 'error');
      return;
    }
    body = new FormData();
    body.set('file', file);
    body.set('fields', JSON.stringify(values));
  }
  const control = $('save-version');
  control.disabled = true;
  try {
    await api(path, { method: existing ? 'PATCH' : 'POST', body });
    $('version-dialog').close();
    if (id === contractId) {
      showNotice('detail-notice', existing ? '已保存核验字段。' : '文件已接收，可在版本列表查看进度。');
      await loadDetail(id);
    }
    void loadArchive();
  } catch (error) {
    presentError(error, $('version-dialog').open ? 'version-notice' : 'notice');
  } finally {
    control.disabled = false;
  }
}

function clearSource() {
  sourceRequest += 1;
  $('source-frame').removeAttribute('src');
  $('source-frame').hidden = true;
  $('source-open').removeAttribute('href');
  $('source-open').hidden = true;
  $('source-quote').textContent = '';
  $('source-quote').hidden = true;
  if (sourceUrl) URL.revokeObjectURL(sourceUrl);
  sourceUrl = null;
}

async function openSource(id, versionId, title, page = null, quote = '') {
  clearSource();
  const request = sourceRequest;
  $('source-title').textContent = title;
  showNotice('source-notice', '正在读取授权原件…');
  if (!$('source-dialog').open) $('source-dialog').showModal();
  try {
    const file = await api(`api/contracts/${id}/versions/${versionId}/file`, { download: true });
    if (request !== sourceRequest || !$('source-dialog').open) return;
    if (file.type !== 'application/pdf') throw new Error('原件格式不支持在线预览。');
    sourceUrl = URL.createObjectURL(file);
    const location = Number.isInteger(page) && page > 0 ? `#page=${page}` : '';
    $('source-frame').src = sourceUrl + location;
    $('source-frame').hidden = false;
    $('source-open').href = sourceUrl + location;
    $('source-open').hidden = false;
    $('source-quote').textContent = quote;
    $('source-quote').hidden = !quote;
    showNotice('source-notice');
  } catch (error) {
    if (request === sourceRequest) presentError(error, 'source-notice');
  }
}

function setSearchScope(scope) {
  searchRequest += 1;
  searchScope = scope;
  $('search-scope').textContent = scope?.label || '全部可访问合同 · 当前版本';
  $('clear-scope').hidden = !scope;
  $('run-search').disabled = false;
  $('results').hidden = true;
  $('result-rows').replaceChildren();
}

function startSearch(scope, question) {
  showNotice('notice');
  $('search-form').reset();
  $('search-filter-details').open = false;
  setSearchScope(scope);
  activateTab('search', true);
  $('question').value = question;
  void compare();
}

function askFromDetail(data, version = null) {
  $('detail-dialog').close();
  startSearch({
    label: `${data.title} · ${version ? `V${version.number}` : '当前版本'}`,
    ids: [data.id], versionId: version?.id,
  }, '这份合同的付款条款、付款期限和起算条件是什么？');
}

function renderResults(data, label, filters) {
  const scopeParts = [`${label} · ${data.count} 份候选`];
  const party = data.scope?.party || filters.party;
  if (party) scopeParts.push(`对方：${party}`);
  if (filters.minimum_amount) scopeParts.push(`金额 ≥ ${money(filters.minimum_amount, filters.currency)}`);
  else if (filters.currency) scopeParts.push(`币种：${filters.currency}`);
  if (filters.expires_from || filters.expires_to) scopeParts.push(`到期 ${filters.expires_from || '不限'} 至 ${filters.expires_to || '不限'}`);
  if (data.truncated) scopeParts.push(`本次展示 ${data.rows.length} 份，请缩小范围`);
  $('results-scope').textContent = scopeParts.join(' · ');
  const cards = document.createDocumentFragment();
  for (const row of data.rows) {
    const card = element('article', 'surface search-result');
    const header = element('div', 'result-top');
    const info = element('div');
    const h = element('h3');
    h.append(button(row.title, () => openDetail(row.contract_id), 'button-link'));
    info.append(h, element('p', 'subtitle', row.version ? `V${row.version}` : '尚未发布'));
    header.append(info, tag(row.status));
    card.append(header);
    if (row.summary?.text) card.append(element('p', 'result-summary', row.summary.text));
    if (row.evidence?.length) {
      const evidence = element('ul', 'result-evidence');
      for (const reference of row.evidence) {
        const item = element('li');
        item.append(element('p', '', reference.text));
        item.append(button(reference.page ? `查看第 ${reference.page} 页` : '查看版本原文', () => {
          void openSource(row.contract_id, row.version_id, `${row.title} · V${row.version}`, reference.page, reference.text);
        }, 'button button-secondary'));
        evidence.append(item);
      }
      card.append(evidence);
    }
    cards.append(card);
  }
  if (!cards.childElementCount) cards.append(element('p', 'surface empty', '没有符合条件的合同。'));
  $('result-rows').replaceChildren(cards);
}

async function compare() {
  const epoch = authEpoch;
  const request = ++searchRequest;
  showNotice('notice');
  const question = $('question').value.trim();
  if (!question) {
    showNotice('notice', '请先输入付款条款问题。', 'error');
    return;
  }
  let filters;
  try {
    filters = parseFilters($('search-form'));
  } catch (error) {
    presentError(error);
    return;
  }
  const label = searchScope?.label || '全部可访问合同 · 当前版本';
  const payload = { question, ...filters };
  if (searchScope?.ids) payload.contract_ids = searchScope.ids;
  if (searchScope?.versionId) payload.version_id = searchScope.versionId;
  if (payload.contract_ids?.length > 100) {
    showNotice('notice', '一次最多选择 100 份合同，请缩小范围。', 'error');
    return;
  }
  $('results').hidden = false;
  $('results-scope').textContent = label;
  $('result-rows').replaceChildren(element('p', 'surface empty', '正在逐份检索付款条款…'));
  const control = $('run-search');
  control.disabled = true;
  try {
    const result = await api('api/contracts/compare', { method: 'POST', body: payload });
    if (request === searchRequest) renderResults(result, label, filters);
  } catch (error) {
    if (request === searchRequest && epoch === authEpoch) {
      $('results').hidden = true;
      presentError(error);
    }
  } finally {
    if (request === searchRequest) control.disabled = false;
  }
}

function installEvents() {
  $('login').addEventListener('click', () => auth.login().catch(presentError));
  $('logout').addEventListener('click', () => {
    auth.logout();
    resetWorkspace();
  });
  for (const name of ['archive', 'search']) {
    const tab = $(`${name}-tab`);
    tab.addEventListener('click', () => activateTab(name));
    tab.addEventListener('keydown', event => {
      if (['ArrowLeft', 'ArrowRight', 'Home', 'End'].includes(event.key)) {
        event.preventDefault();
        const target = { Home: 'archive', End: 'search' }[event.key] || (name === 'archive' ? 'search' : 'archive');
        activateTab(target, true);
      }
    });
  }
  $('archive-filters').addEventListener('submit', event => {
    event.preventDefault();
    try {
      applyFilters(parseFilters(event.currentTarget));
    } catch (error) {
      presentError(error);
    }
  });
  $('archive-filters').addEventListener('reset', () => {
    if (auth?.authenticated) applyFilters({});
  });
  $('prev-page').addEventListener('click', () => {
    void loadArchive(Math.max(0, offset - pageSize));
  });
  $('next-page').addEventListener('click', () => {
    if (offset + pageSize < total) void loadArchive(offset + pageSize);
  });
  $('select-page').addEventListener('change', event => {
    const choice = event.currentTarget.checked;
    for (const entry of rows) {
      if (choice) selected.set(entry.id, entry.title);
      else selected.delete(entry.id);
    }
    renderArchive();
    $('select-page').focus();
  });
  $('compare-selected').addEventListener('click', () => {
    startSearch({ label: `已选 ${selected.size} 份合同 · 当前版本`, ids: [...selected.keys()] }, '比较这些合同的付款条款、付款期限和起算条件。');
  });
  $('search-form').addEventListener('submit', event => {
    event.preventDefault();
    void compare();
  });
  $('clear-scope').addEventListener('click', () => setSearchScope(null));
  $('new-contract').addEventListener('click', () => openRecordForm());
  $('edit-contract').addEventListener('click', () => detail && openRecordForm(detail));
  $('record-form').addEventListener('submit', saveRecord);
  $('version-form').addEventListener('submit', saveVersion);
  $('upload-version').addEventListener('click', () => detail && openVersionForm());
  $('ask-contract').addEventListener('click', () => detail && askFromDetail(detail));
  for (const close of document.querySelectorAll('[data-close]')) {
    close.addEventListener('click', () => $(close.dataset.close).close());
  }
  $('source-dialog').addEventListener('close', () => {
    if (!$('source-dialog').open) clearSource();
  });
  $('detail-dialog').addEventListener('close', () => {
    if ($('detail-dialog').open) return;
    contractId = detail = null;
    detailRequest += 1;
    clearTimeout(detailPoll);
  });
}

async function boot() {
  try {
    const response = await fetch(new URL('ui/config', workspace), { cache: 'no-store', signal: AbortSignal.timeout(15000) });
    if (!response.ok) throw new Error('暂时无法读取登录配置。');
    const config = await response.json();
    auth = new AuthSession(config);
    const maxBytes = Number(config.max_upload_bytes);
    if (maxBytes > 0) {
      const limit = maxBytes < 1048576 ? `${Math.ceil(maxBytes / 1024)} KiB` : `${Math.floor(maxBytes / 1048576 * 10) / 10} MiB`;
      $('upload-limit').textContent = `可提取文本的 PDF，上限 ${limit}。`;
    }
    $('login').disabled = false;
    await auth.callback();
    if (!auth.authenticated) return;
    $('sign-in').hidden = true;
    $('workspace-tabs').hidden = $('account-name').hidden = $('logout').hidden = false;
    $('account-name').textContent = auth.name;
    activateTab('archive');
    const items = await api('api/contract-libraries');
    libraries = new Map(items.map(item => [item.id, item]));
    $('new-contract').hidden = !items.some(item => canWrite(item.id));
    await loadArchive();
  } catch (error) {
    presentError(error);
  }
}

installEvents();
void boot();
