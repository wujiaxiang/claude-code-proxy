import { icon } from '../icons.js';
import { esc, toast, apiJson } from '../app.js';

const VARIANTS = ['', 'none', 'minimal', 'low', 'medium', 'high', 'xhigh', 'max'];

export function createChainBuilder({ container, onSaved }) {
  let _config = null;
  let _aggStatus = null;
  let _expanded = new Set(); // collapsed by default
  let _errors = new Map(); // data-path -> msg
  let _saving = false;
  let _loading = false;
  let _loadError = '';
  let _showDefaults = false;

  // Editable working draft
  let _draft = {
    poolDefaults: {},
    vms: [], // [{ id, defaultPool: [], fallbackPool: [], defaultRetries, fallbackRetries }]
  };

  function hydrateDraft(cfg) {
    _config = cfg;
    const pd = cfg.poolDefaults || {};
    const vms = [];
    const vmMap = cfg.virtualModels || {};
    for (const vmId of Object.keys(vmMap)) {
      const vm = vmMap[vmId] || {};
      vms.push({
        id: vmId,
        defaultPool: (vm.defaultPool || []).map((m) => ({
          port: m.port ?? '',
          model: m.model ?? '',
          weight: m.weight ?? '',
          variant: m.variant ?? '',
        })),
        fallbackPool: (vm.fallbackPool || []).map((m) => ({
          port: m.port ?? '',
          model: m.model ?? '',
          weight: m.weight ?? '',
          variant: m.variant ?? '',
        })),
        defaultRetries: vm.defaultRetries ?? '',
        fallbackRetries: vm.fallbackRetries ?? '',
      });
    }
    _draft = {
      poolDefaults: {
        defaultRetries: pd.defaultRetries ?? '',
        fallbackRetries: pd.fallbackRetries ?? '',
        sessionAffinityTtlSeconds: pd.sessionAffinityTtlSeconds ?? '',
        probeIntervalSeconds: pd.probeIntervalSeconds ?? '',
        weight: pd.weight ?? '',
      },
      vms,
    };
  }

  async function load(aggStatus) {
    _aggStatus = aggStatus || null;
    _loading = true;
    _loadError = '';
    _errors.clear();
    render();
    try {
      const cfg = await apiJson('/api/aggregate/config');
      if (!cfg.configured) {
        _config = cfg;
      } else {
        hydrateDraft(cfg);
      }
    } catch (err) {
      _loadError = err.message || String(err);
    } finally {
      _loading = false;
      render();
    }
  }

  function updateStatus(aggStatus) {
    _aggStatus = aggStatus || null;
    // Update VM header summaries without wiping active form input focus
    if (!_loading && _config?.configured) {
      container.querySelectorAll('[data-vm-header-stats]').forEach((el) => {
        const vmId = el.getAttribute('data-vm-header-stats');
        const vmObj = _draft.vms.find((v) => v.id === vmId);
        if (vmObj) el.innerHTML = vmHeaderMetricsHtml(vmObj);
      });
    }
  }

  function vmMetrics(vm) {
    const membersStats = (_aggStatus?.virtual_models || {})[vm.id] || {};
    let reqs = 0;
    let err = 0;
    let latSum = 0;
    let latCount = 0;
    for (const ms of Object.values(membersStats)) {
      const r = Number(ms.requests || 0);
      reqs += r;
      err += Number(ms.err || 0);
      if (r > 0 && Number(ms.avg_latency_ms || 0) > 0) {
        latSum += Number(ms.avg_latency_ms) * r;
        latCount += r;
      }
    }
    const breakers = _aggStatus?.breakers || {};
    const ports = new Set([
      ...vm.defaultPool.map((m) => String(m.port)),
      ...vm.fallbackPool.map((m) => String(m.port)),
    ]);
    let tripped = 0;
    let probing = 0;
    for (const p of ports) {
      const b = breakers[p] || breakers[Number(p)];
      if (b?.state === 'tripped') tripped += 1;
      else if (b?.state === 'probing') probing += 1;
    }
    const avgMs = latCount > 0 ? Math.round(latSum / latCount) : 0;
    return { reqs, err, avgMs, tripped, probing };
  }

  function vmHeaderMetricsHtml(vm) {
    const m = vmMetrics(vm);
    let brkBadge = '<span class="badge badge-ok">熔断正常</span>';
    if (m.tripped > 0) brkBadge = `<span class="badge badge-danger">${m.tripped} 熔断</span>`;
    else if (m.probing > 0) brkBadge = `<span class="badge badge-warn">${m.probing} 探测中</span>`;
    return `
      <span class="num">${m.reqs} req</span>
      <span class="num ${m.err > 0 ? 'text-danger' : 'muted'}">${m.err} err</span>
      <span class="num muted">${m.avgMs ? `${m.avgMs}ms` : '—'}</span>
      ${brkBadge}
    `;
  }

  function defaultWeightVal() {
    const w = Number(_draft.poolDefaults.weight);
    return Number.isFinite(w) && w > 0 ? w : 1;
  }

  function poolShares(pool) {
    const defW = defaultWeightVal();
    const weights = pool.map((m) => {
      const w = m.weight === '' || m.weight === null || m.weight === undefined ? defW : Number(m.weight);
      return Number.isFinite(w) && w >= 0 ? w : 0;
    });
    const sum = weights.reduce((a, b) => a + b, 0);
    return weights.map((w) => (sum > 0 ? Math.round((w / sum) * 100) : 0));
  }

  function fieldErrorFor(path) {
    if (!path) return '';
    if (_errors.has(path)) return _errors.get(path);
    for (const [ep, msg] of _errors.entries()) {
      if (ep === path || ep.endsWith(`.${path}`)) return msg;
    }
    return '';
  }

  function renderPoolRows(vm, vmIdx, poolKey) {
    const pool = vm[poolKey];
    const shares = poolShares(pool);
    const availablePorts = _config?.availablePorts || {};
    const portKeys = Object.keys(availablePorts).sort((a, b) => Number(a) - Number(b));

    if (pool.length === 0) {
      return '<div class="muted" style="font-size:12px;padding:6px 0;">（空池）</div>';
    }

    return pool.map((mem, idx) => {
      const prefix = `virtualModels.${vm.id}.${poolKey}[${idx}]`;
      const portPath = `${prefix}.port`;
      const modelPath = `${prefix}.model`;
      const weightPath = `${prefix}.weight`;
      const variantPath = `${prefix}.variant`;
      const portErr = fieldErrorFor(portPath);
      const modelErr = fieldErrorFor(modelPath);
      const weightErr = fieldErrorFor(weightPath);
      const listId = `dl-${vmIdx}-${poolKey}-${idx}`;
      const portStr = String(mem.port ?? '');
      const portModels = (availablePorts[portStr]?.models || []).slice().sort();

      return `
        <div class="chain-row" data-vm-idx="${vmIdx}" data-pool-key="${poolKey}" data-row-idx="${idx}">
          <div class="chain-reorder">
            <button type="button" class="btn btn-icon btn-sm" data-move="up" ${idx === 0 ? 'disabled' : ''} title="上移 (Alt+↑)" aria-label="上移">
              ${icon('arrowUp', 13)}
            </button>
            <button type="button" class="btn btn-icon btn-sm" data-move="down" ${idx === pool.length - 1 ? 'disabled' : ''} title="下移 (Alt+↓)" aria-label="下移">
              ${icon('arrowDown', 13)}
            </button>
          </div>
          <div>
            <select class="select ${portErr ? 'field-error' : ''}" style="width:100%;" data-field="port" data-path="${esc(portPath)}" aria-label="目标端口">
              <option value="">选择端口</option>
              ${portKeys.map((pk) => {
                const info = availablePorts[pk];
                return `<option value="${esc(pk)}" ${portStr === pk ? 'selected' : ''}>${esc(pk)} · ${esc(info.label || info.handler || '')}</option>`;
              }).join('')}
              ${portStr && !availablePorts[portStr] ? `<option value="${esc(portStr)}" selected>${esc(portStr)} (自定义)</option>` : ''}
            </select>
            ${portErr ? `<div class="field-err">${esc(portErr)}</div>` : ''}
          </div>
          <div>
            <input type="text" class="input mono ${modelErr ? 'field-error' : ''}" style="width:100%;" list="${listId}"
              data-field="model" data-path="${esc(modelPath)}" value="${esc(mem.model)}"
              placeholder="模型名或 agg:xxx" aria-label="目标模型">
            <datalist id="${listId}">
              ${portModels.map((m) => `<option value="${esc(m)}"></option>`).join('')}
            </datalist>
            ${modelErr ? `<div class="field-err">${esc(modelErr)}</div>` : ''}
          </div>
          <div class="chain-weight-wrap">
            <input type="number" min="0" step="0.1" class="input mono ${weightErr ? 'field-error' : ''}" style="width:68px;"
              data-field="weight" data-path="${esc(weightPath)}" value="${esc(mem.weight)}"
              placeholder="权重" aria-label="权重">
            <span class="chain-share">${shares[idx]}%</span>
          </div>
          <div>
            <select class="select mono" style="width:100%;" data-field="variant" data-path="${esc(variantPath)}" aria-label="思考等级">
              ${VARIANTS.map((v) => `<option value="${esc(v)}" ${String(mem.variant || '') === v ? 'selected' : ''}>${v || 'default'}</option>`).join('')}
            </select>
          </div>
          <button type="button" class="btn btn-icon btn-sm btn-danger" data-remove-mem title="删除成员" aria-label="删除成员">
            ${icon('trash', 13)}
          </button>
        </div>
      `;
    }).join('');
  }

  function render() {
    if (_loading) {
      container.innerHTML = `
        <div class="card">
          <div class="skel skel-lg"></div>
          <div class="skel"></div>
          <div class="skel"></div>
        </div>
      `;
      return;
    }
    if (_loadError) {
      container.innerHTML = `
        <div class="banner banner-danger">
          <span class="banner-ico">${icon('alert', 16)}</span>
          <div class="banner-body">
            <div class="banner-title">加载 8080 聚合配置失败</div>
            <div>${esc(_loadError)}</div>
          </div>
          <button type="button" class="btn btn-sm" id="cb-retry-btn">重试</button>
        </div>
      `;
      container.querySelector('#cb-retry-btn')?.addEventListener('click', () => load(_aggStatus));
      return;
    }
    if (!_config?.configured) {
      container.innerHTML = `
        <div class="card">
          <div class="muted">未配置 8080 聚合网关（targets.json 中缺少 handler=aggregator）。</div>
        </div>
      `;
      return;
    }

    const pd = _draft.poolDefaults;
    const generalErrs = _errors.has('_general') ? _errors.get('_general') : '';

    container.innerHTML = `
      <div class="section-head">
        <div>
          <h3 class="section-title">8080 聚合网关 · 虚拟模型链式路由</h3>
          <div class="muted" style="font-size:12px;margin-top:2px;">支持同级权重分配、降级容灾、链式 agg:xxx 与 Alt+↑/↓ 键盘排序</div>
        </div>
        <div style="display:flex;align-items:center;gap:8px;flex-wrap:wrap;">
          <button type="button" class="btn btn-sm" id="cb-toggle-defaults">
            ${icon('sliders', 13)} 池默认值 ${_showDefaults ? icon('chevronDown', 12) : icon('chevronRight', 12)}
          </button>
          <button type="button" class="btn btn-sm" id="cb-add-vm">${icon('plus', 13)} 新增虚拟模型</button>
          <button type="button" class="btn btn-primary btn-sm" id="cb-save-btn" ${_saving ? 'disabled' : ''}>
            ${_saving ? '保存中…' : `${icon('check', 13)} 保存聚合配置`}
          </button>
        </div>
      </div>

      ${generalErrs ? `
        <div class="banner banner-danger" style="margin-bottom:12px;">
          <span class="banner-ico">${icon('alert', 16)}</span>
          <div class="banner-body">${esc(generalErrs)}</div>
        </div>
      ` : ''}

      ${_showDefaults ? `
        <div class="card" style="margin-bottom:14px;">
          <div class="form-grid">
            ${[
              ['defaultRetries', 'defaultRetries', '如 2'],
              ['fallbackRetries', 'fallbackRetries', '如 1'],
              ['sessionAffinityTtlSeconds', '会话粘性 TTL (s)', '如 3600'],
              ['probeIntervalSeconds', '熔断探测间隔 (s)', '如 300'],
              ['weight', '成员默认权重', '如 1'],
            ].map(([k, lbl, ph]) => {
              const err = fieldErrorFor(`poolDefaults.${k}`);
              return `
                <label class="field">
                  <span class="field-label">${esc(lbl)}</span>
                  <input type="number" min="0" class="input mono ${err ? 'field-error' : ''}" data-pd-key="${esc(k)}" data-path="poolDefaults.${esc(k)}" value="${esc(pd[k])}" placeholder="${esc(ph)}">
                  ${err ? `<span class="field-err">${esc(err)}</span>` : ''}
                </label>
              `;
            }).join('')}
          </div>
        </div>
      ` : ''}

      ${_draft.vms.length === 0
        ? '<div class="card"><div class="muted">暂无虚拟模型，点击上方「新增虚拟模型」。</div></div>'
        : _draft.vms.map((vm, vmIdx) => {
            const isOpen = _expanded.has(vmIdx);
            const idErr = fieldErrorFor(`virtualModels.${vm.id}`);
            return `
              <div class="vm-card" data-vm-idx="${vmIdx}">
                <div class="vm-header" role="button" tabindex="0" aria-expanded="${isOpen ? 'true' : 'false'}" data-toggle-vm="${vmIdx}">
                  <div class="vm-header-left">
                    ${icon(isOpen ? 'chevronDown' : 'chevronRight', 15)}
                    <span class="vm-id">${esc(vm.id || '(未命名虚拟模型)')}</span>
                    <span class="vm-summary">default ${vm.defaultPool.length} · fallback ${vm.fallbackPool.length}</span>
                    ${idErr ? '<span class="badge badge-danger">校验错误</span>' : ''}
                  </div>
                  <div class="vm-header-right" data-vm-header-stats="${esc(vm.id)}">
                    ${vmHeaderMetricsHtml(vm)}
                  </div>
                </div>
                ${isOpen ? `
                  <div class="vm-body">
                    <div style="display:flex;align-items:flex-end;gap:10px;margin-bottom:14px;flex-wrap:wrap;">
                      <label class="field" style="flex:1;min-width:180px;">
                        <span class="field-label">虚拟模型 ID</span>
                        <input type="text" class="input mono ${idErr ? 'field-error' : ''}" data-vm-id-input="${vmIdx}" data-path="virtualModels.${esc(vm.id)}" value="${esc(vm.id)}" placeholder="如 agg:sonnet">
                        ${idErr ? `<span class="field-err">${esc(idErr)}</span>` : ''}
                      </label>
                      <label class="field" style="width:140px;">
                        <span class="field-label">defaultRetries</span>
                        <input type="number" min="0" class="input mono" data-vm-retries="defaultRetries" data-vm-idx="${vmIdx}" data-path="virtualModels.${esc(vm.id)}.defaultRetries" value="${esc(vm.defaultRetries)}" placeholder="继承默认">
                      </label>
                      <label class="field" style="width:140px;">
                        <span class="field-label">fallbackRetries</span>
                        <input type="number" min="0" class="input mono" data-vm-retries="fallbackRetries" data-vm-idx="${vmIdx}" data-path="virtualModels.${esc(vm.id)}.fallbackRetries" value="${esc(vm.fallbackRetries)}" placeholder="继承默认">
                      </label>
                      <button type="button" class="btn btn-danger btn-sm" data-remove-vm="${vmIdx}">
                        ${icon('trash', 13)} 删除虚拟模型
                      </button>
                    </div>

                    <div class="pool-block">
                      <div class="pool-head">
                        <span class="pool-title">默认池 defaultPool (${vm.defaultPool.length})</span>
                        <button type="button" class="btn btn-sm" data-add-mem="defaultPool" data-vm-idx="${vmIdx}">${icon('plus', 13)} 添加成员</button>
                      </div>
                      ${renderPoolRows(vm, vmIdx, 'defaultPool')}
                    </div>

                    <div class="pool-block" style="margin-bottom:0;">
                      <div class="pool-head">
                        <span class="pool-title">降级池 fallbackPool (${vm.fallbackPool.length})</span>
                        <button type="button" class="btn btn-sm" data-add-mem="fallbackPool" data-vm-idx="${vmIdx}">${icon('plus', 13)} 添加降级成员</button>
                      </div>
                      ${renderPoolRows(vm, vmIdx, 'fallbackPool')}
                    </div>
                  </div>
                ` : ''}
              </div>
            `;
          }).join('')
      }
    `;

    bindEvents();
  }

  function moveRow(vmIdx, poolKey, rowIdx, delta) {
    const pool = _draft.vms[vmIdx]?.[poolKey];
    if (!pool) return;
    const nextIdx = rowIdx + delta;
    if (nextIdx < 0 || nextIdx >= pool.length) return;
    const [item] = pool.splice(rowIdx, 1);
    pool.splice(nextIdx, 0, item);
    render();
    // Restore focus onto moved row's first focusable control
    const movedRow = container.querySelector(
      `.chain-row[data-vm-idx="${vmIdx}"][data-pool-key="${poolKey}"][data-row-idx="${nextIdx}"] select[data-field="port"]`
    );
    if (movedRow) movedRow.focus();
  }

  function bindEvents() {
    container.querySelector('#cb-toggle-defaults')?.addEventListener('click', () => {
      _showDefaults = !_showDefaults;
      render();
    });

    container.querySelector('#cb-add-vm')?.addEventListener('click', () => {
      const idx = _draft.vms.length;
      _draft.vms.push({
        id: '',
        defaultPool: [{ port: '', model: '', weight: '', variant: '' }],
        fallbackPool: [],
        defaultRetries: '',
        fallbackRetries: '',
      });
      _expanded.add(idx);
      render();
      container.querySelector(`[data-vm-id-input="${idx}"]`)?.focus();
    });

    container.querySelector('#cb-save-btn')?.addEventListener('click', save);

    container.querySelectorAll('[data-pd-key]').forEach((inp) => {
      inp.addEventListener('input', (e) => {
        _draft.poolDefaults[e.target.getAttribute('data-pd-key')] = e.target.value;
      });
    });

    container.querySelectorAll('[data-toggle-vm]').forEach((hdr) => {
      const toggle = () => {
        const idx = Number(hdr.getAttribute('data-toggle-vm'));
        if (_expanded.has(idx)) _expanded.delete(idx);
        else _expanded.add(idx);
        render();
      };
      hdr.addEventListener('click', toggle);
      hdr.addEventListener('keydown', (e) => {
        if (e.key === 'Enter' || e.key === ' ') {
          e.preventDefault();
          toggle();
        }
      });
    });

    container.querySelectorAll('[data-vm-id-input]').forEach((inp) => {
      inp.addEventListener('input', (e) => {
        const idx = Number(e.target.getAttribute('data-vm-id-input'));
        if (_draft.vms[idx]) _draft.vms[idx].id = e.target.value;
      });
    });

    container.querySelectorAll('[data-vm-retries]').forEach((inp) => {
      inp.addEventListener('input', (e) => {
        const idx = Number(e.target.getAttribute('data-vm-idx'));
        const field = e.target.getAttribute('data-vm-retries');
        if (_draft.vms[idx]) _draft.vms[idx][field] = e.target.value;
      });
    });

    container.querySelectorAll('[data-remove-vm]').forEach((btn) => {
      btn.addEventListener('click', () => {
        const idx = Number(btn.getAttribute('data-remove-vm'));
        _draft.vms.splice(idx, 1);
        const nextExp = new Set();
        for (const old of _expanded) {
          if (old < idx) nextExp.add(old);
          else if (old > idx) nextExp.add(old - 1);
        }
        _expanded = nextExp;
        render();
      });
    });

    container.querySelectorAll('[data-add-mem]').forEach((btn) => {
      btn.addEventListener('click', () => {
        const idx = Number(btn.getAttribute('data-vm-idx'));
        const poolKey = btn.getAttribute('data-add-mem');
        _draft.vms[idx]?.[poolKey]?.push({ port: '', model: '', weight: '', variant: '' });
        render();
      });
    });

    container.querySelectorAll('.chain-row').forEach((row) => {
      const vmIdx = Number(row.getAttribute('data-vm-idx'));
      const poolKey = row.getAttribute('data-pool-key');
      const rowIdx = Number(row.getAttribute('data-row-idx'));
      const mem = _draft.vms[vmIdx]?.[poolKey]?.[rowIdx];
      if (!mem) return;

      row.querySelectorAll('[data-field]').forEach((el) => {
        const field = el.getAttribute('data-field');
        const evt = el.tagName === 'SELECT' ? 'change' : 'input';
        el.addEventListener(evt, (e) => {
          mem[field] = e.target.value;
          const path = el.getAttribute('data-path');
          if (path && _errors.has(path)) {
            _errors.delete(path);
            el.classList.remove('field-error');
            el.closest('div')?.querySelector('.field-err')?.remove();
          }
          if (field === 'port') {
            mem.model = '';
            render();
          } else if (field === 'weight') {
            // Update share percentages live without re-rendering inputs
            const shares = poolShares(_draft.vms[vmIdx][poolKey]);
            container.querySelectorAll(`.chain-row[data-vm-idx="${vmIdx}"][data-pool-key="${poolKey}"] .chain-share`)
              .forEach((sp, i) => {
                if (shares[i] !== undefined) sp.textContent = `${shares[i]}%`;
              });
          }
        });
      });

      row.querySelector('[data-move="up"]')?.addEventListener('click', () => moveRow(vmIdx, poolKey, rowIdx, -1));
      row.querySelector('[data-move="down"]')?.addEventListener('click', () => moveRow(vmIdx, poolKey, rowIdx, 1));
      row.querySelector('[data-remove-mem]')?.addEventListener('click', () => {
        _draft.vms[vmIdx]?.[poolKey]?.splice(rowIdx, 1);
        render();
      });

      // Alt+ArrowUp / Alt+ArrowDown keyboard reorder
      row.addEventListener('keydown', (e) => {
        if (e.altKey && e.key === 'ArrowUp') {
          e.preventDefault();
          moveRow(vmIdx, poolKey, rowIdx, -1);
        } else if (e.altKey && e.key === 'ArrowDown') {
          e.preventDefault();
          moveRow(vmIdx, poolKey, rowIdx, 1);
        }
      });
    });
  }

  async function save() {
    if (_saving) return;
    _errors.clear();

    const poolDefaults = {};
    for (const [k, raw] of Object.entries(_draft.poolDefaults)) {
      const s = String(raw ?? '').trim();
      if (s === '') continue;
      const n = Number(s);
      if (!Number.isFinite(n) || n < 0) {
        _errors.set(`poolDefaults.${k}`, '必须为非负数字');
        _showDefaults = true;
      } else {
        poolDefaults[k] = n;
      }
    }

    const virtualModels = {};
    _draft.vms.forEach((vm, vmIdx) => {
      const vid = String(vm.id || '').trim();
      if (!vid) return;
      if (virtualModels[vid]) {
        _errors.set(`virtualModels.${vid}`, `虚拟模型 ID 重复: ${vid}`);
        _expanded.add(vmIdx);
        return;
      }
      const entry = {};
      for (const poolKey of ['defaultPool', 'fallbackPool']) {
        const list = [];
        vm[poolKey].forEach((mem, rowIdx) => {
          const p = String(mem.port ?? '').trim();
          const m = String(mem.model ?? '').trim();
          const w = String(mem.weight ?? '').trim();
          const v = String(mem.variant ?? '').trim();
          if (!p && !m && !w && !v) return;
          const prefix = `virtualModels.${vid}.${poolKey}[${rowIdx}]`;
          const pn = Number(p);
          if (p === '' || !Number.isInteger(pn) || pn < 0) {
            _errors.set(`${prefix}.port`, '端口必须为非负整数');
            _expanded.add(vmIdx);
            return;
          }
          if (!m) {
            _errors.set(`${prefix}.model`, '模型名不能为空');
            _expanded.add(vmIdx);
            return;
          }
          const outMem = { port: pn, model: m };
          if (w !== '') {
            const wn = Number(w);
            if (!Number.isFinite(wn) || wn < 0) {
              _errors.set(`${prefix}.weight`, '权重必须为非负数字');
              _expanded.add(vmIdx);
              return;
            }
            outMem.weight = wn;
          }
          if (v !== '') outMem.variant = v;
          list.push(outMem);
        });
        entry[poolKey] = list;
      }

      for (const rk of ['defaultRetries', 'fallbackRetries']) {
        const rv = String(vm[rk] ?? '').trim();
        if (rv !== '') {
          const rn = Number(rv);
          if (!Number.isInteger(rn) || rn < 0) {
            _errors.set(`virtualModels.${vid}.${rk}`, '必须为非负整数');
            _expanded.add(vmIdx);
          } else {
            entry[rk] = rn;
          }
        }
      }
      virtualModels[vid] = entry;
    });

    if (Object.keys(virtualModels).length === 0 && _errors.size === 0) {
      _errors.set('_general', '至少需要一个有效虚拟模型');
    }

    if (_errors.size > 0) {
      render();
      toast('请修正高亮的校验错误', 'warn');
      return;
    }

    const payload = { virtualModels };
    if (Object.keys(poolDefaults).length > 0) payload.poolDefaults = poolDefaults;

    _saving = true;
    render();
    try {
      await apiJson('/api/aggregate/config', { method: 'PUT', body: payload });
      toast(`已保存 ${Object.keys(virtualModels).length} 个虚拟模型，8080 聚合路由已热重载`, 'ok');
      await load(_aggStatus);
      if (onSaved) await onSaved();
    } catch (err) {
      if (Array.isArray(err.detail)) {
        for (const item of err.detail) {
          if (item && typeof item === 'object') {
            _errors.set(item.path || '_general', item.msg || item.message || JSON.stringify(item));
          } else {
            _errors.set('_general', String(item));
          }
        }
      } else {
        _errors.set('_general', err.message || String(err));
      }
      toast(`保存失败: ${err.message}`, 'danger');
    } finally {
      _saving = false;
      render();
    }
  }

  return { load, updateStatus, render };
}
