import { icon } from '../icons.js';
import { esc, toast, apiJson } from '../app.js';

let _drawerEl = null;
let _triggerEl = null;
let _currentLabel = null;
let _handlers = {};

export function initDrawer(handlers = {}) {
  _handlers = handlers;
  if (_drawerEl) return _drawerEl;
  const el = document.createElement('aside');
  el.id = 'inspector-drawer';
  el.className = 'drawer';
  el.setAttribute('role', 'complementary');
  el.setAttribute('aria-label', '端口详情检查器');
  el.setAttribute('aria-hidden', 'true');
  document.body.appendChild(el);
  _drawerEl = el;
  return el;
}

export function isDrawerOpen() {
  return Boolean(_drawerEl && _drawerEl.classList.contains('open'));
}

export function getDrawerLabel() {
  return _currentLabel;
}

export function openDrawer(target, snapshot, triggerEl = null) {
  const el = initDrawer(_handlers);
  if (!el.classList.contains('open')) {
    _triggerEl = triggerEl && typeof triggerEl.focus === 'function'
      ? triggerEl
      : (document.activeElement && document.activeElement !== document.body ? document.activeElement : null);
  }
  _currentLabel = target.label;
  renderDrawer(target, snapshot);
  el.classList.add('open');
  el.setAttribute('aria-hidden', 'false');
  document.body.classList.add('drawer-open');
  const closeBtn = el.querySelector('[data-drawer-close]');
  if (closeBtn) closeBtn.focus();
}

export function closeDrawer() {
  if (!_drawerEl || !_drawerEl.classList.contains('open')) return;
  _drawerEl.classList.remove('open');
  _drawerEl.setAttribute('aria-hidden', 'true');
  document.body.classList.remove('drawer-open');
  _currentLabel = null;
  const trig = _triggerEl;
  _triggerEl = null;
  if (trig && typeof trig.focus === 'function' && document.contains(trig)) {
    try { trig.focus(); } catch (_e) {}
  }
}

export function syncDrawerSnapshot(snapshot) {
  if (!isDrawerOpen() || !_currentLabel || !snapshot) return;
  const target = (snapshot.targets || []).find((t) => t.label === _currentLabel);
  if (target) renderDrawer(target, snapshot);
}

function targetStatusMeta(t) {
  if (t.checkinOnly) return { dot: 'dot-warn', badge: 'badge-warn', text: '仅签到/额度' };
  if (!t.enabled) return { dot: 'dot-muted', badge: '', text: '已禁用' };
  if (t.alive) return { dot: 'dot-ok', badge: 'badge-ok', text: '在线' };
  return { dot: 'dot-danger', badge: 'badge-danger', text: '离线' };
}

function clientEndpoint(t, lanIp) {
  const host = lanIp || '127.0.0.1';
  const port = t.listenPort;
  if (!port) return '—';
  if (t.handler === 'anthropic') return `http://${host}:${port}`;
  if (t.handler === 'systemone') return `http://${host}:${port}/v1/systemone`;
  const prefix = t.routePrefix && t.category !== 'crack' ? t.routePrefix : '/v1';
  return `http://${host}:${port}${prefix}`;
}

function upstreamEndpoint(t) {
  if (!t.targetHost) {
    if (t.handler === 'aggregator') return '本地聚合池 (targets.json)';
    if (t.handler === 'anthropic') return 'Anthropic 翻译入口';
    if (t.handler === 'systemone') return '决策路由 (decisionRoutes)';
    return '—';
  }
  const proto = t.targetProtocol || 'https';
  const port = t.targetPort ? `:${t.targetPort}` : '';
  const prefix = t.routePrefix || '';
  return `${proto}://${t.targetHost}${port}${prefix}`;
}

function renderDrawer(t, snapshot) {
  const el = _drawerEl;
  if (!el) return;
  const st = targetStatusMeta(t);
  const stats = t.stats || {};
  const lanIp = (snapshot && snapshot.lanIp) || '127.0.0.1';
  const endpoint = clientEndpoint(t, lanIp);
  const upstream = upstreamEndpoint(t);
  const enabledModels = (t.models || []).filter((m) => m.enabled !== false);
  const shownModels = enabledModels.slice(0, 40);
  const hasSecretMgmt = !['anthropic', 'aggregator', 'systemone'].includes(t.handler);
  const canEditCatalog = !['anthropic', 'aggregator', 'systemone'].includes(t.handler);

  el.innerHTML = `
    <div class="drawer-head">
      <div class="card-title-row">
        <span class="dot ${st.dot}"></span>
        <h2 class="drawer-title">${esc(t.label)}</h2>
        ${t.listenPort ? `<span class="card-port">:${esc(t.listenPort)}</span>` : ''}
      </div>
      <button type="button" class="btn btn-icon btn-sm" data-drawer-close aria-label="关闭检查器">
        ${icon('x', 15)}
      </button>
    </div>
    <div class="drawer-body">
      <div class="card-badges">
        <span class="badge ${st.badge}">${esc(st.text)}</span>
        <span class="badge">${esc(t.category)} · ${esc(t.handler)}</span>
      </div>

      <div class="quota-box">
        <div class="quota-row">
          <span class="kv-k">接入地址</span>
          <button type="button" class="btn btn-sm" data-copy-url="${esc(endpoint)}">
            ${icon('copy', 13)} 复制
          </button>
        </div>
        <div class="mono" style="font-size:12px;overflow-wrap:anywhere;">${esc(endpoint)}</div>
      </div>

      <div class="kv-list">
        <span class="kv-k">上游地址</span>
        <span class="kv-v">${esc(upstream)}</span>
        <span class="kv-k">运行时长</span>
        <span class="kv-v">${esc(t.uptime || '—')}</span>
        <span class="kv-k">凭据状态</span>
        <span class="kv-v">${hasSecretMgmt ? (t.secretSet ? '<span class="text-ok">已配置</span>' : '<span class="text-warn">未配置</span>') : '无需凭据'}</span>
        <span class="kv-k">已启用模型</span>
        <span class="kv-v">${esc(t.enabledModelCount ?? enabledModels.length)} / ${esc(t.modelCount ?? (t.models || []).length)}</span>
      </div>

      <div class="card-metrics" style="border:1px solid var(--border);border-radius:var(--radius-md);padding:10px 12px;">
        <div class="metric-cell">
          <span class="metric-k">总请求</span>
          <span class="metric-v">${esc(stats.totalRequests ?? 0)}</span>
        </div>
        <div class="metric-cell">
          <span class="metric-k">成功率</span>
          <span class="metric-v">${esc(stats.successRate ?? 100)}%</span>
        </div>
        <div class="metric-cell">
          <span class="metric-k">错误 / 429</span>
          <span class="metric-v">${esc(stats.passthroughError ?? 0)} / ${esc(stats.translated429 ?? 0)}</span>
        </div>
      </div>

      <div>
        <div class="section-head" style="margin-bottom:8px;">
          <h3 class="section-title">活跃模型 (${enabledModels.length})</h3>
        </div>
        ${shownModels.length === 0
          ? '<div class="muted" style="font-size:12px;">暂无已启用模型</div>'
          : `<div class="table-wrap"><table class="table">
              <thead><tr><th>模型 ID</th><th style="text-align:right;">请求</th><th style="text-align:right;">错误</th></tr></thead>
              <tbody>
                ${shownModels.map((m) => `
                  <tr>
                    <td class="mono" style="font-size:11.5px;overflow-wrap:anywhere;">${esc(m.id)}</td>
                    <td class="num" style="text-align:right;">${esc(m.requests ?? 0)}</td>
                    <td class="num ${(m.err || 0) > 0 ? 'text-danger' : 'muted'}" style="text-align:right;">${esc(m.err ?? 0)}</td>
                  </tr>
                `).join('')}
              </tbody>
            </table></div>
            ${enabledModels.length > shownModels.length ? `<div class="muted" style="font-size:11.5px;margin-top:6px;">仅显示前 ${shownModels.length} 项，点击下方「编辑模型目录」查看全部。</div>` : ''}`
        }
      </div>
    </div>
    <div class="drawer-foot">
      ${canEditCatalog ? `<button type="button" class="btn btn-primary btn-sm" data-drawer-catalog="${esc(t.label)}">${icon('sliders', 13)} 编辑模型目录</button>` : ''}
      ${hasSecretMgmt ? `<button type="button" class="btn btn-sm" data-drawer-cred="${esc(t.label)}">${icon('key', 13)} 凭据</button>` : ''}
      ${t.canPrune ? `<button type="button" class="btn btn-sm" data-drawer-prune="${esc(t.label)}">${icon('prune', 13)} 清理过期模型</button>` : ''}
    </div>
  `;

  el.querySelector('[data-drawer-close]')?.addEventListener('click', closeDrawer);
  el.querySelector('[data-copy-url]')?.addEventListener('click', async (ev) => {
    const val = ev.currentTarget.getAttribute('data-copy-url') || '';
    try {
      await navigator.clipboard.writeText(val);
      toast('已复制接入地址', 'ok');
    } catch (_e) {
      toast('复制失败，请手动复制', 'warn');
    }
  });
  el.querySelector('[data-drawer-catalog]')?.addEventListener('click', (ev) => {
    const lbl = ev.currentTarget.getAttribute('data-drawer-catalog');
    if (_handlers.onOpenCatalog) _handlers.onOpenCatalog(lbl, ev.currentTarget);
  });
  el.querySelector('[data-drawer-cred]')?.addEventListener('click', (ev) => {
    const lbl = ev.currentTarget.getAttribute('data-drawer-cred');
    if (_handlers.onOpenCred) _handlers.onOpenCred(lbl, ev.currentTarget);
  });
  el.querySelector('[data-drawer-prune]')?.addEventListener('click', async (ev) => {
    const btn = ev.currentTarget;
    const lbl = btn.getAttribute('data-drawer-prune');
    btn.disabled = true;
    try {
      const r = await apiJson(`/api/targets/${encodeURIComponent(lbl)}/prune-models`, { method: 'POST' });
      const removed = r.removed || [];
      if (removed.length > 0) {
        toast(`已清理 ${removed.length} 个过期模型: ${removed.slice(0, 4).join(', ')}`, 'ok');
      } else {
        toast(`无过期模型（共 ${r.keptCount ?? 0} 个与上游一致）`, 'ok');
      }
      if (_handlers.onRefresh) await _handlers.onRefresh();
    } catch (err) {
      toast(`清理失败: ${err.message}`, 'danger');
    } finally {
      btn.disabled = false;
    }
  });
}
