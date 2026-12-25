import { esc } from '../app.js';

const ERROR_CODE_LABELS = {
  '400_client_error': '请求参数错误',
  'context_length_exceeded': '上下文超长',
  '400_over_capacity': '容量不足',
  '401_auth': '凭据失效',
  '402_billing': '欠费',
  'quota_text': '配额耗尽',
  '403_forbidden': '禁止访问',
  '404_not_found': '资源不存在',
  '408_timeout': '请求超时',
  '408_persistent': '408 持续',
  '413_payload_too_large': '请求体过大',
  '422_validation': '参数校验失败',
  '429_rate_limit': '限流',
  '500_upstream': '上游 500',
  '502_bad_gateway': '网关错误',
  '503_unavailable': '服务不可用',
  '504_timeout': '网关超时',
  '524_origin_timeout': '源站超时',
  '529_overloaded': '上游过载',
  '5xx_persistent': '5xx 持续',
  'all_pools_exhausted': '池全部耗尽',
  'content_filter': '内容审核拦截',
  'unclassified': '未分类',
  'ConnectError': '连接失败',
  'ReadTimeout': '读取超时',
  'TimeoutError': '超时',
};

export function errorLabel(code) {
  const s = String(code ?? '');
  if (Object.prototype.hasOwnProperty.call(ERROR_CODE_LABELS, s)) {
    return ERROR_CODE_LABELS[s];
  }
  if (s.endsWith('_transient')) return '瞬时故障重试';
  return s || '未知';
}

function fmtCompact(n) {
  const num = Number(n || 0);
  if (num >= 1_000_000) return `${(num / 1_000_000).toFixed(2)}M`;
  if (num >= 10_000) return `${(num / 1_000).toFixed(1)}k`;
  return num.toLocaleString();
}

function renderBarChart(rows, getOk, getErr, getTotal) {
  if (!rows.length) {
    return '<div class="muted" style="padding:24px 0;text-align:center;">暂无趋势数据</div>';
  }
  const maxTotal = Math.max(1, ...rows.map((r) => Math.max(0, Number(getTotal(r) || 0))));
  const firstDate = rows[0]?.date || '';
  const lastDate = rows[rows.length - 1]?.date || '';

  return `
    <div class="chart-bars" role="img" aria-label="每日请求趋势柱状图">
      ${rows.map((r) => {
        const ok = Math.max(0, Number(getOk(r) || 0));
        const err = Math.max(0, Number(getErr(r) || 0));
        const total = Math.max(ok + err, Number(getTotal(r) || 0));
        const okH = total > 0 ? Math.max(2, Math.round((ok / maxTotal) * 100)) : 0;
        const errH = err > 0 ? Math.max(2, Math.round((err / maxTotal) * 100)) : 0;
        const tip = `${r.date}: 请求 ${total} / 成功 ${ok} / 错误 ${err}`;
        return `
          <div class="chart-col" title="${esc(tip)}">
            ${errH > 0 ? `<div class="chart-bar-err" style="height:${errH}%"></div>` : ''}
            ${okH > 0 ? `<div class="chart-bar-ok" style="height:${okH}%"></div>` : '<div class="chart-bar-ok" style="height:2px;opacity:0.25;"></div>'}
          </div>
        `;
      }).join('')}
    </div>
    <div class="chart-labels">
      <span>${esc(firstDate)}</span>
      <span>${esc(lastDate)}</span>
    </div>
  `;
}

function mergeErrorTypes(rows) {
  const counts = {};
  for (const r of rows) {
    const et = r?.error_types;
    if (!et || typeof et !== 'object') continue;
    for (const [k, v] of Object.entries(et)) {
      const n = Number(v || 0);
      if (n > 0) counts[k] = (counts[k] || 0) + n;
    }
  }
  return Object.entries(counts).sort((a, b) => b[1] - a[1]);
}

function renderHistogram(title, entries) {
  if (!entries.length) {
    return `
      <div class="card">
        <div class="section-title" style="margin-bottom:4px;">${esc(title)}</div>
        <div class="muted" style="font-size:12px;">统计周期内无错误记录</div>
      </div>
    `;
  }
  const maxVal = Math.max(1, entries[0][1]);
  return `
    <div class="card">
      <div class="section-title" style="margin-bottom:6px;">${esc(title)}</div>
      <div style="display:flex;flex-direction:column;gap:8px;">
        ${entries.slice(0, 12).map(([code, count]) => {
          const pct = Math.max(4, Math.round((count / maxVal) * 100));
          const lbl = errorLabel(code);
          return `
            <div style="display:flex;flex-direction:column;gap:3px;">
              <div class="quota-row" style="font-size:12px;">
                <span>${esc(lbl)} ${lbl !== code ? `<span class="mono muted" style="font-size:11px;">(${esc(code)})</span>` : ''}</span>
                <span class="mono">${count.toLocaleString()}</span>
              </div>
              <div class="progress-track">
                <div class="progress-fill" style="width:${pct}%;background:var(--danger);"></div>
              </div>
            </div>
          `;
        }).join('')}
      </div>
    </div>
  `;
}

export function createUsageView() {
  let _days = 7; // 7 | 30
  let _container = null;
  let _snapshot = null;

  function render() {
    if (!_container) return;
    if (!_snapshot) {
      _container.innerHTML = '<div class="card"><div class="skel skel-lg"></div><div class="skel"></div></div>';
      return;
    }

    const trends = _snapshot.trends || {};
    const usageRows = _days === 30 ? (trends.usage30 || []) : (trends.usage7 || []);
    const anthRows = _days === 30 ? (trends.anthropic30 || []) : (trends.anthropic7 || []);
    const aggRows = _days === 30 ? (trends.aggregator30 || []) : (trends.aggregator7 || []);

    const uReq = usageRows.reduce((s, r) => s + Number(r.requests || 0), 0);
    const uOk = usageRows.reduce((s, r) => s + Number(r.ok || 0), 0);
    const uErr = usageRows.reduce((s, r) => s + Number(r.err || 0), 0);
    const u429 = usageRows.reduce((s, r) => s + Number(r.translated429 || 0), 0);
    const uPromptTok = usageRows.reduce((s, r) => s + Number(r.prompt_tokens || 0), 0);
    const uCompTok = usageRows.reduce((s, r) => s + Number(r.completion_tokens || 0), 0);

    const aReq = anthRows.reduce((s, r) => s + Number(r.total_requests || 0), 0);
    const aOk = anthRows.reduce((s, r) => s + Number(r.passthrough_ok || 0), 0);
    const aErr = anthRows.reduce((s, r) => s + Number(r.passthrough_error || 0), 0);

    const gReq = aggRows.reduce((s, r) => s + Number(r.requests || 0), 0);
    const gOk = aggRows.reduce((s, r) => s + Number(r.ok || 0), 0);
    const gDeg = aggRows.reduce((s, r) => s + Number(r.degraded || 0), 0);
    const gErr = aggRows.reduce((s, r) => s + Number(r.err || 0), 0);
    const gLatSum = aggRows.reduce((s, r) => s + Number(r.latency_sum_ms || 0), 0);
    const gLatCnt = aggRows.reduce((s, r) => s + Number(r.latency_count || 0), 0);
    const gAvgMs = gLatCnt > 0 ? Math.round(gLatSum / gLatCnt) : 0;

    const usageErrors = mergeErrorTypes(usageRows);
    const aggErrors = mergeErrorTypes(aggRows);

    _container.innerHTML = `
      <div class="section-head">
        <h2 class="section-title">用量与错误分类统计</h2>
        <div class="seg-tabs" role="tablist" aria-label="统计时间窗">
          <button type="button" class="seg-tab ${_days === 7 ? 'active' : ''}" data-usage-days="7">近 7 天</button>
          <button type="button" class="seg-tab ${_days === 30 ? 'active' : ''}" data-usage-days="30">近 30 天</button>
        </div>
      </div>

      <div class="section">
        <div class="card">
          <div class="section-head" style="margin-bottom:4px;">
            <h3 class="section-title">底层端口直连汇总 (usage_daily · 近 ${_days} 天)</h3>
            <span class="mono muted" style="font-size:12px;">
              请求 ${fmtCompact(uReq)} · 成功 ${fmtCompact(uOk)} · 错误 ${fmtCompact(uErr)} · 429 ${fmtCompact(u429)}
            </span>
          </div>
          <div class="kpi-grid" style="margin-bottom:8px;">
            <div class="kpi-tile">
              <span class="kpi-label">总请求</span>
              <span class="kpi-value" style="font-size:20px;">${fmtCompact(uReq)}</span>
            </div>
            <div class="kpi-tile">
              <span class="kpi-label">Prompt Tokens</span>
              <span class="kpi-value" style="font-size:20px;">${fmtCompact(uPromptTok)}</span>
            </div>
            <div class="kpi-tile">
              <span class="kpi-label">Completion Tokens</span>
              <span class="kpi-value" style="font-size:20px;">${fmtCompact(uCompTok)}</span>
            </div>
            <div class="kpi-tile">
              <span class="kpi-label">429 翻译 / 错误</span>
              <span class="kpi-value" style="font-size:20px;">${fmtCompact(u429)} <span class="muted" style="font-size:14px;">/ ${fmtCompact(uErr)}</span></span>
            </div>
          </div>
          ${renderBarChart(usageRows, (r) => r.ok, (r) => r.err, (r) => r.requests)}
        </div>
      </div>

      <div class="card-grid-2 section">
        <div class="card">
          <div class="section-head" style="margin-bottom:4px;">
            <h3 class="section-title">8081 Anthropic 翻译入口 (近 ${_days} 天)</h3>
          </div>
          <div class="mono muted" style="font-size:12px;margin-bottom:6px;">
            请求 ${fmtCompact(aReq)} · 成功 ${fmtCompact(aOk)} · 错误 ${fmtCompact(aErr)}
          </div>
          ${renderBarChart(anthRows, (r) => r.passthrough_ok, (r) => r.passthrough_error, (r) => r.total_requests)}
        </div>

        <div class="card">
          <div class="section-head" style="margin-bottom:4px;">
            <h3 class="section-title">8080 聚合网关 (近 ${_days} 天)</h3>
          </div>
          <div class="mono muted" style="font-size:12px;margin-bottom:6px;">
            请求 ${fmtCompact(gReq)} · 成功 ${fmtCompact(gOk)} · 降级 ${fmtCompact(gDeg)} · 错误 ${fmtCompact(gErr)} · 平均延迟 ${gAvgMs ? `${gAvgMs}ms` : '—'}
          </div>
          ${renderBarChart(aggRows, (r) => r.ok, (r) => Number(r.err || 0) + Number(r.degraded || 0), (r) => r.requests)}
        </div>
      </div>

      <div class="card-grid-2">
        ${renderHistogram(`底层端口错误分布 (近 ${_days} 天)`, usageErrors)}
        ${renderHistogram(`8080 聚合错误分布 (近 ${_days} 天)`, aggErrors)}
      </div>
    `;

    _container.querySelectorAll('[data-usage-days]').forEach((btn) => {
      btn.addEventListener('click', () => {
        _days = Number(btn.getAttribute('data-usage-days')) === 30 ? 30 : 7;
        render();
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

  return { mount, updateSnapshot };
}
