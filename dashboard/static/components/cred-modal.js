import { icon } from '../icons.js';
import { esc, toast, apiJson, pushOverlay, popOverlay } from '../app.js';

let _credOverlay = null;
let _credTrigger = null;
let _reqSeq = 0;
let _credState = {
  label: '',
  mode: 'form', // 'form' | 'json'
  schema: null,
  singleSecret: false,
  secretRef: '',
  loading: false,
  saving: false,
  error: '',
  onSaved: null,
};

function ensureCredModal() {
  if (_credOverlay) return _credOverlay;
  const ov = document.createElement('div');
  ov.id = 'cred-modal';
  ov.className = 'modal-overlay';
  ov.setAttribute('role', 'dialog');
  ov.setAttribute('aria-modal', 'true');
  ov.setAttribute('aria-labelledby', 'cred-modal-title');
  ov.innerHTML = `
    <div class="modal">
      <div class="modal-head">
        <h3 class="modal-title" id="cred-modal-title">凭据管理</h3>
        <button type="button" class="btn btn-icon btn-sm" id="cred-close-btn" aria-label="关闭">${icon('x', 15)}</button>
      </div>
      <div class="modal-body" id="cred-modal-body"></div>
      <div class="modal-foot">
        <span class="modal-status" id="cred-modal-status"></span>
        <button type="button" class="btn" id="cred-cancel-btn">取消</button>
        <button type="button" class="btn btn-primary" id="cred-save-btn">保存凭据</button>
      </div>
    </div>
  `;
  ov.addEventListener('click', (e) => {
    if (e.target === ov) closeCredentialModal();
  });
  ov.querySelector('#cred-close-btn').addEventListener('click', closeCredentialModal);
  ov.querySelector('#cred-cancel-btn').addEventListener('click', closeCredentialModal);
  ov.querySelector('#cred-save-btn').addEventListener('click', submitCredential);
  document.body.appendChild(ov);
  _credOverlay = ov;
  return ov;
}

export async function openCredentialModal(label, { triggerEl = null, secretRef = '', onSaved = null } = {}) {
  const ov = ensureCredModal();
  const seq = ++_reqSeq;
  _credTrigger = triggerEl && typeof triggerEl.focus === 'function'
    ? triggerEl
    : (document.activeElement && document.activeElement !== document.body ? document.activeElement : null);

  _credState = {
    label,
    mode: 'form',
    schema: null,
    singleSecret: false,
    secretRef,
    loading: true,
    saving: false,
    error: '',
    onSaved,
  };
  ov.classList.add('open');
  pushOverlay('cred-modal', closeCredentialModal);
  renderCredModal();

  try {
    const resp = await fetch(`/api/crack/${encodeURIComponent(label)}/schema`, { cache: 'no-store' });
    if (seq !== _reqSeq) return;
    if (resp.status === 404) {
      _credState.singleSecret = true;
    } else if (!resp.ok) {
      const txt = await resp.text();
      if (seq !== _reqSeq) return;
      throw new Error(`HTTP ${resp.status}: ${txt.slice(0, 120)}`);
    } else {
      const schema = await resp.json();
      if (seq !== _reqSeq) return;
      _credState.schema = schema;
    }
  } catch (err) {
    if (seq !== _reqSeq) return;
    _credState.error = err.message || String(err);
  } finally {
    if (seq !== _reqSeq) return;
    _credState.loading = false;
    renderCredModal();
    const firstInp = ov.querySelector('input');
    if (firstInp) firstInp.focus();
  }
}

export function closeCredentialModal() {
  if (!_credOverlay || !_credOverlay.classList.contains('open')) return;
  _reqSeq += 1;
  _credOverlay.classList.remove('open');
  popOverlay('cred-modal');
  const trig = _credTrigger;
  _credTrigger = null;
  if (trig && typeof trig.focus === 'function' && document.contains(trig)) {
    try { trig.focus(); } catch (_e) {}
  }
}

function setCredStatus(text, kind = '') {
  const el = _credOverlay?.querySelector('#cred-modal-status');
  if (!el) return;
  el.textContent = text;
  el.className = `modal-status ${kind}`.trim();
}

function renderCredModal() {
  if (!_credOverlay) return;
  const titleEl = _credOverlay.querySelector('#cred-modal-title');
  const bodyEl = _credOverlay.querySelector('#cred-modal-body');
  const saveBtn = _credOverlay.querySelector('#cred-save-btn');
  if (!titleEl || !bodyEl) return;

  const displayName = _credState.schema?.displayName || _credState.label;
  titleEl.textContent = `凭据管理 · ${displayName}`;
  setCredStatus('');
  if (saveBtn) {
    saveBtn.disabled = _credState.loading || _credState.saving || Boolean(_credState.error);
    saveBtn.textContent = _credState.saving ? '保存中…' : '保存凭据';
  }

  if (_credState.loading) {
    bodyEl.innerHTML = `
      <div style="display:flex;flex-direction:column;gap:10px;">
        <div class="skel skel-lg"></div>
        <div class="skel"></div>
        <div class="skel skel-lg"></div>
        <div class="skel"></div>
      </div>
    `;
    return;
  }

  if (_credState.error) {
    bodyEl.innerHTML = `
      <div class="banner banner-danger">
        <span class="banner-ico">${icon('alert', 16)}</span>
        <div class="banner-body">
          <div class="banner-title">加载凭据配置失败</div>
          <div>${esc(_credState.error)}</div>
        </div>
      </div>
    `;
    return;
  }

  if (_credState.singleSecret) {
    bodyEl.innerHTML = `
      <div class="field">
        <label class="field-label" for="cred-single-input">API Key / Token (${esc(_credState.secretRef || `${_credState.label}_token`)})</label>
        <input type="password" class="input mono" id="cred-single-input" placeholder="输入新密钥（留空保存将清除密钥）" autocomplete="off">
        <span class="field-hint">写入 secrets.json 后即时热加载生效，密钥原文不会在界面回显。</span>
      </div>
    `;
    return;
  }

  const schema = _credState.schema;
  const fields = schema?.fields || [];
  const rawKeys = Object.keys(schema?.jsonImportMapping || {});
  const jsonHint = `支持字段: ${fields.map((f) => f.key).join(' / ')}${rawKeys.length ? `（或原始命名: ${rawKeys.join(' / ')}）` : ''}`;

  bodyEl.innerHTML = `
    <div class="seg-tabs" style="margin-bottom:14px;" role="tablist">
      <button type="button" class="seg-tab ${_credState.mode === 'form' ? 'active' : ''}" data-cred-tab="form">表单模式</button>
      <button type="button" class="seg-tab ${_credState.mode === 'json' ? 'active' : ''}" data-cred-tab="json">JSON 导入</button>
    </div>

    <div id="cred-pane-form" style="display:${_credState.mode === 'form' ? 'flex' : 'none'};flex-direction:column;gap:12px;">
      ${fields.map((f) => {
        const ftype = f.type || 'text';
        const ph = f.placeholder || (ftype === 'password' ? '留空则不修改' : '可选');
        return `
          <div class="field" data-cred-field="${esc(f.key)}">
            <label class="field-label" for="cred-inp-${esc(f.key)}">
              ${esc(f.label)} ${f.required ? '<span class="text-danger">*</span>' : ''}
            </label>
            <input type="${esc(ftype)}" class="input mono" id="cred-inp-${esc(f.key)}" data-key="${esc(f.key)}" placeholder="${esc(ph)}" autocomplete="off">
            ${f.hint ? `<span class="field-hint">${esc(f.hint)}</span>` : ''}
            <span class="field-err" data-cred-err="${esc(f.key)}"></span>
          </div>
        `;
      }).join('')}
      ${(schema?.readonlyFields || []).length ? `
        <div class="quota-box">
          <span class="muted">只读字段（自动读取，无需填写）: ${schema.readonlyFields.map(esc).join(', ')}</span>
        </div>
      ` : ''}
    </div>

    <div id="cred-pane-json" style="display:${_credState.mode === 'json' ? 'flex' : 'none'};flex-direction:column;gap:8px;">
      <div class="field">
        <label class="field-label" for="cred-json-ta">粘贴凭据 JSON 对象</label>
        <textarea class="textarea mono" id="cred-json-ta" rows="7" placeholder='{"token": "..."}'></textarea>
        <span class="field-hint">${esc(jsonHint)}</span>
      </div>
    </div>
  `;

  bodyEl.querySelectorAll('[data-cred-tab]').forEach((btn) => {
    btn.addEventListener('click', () => {
      _credState.mode = btn.getAttribute('data-cred-tab') || 'form';
      bodyEl.querySelectorAll('[data-cred-tab]').forEach((b) => {
        b.classList.toggle('active', b.getAttribute('data-cred-tab') === _credState.mode);
      });
      const fp = bodyEl.querySelector('#cred-pane-form');
      const jp = bodyEl.querySelector('#cred-pane-json');
      if (fp) fp.style.display = _credState.mode === 'form' ? 'flex' : 'none';
      if (jp) jp.style.display = _credState.mode === 'json' ? 'flex' : 'none';
    });
  });
}

async function submitCredential() {
  if (_credState.saving || _credState.loading) return;
  const bodyEl = _credOverlay?.querySelector('#cred-modal-body');
  if (!bodyEl) return;

  if (_credState.singleSecret) {
    const val = (bodyEl.querySelector('#cred-single-input')?.value || '').trim();
    _credState.saving = true;
    renderCredSaveBtn(true);
    setCredStatus('保存中…');
    try {
      await apiJson(`/api/secrets/${encodeURIComponent(_credState.label)}`, {
        method: 'PUT',
        body: { value: val },
      });
      toast(`已更新 ${_credState.label} 凭据`, 'ok');
      if (_credState.onSaved) await _credState.onSaved(_credState.label, true);
      closeCredentialModal();
    } catch (err) {
      setCredStatus(`保存失败: ${err.message}`, 'err');
    } finally {
      _credState.saving = false;
      renderCredSaveBtn(false);
    }
    return;
  }

  const schema = _credState.schema;
  if (!schema) return;
  let data = {};

  if (_credState.mode === 'form') {
    const errs = [];
    for (const f of schema.fields || []) {
      const inp = bodyEl.querySelector(`input[data-key="${CSS.escape(f.key)}"]`);
      const errEl = bodyEl.querySelector(`[data-cred-err="${CSS.escape(f.key)}"]`);
      if (!inp) continue;
      const val = (inp.value || '').trim();
      inp.classList.remove('field-error');
      if (errEl) errEl.textContent = '';
      if (!val) continue;
      if (f.pattern) {
        try {
          const re = new RegExp(f.pattern);
          if (!re.test(val)) {
            inp.classList.add('field-error');
            if (errEl) errEl.textContent = '格式不符';
            errs.push(`${f.label} 格式不符`);
            continue;
          }
        } catch (_e) {}
      }
      data[f.key] = val;
    }
    if (errs.length) {
      setCredStatus(errs.join('；'), 'err');
      return;
    }
    if (Object.keys(data).length === 0) {
      setCredStatus('未填写任何字段（留空 = 不修改）', 'err');
      return;
    }
  } else {
    const raw = (bodyEl.querySelector('#cred-json-ta')?.value || '').trim();
    if (!raw) {
      setCredStatus('请输入 JSON', 'err');
      return;
    }
    try {
      data = JSON.parse(raw);
    } catch (err) {
      setCredStatus(`JSON 解析失败: ${err.message}`, 'err');
      return;
    }
    if (!data || typeof data !== 'object' || Array.isArray(data)) {
      setCredStatus('JSON 必须是对象', 'err');
      return;
    }
  }

  _credState.saving = true;
  renderCredSaveBtn(true);
  setCredStatus('保存中…');
  try {
    const r = await apiJson(`/api/secrets/${encodeURIComponent(_credState.label)}/bulk`, {
      method: 'PUT',
      body: { data },
    });
    toast(`已保存 ${_credState.label} 凭据 (${r.imported ?? 0} 个字段)`, 'ok');
    if (_credState.onSaved) await _credState.onSaved(_credState.label, true);
    closeCredentialModal();
  } catch (err) {
    setCredStatus(`保存失败: ${err.message}`, 'err');
  } finally {
    _credState.saving = false;
    renderCredSaveBtn(false);
  }
}

function renderCredSaveBtn(saving) {
  const btn = _credOverlay?.querySelector('#cred-save-btn');
  if (!btn) return;
  btn.disabled = saving;
  btn.textContent = saving ? '保存中…' : '保存凭据';
}

// ── CodeBuddy ACP 档位配置 Modal ──
let _acpOverlay = null;
let _acpTrigger = null;
let _acpState = {
  loading: false,
  refreshing: false,
  saving: false,
  error: '',
  cfg: null,
  quotaStatus: null,
  quotaLoading: false,
};

function ensureCbAcpModal() {
  if (_acpOverlay) return _acpOverlay;
  const ov = document.createElement('div');
  ov.id = 'cbacp-modal';
  ov.className = 'modal-overlay';
  ov.setAttribute('role', 'dialog');
  ov.setAttribute('aria-modal', 'true');
  ov.setAttribute('aria-labelledby', 'cbacp-modal-title');
  ov.innerHTML = `
    <div class="modal modal-wide">
      <div class="modal-head">
        <h3 class="modal-title" id="cbacp-modal-title">CodeBuddy ACP 模型档位</h3>
        <button type="button" class="btn btn-icon btn-sm" id="cbacp-close-btn" aria-label="关闭">${icon('x', 15)}</button>
      </div>
      <div class="modal-body" id="cbacp-modal-body"></div>
      <div class="modal-foot">
        <span class="modal-status" id="cbacp-modal-status"></span>
        <button type="button" class="btn" id="cbacp-cancel-btn">取消</button>
        <button type="button" class="btn btn-primary" id="cbacp-save-btn">保存档位</button>
      </div>
    </div>
  `;
  ov.addEventListener('click', (e) => {
    if (e.target === ov) closeCbAcpModal();
  });
  ov.querySelector('#cbacp-close-btn').addEventListener('click', closeCbAcpModal);
  ov.querySelector('#cbacp-cancel-btn').addEventListener('click', closeCbAcpModal);
  ov.querySelector('#cbacp-save-btn').addEventListener('click', saveCbAcp);
  document.body.appendChild(ov);
  _acpOverlay = ov;
  return ov;
}

export async function openCbAcpModal(triggerEl = null) {
  const ov = ensureCbAcpModal();
  _acpTrigger = triggerEl && typeof triggerEl.focus === 'function'
    ? triggerEl
    : (document.activeElement && document.activeElement !== document.body ? document.activeElement : null);

  _acpState = {
    loading: true,
    refreshing: false,
    saving: false,
    error: '',
    cfg: null,
    quotaStatus: null,
    quotaLoading: true,
  };
  ov.classList.add('open');
  pushOverlay('cbacp-modal', closeCbAcpModal);
  renderCbAcp();

  try {
    _acpState.cfg = await apiJson('/api/codebuddy-acp/config?refresh=false');
  } catch (err) {
    _acpState.error = err.message || String(err);
  } finally {
    _acpState.loading = false;
    renderCbAcp();
  }

  // Non-blocking quota fetch
  apiJson('/api/crack/codebuddy/status')
    .then((st) => {
      _acpState.quotaStatus = st;
    })
    .catch((err) => {
      _acpState.quotaStatus = { error: err.message || String(err) };
    })
    .finally(() => {
      _acpState.quotaLoading = false;
      const qBox = _acpOverlay?.querySelector('#cbacp-quota-box');
      if (qBox) qBox.innerHTML = renderCbAcpQuota(_acpState.quotaStatus, _acpState.quotaLoading);
    });
}

export function closeCbAcpModal() {
  if (!_acpOverlay || !_acpOverlay.classList.contains('open')) return;
  _acpOverlay.classList.remove('open');
  popOverlay('cbacp-modal');
  const trig = _acpTrigger;
  _acpTrigger = null;
  if (trig && typeof trig.focus === 'function' && document.contains(trig)) {
    try { trig.focus(); } catch (_e) {}
  }
}

function renderCbAcpQuota(st, loading) {
  if (loading) return '<span class="muted">积分状态加载中…</span>';
  if (!st) return '<span class="muted">暂无积分数据</span>';
  if (st.error) return `<span class="text-danger">积分状态加载失败: ${esc(st.error)}</span>`;
  const accounts = Array.isArray(st.accounts) && st.accounts.length ? st.accounts : [st];
  const lines = [];
  for (const acct of accounts) {
    const label = acct.account && acct.account !== '—' ? acct.account : `CodeBuddy${acct.slot ? ` #${acct.slot}` : ''}`;
    if (acct.error) {
      lines.push(`<div><strong>${esc(label)}</strong>: <span class="text-danger">${esc(acct.error)}</span></div>`);
      continue;
    }
    for (const q of acct.quota || []) {
      if (q.error) {
        lines.push(`<div><strong>${esc(label)}</strong>: <span class="text-danger">${esc(q.error)}</span></div>`);
      } else {
        const limit = Number(q.limit) || 0;
        const used = Number(q.used) || 0;
        const remain = q.remain !== undefined && q.remain !== null ? Number(q.remain) : Math.max(limit - used, 0);
        lines.push(`<div><strong>${esc(q.name || '积分包')}</strong> (${esc(label)}): <span class="mono">${esc(used)} / ${esc(limit)}</span> · 剩 <span class="mono text-ok">${esc(remain)}</span></div>`);
      }
    }
  }
  const ck = st.checkin || {};
  if (ck.energy !== undefined) {
    lines.push(`<div>成长体系 energy: <strong class="mono">${esc(ck.energy)}</strong> · 等级 ${esc(ck.level || '-')} · 任务 ${esc(ck.completedTasks || 0)}/${esc(ck.totalTasks || 0)}</div>`);
  }
  return lines.length ? lines.join('') : '<span class="muted">暂无积分数据</span>';
}

function cbacpSelectHtml(id, models, current) {
  let inPool = false;
  const opts = (models || []).map((m) => {
    const mid = m?.id != null ? String(m.id) : '';
    if (mid === current) inPool = true;
    const rate = m.credits === 0 || m.credits === '0.0' || m.credits === '0' ? '0' : m.credits;
    const tag = m.billing === 'free'
      ? '免费'
      : (rate !== null && rate !== undefined && rate !== 'null' ? `收费 x${rate}` : '收费');
    return `<option value="${esc(mid)}" ${mid === current ? 'selected' : ''}>${esc(mid)} — ${esc(tag)}${m.note || m.name ? ` · ${esc(m.note || m.name)}` : ''}</option>`;
  });
  if (current && !inPool) {
    opts.unshift(`<option value="${esc(current)}" selected>${esc(current)} — (自定义)</option>`);
  }
  return `<select class="select mono" id="${esc(id)}" style="width:100%;">${opts.join('')}</select>`;
}

function renderCbAcp() {
  if (!_acpOverlay) return;
  const bodyEl = _acpOverlay.querySelector('#cbacp-modal-body');
  const saveBtn = _acpOverlay.querySelector('#cbacp-save-btn');
  if (!bodyEl) return;

  if (saveBtn) {
    saveBtn.disabled = _acpState.loading || _acpState.saving || Boolean(_acpState.error);
    saveBtn.textContent = _acpState.saving ? '保存中…' : '保存档位';
  }

  if (_acpState.loading) {
    bodyEl.innerHTML = `
      <div style="display:flex;flex-direction:column;gap:10px;">
        <div class="skel skel-lg"></div>
        <div class="skel"></div>
        <div class="skel skel-lg"></div>
      </div>
    `;
    return;
  }

  if (_acpState.error) {
    bodyEl.innerHTML = `
      <div class="banner banner-danger">
        <span class="banner-ico">${icon('alert', 16)}</span>
        <div class="banner-body">${esc(_acpState.error)}</div>
      </div>
    `;
    return;
  }

  const cfg = _acpState.cfg || {};
  const ag = cfg.agent || {};
  bodyEl.innerHTML = `
    <div style="display:flex;flex-direction:column;gap:14px;">
      <div class="quota-box" id="cbacp-quota-box">${renderCbAcpQuota(_acpState.quotaStatus, _acpState.quotaLoading)}</div>

      <div style="display:flex;align-items:center;justify-content:space-between;gap:10px;flex-wrap:wrap;">
        <span class="muted" style="font-size:12px;">${esc(cfg.billingNote || '保存后 MCP server 热读生效（≤2s）')}</span>
        <button type="button" class="btn btn-sm" id="cbacp-refresh-cat" ${_acpState.refreshing ? 'disabled' : ''}>
          ${icon('refresh', 13)} ${_acpState.refreshing ? '刷新中 (20–60s)…' : '刷新费率目录'}
        </button>
      </div>

      ${[
        ['pro', 'pro — 能力档（复杂重构 / 多文件）'],
        ['flash', 'flash — 速度档（简单任务 / 单文件）'],
      ].map(([tier, label]) => {
        const t = cfg[tier] || {};
        return `
          <div class="card">
            <div class="section-title" style="margin-bottom:4px;">${esc(label)}</div>
            <div class="form-grid">
              <label class="field">
                <span class="field-label">默认免费模型</span>
                ${cbacpSelectHtml(`cbacp-${tier}-default`, cfg.models, t.default_model || '')}
              </label>
              <label class="field">
                <span class="field-label">收费降级模型</span>
                ${cbacpSelectHtml(`cbacp-${tier}-fallback`, cfg.models, t.fallback_model || '')}
              </label>
            </div>
          </div>
        `;
      }).join('')}

      <div class="card">
        <div class="section-title" style="margin-bottom:4px;">执行 Agent 配置</div>
        <div style="display:flex;flex-direction:column;gap:10px;">
          <div style="display:flex;align-items:flex-end;gap:12px;flex-wrap:wrap;">
            <label class="field" style="flex:1;min-width:180px;">
              <span class="field-label">Agent 名称</span>
              <input type="text" class="input mono" id="cbacp-agent-name" value="${esc(ag.name || 'outsourcer')}" placeholder="outsourcer">
            </label>
            <label style="display:inline-flex;align-items:center;gap:8px;height:32px;cursor:pointer;">
              <input type="checkbox" id="cbacp-agent-enabled" ${ag.enabled !== false ? 'checked' : ''}>
              <span style="font-size:12.5px;">启用自定义 Agent</span>
            </label>
          </div>
          <label class="field">
            <span class="field-label">系统提示词 (Prompt)</span>
            <textarea class="textarea" id="cbacp-agent-prompt" rows="6">${esc(ag.prompt || '')}</textarea>
          </label>
        </div>
      </div>

      ${cfg.updatedAt ? `<div class="muted mono" style="font-size:11.5px;">上次保存: ${esc(cfg.updatedAt)}</div>` : ''}
    </div>
  `;

  const refreshBtn = bodyEl.querySelector('#cbacp-refresh-cat');
  refreshBtn?.addEventListener('click', async () => {
    if (_acpState.refreshing) return;
    _acpState.refreshing = true;
    refreshBtn.disabled = true;
    refreshBtn.innerHTML = `${icon('refresh', 13)} 刷新中 (20–60s)…`;
    let refreshed = false;
    try {
      _acpState.cfg = await apiJson('/api/codebuddy-acp/config?refresh=true');
      refreshed = true;
      toast('已刷新 CodeBuddy 模型费率目录', 'ok');
    } catch (err) {
      toast(`刷新失败: ${err.message}`, 'danger');
    } finally {
      _acpState.refreshing = false;
      if (refreshed && _acpOverlay?.classList.contains('open')) {
        renderCbAcp();
      } else if (document.contains(refreshBtn)) {
        refreshBtn.disabled = false;
        refreshBtn.innerHTML = `${icon('refresh', 13)} 刷新费率目录`;
      }
    }
  });
}

function renderCbAcpSaveBtn(saving) {
  const btn = _acpOverlay?.querySelector('#cbacp-save-btn');
  if (!btn) return;
  btn.disabled = saving || _acpState.loading || Boolean(_acpState.error);
  btn.textContent = saving ? '保存中…' : '保存档位';
}

async function saveCbAcp() {
  if (_acpState.saving || _acpState.loading) return;
  const bodyEl = _acpOverlay?.querySelector('#cbacp-modal-body');
  const statusEl = _acpOverlay?.querySelector('#cbacp-modal-status');
  if (!bodyEl) return;

  const payload = {
    pro: {
      default_model: bodyEl.querySelector('#cbacp-pro-default')?.value || '',
      fallback_model: bodyEl.querySelector('#cbacp-pro-fallback')?.value || '',
    },
    flash: {
      default_model: bodyEl.querySelector('#cbacp-flash-default')?.value || '',
      fallback_model: bodyEl.querySelector('#cbacp-flash-fallback')?.value || '',
    },
    agent: {
      name: bodyEl.querySelector('#cbacp-agent-name')?.value || 'outsourcer',
      enabled: Boolean(bodyEl.querySelector('#cbacp-agent-enabled')?.checked),
      prompt: bodyEl.querySelector('#cbacp-agent-prompt')?.value || '',
    },
  };

  _acpState.saving = true;
  renderCbAcpSaveBtn(true);
  if (statusEl) {
    statusEl.className = 'modal-status';
    statusEl.textContent = '保存中…';
  }
  try {
    await apiJson('/api/codebuddy-acp/config', { method: 'PUT', body: payload });
    toast('已保存 CodeBuddy ACP 档位配置（MCP server ≤2s 热生效）', 'ok');
    closeCbAcpModal();
  } catch (err) {
    if (statusEl) {
      statusEl.className = 'modal-status err';
      statusEl.textContent = `保存失败: ${err.message}`;
    }
  } finally {
    _acpState.saving = false;
    renderCbAcpSaveBtn(false);
  }
}
