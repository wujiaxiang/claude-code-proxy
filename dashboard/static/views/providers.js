import { icon } from '../icons.js';
import { esc, toast, apiJson } from '../app.js';

export function createProvidersView({ onOpenCatalog, onOpenCred, onOpenCbAcp, onInspectTarget, onRefresh }) {
  // Cached async statuses across renders (loaded once, updated via explicit refresh)
  const _crackCache = new Map(); // label -> { loading, data, error, fetchedAt, isRefresh }
  let _minimaxState = { loading: false, data: null, error: '', loaded: false };
  let _checkinCollapsed = false; // expanded by default
  let _container = null;
  let _snapshot = null;

  function fetchCrackStatus(label, forceRefresh = false) {
    const prev = _crackCache.get(label);
    if (!forceRefresh && prev && (prev.loading || prev.data || prev.error)) return;

    _crackCache.set(label, {
      loading: true,
      data: prev?.data || null,
      error: '',
      fetchedAt: prev?.fetchedAt || 0,
      isRefresh: forceRefresh,
    });
    updateCrackBox(label);

    apiJson(`/api/crack/${encodeURIComponent(label)}/status?refresh=${forceRefresh ? '1' : '0'}`)
      .then((data) => {
        _crackCache.set(label, {
          loading: false,
          data,
          error: '',
          fetchedAt: Date.now(),
          isRefresh: forceRefresh,
        });
      })
      .catch((err) => {
        _crackCache.set(label, {
          loading: false,
          data: prev?.data || null,
          error: err.message || String(err),
          fetchedAt: prev?.fetchedAt || 0,
          isRefresh: forceRefresh,
        });
      })
      .finally(() => {
        updateCrackBox(label);
      });
  }

  function updateCrackBox(label) {
    if (!_container) return;
    const box = _container.querySelector(`[data-crack-box="${CSS.escape(label)}"]`);
    if (box) box.innerHTML = renderCrackBoxBody(label);
    const badge = _container.querySelector(`[data-crack-stale="${CSS.escape(label)}"]`);
    const entry = _crackCache.get(label);
    if (badge) {
      const isStale = Boolean(entry?.fetchedAt && !entry.isRefresh && (Date.now() - entry.fetchedAt > 30000));
      badge.style.display = isStale ? 'inline-flex' : 'none';
    }
    const refBtn = _container.querySelector(`[data-crack-refresh="${CSS.escape(label)}"]`);
    if (refBtn) refBtn.disabled = Boolean(entry?.loading);
  }

  function renderAccountBlock(acct, label) {
    const caps = acct.capabilities || {};
    const accountName = acct.account || '—';
    const slotTxt = acct.slot ? ` #${acct.slot}` : '';
    const title = `${acct.displayName || label} · ${accountName}${slotTxt}`;
    const rows = [];

    if (caps.hasCheckin && acct.checkin) {
      const c = acct.checkin;
      const ci = c.checkedIn
        ? `<span class="text-ok">已签到${c.credits ? ` (+${esc(c.credits)})` : ''}</span>`
        : '<span class="text-warn">未签到</span>';
      rows.push(`<div class="quota-row"><span class="muted">今日签到</span><span>${ci}</span></div>`);
    }
    if (acct.refresh?.tokenExpireAt) {
      rows.push(`<div class="quota-row"><span class="muted">Token 到期</span><span class="mono">${esc(acct.refresh.tokenExpireAt.replace('T', ' ').slice(0, 16))}</span></div>`);
    }
    if (caps.hasCheckin || caps.hasRefresh) {
      const last = acct.lastDailyRun ? acct.lastDailyRun.replace('T', ' ').slice(0, 16) : '';
      rows.push(`<div class="quota-row"><span class="muted">定时刷新</span><span class="mono">${last ? esc(last) : '<span class="muted">尚未运行</span>'}</span></div>`);
    }
    for (const q of acct.quota || []) {
      if (q.error) {
        rows.push(`<div class="text-danger">${esc(q.error)}</div>`);
      } else {
        const limit = q.limit === undefined || q.limit === null ? '∞' : q.limit;
        const exp = q.expireAt ? ` · ${q.expireAt.replace('T', ' ').slice(0, 10)}` : '';
        rows.push(`<div class="quota-row"><span class="muted">${esc(q.name || '额度')}</span><span class="mono">${esc(q.used)} / ${esc(limit)}<span class="muted">${esc(exp)}</span></span></div>`);
      }
    }
    return `
      <div style="display:flex;flex-direction:column;gap:4px;">
        <div style="font-weight:600;color:var(--text-primary);">${esc(title)}</div>
        ${rows.join('')}
      </div>
    `;
  }

  function renderCrackBoxBody(label) {
    const entry = _crackCache.get(label);
    if (!entry || (entry.loading && !entry.data)) {
      return '<div class="skel"></div><div class="skel"></div>';
    }
    if (entry.error && !entry.data) {
      return `<div class="text-danger">查询失败: ${esc(entry.error)}</div>`;
    }
    const r = entry.data;
    if (!r) return '<div class="muted">暂无状态</div>';
    if (!r.supported) return `<div class="muted">${esc(r.message || '由外部容器/同步器维护凭据')}</div>`;
    if (!r.configured) return `<div class="text-warn">${esc(r.message || '凭据未配置')}</div>`;
    if (r.error) return `<div class="text-danger">状态异常: ${esc(r.error)}</div>`;

    if (Array.isArray(r.accounts) && r.accounts.length > 0) {
      return r.accounts.map((a) => (
        a.error
          ? `<div class="text-danger">账号 #${esc(a.slot)} 异常: ${esc(a.error)}</div>`
          : renderAccountBlock(a, label)
      )).join('<div style="border-top:1px solid var(--border);margin:4px 0;"></div>');
    }
    return renderAccountBlock(r, label);
  }

  async function fetchMiniMaxQuota() {
    if (_minimaxState.loading) return;
    _minimaxState = { ..._minimaxState, loading: true, error: '' };
    updateMiniMaxBox();
    try {
      const data = await apiJson('/api/targets/minimax-tokenplan/quota');
      _minimaxState = { loading: false, data, error: '', loaded: true };
    } catch (err) {
      _minimaxState = { loading: false, data: _minimaxState.data, error: err.message || String(err), loaded: true };
    } finally {
      updateMiniMaxBox();
    }
  }

  function updateMiniMaxBox() {
    if (!_container) return;
    const box = _container.querySelector('#minimax-quota-box');
    if (box) box.innerHTML = renderMiniMaxBody();
    const btn = _container.querySelector('#minimax-quota-btn');
    if (btn) {
      btn.disabled = _minimaxState.loading;
      btn.textContent = _minimaxState.loading ? '查询中…' : (_minimaxState.loaded ? '刷新额度' : '查询额度');
    }
  }

  function fmtReset(resetAt, resetInMs) {
    let ts = Number(resetAt);
    if (!Number.isFinite(ts) || ts <= 0) {
      const rem = Number(resetInMs);
      if (Number.isFinite(rem) && rem > 0) ts = Date.now() + rem;
    }
    if (!Number.isFinite(ts) || ts <= 0) return '时间未知';
    if (ts < 1e12) ts *= 1000;
    const d = new Date(ts);
    const pad = (n) => (n < 10 ? '0' : '') + n;
    return `${d.getMonth() + 1}-${pad(d.getDate())} ${pad(d.getHours())}:${pad(d.getMinutes())}`;
  }

  function renderMiniMaxWindow(title, w) {
    const unlimited = w?.unlimited === true;
    const rem = Number(w?.remainingPercent);
    const hasRem = w?.remainingPercent !== null && w?.remainingPercent !== undefined && Number.isFinite(rem);
    const valTxt = unlimited ? '不限量' : (hasRem ? `剩余 ${rem.toFixed(1).replace(/\.0$/, '')}%` : '暂无数据');
    const barW = hasRem ? Math.max(0, Math.min(100, rem)) : 0;
    const metaParts = [];
    if (hasRem && Number(w?.boost) > 1) metaParts.push(`${Number(w.boost)}× 加成`);
    if (w?.total !== null && w?.total !== undefined) metaParts.push(`已用 ${w.used ?? 0}/${w.total}`);
    if (!unlimited) metaParts.push(`重置 ${fmtReset(w?.resetAt, w?.resetInMs)}`);

    return `
      <div style="display:flex;flex-direction:column;gap:3px;">
        <div class="quota-row">
          <span class="muted">${esc(title)}</span>
          <span class="mono">${esc(valTxt)}</span>
        </div>
        ${unlimited ? '' : `<div class="progress-track"><div class="progress-fill" style="width:${barW}%"></div></div>`}
        ${metaParts.length ? `<div class="muted mono" style="font-size:11px;">${esc(metaParts.join(' · '))}</div>` : ''}
      </div>
    `;
  }

  function renderMiniMaxBody() {
    if (_minimaxState.loading && !_minimaxState.data) {
      return '<div class="skel"></div><div class="skel"></div>';
    }
    if (_minimaxState.error) {
      return `<div class="text-danger">额度查询失败: ${esc(_minimaxState.error)}</div>`;
    }
    if (!_minimaxState.loaded) {
      return '<div class="muted">点击右上角「查询额度」拉取 5 小时 / 周窗口配额。</div>';
    }
    const models = _minimaxState.data?.models || [];
    if (!models.length) return '<div class="muted">暂无套餐额度数据</div>';
    return models.map((m) => `
      <div style="display:flex;flex-direction:column;gap:6px;">
        <div style="font-weight:600;color:var(--text-primary);">${esc(m.name || '未知模型')}</div>
        ${m.notInPlan
          ? '<div class="muted">此模型不在当前套餐内</div>'
          : `${String(m.name || '').toLowerCase() !== 'video' ? renderMiniMaxWindow('5 小时窗口', m.interval) : ''}
             ${renderMiniMaxWindow('周额度窗口', m.weekly)}`}
      </div>
    `).join('<div style="border-top:1px solid var(--border);margin:6px 0;"></div>');
  }

  function renderCrackCard(t, isCheckinOnly) {
    const stDot = isCheckinOnly ? 'dot-warn' : (t.alive ? 'dot-ok' : 'dot-danger');
    const recrackAvailable = t.crackEnv ? t.crackEnv.available !== false : Boolean(t.crackTool);
    const recrackTitle = t.crackEnv?.reason || '触发重新提取凭据';
    const entry = _crackCache.get(t.label);
    const isStale = Boolean(entry?.fetchedAt && !entry.isRefresh);

    return `
      <div class="card">
        <div class="card-head">
          <div class="card-title-row">
            <span class="dot ${stDot}"></span>
            <span class="card-name">${esc(t.label)}</span>
            ${t.listenPort ? `<span class="card-port">:${esc(t.listenPort)}</span>` : ''}
          </div>
          <div class="card-badges">
            ${isCheckinOnly
              ? '<span class="badge badge-warn">仅签到/额度</span>'
              : `<span class="badge ${t.alive ? 'badge-ok' : 'badge-danger'}">${t.alive ? '在线' : '离线'}</span>`}
            <span class="badge" data-crack-stale="${esc(t.label)}" style="display:${isStale ? 'inline-flex' : 'none'};">Cached</span>
          </div>
        </div>

        <div class="card-meta">
          <span class="card-host">${esc(t.targetHost || '—')}</span>
          <span class="mono ${t.secretSet ? 'text-ok' : 'text-warn'}" style="font-size:11.5px;">${t.secretSet ? '凭据已配置' : '未配置凭据'}</span>
        </div>

        <div class="quota-box">
          <div class="quota-row" style="margin-bottom:2px;">
            <span class="muted" style="font-weight:600;">账号与额度状态</span>
            <button type="button" class="btn btn-sm" data-crack-refresh="${esc(t.label)}" ${entry?.loading ? 'disabled' : ''}>
              ${icon('refresh', 12)} 刷新
            </button>
          </div>
          <div data-crack-box="${esc(t.label)}">${renderCrackBoxBody(t.label)}</div>
        </div>

        <div class="card-actions">
          <button type="button" class="btn btn-sm" data-prov-cred="${esc(t.label)}" data-secret-ref="${esc(t.secretRef || '')}">
            ${icon('key', 13)} 凭据
          </button>
          ${!isCheckinOnly ? `
            <button type="button" class="btn btn-sm" data-prov-catalog="${esc(t.label)}">
              ${icon('sliders', 13)} 模型目录 (${esc(t.enabledModelCount ?? 0)})
            </button>
          ` : ''}
          ${t.canPrune ? `
            <button type="button" class="btn btn-sm" data-prov-prune="${esc(t.label)}">
              ${icon('prune', 13)} 清理过期
            </button>
          ` : ''}
          ${t.crackTool ? `
            <button type="button" class="btn btn-sm" data-prov-recrack="${esc(t.label)}" ${recrackAvailable ? '' : 'disabled'} title="${esc(recrackTitle)}">
              ${icon('zap', 13)} 重提取
            </button>
          ` : ''}
          ${t.label === 'codebuddy' ? `
            <button type="button" class="btn btn-primary btn-sm" id="prov-cbacp-btn">
              ${icon('cpu', 13)} CB 模型档位
            </button>
          ` : ''}
          <button type="button" class="btn btn-sm" data-prov-inspect="${esc(t.label)}">详情</button>
        </div>
      </div>
    `;
  }

  function renderDirectCard(t) {
    const isMiniMax = t.label === 'minimax-tokenplan';
    const stDot = !t.enabled ? 'dot-muted' : (t.alive ? 'dot-ok' : 'dot-danger');
    return `
      <div class="card">
        <div class="card-head">
          <div class="card-title-row">
            <span class="dot ${stDot}"></span>
            <span class="card-name">${esc(t.label)}</span>
            ${t.listenPort ? `<span class="card-port">:${esc(t.listenPort)}</span>` : ''}
          </div>
          <div class="card-badges">
            <span class="badge ${t.alive ? 'badge-ok' : 'badge-danger'}">${t.alive ? '在线' : '离线'}</span>
            <span class="badge ${t.isFree ? '' : 'badge-warn'}">${t.isFree ? '免费' : '付费'}</span>
          </div>
        </div>
        <div class="card-meta">
          <span class="card-host">${esc(t.targetHost || '—')}${esc(t.routePrefix || '')}</span>
          <span class="mono ${t.secretSet ? 'text-ok' : 'muted'}" style="font-size:11.5px;">${t.secretSet ? 'Key 已配置' : '透传 / 未配 Key'}</span>
        </div>

        ${isMiniMax ? `
          <div class="quota-box">
            <div class="quota-row">
              <span class="muted" style="font-weight:600;">MiniMax Token Plan 套餐额度</span>
              <button type="button" class="btn btn-sm" id="minimax-quota-btn" ${_minimaxState.loading ? 'disabled' : ''}>
                ${_minimaxState.loading ? '查询中…' : (_minimaxState.loaded ? '刷新额度' : '查询额度')}
              </button>
            </div>
            <div id="minimax-quota-box">${renderMiniMaxBody()}</div>
          </div>
        ` : ''}

        <div class="card-actions">
          <button type="button" class="btn btn-sm" data-prov-catalog="${esc(t.label)}">
            ${icon('sliders', 13)} 模型目录 (${esc(t.enabledModelCount ?? 0)}/${esc(t.modelCount ?? 0)})
          </button>
          <button type="button" class="btn btn-sm" data-prov-cred="${esc(t.label)}" data-secret-ref="${esc(t.secretRef || '')}">
            ${icon('key', 13)} 凭据
          </button>
          <button type="button" class="btn btn-sm" data-prov-inspect="${esc(t.label)}">详情</button>
        </div>
      </div>
    `;
  }

  function render() {
    if (!_container) return;
    if (!_snapshot) {
      _container.innerHTML = '<div class="card-grid-2"><div class="card"><div class="skel skel-lg"></div></div><div class="card"><div class="skel skel-lg"></div></div></div>';
      return;
    }

    const targets = _snapshot.targets || [];
    const activeCrack = targets.filter((t) => t.category === 'crack' && !t.checkinOnly);
    const checkinOnly = targets.filter((t) => t.checkinOnly);
    const subsAndDirect = targets.filter(
      (t) => !t.checkinOnly && t.category !== 'crack' && !['anthropic', 'aggregator', 'systemone'].includes(t.handler)
    );

    _container.innerHTML = `
      <div class="section">
        <div class="section-head">
          <h2 class="section-title">活跃破解网关 (${activeCrack.length})</h2>
        </div>
        <div class="card-grid-2">
          ${activeCrack.map((t) => renderCrackCard(t, false)).join('')}
        </div>
      </div>

      ${checkinOnly.length > 0 ? `
        <div class="section">
          <div class="section-head">
            <button type="button" class="btn btn-sm" id="prov-toggle-checkin" aria-expanded="${!_checkinCollapsed}">
              ${icon(_checkinCollapsed ? 'chevronRight' : 'chevronDown', 14)}
              <span>仅签到 / 额度维护 (${checkinOnly.length})</span>
              <span class="badge badge-warn">仅签到/额度</span>
            </button>
          </div>
          ${_checkinCollapsed ? '' : `
            <div class="card-grid-2">
              ${checkinOnly.map((t) => renderCrackCard(t, true)).join('')}
            </div>
          `}
        </div>
      ` : ''}

      <div class="section">
        <div class="section-head">
          <h2 class="section-title">订阅套餐与免费 / 付费直连 (${subsAndDirect.length})</h2>
        </div>
        <div class="card-grid">
          ${subsAndDirect.map(renderDirectCard).join('')}
        </div>
      </div>
    `;

    bindEvents(targets);

    // Kick off non-blocking initial crack status load once per card
    for (const t of [...activeCrack, ...checkinOnly]) {
      fetchCrackStatus(t.label, false);
    }
  }

  function bindEvents(targets) {
    _container.querySelector('#prov-toggle-checkin')?.addEventListener('click', () => {
      _checkinCollapsed = !_checkinCollapsed;
      render();
    });

    _container.querySelector('#prov-cbacp-btn')?.addEventListener('click', (e) => {
      if (onOpenCbAcp) onOpenCbAcp(e.currentTarget);
    });

    _container.querySelector('#minimax-quota-btn')?.addEventListener('click', fetchMiniMaxQuota);

    _container.querySelectorAll('[data-crack-refresh]').forEach((btn) => {
      btn.addEventListener('click', () => {
        fetchCrackStatus(btn.getAttribute('data-crack-refresh'), true);
      });
    });

    _container.querySelectorAll('[data-prov-catalog]').forEach((btn) => {
      btn.addEventListener('click', () => {
        if (onOpenCatalog) onOpenCatalog(btn.getAttribute('data-prov-catalog'), btn);
      });
    });

    _container.querySelectorAll('[data-prov-cred]').forEach((btn) => {
      btn.addEventListener('click', () => {
        const lbl = btn.getAttribute('data-prov-cred');
        const ref = btn.getAttribute('data-secret-ref') || '';
        if (onOpenCred) {
          onOpenCred(lbl, btn, ref, async (savedLbl, forceStatusRefresh) => {
            if (forceStatusRefresh && _crackCache.has(savedLbl)) {
              fetchCrackStatus(savedLbl, true);
            }
            if (onRefresh) await onRefresh();
          });
        }
      });
    });

    _container.querySelectorAll('[data-prov-prune]').forEach((btn) => {
      btn.addEventListener('click', async () => {
        const lbl = btn.getAttribute('data-prov-prune');
        btn.disabled = true;
        try {
          const r = await apiJson(`/api/targets/${encodeURIComponent(lbl)}/prune-models`, { method: 'POST' });
          const removed = r.removed || [];
          toast(
            removed.length ? `已清理 ${removed.length} 个过期模型: ${removed.slice(0, 4).join(', ')}` : `无过期模型（共 ${r.keptCount ?? 0} 个）`,
            'ok'
          );
          if (onRefresh) await onRefresh();
        } catch (err) {
          toast(`清理失败: ${err.message}`, 'danger');
        } finally {
          btn.disabled = false;
        }
      });
    });

    _container.querySelectorAll('[data-prov-recrack]').forEach((btn) => {
      btn.addEventListener('click', async () => {
        const lbl = btn.getAttribute('data-prov-recrack');
        btn.disabled = true;
        try {
          const r = await apiJson(`/api/targets/${encodeURIComponent(lbl)}/recrack`, { method: 'POST' });
          if (r.ok) {
            toast(`${lbl}: ${r.message || '重新提取成功'}`, 'ok');
            fetchCrackStatus(lbl, true);
            if (onRefresh) await onRefresh();
          } else {
            toast(`${lbl}: ${r.message || '提取失败'}`, 'warn');
          }
        } catch (err) {
          toast(`提取失败: ${err.message}`, 'danger');
        } finally {
          btn.disabled = false;
        }
      });
    });

    _container.querySelectorAll('[data-prov-inspect]').forEach((btn) => {
      btn.addEventListener('click', () => {
        const lbl = btn.getAttribute('data-prov-inspect');
        const t = targets.find((x) => x.label === lbl);
        if (t && onInspectTarget) onInspectTarget(t, btn);
      });
    });
  }

  function mount(container, snapshot) {
    _container = container;
    _snapshot = snapshot;
    render();
  }

  function updateSnapshot(snapshot) {
    _snapshot = snapshot;
    if (_container) render();
  }

  return { mount, updateSnapshot, refreshCrackStatus: fetchCrackStatus };
}
