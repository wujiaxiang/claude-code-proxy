import { icon } from './icons.js';
import { renderOverview } from './views/overview.js';
import { createRoutingView } from './views/routing.js';
import { createProvidersView } from './views/providers.js';
import { createUsageView } from './views/usage.js';
import { initDrawer, openDrawer, closeDrawer, isDrawerOpen, syncDrawerSnapshot } from './components/drawer.js';
import { openCatalogEditor } from './components/catalog-editor.js';
import { openCredentialModal, openCbAcpModal } from './components/cred-modal.js';

const VALID_VIEWS = new Set(['overview', 'routing', 'providers', 'usage']);
const POLL_MS = 10_000;

const store = {
  snapshot: null,
  activeView: parseHash(),
  theme: getInitialTheme(),
  lastSyncedAt: 0,
  offlineError: '',
  reloading: false,
  exporting: false,
};

const _overlayStack = []; // [{ id, closeFn }]
let _pollTimer = null;
let _inFlightSnapshot = null;
let _importOverlay = null;
let _importTrigger = null;

// ── Shared Helpers ──

export function esc(val) {
  return String(val ?? '')
    .replace(/&/g, '&amp;')
    .replace(/</g, '&lt;')
    .replace(/>/g, '&gt;')
    .replace(/"/g, '&quot;')
    .replace(/'/g, '&#39;');
}

export async function apiJson(url, opts = {}) {
  const init = {
    method: opts.method || 'GET',
    headers: { ...(opts.headers || {}) },
    cache: 'no-store',
  };
  if (opts.body !== undefined) {
    init.headers['Content-Type'] = 'application/json';
    init.body = JSON.stringify(opts.body);
  }
  const resp = await fetch(url, init);
  const text = await resp.text();
  let data = null;
  try {
    data = text ? JSON.parse(text) : {};
  } catch (_e) {
    data = { detail: text };
  }
  if (!resp.ok) {
    const detail = data && data.detail !== undefined ? data.detail : text;
    const msg = typeof detail === 'string'
      ? detail
      : (Array.isArray(detail)
        ? detail.map((d) => (d && d.msg ? `${d.path ? `${d.path}: ` : ''}${d.msg}` : JSON.stringify(d))).join('；')
        : JSON.stringify(detail));
    const err = new Error(msg || `HTTP ${resp.status}`);
    err.status = resp.status;
    err.detail = detail;
    throw err;
  }
  return data;
}

export function toast(message, kind = 'ok', opts = {}) {
  let stack = document.getElementById('toast-stack');
  if (!stack) {
    stack = document.createElement('div');
    stack.id = 'toast-stack';
    stack.className = 'toast-stack';
    stack.setAttribute('aria-live', 'polite');
    document.body.appendChild(stack);
  }
  const duration = Number(opts.duration || 4000);
  const el = document.createElement('div');
  el.className = `toast toast-${kind}`;
  el.setAttribute('role', 'status');
  el.innerHTML = `
    <span style="flex:1;min-width:0;">${esc(message)}</span>
    ${opts.undoLabel && typeof opts.onUndo === 'function'
      ? `<button type="button" class="btn btn-sm" data-toast-undo>${icon('undo', 12)} ${esc(opts.undoLabel)}</button>`
      : ''}
    <button type="button" class="btn btn-icon btn-sm" data-toast-close aria-label="关闭通知">${icon('x', 13)}</button>
  `;
  const remove = () => {
    if (el.parentNode) el.parentNode.removeChild(el);
  };
  const timer = setTimeout(remove, duration);
  el.querySelector('[data-toast-close]')?.addEventListener('click', () => {
    clearTimeout(timer);
    remove();
  });
  el.querySelector('[data-toast-undo]')?.addEventListener('click', async (ev) => {
    clearTimeout(timer);
    const btn = ev.currentTarget;
    btn.disabled = true;
    try {
      await opts.onUndo();
    } catch (err) {
      toast(`撤销失败: ${err.message}`, 'danger');
    } finally {
      remove();
    }
  });
  stack.appendChild(el);
}

export function pushOverlay(id, closeFn) {
  const idx = _overlayStack.findIndex((o) => o.id === id);
  if (idx !== -1) _overlayStack.splice(idx, 1);
  _overlayStack.push({ id, closeFn });
}

export function popOverlay(id) {
  const idx = _overlayStack.findIndex((o) => o.id === id);
  if (idx !== -1) _overlayStack.splice(idx, 1);
}

// ── Theme & Router ──

function getInitialTheme() {
  try {
    const saved = localStorage.getItem('ccp_theme');
    if (saved === 'light' || saved === 'dark') return saved;
  } catch (_e) {}
  return document.documentElement.getAttribute('data-theme') === 'light' ? 'light' : 'dark';
}

function setTheme(theme) {
  store.theme = theme === 'light' ? 'light' : 'dark';
  document.documentElement.setAttribute('data-theme', store.theme);
  try {
    localStorage.setItem('ccp_theme', store.theme);
  } catch (_e) {}
  renderChrome();
}

function parseHash() {
  const raw = (location.hash || '').replace(/^#\/?/, '').trim().toLowerCase();
  return VALID_VIEWS.has(raw) ? raw : 'overview';
}

function navigate(view) {
  if (!VALID_VIEWS.has(view)) view = 'overview';
  if (store.activeView !== view) {
    store.activeView = view;
    if (location.hash !== `#${view}`) {
      history.replaceState(null, '', `#${view}`);
    }
    renderChrome();
    mountActiveView();
  }
}

// ── Views & Controllers ──

const routingView = createRoutingView({
  onSaved: () => refreshSnapshot(true),
});

const providersView = createProvidersView({
  onOpenCatalog: (label, triggerEl) => openCatalogEditor(label, triggerEl, () => refreshSnapshot(true)),
  onOpenCred: (label, triggerEl, secretRef, onSaved) =>
    openCredentialModal(label, { triggerEl, secretRef, onSaved }),
  onOpenCbAcp: (triggerEl) => openCbAcpModal(triggerEl),
  onInspectTarget: (target, triggerEl) => handleInspectTarget(target, triggerEl),
  onRefresh: () => refreshSnapshot(true),
});

const usageView = createUsageView();

function handleInspectTarget(target, triggerEl) {
  openDrawer(target, store.snapshot, triggerEl);
  if (store.activeView === 'overview') {
    const viewEl = document.getElementById('view-container');
    if (viewEl) {
      renderOverview(viewEl, {
        snapshot: store.snapshot,
        onInspectTarget: handleInspectTarget,
        onNavigate: navigate,
      });
    }
  }
}

// ── Snapshot Polling ──

async function refreshSnapshot(manual = false) {
  if (_inFlightSnapshot) return _inFlightSnapshot;
  const run = (async () => {
    try {
      const data = await apiJson('/api/dashboard/snapshot');
      store.snapshot = data;
      store.lastSyncedAt = Date.now();
      store.offlineError = '';
      syncDrawerSnapshot(data);
      updateActiveViewSnapshot();
      renderChrome();
      if (manual) toast('状态已刷新', 'ok', { duration: 1800 });
    } catch (err) {
      store.offlineError = err.message || '无法连接管理后端';
      renderChrome();
      if (manual) toast(`刷新失败: ${store.offlineError}`, 'danger');
    } finally {
      _inFlightSnapshot = null;
    }
  })();
  _inFlightSnapshot = run;
  return run;
}

function startPolling() {
  stopPolling();
  _pollTimer = setInterval(() => {
    if (!document.hidden) refreshSnapshot(false);
  }, POLL_MS);
}

function stopPolling() {
  if (_pollTimer) {
    clearInterval(_pollTimer);
    _pollTimer = null;
  }
}

// ── Config Export / Import / Reload ──

async function exportConfig() {
  if (store.exporting) return;
  store.exporting = true;
  renderChrome();
  try {
    const data = await apiJson('/api/config/export');
    const blob = new Blob([JSON.stringify(data, null, 2)], { type: 'application/json' });
    const url = URL.createObjectURL(blob);
    const a = document.createElement('a');
    a.href = url;
    a.download = `proxy-config-${new Date().toISOString().slice(0, 19).replace(/[:T]/g, '-')}.json`;
    document.body.appendChild(a);
    a.click();
    document.body.removeChild(a);
    URL.revokeObjectURL(url);
    toast('已导出完整配置（含 secrets，请妥善保管）', 'ok');
  } catch (err) {
    toast(`导出失败: ${err.message}`, 'danger');
  } finally {
    store.exporting = false;
    renderChrome();
  }
}

function closeImportModal() {
  if (!_importOverlay || !_importOverlay.classList.contains('open')) return;
  _importOverlay.classList.remove('open');
  popOverlay('import-modal');
  const trig = _importTrigger;
  _importTrigger = null;
  if (trig && typeof trig.focus === 'function' && document.contains(trig)) {
    try { trig.focus(); } catch (_e) {}
  }
}

function openImportModal(triggerEl) {
  if (!_importOverlay) {
    const ov = document.createElement('div');
    ov.id = 'import-modal';
    ov.className = 'modal-overlay';
    ov.setAttribute('role', 'dialog');
    ov.setAttribute('aria-modal', 'true');
    ov.setAttribute('aria-labelledby', 'import-modal-title');
    ov.innerHTML = `
      <div class="modal">
        <div class="modal-head">
          <h3 class="modal-title" id="import-modal-title">导入全量配置</h3>
          <button type="button" class="btn btn-icon btn-sm" id="imp-close-btn" aria-label="关闭">${icon('x', 15)}</button>
        </div>
        <div class="modal-body" style="display:flex;flex-direction:column;gap:12px;">
          <div class="banner banner-warn" style="margin-bottom:0;">
            <span class="banner-ico">${icon('alert', 16)}</span>
            <div class="banner-body">导入将覆盖当前 <code>targets.json</code> 与 <code>secrets.json</code>，请确认配置来源可信。</div>
          </div>
          <div style="display:flex;align-items:center;gap:8px;">
            <input type="file" id="imp-file-input" accept=".json,application/json" style="display:none;">
            <button type="button" class="btn btn-sm" id="imp-pick-file">${icon('upload', 13)} 选择 JSON 文件</button>
            <span class="muted" id="imp-file-name" style="font-size:12px;">或直接在下方粘贴导出 JSON</span>
          </div>
          <textarea class="textarea mono" id="imp-json-ta" rows="10" placeholder='{"version": 2, "targets": {...}, "secrets": {...}}'></textarea>
        </div>
        <div class="modal-foot">
          <span class="modal-status" id="imp-status"></span>
          <button type="button" class="btn" id="imp-cancel-btn">取消</button>
          <button type="button" class="btn btn-primary" id="imp-submit-btn">确认导入</button>
        </div>
      </div>
    `;
    ov.addEventListener('click', (e) => { if (e.target === ov) closeImportModal(); });
    ov.querySelector('#imp-close-btn').addEventListener('click', closeImportModal);
    ov.querySelector('#imp-cancel-btn').addEventListener('click', closeImportModal);
    ov.querySelector('#imp-pick-file').addEventListener('click', () => ov.querySelector('#imp-file-input').click());
    ov.querySelector('#imp-file-input').addEventListener('change', (e) => {
      const file = e.target.files?.[0];
      if (!file) return;
      ov.querySelector('#imp-file-name').textContent = file.name;
      const reader = new FileReader();
      reader.onload = (ev) => {
        ov.querySelector('#imp-json-ta').value = String(ev.target?.result || '');
        e.target.value = '';
      };
      reader.readAsText(file);
    });
    ov.querySelector('#imp-submit-btn').addEventListener('click', async (ev) => {
      const btn = ev.currentTarget;
      const statusEl = ov.querySelector('#imp-status');
      const raw = (ov.querySelector('#imp-json-ta').value || '').trim();
      if (!raw) {
        statusEl.className = 'modal-status err';
        statusEl.textContent = '请先选择或粘贴 JSON 配置';
        return;
      }
      let payload;
      try {
        payload = JSON.parse(raw);
      } catch (err) {
        statusEl.className = 'modal-status err';
        statusEl.textContent = `JSON 解析失败: ${err.message}`;
        return;
      }
      btn.disabled = true;
      btn.textContent = '导入中…';
      statusEl.className = 'modal-status';
      statusEl.textContent = '校验并热重载中…';
      try {
        const res = await apiJson('/api/config/import', { method: 'POST', body: payload });
        toast(`导入成功: targets=${res.targetsCount}, secrets=${res.secretsCount}`, 'ok', { duration: 6000 });
        closeImportModal();
        await refreshSnapshot(false);
        mountActiveView();
      } catch (err) {
        statusEl.className = 'modal-status err';
        statusEl.textContent = `导入失败: ${err.message}`;
      } finally {
        btn.disabled = false;
        btn.textContent = '确认导入';
      }
    });
    document.body.appendChild(ov);
    _importOverlay = ov;
  }

  _importTrigger = triggerEl && typeof triggerEl.focus === 'function' ? triggerEl : null;
  _importOverlay.querySelector('#imp-status').textContent = '';
  _importOverlay.querySelector('#imp-json-ta').value = '';
  _importOverlay.querySelector('#imp-file-name').textContent = '或直接在下方粘贴导出 JSON';
  _importOverlay.classList.add('open');
  pushOverlay('import-modal', closeImportModal);
  _importOverlay.querySelector('#imp-pick-file')?.focus();
}

async function triggerReload() {
  if (store.reloading) return;
  store.reloading = true;
  renderChrome();
  try {
    await apiJson('/api/reload', { method: 'POST' });
    toast('配置已热重载', 'ok');
    await refreshSnapshot(false);
    mountActiveView();
  } catch (err) {
    toast(`重载失败: ${err.message}`, 'danger');
  } finally {
    store.reloading = false;
    renderChrome();
  }
}

// ── Shell Rendering ──

const NAV_ITEMS = [
  { id: 'overview', label: '总览', iconName: 'overview' },
  { id: 'routing', label: '路由编排', iconName: 'routing' },
  { id: 'providers', label: '供应商', iconName: 'providers' },
  { id: 'usage', label: '用量分析', iconName: 'usage' },
];

const VIEW_TITLES = {
  overview: 'Gateway Overview',
  routing: 'Routing & Pools (8080 / 8081 / 8099)',
  providers: 'Providers & Credentials',
  usage: 'Usage & Error Analytics',
};

function formatSyncTime() {
  if (!store.lastSyncedAt) return '同步中…';
  const d = new Date(store.lastSyncedAt);
  const pad = (n) => (n < 10 ? '0' : '') + n;
  return `${pad(d.getHours())}:${pad(d.getMinutes())}:${pad(d.getSeconds())}`;
}

function buildShellOnce() {
  const appEl = document.getElementById('app');
  if (!appEl) return;
  appEl.className = 'shell';
  appEl.innerHTML = `
    <aside class="rail" aria-label="主导航">
      <div class="brand">
        <span class="brand-mark">${icon('terminal', 14)}</span>
        <div class="brand-text">
          <div class="brand-title">Gateway Console</div>
          <div class="brand-sub" id="rail-port-meta">:8081 / :8079</div>
        </div>
      </div>
      <nav class="nav-list" id="rail-nav">
        ${NAV_ITEMS.map((item) => `
          <button type="button" class="nav-item" data-nav="${item.id}">
            ${icon(item.iconName, 15)}
            <span>${esc(item.label)}</span>
            <span class="nav-badge" data-nav-badge="${item.id}"></span>
          </button>
        `).join('')}
      </nav>
      <div class="rail-foot">
        <div class="rail-meta" id="rail-lan-meta">LAN —</div>
        <button type="button" class="btn btn-sm" id="btn-export-cfg" style="justify-content:flex-start;">${icon('download', 13)} 导出配置</button>
        <button type="button" class="btn btn-sm" id="btn-import-cfg" style="justify-content:flex-start;">${icon('upload', 13)} 导入配置</button>
      </div>
    </aside>

    <div class="main-wrap">
      <header class="topbar">
        <div class="topbar-left">
          <h1 class="page-title" id="topbar-title">Gateway Overview</h1>
          <span class="sync-pill" id="topbar-sync">
            <span class="dot dot-ok" id="sync-dot"></span>
            <span id="sync-time">同步中…</span>
          </span>
        </div>
        <div class="topbar-actions">
          <button type="button" class="btn btn-sm" id="btn-theme-toggle" aria-label="切换明暗主题"></button>
          <button type="button" class="btn btn-sm" id="btn-reload-cfg">${icon('zap', 13)} 重载</button>
          <button type="button" class="btn btn-primary btn-sm" id="btn-refresh-now">${icon('refresh', 13)} 刷新</button>
        </div>
      </header>

      <nav class="mobile-nav" id="mobile-nav" aria-label="移动端导航">
        ${NAV_ITEMS.map((item) => `
          <button type="button" class="mobile-pill" data-nav="${item.id}">
            ${icon(item.iconName, 14)}
            <span>${esc(item.label)}</span>
          </button>
        `).join('')}
      </nav>

      <main class="content">
        <div id="offline-banner-slot"></div>
        <div id="view-container"></div>
      </main>
    </div>
  `;

  appEl.querySelectorAll('[data-nav]').forEach((btn) => {
    btn.addEventListener('click', () => navigate(btn.getAttribute('data-nav')));
  });
  appEl.querySelector('#btn-theme-toggle')?.addEventListener('click', () => {
    setTheme(store.theme === 'dark' ? 'light' : 'dark');
  });
  appEl.querySelector('#btn-refresh-now')?.addEventListener('click', () => refreshSnapshot(true));
  appEl.querySelector('#btn-reload-cfg')?.addEventListener('click', triggerReload);
  appEl.querySelector('#btn-export-cfg')?.addEventListener('click', exportConfig);
  appEl.querySelector('#btn-import-cfg')?.addEventListener('click', (e) => openImportModal(e.currentTarget));
}

function renderChrome() {
  const titleEl = document.getElementById('topbar-title');
  if (titleEl) titleEl.textContent = VIEW_TITLES[store.activeView] || 'Gateway Console';

  document.querySelectorAll('[data-nav]').forEach((btn) => {
    const active = btn.getAttribute('data-nav') === store.activeView;
    btn.classList.toggle('active', active);
    btn.setAttribute('aria-current', active ? 'page' : 'false');
  });

  const themeBtn = document.getElementById('btn-theme-toggle');
  if (themeBtn) {
    themeBtn.innerHTML = store.theme === 'dark'
      ? `${icon('sun', 14)} 浅色`
      : `${icon('moon', 14)} 深色`;
  }

  const reloadBtn = document.getElementById('btn-reload-cfg');
  if (reloadBtn) reloadBtn.disabled = store.reloading;

  const exportBtn = document.getElementById('btn-export-cfg');
  if (exportBtn) exportBtn.disabled = store.exporting;

  const syncTime = document.getElementById('sync-time');
  const syncDot = document.getElementById('sync-dot');
  if (syncTime) syncTime.textContent = store.offlineError ? '离线降级' : `Synced ${formatSyncTime()}`;
  if (syncDot) syncDot.className = `dot ${store.offlineError ? 'dot-warn' : 'dot-ok'}`;

  if (store.snapshot) {
    const portMeta = document.getElementById('rail-port-meta');
    if (portMeta) {
      portMeta.textContent = `:${store.snapshot.listenPort ?? 8081} / :${store.snapshot.dashboardPort ?? 8079}`;
    }
    const lanMeta = document.getElementById('rail-lan-meta');
    if (lanMeta) lanMeta.textContent = `LAN ${store.snapshot.lanIp || '127.0.0.1'}`;

    const tBadge = document.querySelector('[data-nav-badge="overview"]');
    if (tBadge) {
      const alive = (store.snapshot.targets || []).filter((t) => t.enabled && t.alive).length;
      const enabled = (store.snapshot.targets || []).filter((t) => t.enabled).length;
      tBadge.textContent = `${alive}/${enabled}`;
    }
  }

  const offlineSlot = document.getElementById('offline-banner-slot');
  if (offlineSlot) {
    if (store.offlineError) {
      offlineSlot.innerHTML = `
        <div class="banner banner-warn" role="alert">
          <span class="banner-ico">${icon('alert', 16)}</span>
          <div class="banner-body">
            <div class="banner-title">后端状态同步失败（当前展示最近一次成功快照）</div>
            <div class="muted" style="font-size:12px;">${esc(store.offlineError)}</div>
          </div>
          <button type="button" class="btn btn-sm" id="offline-retry-btn">立即重试</button>
        </div>
      `;
      offlineSlot.querySelector('#offline-retry-btn')?.addEventListener('click', () => refreshSnapshot(true));
    } else {
      offlineSlot.innerHTML = '';
    }
  }
}

function mountActiveView() {
  const container = document.getElementById('view-container');
  if (!container) return;
  if (store.activeView === 'overview') {
    renderOverview(container, {
      snapshot: store.snapshot,
      onInspectTarget: handleInspectTarget,
      onNavigate: navigate,
    });
  } else if (store.activeView === 'routing') {
    routingView.mount(container, store.snapshot);
  } else if (store.activeView === 'providers') {
    providersView.mount(container, store.snapshot);
  } else if (store.activeView === 'usage') {
    usageView.mount(container, store.snapshot);
  }
}

function updateActiveViewSnapshot() {
  const container = document.getElementById('view-container');
  if (!container) return;
  if (store.activeView === 'overview') {
    renderOverview(container, {
      snapshot: store.snapshot,
      onInspectTarget: handleInspectTarget,
      onNavigate: navigate,
    });
  } else if (store.activeView === 'routing') {
    routingView.updateSnapshot(store.snapshot);
  } else if (store.activeView === 'providers') {
    providersView.updateSnapshot(store.snapshot);
  } else if (store.activeView === 'usage') {
    usageView.updateSnapshot(store.snapshot);
  }
}

// ── Global Events & Bootstrap ──

function setupGlobalEvents() {
  window.addEventListener('hashchange', () => {
    const next = parseHash();
    if (next !== store.activeView) {
      store.activeView = next;
      renderChrome();
      mountActiveView();
    }
  });

  document.addEventListener('visibilitychange', () => {
    if (!document.hidden && Date.now() - store.lastSyncedAt > POLL_MS) {
      refreshSnapshot(false);
    }
  });

  document.addEventListener('keydown', (e) => {
    if (e.key !== 'Escape') return;
    if (_overlayStack.length > 0) {
      e.preventDefault();
      const top = _overlayStack[_overlayStack.length - 1];
      top.closeFn();
      return;
    }
    if (isDrawerOpen()) {
      e.preventDefault();
      closeDrawer();
      if (store.activeView === 'overview') updateActiveViewSnapshot();
    }
  });
}

function boot() {
  initDrawer({
    onOpenCatalog: (label, trig) => openCatalogEditor(label, trig, () => refreshSnapshot(true)),
    onOpenCred: (label, trig) => {
      const t = (store.snapshot?.targets || []).find((x) => x.label === label);
      openCredentialModal(label, {
        triggerEl: trig,
        secretRef: t?.secretRef || '',
        onSaved: async (savedLbl, force) => {
          if (force) providersView.refreshCrackStatus(savedLbl, true);
          await refreshSnapshot(false);
        },
      });
    },
    onRefresh: () => refreshSnapshot(true),
  });

  buildShellOnce();
  renderChrome();
  mountActiveView();
  setupGlobalEvents();
  refreshSnapshot(false).then(() => {
    if (store.activeView === 'routing') {
      routingView.updateSnapshot(store.snapshot);
    }
  });
  startPolling();
}

boot();
