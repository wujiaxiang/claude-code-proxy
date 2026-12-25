import { icon } from '../icons.js';
import { esc, toast, apiJson } from '../app.js';
import { createChainBuilder } from '../components/chain-builder.js';

export function createRoutingView({ onSaved }) {
  let _activeTab = 'agg'; // 'agg' | 'anthropic' | 'decisions'
  let _container = null;
  let _snapshot = null;
  let _chainBuilder = null;

  // 8081 models state
  let _anthState = {
    loading: false,
    saving: false,
    error: '',
    defaultPort: 8082,
    models: [], // [{ name, aliasesText, port, model, protocol }]
    availablePorts: {},
    errors: new Map(),
  };

  async function loadAnthropicModels() {
    _anthState.loading = true;
    _anthState.error = '';
    _anthState.errors.clear();
    render();
    try {
      const [mData, aggData] = await Promise.all([
        apiJson('/api/models'),
        apiJson('/api/aggregate/config'),
      ]);
      _anthState.defaultPort = Number(mData.modelDefaults?.defaultPort ?? 8082);
      _anthState.availablePorts = aggData.availablePorts || {};
      _anthState.models = (mData.models || []).map((m) => ({
        name: String(m.name || ''),
        aliasesText: Array.isArray(m.aliases) ? m.aliases.join(', ') : '',
        port: String(m.target?.port ?? ''),
        model: String(m.target?.model || ''),
        protocol: m.target?.protocol === 'messages' ? 'messages' : 'openai',
      }));
    } catch (err) {
      _anthState.error = err.message || String(err);
    } finally {
      _anthState.loading = false;
      render();
    }
  }

  function anthErrorFor(path) {
    if (_anthState.errors.has(path)) return _anthState.errors.get(path);
    for (const [ep, msg] of _anthState.errors.entries()) {
      if (ep === path || ep.endsWith(`.${path}`)) return msg;
    }
    return '';
  }

  function renderAnthropicTab(bodyEl) {
    if (_anthState.loading) {
      bodyEl.innerHTML = '<div class="card"><div class="skel skel-lg"></div><div class="skel"></div><div class="skel"></div></div>';
      return;
    }
    if (_anthState.error) {
      bodyEl.innerHTML = `
        <div class="banner banner-danger">
          <span class="banner-ico">${icon('alert', 16)}</span>
          <div class="banner-body">${esc(_anthState.error)}</div>
          <button type="button" class="btn btn-sm" id="anth-retry-btn">重试</button>
        </div>
      `;
      bodyEl.querySelector('#anth-retry-btn')?.addEventListener('click', loadAnthropicModels);
      return;
    }

    const tokenSaver = _snapshot?.anthropic?.tokenSaver || { enabled: false, minSize: 1024, maxSize: 200000 };
    const ports = _anthState.availablePorts || {};
    const portKeys = Object.keys(ports).sort((a, b) => Number(a) - Number(b));
    const genErr = _anthState.errors.get('_general') || '';
    const dpErr = anthErrorFor('modelDefaults.defaultPort');

    bodyEl.innerHTML = `
      <div class="section-head">
        <div>
          <h3 class="section-title">8081 Anthropic 模型别名与转发路由</h3>
          <div class="muted" style="font-size:12px;margin-top:2px;">将 Claude / Anthropic 模型名与别名路由到指定本地端口（含 8080 虚拟模型 agg:xxx）</div>
        </div>
        <div style="display:flex;align-items:center;gap:8px;flex-wrap:wrap;">
          <button type="button" class="btn btn-sm" id="anth-add-row">${icon('plus', 13)} 添加模型</button>
          <button type="button" class="btn btn-primary btn-sm" id="anth-save-btn" ${_anthState.saving ? 'disabled' : ''}>
            ${_anthState.saving ? '保存中…' : `${icon('check', 13)} 保存模型定义`}
          </button>
        </div>
      </div>

      ${genErr ? `<div class="banner banner-danger"><span class="banner-ico">${icon('alert', 16)}</span><div class="banner-body">${esc(genErr)}</div></div>` : ''}

      <div class="card" style="margin-bottom:14px;">
        <div style="display:flex;align-items:center;justify-content:space-between;gap:16px;flex-wrap:wrap;">
          <label class="field" style="width:240px;">
            <span class="field-label">modelDefaults.defaultPort（未命中兜底端口）</span>
            <input type="number" min="0" class="input mono ${dpErr ? 'field-error' : ''}" id="anth-default-port" data-path="modelDefaults.defaultPort" value="${esc(_anthState.defaultPort)}">
            ${dpErr ? `<span class="field-err">${esc(dpErr)}</span>` : ''}
          </label>
          <div style="display:flex;align-items:center;gap:10px;">
            <label class="switch" title="RTK Token Saver 状态（在 targets.json 配置）">
              <input type="checkbox" ${tokenSaver.enabled ? 'checked' : ''} disabled aria-label="RTK Token Saver">
              <span class="switch-track"></span>
            </label>
            <div>
              <div style="font-size:12.5px;font-weight:500;">RTK Token Saver · ${tokenSaver.enabled ? '<span class="text-ok">已启用</span>' : '<span class="muted">未启用</span>'}</div>
              <div class="muted mono" style="font-size:11px;">targets.json 只读 · ${esc(tokenSaver.minSize)}–${esc(tokenSaver.maxSize)} B</div>
            </div>
          </div>
        </div>
      </div>

      <div class="card">
        ${_anthState.models.length === 0
          ? '<div class="muted">暂无模型定义，点击上方「添加模型」。</div>'
          : _anthState.models.map((row, idx) => {
              const pfx = `models[${idx}]`;
              const nameErr = anthErrorFor(`${pfx}.name`);
              const portErr = anthErrorFor(`${pfx}.target.port`);
              const modelErr = anthErrorFor(`${pfx}.target.model`);
              const dlId = `anth-dl-${idx}`;
              const portModels = (ports[String(row.port)]?.models || []).slice().sort();

              return `
                <div class="alias-row" data-anth-idx="${idx}">
                  <div>
                    <input type="text" class="input mono ${nameErr ? 'field-error' : ''}" style="width:100%;" data-anth-field="name" data-path="${pfx}.name" value="${esc(row.name)}" placeholder="主模型名（如 sonnet）" aria-label="模型名">
                    ${nameErr ? `<div class="field-err">${esc(nameErr)}</div>` : ''}
                  </div>
                  <div>
                    <input type="text" class="input mono" style="width:100%;" data-anth-field="aliasesText" data-path="${pfx}.aliases" value="${esc(row.aliasesText)}" placeholder="别名，逗号分隔" aria-label="别名">
                  </div>
                  <div>
                    <select class="select ${portErr ? 'field-error' : ''}" style="width:100%;" data-anth-field="port" data-path="${pfx}.target.port" aria-label="下游端口">
                      <option value="">选择端口</option>
                      ${portKeys.map((pk) => `<option value="${esc(pk)}" ${String(row.port) === pk ? 'selected' : ''}>${esc(pk)} · ${esc(ports[pk].label || ports[pk].handler || '')}</option>`).join('')}
                      ${row.port && !ports[String(row.port)] ? `<option value="${esc(row.port)}" selected>${esc(row.port)} (自定义)</option>` : ''}
                    </select>
                    ${portErr ? `<div class="field-err">${esc(portErr)}</div>` : ''}
                  </div>
                  <div>
                    <input type="text" class="input mono ${modelErr ? 'field-error' : ''}" style="width:100%;" list="${dlId}" data-anth-field="model" data-path="${pfx}.target.model" value="${esc(row.model)}" placeholder="真实模型或 agg:xxx" aria-label="目标模型">
                    <datalist id="${dlId}">
                      ${portModels.map((m) => `<option value="${esc(m)}"></option>`).join('')}
                    </datalist>
                    ${modelErr ? `<div class="field-err">${esc(modelErr)}</div>` : ''}
                  </div>
                  <div>
                    <select class="select mono" style="width:100%;" data-anth-field="protocol" data-path="${pfx}.target.protocol" aria-label="下游协议">
                      <option value="openai" ${row.protocol === 'openai' ? 'selected' : ''}>openai</option>
                      <option value="messages" ${row.protocol === 'messages' ? 'selected' : ''}>messages</option>
                    </select>
                  </div>
                  <button type="button" class="btn btn-icon btn-sm btn-danger" data-anth-del="${idx}" title="删除行" aria-label="删除行">
                    ${icon('trash', 13)}
                  </button>
                </div>
              `;
            }).join('')
        }
      </div>
    `;

    bodyEl.querySelector('#anth-default-port')?.addEventListener('input', (e) => {
      _anthState.defaultPort = e.target.value;
    });
    bodyEl.querySelector('#anth-add-row')?.addEventListener('click', () => {
      _anthState.models.push({ name: '', aliasesText: '', port: String(_anthState.defaultPort || 8082), model: '', protocol: 'openai' });
      render();
    });
    bodyEl.querySelector('#anth-save-btn')?.addEventListener('click', saveAnthropicModels);
    bodyEl.querySelectorAll('[data-anth-del]').forEach((btn) => {
      btn.addEventListener('click', () => {
        const idx = Number(btn.getAttribute('data-anth-del'));
        _anthState.models.splice(idx, 1);
        render();
      });
    });
    bodyEl.querySelectorAll('.alias-row').forEach((rowEl) => {
      const idx = Number(rowEl.getAttribute('data-anth-idx'));
      const item = _anthState.models[idx];
      if (!item) return;
      rowEl.querySelectorAll('[data-anth-field]').forEach((inp) => {
        const f = inp.getAttribute('data-anth-field');
        const evt = inp.tagName === 'SELECT' ? 'change' : 'input';
        inp.addEventListener(evt, (e) => {
          item[f] = e.target.value;
          if (f === 'port') {
            item.model = '';
            render();
          }
        });
      });
    });
  }

  async function saveAnthropicModels() {
    if (_anthState.saving) return;
    _anthState.errors.clear();
    const dp = Number(String(_anthState.defaultPort).trim());
    if (!Number.isInteger(dp) || dp < 0) {
      _anthState.errors.set('modelDefaults.defaultPort', '必须为非负整数');
    }

    const outModels = [];
    _anthState.models.forEach((row, idx) => {
      const name = String(row.name || '').trim();
      const aliases = String(row.aliasesText || '')
        .split(',')
        .map((x) => x.trim())
        .filter(Boolean);
      const portStr = String(row.port ?? '').trim();
      const model = String(row.model || '').trim();
      if (!name && !aliases.length && !portStr && !model) return;
      if (!name) _anthState.errors.set(`models[${idx}].name`, '模型名不能为空');
      const portNum = Number(portStr);
      if (portStr === '' || !Number.isInteger(portNum) || portNum < 0) {
        _anthState.errors.set(`models[${idx}].target.port`, '端口必须为非负整数');
      }
      if (!model) _anthState.errors.set(`models[${idx}].target.model`, '真实模型不能为空');
      const target = { port: portNum, model };
      if (row.protocol === 'messages') target.protocol = 'messages';
      outModels.push({ name, aliases, target });
    });

    if (_anthState.errors.size > 0) {
      render();
      toast('请修正高亮的表单错误', 'warn');
      return;
    }

    _anthState.saving = true;
    render();
    try {
      await apiJson('/api/models', {
        method: 'PUT',
        body: { models: outModels, modelDefaults: { defaultPort: dp } },
      });
      toast(`已保存 ${outModels.length} 个 8081 模型定义`, 'ok');
      await loadAnthropicModels();
      if (onSaved) await onSaved();
    } catch (err) {
      if (Array.isArray(err.detail)) {
        for (const item of err.detail) {
          if (item && typeof item === 'object') {
            _anthState.errors.set(item.path || '_general', item.msg || item.message || JSON.stringify(item));
          } else {
            _anthState.errors.set('_general', String(item));
          }
        }
      } else {
        _anthState.errors.set('_general', err.message || String(err));
      }
      toast(`保存失败: ${err.message}`, 'danger');
    } finally {
      _anthState.saving = false;
      render();
    }
  }

  function renderDecisionsTab(bodyEl) {
    const targets = _snapshot?.targets || [];
    const sysTarget = targets.find((t) => t.handler === 'systemone');
    if (!sysTarget) {
      bodyEl.innerHTML = '<div class="card"><div class="muted">未配置 8099 systemone 决策聚合网关。</div></div>';
      return;
    }
    const routes = sysTarget.decisionRoutes || {};
    const keys = Object.keys(routes).sort();
    const portToLabel = new Map(targets.map((t) => [Number(t.listenPort), t.label]));

    bodyEl.innerHTML = `
      <div class="section-head">
        <div>
          <h3 class="section-title">8099 Decisions (systemone) 路由表</h3>
          <div class="muted" style="font-size:12px;margin-top:2px;">端点: POST /v1/systemone · POST /v1/decisions（只读展示，由 targets.json decisionRoutes 驱动）</div>
        </div>
        <span class="badge ${sysTarget.alive ? 'badge-ok' : 'badge-danger'}">${sysTarget.alive ? '在线' : '离线'} · :${esc(sysTarget.listenPort)}</span>
      </div>

      ${keys.length === 0
        ? '<div class="card"><div class="muted">decisionRoutes 为空。</div></div>'
        : `<div class="table-wrap">
            <table class="table">
              <thead>
                <tr>
                  <th>决策模型</th>
                  <th>目标端口</th>
                  <th>下游协议路径</th>
                  <th>调用统计</th>
                </tr>
              </thead>
              <tbody>
                ${keys.map((mid) => {
                  const rt = routes[mid] || {};
                  const port = rt.port;
                  const lbl = portToLabel.get(Number(port)) || '';
                  const protoParts = [];
                  if (rt.systemone) protoParts.push(`System One: ${rt.systemone}`);
                  if (rt.decisions) protoParts.push(`OpenAI Decisions: ${rt.decisions}`);
                  const ms = sysTarget.stats?.modelStats?.[mid] || {};
                  const reqs = Number(ms.requests || 0);
                  const err = Number(ms.err || 0);
                  return `
                    <tr>
                      <td class="mono">${esc(mid)}</td>
                      <td class="mono">:${esc(port)}${lbl ? ` <span class="muted">(${esc(lbl)})</span>` : ''}</td>
                      <td class="mono" style="font-size:11.5px;">${esc(protoParts.join(' · ') || '—')}</td>
                      <td class="num">${reqs} req ${err > 0 ? `<span class="text-danger">(${err} err)</span>` : ''}</td>
                    </tr>
                  `;
                }).join('')}
              </tbody>
            </table>
          </div>`
      }
    `;
  }

  function renderAggMetaStrip() {
    const agg = _snapshot?.aggregateStatus;
    if (!agg?.configured) return '';
    const sess = agg.session || {};
    const hitRate = sess.hit_rate != null ? `${(Number(sess.hit_rate) * 100).toFixed(1)}%` : '—';
    const breakers = agg.breakers || {};
    const tripped = Object.entries(breakers).filter(([, b]) => b?.state === 'tripped');
    const probing = Object.entries(breakers).filter(([, b]) => b?.state === 'probing');

    return `
      <div class="card" style="margin-bottom:14px;">
        <div style="display:flex;align-items:center;justify-content:space-between;gap:12px;flex-wrap:wrap;">
          <div style="display:flex;align-items:center;gap:14px;flex-wrap:wrap;font-size:12.5px;">
            <span>会话粘性: <strong class="mono">${esc(sess.active ?? 0)}</strong> 活跃</span>
            <span>命中率: <strong class="mono">${esc(hitRate)}</strong> <span class="muted mono">(${esc(sess.hits ?? 0)}/${esc((sess.hits ?? 0) + (sess.misses ?? 0))})</span></span>
          </div>
          <div style="display:flex;align-items:center;gap:6px;flex-wrap:wrap;">
            ${tripped.length === 0 && probing.length === 0
              ? '<span class="badge badge-ok">全部端口熔断器正常</span>'
              : `${tripped.map(([p, b]) => `<span class="badge badge-danger" title="${esc(b.reason || '')}">:${esc(p)} 已熔断</span>`).join('')}
                 ${probing.map(([p]) => `<span class="badge badge-warn">:${esc(p)} 探测中</span>`).join('')}`
            }
          </div>
        </div>
      </div>
    `;
  }

  function render() {
    if (!_container) return;
    _container.innerHTML = `
      <div style="display:flex;align-items:center;justify-content:space-between;gap:12px;margin-bottom:16px;flex-wrap:wrap;">
        <div class="seg-tabs" role="tablist" aria-label="路由配置分区">
          <button type="button" class="seg-tab ${_activeTab === 'agg' ? 'active' : ''}" role="tab" aria-selected="${_activeTab === 'agg'}" data-rt-tab="agg">8080 聚合路由</button>
          <button type="button" class="seg-tab ${_activeTab === 'anthropic' ? 'active' : ''}" role="tab" aria-selected="${_activeTab === 'anthropic'}" data-rt-tab="anthropic">8081 模型别名</button>
          <button type="button" class="seg-tab ${_activeTab === 'decisions' ? 'active' : ''}" role="tab" aria-selected="${_activeTab === 'decisions'}" data-rt-tab="decisions">8099 决策路由</button>
        </div>
      </div>
      <div id="rt-agg-meta"></div>
      <div id="rt-body"></div>
    `;

    _container.querySelectorAll('[data-rt-tab]').forEach((btn) => {
      btn.addEventListener('click', () => {
        const next = btn.getAttribute('data-rt-tab');
        if (next === _activeTab) return;
        _activeTab = next;
        if (_activeTab === 'anthropic') {
          loadAnthropicModels();
        } else {
          render();
        }
      });
    });

    const metaEl = _container.querySelector('#rt-agg-meta');
    const bodyEl = _container.querySelector('#rt-body');
    if (_activeTab === 'agg') {
      if (metaEl) metaEl.innerHTML = renderAggMetaStrip();
      _chainBuilder = createChainBuilder({
        container: bodyEl,
        onSaved,
      });
      _chainBuilder.load(_snapshot?.aggregateStatus);
    } else if (_activeTab === 'anthropic') {
      if (metaEl) metaEl.innerHTML = '';
      renderAnthropicTab(bodyEl);
    } else {
      if (metaEl) metaEl.innerHTML = '';
      renderDecisionsTab(bodyEl);
    }
  }

  function mount(container, snapshot) {
    _container = container;
    _snapshot = snapshot;
    render();
  }

  function updateSnapshot(snapshot) {
    _snapshot = snapshot;
    if (!_container) return;
    if (_activeTab === 'agg') {
      const metaEl = _container.querySelector('#rt-agg-meta');
      if (metaEl) metaEl.innerHTML = renderAggMetaStrip();
      _chainBuilder?.updateStatus(snapshot?.aggregateStatus);
    } else if (_activeTab === 'decisions') {
      const bodyEl = _container.querySelector('#rt-body');
      if (bodyEl) renderDecisionsTab(bodyEl);
    }
  }

  return { mount, updateSnapshot };
}
