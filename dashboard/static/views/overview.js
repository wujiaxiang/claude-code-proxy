import { icon } from '../icons.js';
import { esc } from '../app.js';
import { getDrawerLabel } from '../components/drawer.js';

function statusMeta(t) {
  if (t.checkinOnly) return { dot: 'dot-warn', badgeCls: 'badge-warn', badgeText: '仅签到/额度' };
  if (!t.enabled) return { dot: 'dot-muted', badgeCls: '', badgeText: '已禁用' };
  if (t.alive) return { dot: 'dot-ok', badgeCls: 'badge-ok', badgeText: '在线' };
  return { dot: 'dot-danger', badgeCls: 'badge-danger', badgeText: '离线' };
}

function secondBadge(t) {
  if (t.handler === 'aggregator') return { cls: 'badge-accent', text: '聚合网关' };
  if (t.handler === 'anthropic') return { cls: 'badge-accent', text: '翻译入口' };
  if (t.handler === 'systemone') return { cls: 'badge-accent', text: '决策路由' };
  return t.isFree ? { cls: '', text: '免费' } : { cls: 'badge-warn', text: '收费' };
}

export function renderOverview(container, { snapshot, onInspectTarget, onNavigate }) {
  if (!snapshot) {
    container.innerHTML = `
      <div class="kpi-grid">
        ${Array.from({ length: 4 }).map(() => '<div class="kpi-tile"><div class="skel"></div><div class="skel skel-lg"></div></div>').join('')}
      </div>
      <div class="card-grid">
        ${Array.from({ length: 6 }).map(() => '<div class="card"><div class="skel"></div><div class="skel skel-lg"></div></div>').join('')}
      </div>
    `;
    return;
  }

  const targets = snapshot.targets || [];
  const enabledTargets = targets.filter((t) => t.enabled);
  const aliveTargets = enabledTargets.filter((t) => t.alive);
  const totalReqs = Number(snapshot.totalRequests || 0);
  const totalOk = Number(snapshot.totalOk || 0);
  const totalErr = Number(snapshot.totalErr || 0);
  const total429 = Number(snapshot.total429 || 0);
  const successRate = totalReqs > 0 ? ((totalOk / totalReqs) * 100).toFixed(1) : '100.0';

  const breakers = snapshot.aggregateStatus?.breakers || {};
  const trippedCount = Object.values(breakers).filter((b) => b?.state === 'tripped').length;
  const probingCount = Object.values(breakers).filter((b) => b?.state === 'probing').length;

  const dangling = snapshot.dangling || [];
  const selectedLabel = getDrawerLabel();

  container.innerHTML = `
    <div class="kpi-grid">
      <div class="kpi-tile">
        <span class="kpi-label">活跃端口</span>
        <span class="kpi-value">${aliveTargets.length}<span class="muted" style="font-size:15px;"> / ${enabledTargets.length}</span></span>
        <span class="kpi-sub">总定义 ${targets.length} 个 target</span>
      </div>
      <div class="kpi-tile">
        <span class="kpi-label">累计请求</span>
        <span class="kpi-value">${totalReqs.toLocaleString()}</span>
        <span class="kpi-sub">正常 ${totalOk.toLocaleString()} · 429 ${total429.toLocaleString()}</span>
      </div>
      <div class="kpi-tile">
        <span class="kpi-label">成功率</span>
        <span class="kpi-value">${successRate}%</span>
        <span class="kpi-sub">${totalErr > 0 ? `<span class="text-danger">${totalErr} 错误</span>` : '零错误'}</span>
      </div>
      <div class="kpi-tile">
        <span class="kpi-label">8080 熔断 / 错误</span>
        <span class="kpi-value ${trippedCount > 0 ? 'text-danger' : (probingCount > 0 ? 'text-warn' : '')}">${trippedCount}</span>
        <span class="kpi-sub">探测中 ${probingCount} · 代理错误 ${totalErr}</span>
      </div>
    </div>

    ${dangling.length > 0 ? `
      <div class="banner banner-warn" role="status">
        <span class="banner-ico">${icon('alert', 16)}</span>
        <div class="banner-body">
          <div class="banner-title">配置存在 ${dangling.length} 处悬空引用</div>
          <ul class="banner-list">
            ${dangling.map((d) => `<li><code>${esc(d.path || '')}</code>${esc(d.msg || '')}</li>`).join('')}
          </ul>
        </div>
        <button type="button" class="btn btn-sm" id="ov-fix-routing">前往路由修正</button>
      </div>
    ` : ''}

    <div class="section">
      <div class="section-head">
        <h2 class="section-title">网关端口健康与流量矩阵 (${targets.length})</h2>
        <span class="muted" style="font-size:12px;">点击任意卡片打开右侧检查器</span>
      </div>
      <div class="card-grid">
        ${targets.map((t) => {
          const st = statusMeta(t);
          const b2 = secondBadge(t);
          const s = t.stats || {};
          const reqs = Number(s.totalRequests || 0);
          const err = Number(s.passthroughError || 0);
          const rate = reqs > 0 ? `${s.successRate ?? 100}%` : '—';
          const isSelected = selectedLabel === t.label;
          const hostTxt = t.targetHost
            ? `${t.targetHost}${t.routePrefix || ''}`
            : (t.handler === 'aggregator' ? 'virtualModels pool' : (t.handler === 'systemone' ? 'decisionRoutes' : 'local entry'));

          return `
            <div class="card card-clickable ${isSelected ? 'card-selected' : ''}" role="button" tabindex="0" data-inspect-label="${esc(t.label)}" aria-label="检查 ${esc(t.label)}">
              <div class="card-head">
                <div class="card-title-row">
                  <span class="dot ${st.dot}"></span>
                  <span class="card-name">${esc(t.label)}</span>
                  ${t.listenPort ? `<span class="card-port">:${esc(t.listenPort)}</span>` : ''}
                </div>
                <div class="card-badges">
                  <span class="badge ${st.badgeCls}">${esc(st.badgeText)}</span>
                  <span class="badge ${b2.cls}">${esc(b2.text)}</span>
                </div>
              </div>
              <div class="card-meta">
                <span class="card-host" title="${esc(hostTxt)}">${esc(hostTxt)}</span>
                <span class="mono muted" style="font-size:11.5px;flex-shrink:0;">${esc(t.enabledModelCount ?? 0)} 模型</span>
              </div>
              <div class="card-metrics">
                <div class="metric-cell">
                  <span class="metric-k">请求</span>
                  <span class="metric-v">${reqs.toLocaleString()}</span>
                </div>
                <div class="metric-cell">
                  <span class="metric-k">成功率</span>
                  <span class="metric-v">${esc(rate)}</span>
                </div>
                <div class="metric-cell">
                  <span class="metric-k">错误</span>
                  <span class="metric-v ${err > 0 ? 'text-danger' : 'muted'}">${err}</span>
                </div>
              </div>
            </div>
          `;
        }).join('')}
      </div>
    </div>
  `;

  container.querySelector('#ov-fix-routing')?.addEventListener('click', () => {
    if (onNavigate) onNavigate('routing');
  });

  container.querySelectorAll('[data-inspect-label]').forEach((card) => {
    const activate = () => {
      const lbl = card.getAttribute('data-inspect-label');
      const target = targets.find((x) => x.label === lbl);
      if (target && onInspectTarget) onInspectTarget(target, card);
    };
    card.addEventListener('click', activate);
    card.addEventListener('keydown', (e) => {
      if (e.key === 'Enter' || e.key === ' ') {
        e.preventDefault();
        activate();
      }
    });
  });
}
