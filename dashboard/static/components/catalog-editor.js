import { icon } from '../icons.js';
import { esc, toast, apiJson, pushOverlay, popOverlay } from '../app.js';

const PAGE_SIZE = 50;

let _overlay = null;
let _triggerEl = null;
let _onSaved = null;

// Single source of truth in memory (never scraped from DOM)
const _state = {
  label: '',
  port: null,
  source: 'local',
  stale: false,
  syncedAt: null,
  canPrune: false,
  modelMap: new Map(), // id -> { id, display, enabled, isFree, requests, ok, err }
  initialEnabledMap: new Map(), // id -> boolean (for diff summary & Undo)
  initialSnapshot: [], // [{ id, enabled }]
  tab: 'list', // 'list' | 'json'
  query: '',
  facet: 'all', // 'all' | 'enabled' | 'disabled' | 'free'
  sort: 'enabled-first', // 'enabled-first' | 'az' | 'requests'
  page: 1,
  loading: false,
  saving: false,
  error: '',
  rawJsonText: '',
  rawJsonError: '',
  dirtyFromJson: false,
};

let _searchTimer = null;
let _reqSeq = 0;

function ensureModal() {
  if (_overlay) return _overlay;
  const ov = document.createElement('div');
  ov.id = 'catalog-modal';
  ov.className = 'modal-overlay';
  ov.setAttribute('role', 'dialog');
  ov.setAttribute('aria-modal', 'true');
  ov.setAttribute('aria-labelledby', 'catalog-modal-title');
  ov.innerHTML = `
    <div class="modal modal-wide">
      <div class="modal-head">
        <div style="display:flex;align-items:center;gap:10px;min-width:0;">
          <h3 class="modal-title" id="catalog-modal-title">模型目录</h3>
          <span class="badge" id="catalog-sync-badge" style="display:none;"></span>
        </div>
        <button type="button" class="btn btn-icon btn-sm" id="catalog-close-btn" aria-label="关闭">
          ${icon('x', 15)}
        </button>
      </div>
      <div class="modal-body" id="catalog-modal-body"></div>
      <div class="modal-foot">
        <span class="modal-status" id="catalog-modal-status"></span>
        <button type="button" class="btn" id="catalog-cancel-btn">取消</button>
        <button type="button" class="btn btn-primary" id="catalog-save-btn">保存更改</button>
      </div>
    </div>
  `;
  ov.addEventListener('click', (e) => {
    if (e.target === ov) closeCatalogEditor();
  });
  ov.querySelector('#catalog-close-btn').addEventListener('click', closeCatalogEditor);
  ov.querySelector('#catalog-cancel-btn').addEventListener('click', closeCatalogEditor);
  ov.querySelector('#catalog-save-btn').addEventListener('click', handleSave);
  document.body.appendChild(ov);
  _overlay = ov;
  return ov;
}

export async function openCatalogEditor(label, triggerEl = null, onSaved = null) {
  const ov = ensureModal();
  _onSaved = onSaved;
  _triggerEl = triggerEl && typeof triggerEl.focus === 'function'
    ? triggerEl
    : (document.activeElement && document.activeElement !== document.body ? document.activeElement : null);

  Object.assign(_state, {
    label,
    port: null,
    source: 'local',
    stale: false,
    syncedAt: null,
    canPrune: false,
    modelMap: new Map(),
    initialEnabledMap: new Map(),
    initialSnapshot: [],
    tab: 'list',
    query: '',
    facet: 'all',
    sort: 'enabled-first',
    page: 1,
    loading: true,
    saving: false,
    error: '',
    rawJsonText: '',
    rawJsonError: '',
    dirtyFromJson: false,
  });

  ov.classList.add('open');
  pushOverlay('catalog-modal', closeCatalogEditor);
  render();
  await fetchCatalog(false);
}

export function closeCatalogEditor() {
  if (!_overlay || !_overlay.classList.contains('open')) return;
  _reqSeq += 1;
  _overlay.classList.remove('open');
  popOverlay('catalog-modal');
  if (_searchTimer) {
    clearTimeout(_searchTimer);
    _searchTimer = null;
  }
  const trig = _triggerEl;
  _triggerEl = null;
  if (trig && typeof trig.focus === 'function' && document.contains(trig)) {
    try { trig.focus(); } catch (_e) {}
  }
}

async function fetchCatalog(forceRefresh) {
  const seq = ++_reqSeq;
  const targetLabel = _state.label;
  _state.loading = true;
  _state.error = '';
  render();
  try {
    const data = await apiJson(
      `/api/targets/${encodeURIComponent(targetLabel)}/models?format=json&refresh=${forceRefresh ? 1 : 0}`
    );
    if (seq !== _reqSeq) return;
    _state.port = data.port;
    _state.source = data.source || 'local';
    _state.stale = Boolean(data.stale);
    _state.syncedAt = data.syncedAt || null;
    _state.canPrune = Boolean(data.canPrune);

    const nextMap = new Map();
    const initEnabled = new Map();
    const initSnap = [];
    for (const m of data.models || []) {
      const id = String(m.id || '').trim();
      if (!id || id === '全部模型') continue;
      const extra = (m.raw && typeof m.raw === 'object' && !Array.isArray(m.raw))
        ? { ...m.raw }
        : null;
      const entry = {
        id,
        display: String(m.display || id),
        enabled: m.enabled !== false,
        isFree: Boolean(m.isFree),
        requests: Number(m.requests || 0),
        ok: Number(m.ok || 0),
        err: Number(m.err || 0),
        extra,
      };
      nextMap.set(id, entry);
      initEnabled.set(id, entry.enabled);
      initSnap.push(
        entry.extra
          ? { ...entry.extra, id: entry.id, enabled: entry.enabled }
          : { id: entry.id, enabled: entry.enabled }
      );
    }
    _state.modelMap = nextMap;
    _state.initialEnabledMap = initEnabled;
    _state.initialSnapshot = initSnap;
    _state.page = 1;
    _state.rawJsonText = JSON.stringify(initSnap, null, 2);
    _state.dirtyFromJson = false;
  } catch (err) {
    if (seq !== _reqSeq) return;
    _state.error = err.message || String(err);
  } finally {
    if (seq !== _reqSeq) return;
    _state.loading = false;
    render();
    const searchEl = _overlay?.querySelector('#cat-search-input');
    if (searchEl && _state.tab === 'list') searchEl.focus();
  }
}

function formatSyncBadge() {
  if (_state.loading) return '加载中…';
  const parts = [];
  if (_state.source === 'live') parts.push('Live');
  else if (_state.source === 'cache') parts.push('Cached');
  else parts.push('Local');

  if (_state.syncedAt) {
    const ms = Date.now() - Date.parse(_state.syncedAt);
    if (Number.isFinite(ms) && ms >= 0) {
      const sec = Math.floor(ms / 1000);
      if (sec < 60) parts.push(`synced ${sec}s ago`);
      else if (sec < 3600) parts.push(`synced ${Math.floor(sec / 60)}m ago`);
      else parts.push(`synced ${Math.floor(sec / 3600)}h ago`);
    }
  }
  if (_state.stale) parts.push('stale');
  return parts.join(' · ');
}

function getFilteredModels() {
  const q = _state.query.trim().toLowerCase();
  const items = [];
  for (const m of _state.modelMap.values()) {
    if (_state.facet === 'enabled' && !m.enabled) continue;
    if (_state.facet === 'disabled' && m.enabled) continue;
    if (_state.facet === 'free' && !m.isFree) continue;
    if (q) {
      const hay = `${m.id} ${m.display}`.toLowerCase();
      if (!hay.includes(q)) continue;
    }
    items.push(m);
  }
  items.sort((a, b) => {
    if (_state.sort === 'enabled-first') {
      if (a.enabled !== b.enabled) return a.enabled ? -1 : 1;
      return a.id.localeCompare(b.id);
    }
    if (_state.sort === 'requests') {
      if (b.requests !== a.requests) return b.requests - a.requests;
      return a.id.localeCompare(b.id);
    }
    return a.id.localeCompare(b.id);
  });
  return items;
}

function syncJsonIntoMap(rawText) {
  let parsed;
  try {
    parsed = JSON.parse(rawText);
  } catch (err) {
    _state.rawJsonError = `JSON 语法错误: ${err.message}`;
    return false;
  }
  if (!Array.isArray(parsed)) {
    _state.rawJsonError = 'JSON 根节点必须是数组（例如 [{"id":"gpt-4o","enabled":true}] 或 ["gpt-4o"]）';
    return false;
  }
  const nextMap = new Map();
  for (const item of parsed) {
    let id = '';
    let enabled = true;
    let extra = null;
    let displayOverride = null;
    let isFreeOverride;
    if (typeof item === 'string') {
      id = item.trim();
    } else if (item && typeof item === 'object' && !Array.isArray(item)) {
      id = String(item.id || item.name || '').trim();
      enabled = item.enabled !== false;
      const { id: _id, enabled: _en, ...rest } = item;
      if (Object.keys(rest).length > 0) {
        extra = rest;
      }
      if (item.display_name || item.display) {
        displayOverride = String(item.display_name || item.display);
      }
      if (item.isFree !== undefined) {
        isFreeOverride = Boolean(item.isFree);
      }
    }
    if (!id || id === '全部模型') continue;
    const prev = _state.modelMap.get(id);
    if (typeof item === 'string' && prev?.extra) {
      extra = { ...prev.extra };
    }
    nextMap.set(id, {
      id,
      display: displayOverride || (prev ? prev.display : id),
      enabled,
      isFree: isFreeOverride !== undefined ? isFreeOverride : (prev ? prev.isFree : false),
      requests: prev ? prev.requests : 0,
      ok: prev ? prev.ok : 0,
      err: prev ? prev.err : 0,
      extra,
    });
  }
  _state.modelMap = nextMap;
  _state.rawJsonError = '';
  _state.page = 1;
  return true;
}

function mapToPayload() {
  return Array.from(_state.modelMap.values()).map((m) => (
    m.extra
      ? { ...m.extra, id: m.id, enabled: Boolean(m.enabled) }
      : { id: m.id, enabled: Boolean(m.enabled) }
  ));
}

function computeDiffSummary() {
  let addedOn = 0;
  let turnedOff = 0;
  for (const [id, m] of _state.modelMap.entries()) {
    const was = _state.initialEnabledMap.get(id);
    if (was === undefined) {
      if (m.enabled) addedOn += 1;
    } else if (!was && m.enabled) {
      addedOn += 1;
    } else if (was && !m.enabled) {
      turnedOff += 1;
    }
  }
  for (const [id, was] of _state.initialEnabledMap.entries()) {
    if (!_state.modelMap.has(id) && was) turnedOff += 1;
  }
  return { addedOn, turnedOff };
}

async function handleSave() {
  if (_state.saving || _state.loading) return;
  const fromJsonTab = _state.tab === 'json';
  if (fromJsonTab) {
    const ok = syncJsonIntoMap(_state.rawJsonText);
    if (!ok) {
      render();
      return;
    }
  }
  const payloadModels = mapToPayload();
  const prevSnapshot = JSON.parse(JSON.stringify(_state.initialSnapshot));
  const targetLabel = _state.label;
  const { addedOn, turnedOff } = computeDiffSummary();

  _state.saving = true;
  render();
  const statusEl = _overlay?.querySelector('#catalog-modal-status');
  if (statusEl) {
    statusEl.className = 'modal-status';
    statusEl.textContent = '保存中…';
  }
  try {
    const saveBody = (_state.tab === 'json' || _state.dirtyFromJson)
      ? { models: payloadModels, replaceModels: true }
      : { models: payloadModels };
    await apiJson(`/api/targets/${encodeURIComponent(targetLabel)}`, {
      method: 'PUT',
      body: saveBody,
    });
    const enabledCount = payloadModels.filter((m) => m.enabled).length;
    const diffText = (addedOn || turnedOff)
      ? `+${addedOn} 启用, -${turnedOff} 禁用`
      : `共 ${payloadModels.length} 项（启用 ${enabledCount}）`;
    toast(`已保存 ${targetLabel}: ${diffText}`, 'ok', {
      duration: 6000,
      undoLabel: '撤销',
      onUndo: async () => {
        await apiJson(`/api/targets/${encodeURIComponent(targetLabel)}`, {
          method: 'PUT',
          body: { models: prevSnapshot, replaceModels: true },
        });
        toast(`已撤销 ${targetLabel} 的模型目录更改`, 'ok');
        if (_onSaved) await _onSaved();
      },
    });
    if (_onSaved) await _onSaved();
    closeCatalogEditor();
  } catch (err) {
    if (statusEl) {
      statusEl.className = 'modal-status err';
      statusEl.textContent = `保存失败: ${err.message}`;
    }
    toast(`保存模型目录失败: ${err.message}`, 'danger');
  } finally {
    _state.saving = false;
    if (_overlay && _overlay.classList.contains('open')) render();
  }
}

function render() {
  if (!_overlay) return;
  const titleEl = _overlay.querySelector('#catalog-modal-title');
  const badgeEl = _overlay.querySelector('#catalog-sync-badge');
  const bodyEl = _overlay.querySelector('#catalog-modal-body');
  const saveBtn = _overlay.querySelector('#catalog-save-btn');
  if (!titleEl || !bodyEl) return;

  titleEl.textContent = `模型目录 · ${_state.label}${_state.port ? ` :${_state.port}` : ''}`;
  if (badgeEl) {
    badgeEl.style.display = 'inline-flex';
    badgeEl.className = `badge ${_state.stale ? 'badge-warn' : ''}`;
    badgeEl.textContent = formatSyncBadge();
  }
  if (saveBtn) {
    saveBtn.disabled = _state.loading || _state.saving;
    saveBtn.textContent = _state.saving ? '保存中…' : '保存更改';
  }

  if (_state.loading) {
    bodyEl.innerHTML = `
      <div style="display:flex;flex-direction:column;gap:8px;">
        <div class="skel skel-lg"></div>
        <div class="skel"></div>
        <div class="skel"></div>
        <div class="skel"></div>
        <div class="skel"></div>
      </div>
    `;
    return;
  }

  if (_state.error) {
    bodyEl.innerHTML = `
      <div class="banner banner-danger">
        <span class="banner-ico">${icon('alert', 16)}</span>
        <div class="banner-body">
          <div class="banner-title">加载模型目录失败</div>
          <div>${esc(_state.error)}</div>
        </div>
        <button type="button" class="btn btn-sm" id="cat-retry-btn">重试</button>
      </div>
    `;
    bodyEl.querySelector('#cat-retry-btn')?.addEventListener('click', () => fetchCatalog(false));
    return;
  }

  const totalCount = _state.modelMap.size;
  let enabledTotal = 0;
  for (const m of _state.modelMap.values()) {
    if (m.enabled) enabledTotal += 1;
  }

  const tabBar = `
    <div style="display:flex;align-items:center;justify-content:space-between;gap:8px;margin-bottom:10px;flex-wrap:wrap;">
      <div class="seg-tabs" role="tablist">
        <button type="button" class="seg-tab ${_state.tab === 'list' ? 'active' : ''}" data-cat-tab="list">可视化列表</button>
        <button type="button" class="seg-tab ${_state.tab === 'json' ? 'active' : ''}" data-cat-tab="json">Raw JSON</button>
      </div>
      <div style="display:flex;align-items:center;gap:8px;">
        <button type="button" class="btn btn-sm" id="cat-refresh-btn">${icon('refresh', 13)} 刷新上游</button>
      </div>
    </div>
  `;

  if (_state.tab === 'json') {
    bodyEl.innerHTML = `
      ${tabBar}
      <div class="field">
        <label class="field-label" for="cat-json-ta">编辑 JSON 数组（格式：[{"id": "...", "enabled": true}]）</label>
        <textarea class="textarea mono" id="cat-json-ta" rows="16" style="font-size:12px;">${esc(_state.rawJsonText)}</textarea>
        ${_state.rawJsonError ? `<div class="field-err">${esc(_state.rawJsonError)}</div>` : '<div class="field-hint">切换回列表或点击「保存更改」将同步到内存 Map 并提交全部模型。</div>'}
      </div>
    `;
    bindTabAndRefresh(bodyEl);
    const ta = bodyEl.querySelector('#cat-json-ta');
    ta?.addEventListener('input', (e) => {
      _state.rawJsonText = e.target.value;
      _state.rawJsonError = '';
    });
    return;
  }

  const filtered = getFilteredModels();
  const totalPages = Math.max(1, Math.ceil(filtered.length / PAGE_SIZE));
  if (_state.page > totalPages) _state.page = totalPages;
  const start = (_state.page - 1) * PAGE_SIZE;
  const pageItems = filtered.slice(start, start + PAGE_SIZE);

  bodyEl.innerHTML = `
    ${tabBar}
    <div class="cat-sticky">
      <div class="cat-row-top">
        <div class="cat-search-box">
          ${icon('search', 14)}
          <input type="text" class="input" id="cat-search-input" value="${esc(_state.query)}" placeholder="搜索模型 ID 或名称…" aria-label="搜索模型">
        </div>
        <select class="select" id="cat-sort-select" aria-label="排序方式">
          <option value="enabled-first" ${_state.sort === 'enabled-first' ? 'selected' : ''}>已启用优先</option>
          <option value="az" ${_state.sort === 'az' ? 'selected' : ''}>名称 A–Z</option>
          <option value="requests" ${_state.sort === 'requests' ? 'selected' : ''}>按请求量</option>
        </select>
      </div>
      <div class="cat-toolbar">
        <div class="chip-group" role="group" aria-label="筛选条件">
          <button type="button" class="chip ${_state.facet === 'all' ? 'active' : ''}" data-facet="all">全部</button>
          <button type="button" class="chip ${_state.facet === 'enabled' ? 'active' : ''}" data-facet="enabled">已启用</button>
          <button type="button" class="chip ${_state.facet === 'disabled' ? 'active' : ''}" data-facet="disabled">未启用</button>
          <button type="button" class="chip ${_state.facet === 'free' ? 'active' : ''}" data-facet="free">免费</button>
        </div>
        <div style="display:flex;align-items:center;gap:6px;flex-wrap:wrap;">
          <span class="mono muted" style="font-size:11.5px;">显示 ${filtered.length} / ${totalCount} · 已启用 ${enabledTotal}</span>
          <button type="button" class="btn btn-sm" id="cat-bulk-enable" ${filtered.length === 0 ? 'disabled' : ''}>启用筛选结果</button>
          <button type="button" class="btn btn-sm" id="cat-bulk-disable" ${filtered.length === 0 ? 'disabled' : ''}>禁用筛选结果</button>
        </div>
      </div>
    </div>

    ${pageItems.length === 0
      ? '<div class="muted" style="padding:18px;text-align:center;">没有匹配的模型</div>'
      : `<div class="cat-list">
          ${pageItems.map((m) => `
            <div class="cat-item" data-model-id="${esc(m.id)}">
              <div class="cat-item-info">
                <div class="cat-item-id">${esc(m.id)}</div>
                <div class="cat-item-sub">
                  <span>${esc(m.display)}</span>
                  ${m.isFree ? '<span class="text-ok">free</span>' : ''}
                  ${m.requests > 0 ? `<span class="num">${esc(m.requests)} req (${esc(m.err)} err)</span>` : ''}
                </div>
              </div>
              <label class="switch" title="启用/禁用 ${esc(m.id)}">
                <input type="checkbox" class="cat-toggle" data-id="${esc(m.id)}" ${m.enabled ? 'checked' : ''} aria-label="启用 ${esc(m.id)}">
                <span class="switch-track"></span>
              </label>
              <button type="button" class="btn btn-icon btn-sm" data-remove-id="${esc(m.id)}" title="移除 ${esc(m.id)}" aria-label="移除 ${esc(m.id)}">
                ${icon('trash', 13)}
              </button>
            </div>
          `).join('')}
        </div>`
    }

    ${totalPages > 1 ? `
      <div class="cat-pager">
        <button type="button" class="btn btn-sm" id="cat-prev-page" ${_state.page <= 1 ? 'disabled' : ''}>${icon('chevronLeft', 13)} 上一页</button>
        <span class="mono">第 ${_state.page} / ${totalPages} 页（每页 ${PAGE_SIZE} 条）</span>
        <button type="button" class="btn btn-sm" id="cat-next-page" ${_state.page >= totalPages ? 'disabled' : ''}>下一页 ${icon('chevronRight', 13)}</button>
      </div>
    ` : ''}

    <div class="cat-add">
      <input type="text" class="input mono" id="cat-add-input" style="flex:1;" placeholder="手动添加自定义模型 ID…" aria-label="自定义模型 ID">
      <button type="button" class="btn btn-sm" id="cat-add-btn">${icon('plus', 13)} 添加</button>
    </div>
  `;

  bindTabAndRefresh(bodyEl);

  const searchInput = bodyEl.querySelector('#cat-search-input');
  searchInput?.addEventListener('input', (e) => {
    const val = e.target.value;
    if (_searchTimer) clearTimeout(_searchTimer);
    _searchTimer = setTimeout(() => {
      _state.query = val;
      _state.page = 1;
      render();
      const el = _overlay?.querySelector('#cat-search-input');
      if (el) {
        el.focus();
        el.setSelectionRange(val.length, val.length);
      }
    }, 80);
  });

  bodyEl.querySelector('#cat-sort-select')?.addEventListener('change', (e) => {
    _state.sort = e.target.value;
    _state.page = 1;
    render();
  });

  bodyEl.querySelectorAll('[data-facet]').forEach((btn) => {
    btn.addEventListener('click', () => {
      _state.facet = btn.getAttribute('data-facet') || 'all';
      _state.page = 1;
      render();
    });
  });

  bodyEl.querySelector('#cat-bulk-enable')?.addEventListener('click', () => {
    for (const item of getFilteredModels()) {
      const m = _state.modelMap.get(item.id);
      if (m) m.enabled = true;
    }
    render();
  });

  bodyEl.querySelector('#cat-bulk-disable')?.addEventListener('click', () => {
    for (const item of getFilteredModels()) {
      const m = _state.modelMap.get(item.id);
      if (m) m.enabled = false;
    }
    render();
  });

  bodyEl.querySelectorAll('.cat-toggle').forEach((cb) => {
    cb.addEventListener('change', (e) => {
      const id = e.target.getAttribute('data-id');
      const m = _state.modelMap.get(id);
      if (m) m.enabled = Boolean(e.target.checked);
      render();
    });
  });

  bodyEl.querySelectorAll('[data-remove-id]').forEach((btn) => {
    btn.addEventListener('click', () => {
      const id = btn.getAttribute('data-remove-id');
      _state.modelMap.delete(id);
      render();
    });
  });

  bodyEl.querySelector('#cat-prev-page')?.addEventListener('click', () => {
    if (_state.page > 1) { _state.page -= 1; render(); }
  });
  bodyEl.querySelector('#cat-next-page')?.addEventListener('click', () => {
    if (_state.page < totalPages) { _state.page += 1; render(); }
  });

  const addFn = () => {
    const inp = bodyEl.querySelector('#cat-add-input');
    const id = (inp?.value || '').trim();
    if (!id) return;
    if (_state.modelMap.has(id)) {
      const existing = _state.modelMap.get(id);
      existing.enabled = true;
    } else {
      _state.modelMap.set(id, {
        id,
        display: id,
        enabled: true,
        isFree: false,
        requests: 0,
        ok: 0,
        err: 0,
      });
    }
    if (inp) inp.value = '';
    render();
  };
  bodyEl.querySelector('#cat-add-btn')?.addEventListener('click', addFn);
  bodyEl.querySelector('#cat-add-input')?.addEventListener('keydown', (e) => {
    if (e.key === 'Enter') {
      e.preventDefault();
      addFn();
    }
  });
}

function bindTabAndRefresh(bodyEl) {
  bodyEl.querySelectorAll('[data-cat-tab]').forEach((btn) => {
    btn.addEventListener('click', () => {
      const next = btn.getAttribute('data-cat-tab');
      if (next === _state.tab) return;
      if (next === 'json') {
        _state.rawJsonText = JSON.stringify(mapToPayload(), null, 2);
        _state.rawJsonError = '';
        _state.tab = 'json';
        render();
      } else {
        const beforeJson = JSON.stringify(mapToPayload(), null, 2);
        if (syncJsonIntoMap(_state.rawJsonText)) {
          if (_state.rawJsonText !== beforeJson) {
            _state.dirtyFromJson = true;
          }
          _state.tab = 'list';
          render();
        } else {
          render();
        }
      }
    });
  });
  bodyEl.querySelector('#cat-refresh-btn')?.addEventListener('click', () => fetchCatalog(true));
}
