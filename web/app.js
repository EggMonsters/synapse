(() => {
  'use strict';

  const POLL_INTERVAL_MS = 3000;
  const LOW_SAMPLE_THRESHOLD = 3;

  const EFFORTS = ['none', 'low', 'medium', 'high'];
  const KINDS = ['plan', 'code', 'fix', 'review', 'docs'];

  const KIND_LABELS = {
    auto: '自动',
    plan: '规划',
    code: '编码',
    fix: '修复',
    review: '审查',
    docs: '文档'
  };

  const EFFORT_LABELS = {
    auto: '自适应',
    default: '服务默认',
    none: '关闭',
    low: '低',
    medium: '中',
    high: '高'
  };

  const STATUS_LABELS = {
    queued: '排队中',
    running: '运行中',
    review: '待验收',
    passed: '已通过',
    failed: '已失败',
    paused: '已暂停',
    escalated: '待求助',
    cancelled: '已取消'
  };

  const STRATEGY_LABELS = {
    direct: '直接实现',
    plan_first: '先规划再实现',
    test_first: '测试驱动',
    example_guided: '示例对照',
    multi_candidate: '多方案择优',
    debug_loop: '报错定向修复',
    decompose: '任务拆分',
    rollback_retry: '回滚换路',
    experience_reuse: '复用经验'
  };

  const SCHEDULER_MODE_LABELS = {
    async: '完整混合 · 异步预判',
    sync: '完整混合 · 同步决策',
    rules: '实验 · 仅 Python',
    jev_only: '实验 · 仅 Jev',
    direct: '实验 · 无中间层直连'
  };

  const VIEW_META = {
    overview: {
      title: '任务总览',
      subtitle: '查看队列、验收结果和模型表现'
    },
    lab: {
      title: '能力评估',
      subtitle: '比较同一组任务在不同推理强度下的表现'
    },
    profile: {
      title: '模型档案',
      subtitle: '按任务类型查看通过率、耗时和用量'
    },
    analytics: {
      title: '数据分析',
      subtitle: '查看真实效能统计、高端 AI 求助队列与实时事件日志'
    },
    monitor: {
      title: '性能监视器',
      subtitle: '本机 CPU / 内存 / GPU 实时曲线、框架通信 APM 与任务阶段耗时拆解'
    },
    research: {
      title: 'Alpha 与研究模式',
      subtitle: '完全离线脱敏实验包导出与多测试者本地合并分析'
    }
  };

  const state = {
    data: {
      model: { id: '', online: false, context: 0, url: '', error: '' },
      tasks: [],
      profiles: [],
      jev: false,
      pool_mode: 'single',
      workers: [],
      scheduler: null,
      strategy_mode: 'LOCAL_FIRST',
      local_only_projects: [],
      high_end_daily_budget: 0,
      solver: null,
      buffer: null,
      events: [],
      escalations_open: 0
    },
    loaded: false,
    connectionError: '',
    lastSyncedAt: null,
    stateEtag: '',
    activeView: 'overview',
    selectedLabEffort: 'medium',
    lastEnabledLabEffort: 'medium',
    filters: {
      search: '',
      status: 'all',
      kind: 'all',
      project: 'all'
    },
    labFilters: {
      effort: 'all',
      status: 'all'
    },
    analytics: {
      data: null,
      escalations: [],
      escalationsOpenCount: 0,
      events: [],
      buffer: null,
      loading: false,
      loaded: false,
      error: '',
      lastLoadedAt: null,
      filters: {
        project: 'all',
        days: 'all',
        model: 'all',
        kind: 'all'
      },
      escStatusFilter: 'all',
      eventLevelFilter: 'all',
      openResolveIds: {},
      resolveDrafts: {},
      resolveResume: {}
    },
    activeDrawerTaskId: null,
    lastDrawerSignature: '',
    drawerContextCache: {},
    followupParentTask: null,
    isFetching: false,
    pollTimer: null
  };

  /* ---------- Safe HTML Escaping & Formatting ---------- */

  function escapeHtml(value) {
    if (value === null || value === undefined) return '';
    return String(value)
      .replace(/&/g, '&amp;')
      .replace(/</g, '&lt;')
      .replace(/>/g, '&gt;')
      .replace(/"/g, '&quot;')
      .replace(/'/g, '&#39;');
  }

  function formatDuration(ms) {
    const n = Number(ms);
    if (!Number.isFinite(n) || n <= 0) return '—';
    if (n < 1000) return `${Math.round(n)} ms`;
    if (n < 60000) return `${(n / 1000).toFixed(1)} s`;
    const mins = Math.floor(n / 60000);
    const secs = Math.round((n % 60000) / 1000);
    return `${mins}m ${secs}s`;
  }

  function formatTokens(tokens) {
    const n = Number(tokens);
    if (!Number.isFinite(n) || n <= 0) return '—';
    if (n >= 1000000) return `${(n / 1000000).toFixed(2)}M`;
    if (n >= 10000) return `${(n / 1000).toFixed(1)}k`;
    return n.toLocaleString('zh-CN');
  }

  function toNonNegInt(value) {
    const n = Number(value);
    if (!Number.isFinite(n) || n <= 0) return 0;
    return Math.floor(n);
  }

  function formatTokenCount(tokens) {
    const n = Number(tokens);
    if (!Number.isFinite(n) || n <= 0) return '0';
    return formatTokens(n);
  }

  function formatPrefixCache(promptTokens, cachedTokens, samples = null) {
    if (samples !== null && toNonNegInt(samples) <= 0) {
      return '暂无上报';
    }
    const prompt = Number(promptTokens);
    const cached = Number(cachedTokens);
    const hasPrompt = Number.isFinite(prompt) && prompt >= 0;
    const hasCached = Number.isFinite(cached) && cached >= 0;
    if (!hasPrompt && !hasCached) return '暂无上报';

    let text = '';
    if (hasPrompt && hasCached) {
      const pct = prompt > 0 ? Math.min(100, Math.max(0, Math.round((cached / prompt) * 100))) : 0;
      text = `${pct}% (${formatTokenCount(cached)}/${formatTokenCount(prompt)})`;
    } else if (hasCached) {
      text = `命中 ${formatTokenCount(cached)}`;
    } else {
      text = `输入 ${formatTokenCount(prompt)}`;
    }

    if (samples !== null) {
      text += ` · ${toNonNegInt(samples)} 次`;
    }
    return text;
  }

  function isEffortEnabled() {
    return state.data.model.effort !== false;
  }

  function getActiveEfforts() {
    return isEffortEnabled() ? EFFORTS : ['default'];
  }

  function getModelStatusInfo(model) {
    const hasCtx = Number(model.context) > 0;
    const ctxText = hasCtx ? formatContext(model.context) : '未上报';
    if (model.online) {
      return {
        badgeClass: 'badge-passed',
        label: '在线可用',
        shortLabel: '在线',
        dotClass: 'is-online',
        sub: hasCtx ? `在线 · ${ctxText} 上下文` : '在线 · 上下文未上报',
        meta: hasCtx ? `在线 · 上下文 ${ctxText}` : '在线 · 上下文未上报'
      };
    }
    if (model.error) {
      return {
        badgeClass: 'badge-review',
        label: '探测失败',
        shortLabel: '探测失败',
        dotClass: 'is-offline',
        sub: '探测失败（端点可能不支持 /models），仍可尝试执行',
        meta: `探测失败 · ${model.error}`
      };
    }
    return {
      badgeClass: 'badge-failed',
      label: '离线不可达',
      shortLabel: '离线',
      dotClass: 'is-offline',
      sub: '服务离线，请检查端点',
      meta: '模型离线'
    };
  }

  function getPoolSummary() {
    const { pool_mode, workers } = state.data;
    const list = Array.isArray(workers) ? workers.filter(Boolean) : [];
    const enabled = list.filter((w) => w.enabled);
    const disabled = list.filter((w) => !w.enabled);
    const onlineCount = enabled.filter((w) => w.online).length;
    const totalActive = enabled.reduce((sum, w) => sum + toNonNegInt(w.active), 0);
    const totalConc = enabled.reduce((sum, w) => sum + Math.max(1, toNonNegInt(w.concurrency || 1)), 0);
    return {
      isPool: pool_mode === 'pool',
      all: list,
      enabled,
      disabled,
      onlineCount,
      totalActive,
      totalConc
    };
  }

  function getWorkerStatusInfo(w) {
    const cooldown = toNonNegInt(w && w.cooldown);
    const budget = toNonNegInt(w && w.daily_budget);
    const usedTokens = toNonNegInt(w && w.daily_tokens);
    if (cooldown > 0) {
      return { badgeClass: 'badge-review', label: `冷却 ${cooldown}s`, dotClass: 'is-offline', error: '' };
    }
    if (budget > 0 && usedTokens >= budget) {
      return { badgeClass: 'badge-review', label: '已达日预算', dotClass: 'is-offline', error: '' };
    }
    if (w && w.online) {
      return { badgeClass: 'badge-passed', label: '在线', dotClass: 'is-online', error: '' };
    }
    const err = String((w && w.error) || '').trim();
    if (!err || err === '检测中') {
      return { badgeClass: 'badge-queued', label: '检测中', dotClass: 'is-offline', error: '' };
    }
    return { badgeClass: 'badge-review', label: '探测失败', dotClass: 'is-offline', error: err };
  }

  function renderPoolRowsHtml(detailed = false) {
    const pool = getPoolSummary();
    if (!pool.isPool) return '';
    const { enabled, disabled, onlineCount, totalActive, totalConc } = pool;
    const modeRow = `
      <div class="model-kv-row">
        <span class="model-kv-key">执行模式</span>
        <span class="model-kv-val model-kv-val-wrap">
          <span class="badge badge-running"><span class="badge-dot"></span>异构并行池 · ${enabled.length} 启用</span>
          <span class="mono" style="font-size: 12px; color: var(--ink-muted);">在线 ${onlineCount}/${enabled.length} · 并发 ${totalActive}/${totalConc}</span>
        </span>
      </div>
    `;
    if (!enabled.length) {
      return `
        ${modeRow}
        <div class="pool-workers-block">
          <div class="pool-workers-head">
            <span>并行 Worker 列表</span>
            <span class="badge badge-review">未启用 Worker</span>
          </div>
          ${disabled.length ? `<div class="pool-workers-paused">已停用：${escapeHtml(disabled.map((w) => w.name).join('、'))}</div>` : ''}
        </div>
      `;
    }
    const itemsHtml = enabled.map((w) => {
      const st = getWorkerStatusInfo(w);
      const active = toNonNegInt(w.active);
      const conc = Math.max(1, toNonNegInt(w.concurrency || 1));
      const parts = [`并发 ${active}/${conc}`];
      if (Number(w.context) > 0) parts.push(`上下文 ${formatContext(w.context)}`);
      if (toNonNegInt(w.daily_budget) > 0) {
        parts.push(`日预算 ${formatTokenCount(w.daily_tokens)}/${formatTokenCount(w.daily_budget)}`);
      } else if (detailed && (toNonNegInt(w.daily_calls) > 0 || toNonNegInt(w.daily_tokens) > 0)) {
        parts.push(`今日 ${toNonNegInt(w.daily_calls)} 次 · ${formatTokenCount(w.daily_tokens)} tok`);
      }
      if (detailed && toNonNegInt(w.timeout) > 0) {
        parts.push(`超时 ${toNonNegInt(w.timeout)}s`);
      }
      const modelHtml = w.model ? `<span class="pool-worker-model mono">${escapeHtml(w.model)}</span>` : '';
      const errHtml = detailed && st.error
        ? `<div class="pool-worker-err" title="${escapeHtml(st.error)}">${escapeHtml(st.error)}</div>`
        : '';
      return `
        <div class="pool-worker-item">
          <div class="pool-worker-top">
            <div class="pool-worker-title">
              <span class="status-dot ${st.dotClass}"></span>
              <span class="pool-worker-name">${escapeHtml(w.name)}</span>
              ${modelHtml}
            </div>
            <span class="badge ${st.badgeClass}"${st.error ? ` title="${escapeHtml(st.error)}"` : ''}>${escapeHtml(st.label)}</span>
          </div>
          <div class="pool-worker-meta mono">${escapeHtml(parts.join(' · '))}</div>
          ${errHtml}
        </div>
      `;
    }).join('');
    const pausedHtml = disabled.length
      ? `<div class="pool-workers-paused">未启用 (${disabled.length})：${escapeHtml(disabled.map((w) => w.name).join('、'))}</div>`
      : '';
    return `
      ${modeRow}
      <div class="pool-workers-block">
        <div class="pool-workers-head">
          <span>并行启用节点</span>
          <span class="pool-workers-summary mono">${escapeHtml(enabled.map((w) => w.name).join(' + '))}</span>
        </div>
        <div class="pool-workers-list">${itemsHtml}</div>
        ${pausedHtml}
      </div>
    `;
  }

  function renderJudgeRowHtml(jev, scheduler) {
    const modeKey = scheduler && typeof scheduler.mode === 'string' ? scheduler.mode : '';
    if (modeKey === 'rules') {
      return `
        <div class="model-kv-row">
          <span class="model-kv-key">决策模型</span>
          <span class="model-kv-val"><span class="pill-neutral">仅规则模式</span></span>
        </div>
      `;
    }
    const judgeName = scheduler && typeof scheduler.judge === 'string' ? scheduler.judge.trim() : '';
    const statusHtml = jev
      ? '<span class="badge badge-passed">在线</span>'
      : '<span class="pill-neutral">未就绪</span>';
    const valHtml = judgeName
      ? `<span class="mono">${escapeHtml(judgeName)}</span> ${statusHtml}`
      : (jev ? '<span class="badge badge-passed">已启用</span>' : '<span class="pill-neutral">未启用</span>');
    return `
      <div class="model-kv-row">
        <span class="model-kv-key">决策模型</span>
        <span class="model-kv-val model-kv-val-wrap">${valHtml}</span>
      </div>
    `;
  }

  function renderSchedulerRowsHtml(scheduler, detailed = false) {
    if (!scheduler || typeof scheduler !== 'object') return '';

    const modeKey = typeof scheduler.mode === 'string' ? scheduler.mode : '';
    const modeLabel = SCHEDULER_MODE_LABELS[modeKey] || modeKey || '—';
    const cacheText = formatPrefixCache(
      scheduler.prompt_tokens,
      scheduler.cached_tokens,
      scheduler.cache_samples
    );

    if (modeKey === 'rules') {
      const modeVal = detailed ? '仅规则（跳过外部决策）' : modeLabel;
      return `
        <div class="model-kv-row">
          <span class="model-kv-key">调度模式</span>
          <span class="model-kv-val"><span class="pill-neutral">${escapeHtml(modeVal)}</span></span>
        </div>
        <div class="model-kv-row">
          <span class="model-kv-key">会话前缀缓存</span>
          <span class="model-kv-val model-kv-val-wrap mono" title="${escapeHtml(cacheText)}">${escapeHtml(cacheText)}</span>
        </div>
      `;
    }

    const ready = toNonNegInt(scheduler.ready);
    const lookahead = toNonNegInt(scheduler.lookahead);
    const cooldown = toNonNegInt(scheduler.cooldown);
    const hasActive = scheduler.active !== null && scheduler.active !== undefined && scheduler.active !== '';
    const queueText = hasActive
      ? `分类中 #${scheduler.active}`
      : `就绪 ${ready}/${lookahead}`;

    if (!detailed) {
      const cooldownHtml = cooldown > 0
        ? `<span class="badge badge-review">冷却 ${escapeHtml(cooldown)}s</span>`
        : '正常';
      return `
        <div class="model-kv-row">
          <span class="model-kv-key">调度模式</span>
          <span class="model-kv-val model-kv-val-wrap mono" title="${escapeHtml(`${modeLabel} · ${queueText}`)}">${escapeHtml(modeLabel)} · ${escapeHtml(queueText)}</span>
        </div>
        <div class="model-kv-row">
          <span class="model-kv-key">熔断冷却</span>
          <span class="model-kv-val">${cooldownHtml}</span>
        </div>
        <div class="model-kv-row">
          <span class="model-kv-key">会话前缀缓存</span>
          <span class="model-kv-val model-kv-val-wrap mono" title="${escapeHtml(cacheText)}">${escapeHtml(cacheText)}</span>
        </div>
      `;
    }

    const hits = toNonNegInt(scheduler.hits);
    const calls = toNonNegInt(scheduler.calls);
    const failures = toNonNegInt(scheduler.failures);
    const fallback = toNonNegInt(scheduler.fallback);
    const artifactHits = toNonNegInt(scheduler.artifact_hits);
    const reorders = toNonNegInt(scheduler.cache_reorders);
    const artifactsStored = toNonNegInt(scheduler.artifacts);
    const cooldownTag = cooldown > 0
      ? `<span class="pill-neutral pill-low-sample">熔断 ${escapeHtml(cooldown)}s</span>`
      : '无熔断';
    const countsText = `决策缓存 ${hits} · 调用 ${calls} · 失败 ${failures} · 回退 ${fallback}`;
    const cacheMgrText = `结果缓存 ${artifactHits} (库 ${artifactsStored}) · 亲和调度 ${reorders}`;

    return `
      <div class="model-kv-row">
        <span class="model-kv-key">调度模式</span>
        <span class="model-kv-val model-kv-val-wrap mono">${escapeHtml(modeLabel)} · ${escapeHtml(queueText)} · ${cooldownTag}</span>
      </div>
      <div class="model-kv-row">
        <span class="model-kv-key">会话调度计数</span>
        <span class="model-kv-val model-kv-val-wrap mono" title="${escapeHtml(countsText)}">${escapeHtml(countsText)}</span>
      </div>
      <div class="model-kv-row">
        <span class="model-kv-key">缓存与亲和</span>
        <span class="model-kv-val model-kv-val-wrap mono" title="${escapeHtml(cacheMgrText)}">${escapeHtml(cacheMgrText)}</span>
      </div>
      <div class="model-kv-row">
        <span class="model-kv-key">会话前缀缓存</span>
        <span class="model-kv-val model-kv-val-wrap mono" title="${escapeHtml(cacheText)}">${escapeHtml(cacheText)}</span>
      </div>
    `;
  }

  function renderTaskCacheMetaHtml(task) {
    if (!task) return '';
    const hasPrompt = task.prompt_tokens !== null && task.prompt_tokens !== undefined;
    const hasCached = task.cached_tokens !== null && task.cached_tokens !== undefined;
    if (!hasPrompt && !hasCached) return '';
    const text = formatPrefixCache(
      hasPrompt ? task.prompt_tokens : NaN,
      hasCached ? task.cached_tokens : NaN
    );
    if (text === '暂无上报') return '';
    return `
      <div class="detail-meta-item detail-meta-item-wide">
        <span class="detail-meta-label">前缀缓存</span>
        <span class="detail-meta-value mono" title="${escapeHtml(text)}">${escapeHtml(text)}</span>
      </div>
    `;
  }

  function formatContext(ctx) {
    const n = Number(ctx);
    if (!Number.isFinite(n) || n <= 0) return '—';
    if (n >= 1024 && n % 1024 === 0) return `${n / 1024}K`;
    return n.toLocaleString('zh-CN');
  }

  function formatTime(iso) {
    if (!iso) return '—';
    const date = new Date(iso);
    if (Number.isNaN(date.getTime())) return '—';
    const diffSec = Math.floor((Date.now() - date.getTime()) / 1000);
    if (diffSec >= 0 && diffSec < 60) return '刚刚';
    if (diffSec >= 60 && diffSec < 3600) return `${Math.floor(diffSec / 60)} 分钟前`;
    if (diffSec >= 3600 && diffSec < 86400) return `${Math.floor(diffSec / 3600)} 小时前`;
    const pad = (v) => String(v).padStart(2, '0');
    return `${pad(date.getMonth() + 1)}-${pad(date.getDate())} ${pad(date.getHours())}:${pad(date.getMinutes())}`;
  }

  function formatFullTime(iso) {
    if (!iso) return '—';
    const date = new Date(iso);
    if (Number.isNaN(date.getTime())) return '—';
    const pad = (v) => String(v).padStart(2, '0');
    return `${date.getFullYear()}-${pad(date.getMonth() + 1)}-${pad(date.getDate())} ${pad(date.getHours())}:${pad(date.getMinutes())}:${pad(date.getSeconds())}`;
  }

  function getTaskDisplayTitle(task) {
    const title = (task.title || '').trim();
    if (title) return title;
    const prompt = (task.prompt || '').trim().replace(/\s+/g, ' ');
    if (prompt) return prompt.length > 56 ? `${prompt.slice(0, 56)}…` : prompt;
    return `未命名任务 #${Number(task.id) || 0}`;
  }

  function renderStatusBadge(status) {
    const safeStatus = STATUS_LABELS[status] ? status : 'queued';
    const label = STATUS_LABELS[safeStatus] || status || '未知';
    return `<span class="badge badge-${escapeHtml(safeStatus)}"><span class="badge-dot"></span>${escapeHtml(label)}</span>`;
  }

  function renderKindPill(kind) {
    const label = KIND_LABELS[kind] || kind || '—';
    return `<span class="pill-neutral">${escapeHtml(label)}</span>`;
  }

  function renderEffortText(effort, selected) {
    const req = EFFORT_LABELS[effort] || effort || '—';
    if (effort === 'auto' && selected) {
      const sel = EFFORT_LABELS[selected] || selected;
      return `${escapeHtml(req)}<span class="effort-arrow">→</span><strong>${escapeHtml(sel)}</strong>`;
    }
    if (selected && selected !== effort) {
      const sel = EFFORT_LABELS[selected] || selected;
      return `${escapeHtml(req)}<span class="effort-arrow">→</span>${escapeHtml(sel)}`;
    }
    return escapeHtml(req);
  }

  function showToast(message, type = 'default') {
    const container = document.getElementById('toast-container');
    if (!container) return;
    const el = document.createElement('div');
    el.className = `toast${type === 'error' ? ' is-error' : type === 'success' ? ' is-success' : ''}`;
    el.textContent = message;
    container.appendChild(el);
    window.setTimeout(() => {
      el.remove();
    }, 3400);
  }

  /* ---------- API Helpers ---------- */

  async function apiPost(url, payload) {
    const res = await fetch(url, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(payload || {})
    });
    let body = {};
    try {
      body = await res.json();
    } catch (_) {
      body = {};
    }
    if (!res.ok) {
      throw new Error(body.error || `请求失败 (HTTP ${res.status})`);
    }
    return body;
  }

  async function fetchState(manual = false) {
    if (state.isFetching) return;
    state.isFetching = true;
    const refreshIcon = document.getElementById('refresh-icon');
    if (manual && refreshIcon) refreshIcon.classList.add('is-spinning');

    try {
      const headers = {};
      if (!manual && state.stateEtag) {
        headers['If-None-Match'] = state.stateEtag;
      }
      const res = await fetch('/api/state', { cache: 'no-store', headers });
      if (res.status === 304) {
        const nextEtag = res.headers && typeof res.headers.get === 'function' ? res.headers.get('ETag') : '';
        if (nextEtag) state.stateEtag = nextEtag;
        state.connectionError = '';
        state.lastSyncedAt = new Date();
        renderConnectionBanner();
        const syncEl = document.getElementById('sync-status-text');
        if (syncEl) {
          const pad = (v) => String(v).padStart(2, '0');
          const t = state.lastSyncedAt;
          syncEl.textContent = `已同步 ${pad(t.getHours())}:${pad(t.getMinutes())}:${pad(t.getSeconds())}`;
        }
        return;
      }
      if (!res.ok) {
        let errText = `HTTP ${res.status}`;
        try {
          const errJson = await res.json();
          if (errJson && errJson.error) errText = errJson.error;
        } catch (_) {
          // ignore
        }
        throw new Error(errText);
      }
      const nextEtag = res.headers && typeof res.headers.get === 'function' ? res.headers.get('ETag') : '';
      if (nextEtag) state.stateEtag = nextEtag;
      const data = await res.json();
      const currentModel = data && data.model ? data.model : { id: '', online: false, context: 0, url: '', error: '' };
      state.data = {
        model: currentModel,
        tasks: Array.isArray(data && data.tasks) ? data.tasks : [],
        profiles: (Array.isArray(data && data.profiles) ? data.profiles : []).filter(
          (p) => p && p.model === currentModel.id && p.revision === currentModel.revision
        ),
        jev: Boolean(data && data.jev),
        pool_mode: (data && data.pool_mode) || 'single',
        workers: Array.isArray(data && data.workers) ? data.workers : [],
        scheduler: data && data.scheduler && typeof data.scheduler === 'object' ? data.scheduler : null,
        strategy_mode: (data && data.strategy_mode) || 'LOCAL_FIRST',
        local_only_projects: Array.isArray(data && data.local_only_projects) ? data.local_only_projects : [],
        high_end_daily_budget: Number(data && data.high_end_daily_budget) || 0,
        solver: data && data.solver && typeof data.solver === 'object' ? data.solver : null,
        buffer: data && data.buffer && typeof data.buffer === 'object' ? data.buffer : null,
        events: Array.isArray(data && data.events) ? data.events : [],
        escalations_open: toNonNegInt(data && data.escalations_open)
      };
      state.loaded = true;
      state.connectionError = '';
      state.lastSyncedAt = new Date();
      renderAll();
      window.SynapseMonitor?.updateStateSnapshot(data);
    } catch (err) {
      state.connectionError = err && err.message ? `无法获取服务状态：${err.message}` : '无法连接本地控制服务，正在重试...';
      renderConnectionBanner();
    } finally {
      state.isFetching = false;
      if (refreshIcon) refreshIcon.classList.remove('is-spinning');
    }
  }

  /* ---------- Aggregation Helpers (Strict Real Data) ---------- */

  function aggregateProfilesByEffort(profiles) {
    const activeEfforts = getActiveEfforts();
    const map = {};
    activeEfforts.forEach((effort) => {
      map[effort] = {
        effort,
        total: 0,
        passed: 0,
        weightedMs: 0,
        tokens: 0
      };
    });

    profiles.forEach((p) => {
      if (!p || !map[p.effort]) return;
      const total = Number(p.total) || 0;
      const passed = Number(p.passed) || 0;
      const avgMs = Number(p.avg_ms) || 0;
      const tokens = Number(p.tokens) || 0;
      const bucket = map[p.effort];
      bucket.total += total;
      bucket.passed += passed;
      bucket.weightedMs += avgMs * total;
      bucket.tokens += tokens;
    });

    return activeEfforts.map((effort) => {
      const b = map[effort];
      return {
        effort,
        total: b.total,
        passed: b.passed,
        rate: b.total > 0 ? Math.round((b.passed / b.total) * 100) : null,
        avgMs: b.total > 0 ? b.weightedMs / b.total : 0,
        tokens: b.tokens
      };
    });
  }

  function renderEffortBarsHtml(profiles) {
    const rows = aggregateProfilesByEffort(profiles);
    const totalSamples = rows.reduce((sum, r) => sum + r.total, 0);

    if (totalSamples === 0) {
      return `
        <div class="empty-state" style="padding: 26px 12px;">
          <div class="empty-icon">
            <svg width="20" height="20" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.6" stroke-linecap="round" stroke-linejoin="round">
              <path d="M18 20V10M12 20V4M6 20v-6"/>
            </svg>
          </div>
          <p class="empty-title">暂无实测样本</p>
          <p class="empty-desc">完成工程任务或运行能力评估套件后，此处将呈现各推理档位的真实通过率与耗时。</p>
        </div>
      `;
    }

    return `<div class="effort-bars">${rows.map((r) => {
      const hasData = r.total > 0;
      const pct = hasData ? r.rate : 0;
      const fillClass = !hasData ? 'is-empty' : pct < 60 ? 'is-low-rate' : '';
      const lowTag = hasData && r.total < LOW_SAMPLE_THRESHOLD
        ? ' <span class="pill-neutral pill-low-sample">样本少</span>'
        : '';
      return `
        <div class="effort-bar-row">
          <div class="effort-bar-label">
            <span class="effort-bar-name">${escapeHtml(EFFORT_LABELS[r.effort])}</span>
            <span class="effort-bar-code">${escapeHtml(r.effort)}</span>
          </div>
          <div class="effort-bar-track-wrap">
            <div class="effort-bar-track" aria-label="${escapeHtml(EFFORT_LABELS[r.effort])} 档位通过率 ${hasData ? pct + '%' : '无数据'}">
              <div class="effort-bar-fill ${fillClass}" style="width: ${pct}%"></div>
            </div>
            <div class="effort-bar-sub">
              <span>${hasData ? `${r.passed} / ${r.total} 通过` : '暂无样本'}${lowTag}</span>
              <span>${hasData ? `Token ${escapeHtml(formatTokens(r.tokens))}` : ''}</span>
            </div>
          </div>
          <div class="effort-bar-metrics">
            <span class="effort-bar-pct">${hasData ? `${pct}%` : '—'}</span>
            <span class="effort-bar-detail">${hasData ? `均耗 ${escapeHtml(formatDuration(r.avgMs))}` : '无耗时记录'}</span>
          </div>
        </div>
      `;
    }).join('')}</div>`;
  }

  /* ---------- Render Functions ---------- */

  function renderConnectionBanner() {
    const banner = document.getElementById('connection-banner');
    const text = document.getElementById('connection-banner-text');
    if (!banner || !text) return;
    if (state.connectionError) {
      text.textContent = state.connectionError;
      banner.hidden = false;
    } else {
      banner.hidden = true;
    }
  }

  function renderSidebarStatus() {
    const { model, tasks } = state.data;
    const dot = document.getElementById('sidebar-model-dot');
    const idEl = document.getElementById('sidebar-model-id');
    const metaEl = document.getElementById('sidebar-model-meta');
    const syncEl = document.getElementById('sync-status-text');

    const pool = getPoolSummary();
    const modelInfo = getModelStatusInfo(model);
    if (pool.isPool) {
      const namesText = pool.enabled.map((w) => w.name).join(' + ');
      const detailTitle = pool.enabled.length
        ? `${namesText} · 在线 ${pool.onlineCount}/${pool.enabled.length} · 并发 ${pool.totalActive}/${pool.totalConc}`
        : '并行池未启用任何 Worker';
      if (dot) {
        dot.className = `status-dot ${pool.onlineCount > 0 ? 'is-online' : 'is-offline'}`;
      }
      if (idEl) {
        idEl.textContent = pool.enabled.length ? `并行池 (${pool.enabled.length} Worker)` : '并行池 (未启用)';
        idEl.title = detailTitle;
      }
      if (metaEl) {
        metaEl.textContent = pool.enabled.length
          ? `${namesText} · 并发 ${pool.totalActive}/${pool.totalConc}`
          : '请在「模型与 API」启用端点';
        metaEl.title = detailTitle;
      }
    } else {
      if (dot) {
        dot.className = `status-dot ${modelInfo.dotClass}`;
      }
      if (idEl) {
        idEl.textContent = model.id || '未配置模型';
        idEl.title = model.id || '';
      }
      if (metaEl) {
        metaEl.textContent = modelInfo.meta;
        metaEl.title = modelInfo.meta;
      }
    }
    if (syncEl && state.lastSyncedAt) {
      const pad = (v) => String(v).padStart(2, '0');
      const t = state.lastSyncedAt;
      syncEl.textContent = `已同步 ${pad(t.getHours())}:${pad(t.getMinutes())}:${pad(t.getSeconds())}`;
    }

    const regularActive = tasks.filter((t) => !t.lab && (t.status === 'queued' || t.status === 'running' || t.status === 'review')).length;
    const labActive = tasks.filter((t) => t.lab && (t.status === 'queued' || t.status === 'running')).length;

    const ovBadge = document.getElementById('nav-badge-overview');
    if (ovBadge) {
      ovBadge.textContent = String(regularActive);
      ovBadge.hidden = regularActive === 0;
    }
    const labBadge = document.getElementById('nav-badge-lab');
    if (labBadge) {
      labBadge.textContent = String(labActive);
      labBadge.hidden = labActive === 0;
    }
    const escOpen = toNonNegInt(state.data.escalations_open);
    const analyticsBadge = document.getElementById('nav-badge-analytics');
    if (analyticsBadge) {
      analyticsBadge.textContent = String(escOpen);
      analyticsBadge.hidden = escOpen === 0;
    }
  }

  function syncAnalyticsFilterOptions() {
    const tasks = state.data.tasks || [];
    const workers = state.data.workers || [];
    const projects = Array.from(
      new Set(tasks.map((t) => (t.project || '').trim()).filter(Boolean))
    ).sort((a, b) => a.localeCompare(b, 'zh-CN'));
    const projSel = document.getElementById('analytics-filter-project');
    if (projSel) {
      const cur = state.analytics.filters.project;
      const existing = Array.from(projSel.options).map((o) => o.value);
      const next = ['all', ...projects];
      if (existing.join('\0') !== next.join('\0')) {
        projSel.innerHTML = '<option value="all">全部项目</option>' +
          projects.map((p) => `<option value="${escapeHtml(p)}">${escapeHtml(p)}</option>`).join('');
        projSel.value = next.includes(cur) ? cur : 'all';
        state.analytics.filters.project = projSel.value;
      }
    }

    const modelSet = new Set();
    tasks.forEach((t) => {
      const m = (t.model || '').trim();
      if (m) modelSet.add(m);
    });
    workers.forEach((w) => {
      const m = (w && w.model ? String(w.model) : '').trim();
      if (m) modelSet.add(m);
    });
    const modelsList = Array.from(modelSet).sort((a, b) => a.localeCompare(b));
    const modelSel = document.getElementById('analytics-filter-model');
    if (modelSel) {
      const cur = state.analytics.filters.model;
      const existing = Array.from(modelSel.options).map((o) => o.value);
      const next = ['all', ...modelsList];
      if (existing.join('\0') !== next.join('\0')) {
        modelSel.innerHTML = '<option value="all">全部模型</option>' +
          modelsList.map((m) => `<option value="${escapeHtml(m)}">${escapeHtml(m)}</option>`).join('');
        modelSel.value = next.includes(cur) ? cur : 'all';
        state.analytics.filters.model = modelSel.value;
      }
    }
  }

  function renderProjectOptions(regularTasks) {
    const projects = Array.from(
      new Set(
        regularTasks
          .map((t) => (t.project || '').trim())
          .filter(Boolean)
      )
    ).sort((a, b) => a.localeCompare(b, 'zh-CN'));

    // Update filter dropdown without disturbing current selection
    const select = document.getElementById('filter-project');
    if (select) {
      const currentVal = select.value;
      const existingValues = Array.from(select.options).map((o) => o.value);
      const nextValues = ['all', ...projects];
      if (existingValues.join('\0') !== nextValues.join('\0')) {
        select.innerHTML = `<option value="all">全部项目</option>` +
          projects.map((p) => `<option value="${escapeHtml(p)}">${escapeHtml(p)}</option>`).join('');
        select.value = nextValues.includes(currentVal) ? currentVal : 'all';
        state.filters.project = select.value;
      }
    }

    // Update modal datalist
    const datalist = document.getElementById('project-datalist');
    if (datalist) {
      const html = projects.map((p) => `<option value="${escapeHtml(p)}"></option>`).join('');
      if (datalist.innerHTML !== html) {
        datalist.innerHTML = html;
      }
    }
  }

  function renderOverview() {
    const { model, tasks, profiles, jev, scheduler } = state.data;
    const regularTasks = tasks.filter((t) => !t.lab);

    renderProjectOptions(regularTasks);

    const runningCount = regularTasks.filter((t) => t.status === 'running').length;
    const queuedCount = regularTasks.filter((t) => t.status === 'queued').length;
    const reviewCount = regularTasks.filter((t) => t.status === 'review').length;
    const passedCount = regularTasks.filter((t) => t.status === 'passed').length;
    const failedCount = regularTasks.filter((t) => t.status === 'failed').length;
    const decidedCount = passedCount + failedCount;
    const passRateText = decidedCount > 0 ? `${Math.round((passedCount / decidedCount) * 100)}%` : '—';

    const modelInfo = getModelStatusInfo(model);
    const pool = getPoolSummary();
    const poolNamesText = pool.enabled.map((w) => w.name).join(' + ');
    const nodeCardHtml = pool.isPool
      ? `
        <div class="stat-card">
          <div class="stat-label-row">
            <span>并行模型节点</span>
            <span class="status-dot ${pool.onlineCount > 0 ? 'is-online' : 'is-offline'}"></span>
          </div>
          <div class="stat-value" style="font-size: 20px; padding-top: 4px;">${pool.enabled.length > 0 ? `${pool.enabled.length} 个并行 Worker` : '未启用节点'}</div>
          <div class="stat-sub" title="${escapeHtml(poolNamesText ? `${poolNamesText} · 在线 ${pool.onlineCount}/${pool.enabled.length} · 并发 ${pool.totalActive}/${pool.totalConc}` : '未启用并行 Worker')}">${escapeHtml(poolNamesText ? `${poolNamesText} · 并发 ${pool.totalActive}/${pool.totalConc}` : '请在「模型与 API」启用端点')}</div>
        </div>
      `
      : `
        <div class="stat-card">
          <div class="stat-label-row">
            <span>模型节点</span>
            <span class="status-dot ${modelInfo.dotClass}"></span>
          </div>
          <div class="stat-value" style="font-size: 20px; padding-top: 4px;">${escapeHtml(model.id || '未连接')}</div>
          <div class="stat-sub">${escapeHtml(modelInfo.sub)}</div>
        </div>
      `;
    const statsEl = document.getElementById('overview-stats');
    if (statsEl) {
      statsEl.innerHTML = `
        <div class="stat-card">
          <div class="stat-label-row">
            <span>活跃任务</span>
            <svg width="15" height="15" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.7" stroke-linecap="round" stroke-linejoin="round"><circle cx="12" cy="12" r="9"/><polyline points="12 7 12 12 15 15"/></svg>
          </div>
          <div class="stat-value">${runningCount + queuedCount}</div>
          <div class="stat-sub">运行中 ${runningCount} · 排队中 ${queuedCount}</div>
        </div>

        <div class="stat-card">
          <div class="stat-label-row">
            <span>待任务验收</span>
            <svg width="15" height="15" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.7" stroke-linecap="round" stroke-linejoin="round"><path d="M9 11l3 3L22 4"/><path d="M21 12v7a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2V5a2 2 0 0 1 2-2h11"/></svg>
          </div>
          <div class="stat-value ${reviewCount > 0 ? 'stat-highlight-amber' : ''}">${reviewCount}</div>
          <div class="stat-sub">${reviewCount > 0 ? '可由 Codex / AGY 核验，或点击任务直接验收' : '当前无待验收任务'}</div>
        </div>

        <div class="stat-card">
          <div class="stat-label-row">
            <span>工程任务通过率</span>
            <svg width="15" height="15" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.7" stroke-linecap="round" stroke-linejoin="round"><path d="M22 11.08V12a10 10 0 1 1-5.93-9.14"/><polyline points="22 4 12 14.01 9 11.01"/></svg>
          </div>
          <div class="stat-value ${decidedCount > 0 && passedCount === decidedCount ? 'stat-highlight-emerald' : ''}">${passRateText}</div>
          <div class="stat-sub">${decidedCount > 0 ? `通过 ${passedCount} · 失败 ${failedCount}` : `共 ${regularTasks.length} 项常规任务`}</div>
        </div>

        ${nodeCardHtml}
      `;
    }

    // Effort bar visualization (including lab via profiles)
    const totalSamples = profiles.reduce((sum, p) => sum + (Number(p.total) || 0), 0);
    const totalPill = document.getElementById('effort-chart-total');
    if (totalPill) totalPill.textContent = `${totalSamples} 样本`;

    const chartEl = document.getElementById('overview-effort-chart');
    if (chartEl) {
      chartEl.innerHTML = renderEffortBarsHtml(profiles);
    }

    // Model status card
    const modelStatusEl = document.getElementById('overview-model-status');
    if (modelStatusEl) {
      const ctxVal = Number(model.context) > 0 ? `${formatContext(model.context)} tokens` : '未上报';
      const primaryRowsHtml = pool.isPool
        ? `
          ${renderPoolRowsHtml(false)}
          <div class="model-kv-row">
            <span class="model-kv-key">默认主模型</span>
            <span class="model-kv-val mono" title="${escapeHtml(model.url || '')}">${escapeHtml(model.id || '—')}</span>
          </div>
        `
        : `
          <div class="model-kv-row">
            <span class="model-kv-key">连接状态</span>
            <span class="model-kv-val">
              <span class="badge ${modelInfo.badgeClass}">
                <span class="badge-dot"></span>${escapeHtml(modelInfo.label)}
              </span>
            </span>
          </div>
          <div class="model-kv-row">
            <span class="model-kv-key">模型标识</span>
            <span class="model-kv-val mono">${escapeHtml(model.id || '—')}</span>
          </div>
          <div class="model-kv-row">
            <span class="model-kv-key">上下文窗口</span>
            <span class="model-kv-val mono">${escapeHtml(ctxVal)}</span>
          </div>
          <div class="model-kv-row">
            <span class="model-kv-key">服务地址</span>
            <span class="model-kv-val mono" title="${escapeHtml(model.url || '')}">${escapeHtml(model.url || '—')}</span>
          </div>
        `;
      modelStatusEl.innerHTML = `
        <div class="model-kv-list">
          ${primaryRowsHtml}
          ${renderJudgeRowHtml(jev, scheduler)}
          ${renderSchedulerRowsHtml(scheduler, false)}
        </div>
        ${model.error ? `<div class="model-error-box">${escapeHtml(model.error)}</div>` : ''}
      `;
    }

    renderTaskTable(regularTasks);
  }

  function renderTaskTable(regularTasks) {
    const container = document.getElementById('task-table-container');
    const countEl = document.getElementById('task-table-count');
    if (!container) return;

    const q = state.filters.search.trim().toLowerCase();
    const filtered = regularTasks.filter((t) => {
      if (state.filters.status !== 'all' && t.status !== state.filters.status) return false;
      if (state.filters.kind !== 'all' && t.kind !== state.filters.kind) return false;
      if (state.filters.project !== 'all' && (t.project || '').trim() !== state.filters.project) return false;
      if (q) {
        const hay = `#${t.id} ${t.title || ''} ${t.project || ''} ${t.prompt || ''}`.toLowerCase();
        if (!hay.includes(q)) return false;
      }
      return true;
    });

    if (countEl) {
      countEl.textContent = filtered.length === regularTasks.length
        ? `共 ${regularTasks.length} 条`
        : `显示 ${filtered.length} / ${regularTasks.length} 条`;
    }

    if (regularTasks.length === 0) {
      container.innerHTML = `
        <div class="empty-state">
          <div class="empty-icon">
            <svg width="20" height="20" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.6" stroke-linecap="round" stroke-linejoin="round">
              <rect x="3" y="4" width="18" height="16" rx="2"/>
              <path d="M7 9h10M7 13h6"/>
            </svg>
          </div>
          <p class="empty-title">还没有工程任务</p>
          <p class="empty-desc">点击右上角「新建任务」提交你的第一条工程指令，Synapse 将自动分类并匹配合适的推理档位。</p>
          <button type="button" class="btn btn-primary btn-sm" data-action="open-new-task">+ 新建任务</button>
        </div>
      `;
      return;
    }

    if (filtered.length === 0) {
      container.innerHTML = `
        <div class="empty-state">
          <div class="empty-icon">
            <svg width="20" height="20" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.6" stroke-linecap="round" stroke-linejoin="round">
              <circle cx="11" cy="11" r="7"/>
              <path d="M21 21l-4.35-4.35"/>
            </svg>
          </div>
          <p class="empty-title">没有匹配的任务</p>
          <p class="empty-desc">尝试调整搜索关键词或状态、类型与项目筛选条件。</p>
          <button type="button" class="btn btn-secondary btn-sm" data-action="reset-filters">清除筛选条件</button>
        </div>
      `;
      return;
    }

    container.innerHTML = `
      <table class="data-table">
        <thead>
          <tr>
            <th>任务</th>
            <th>类型</th>
            <th>推理档位</th>
            <th>状态</th>
            <th>耗时 / Token</th>
            <th>更新时间</th>
            <th style="text-align: right;">操作</th>
          </tr>
        </thead>
        <tbody>
          ${filtered.map((t) => {
            const id = Number(t.id) || 0;
            const projectPill = (t.project || '').trim()
              ? `<span class="pill-neutral">${escapeHtml(t.project.trim())}</span>`
              : '';
            const parentPill = t.parent !== null && t.parent !== undefined
              ? `<span class="pill-neutral pill-parent">续 #${Number(t.parent)}</span>`
              : '';
            let quickBtn = '';
            if (t.status === 'queued') {
              quickBtn = `
                <button type="button" class="btn btn-secondary btn-sm" data-task-action="pause" data-task-id="${id}">暂停</button>
                <button type="button" class="btn btn-secondary btn-sm" data-task-action="cancel" data-task-id="${id}">取消</button>
              `;
            } else if (t.status === 'running') {
              quickBtn = `<button type="button" class="btn btn-secondary btn-sm" data-task-action="cancel" data-task-id="${id}">取消</button>`;
            } else if (t.status === 'paused' || t.status === 'escalated') {
              quickBtn = `<button type="button" class="btn btn-primary btn-sm" data-task-action="resume" data-task-id="${id}">恢复</button>`;
            } else if (t.status === 'failed') {
              quickBtn = `
                <button type="button" class="btn btn-primary btn-sm" data-task-action="solve" data-task-id="${id}" title="由 Solver 评估进展并换策略重试或升级求助">自动求解</button>
                <button type="button" class="btn btn-secondary btn-sm" data-task-action="retry" data-task-id="${id}">重试</button>
              `;
            } else if (t.status === 'cancelled') {
              quickBtn = `<button type="button" class="btn btn-secondary btn-sm" data-task-action="retry" data-task-id="${id}">重试</button>`;
            } else if (t.status === 'review') {
              quickBtn = `
                <button type="button" class="btn btn-primary btn-sm" data-open-task="${id}">去验收</button>
                <button type="button" class="btn btn-secondary btn-sm" data-task-action="solve" data-task-id="${id}" title="由 Solver 评估进展并换策略重试或升级求助">自动求解</button>
              `;
            }
            return `
              <tr class="is-clickable" data-open-task="${id}">
                <td>
                  <div class="task-cell-main">
                    <div class="task-title-line">
                      <span class="task-id">#${id}</span>
                      <span class="task-title-text" title="${escapeHtml(getTaskDisplayTitle(t))}">${escapeHtml(getTaskDisplayTitle(t))}</span>
                    </div>
                    ${projectPill || parentPill ? `<div class="task-meta-line">${projectPill}${parentPill}</div>` : ''}
                  </div>
                </td>
                <td>${renderKindPill(t.kind)}</td>
                <td class="effort-cell">${renderEffortText(t.effort, t.selected)}</td>
                <td>${renderStatusBadge(t.status)}</td>
                <td class="metric-cell">${escapeHtml(formatDuration(t.ms))} · ${escapeHtml(formatTokens(t.tokens))}</td>
                <td class="time-cell" title="${escapeHtml(formatFullTime(t.updated || t.created))}">${escapeHtml(formatTime(t.updated || t.created))}</td>
                <td>
                  <div class="row-actions">
                    ${quickBtn}
                    <button type="button" class="btn btn-secondary btn-sm" data-open-task="${id}">详情</button>
                  </div>
                </td>
              </tr>
            `;
          }).join('')}
        </tbody>
      </table>
    `;
  }

  function renderLab() {
    const labTasks = state.data.tasks.filter((t) => Boolean(t.lab));

    const strip = document.getElementById('lab-summary-strip');
    if (strip) {
      const active = labTasks.filter((t) => t.status === 'queued' || t.status === 'running').length;
      const passed = labTasks.filter((t) => t.status === 'passed').length;
      const failed = labTasks.filter((t) => t.status === 'failed').length;
      const decided = passed + failed;
      const rate = decided > 0 ? `${Math.round((passed / decided) * 100)}%` : '—';
      strip.innerHTML = `
        <span class="lab-strip-item">累计评估 <strong>${labTasks.length}</strong> 项</span>
        <span class="lab-strip-item">进行中 <strong>${active}</strong></span>
        <span class="lab-strip-item">通过 <strong>${passed}</strong></span>
        <span class="lab-strip-item">失败 <strong>${failed}</strong></span>
        <span class="lab-strip-item">评估通过率 <strong>${rate}</strong></span>
      `;
    }

    const container = document.getElementById('lab-table-container');
    if (!container) return;

    const filtered = labTasks.filter((t) => {
      const eff = t.selected || t.effort;
      if (state.labFilters.effort !== 'all' && eff !== state.labFilters.effort && t.effort !== state.labFilters.effort) {
        return false;
      }
      if (state.labFilters.status !== 'all' && t.status !== state.labFilters.status) {
        return false;
      }
      return true;
    });

    if (labTasks.length === 0) {
      container.innerHTML = `
        <div class="empty-state">
          <div class="empty-icon">
            <svg width="20" height="20" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.6" stroke-linecap="round" stroke-linejoin="round">
              <path d="M9 3h6"/>
              <path d="M10 3v6.5L5.2 18.2A2 2 0 0 0 6.9 21h10.2a2 2 0 0 0 1.7-2.8L14 9.5V3"/>
            </svg>
          </div>
          <p class="empty-title">暂无能力评估记录</p>
          <p class="empty-desc">在上方选择推理档位并点击「运行评估套件」，系统将自动调度 5 项标准基准任务。</p>
        </div>
      `;
      return;
    }

    if (filtered.length === 0) {
      container.innerHTML = `
        <div class="empty-state">
          <p class="empty-title">当前筛选条件下无评估记录</p>
          <p class="empty-desc">请切换档位或状态筛选器查看其他历史评估。</p>
        </div>
      `;
      return;
    }

    container.innerHTML = `
      <table class="data-table">
        <thead>
          <tr>
            <th>评估任务</th>
            <th>类型</th>
            <th>评估档位</th>
            <th>状态</th>
            <th>耗时</th>
            <th>Token</th>
            <th>时间</th>
            <th style="text-align: right;">操作</th>
          </tr>
        </thead>
        <tbody>
          ${filtered.map((t) => {
            const id = Number(t.id) || 0;
            let quickBtn = '';
            if (t.status === 'queued' || t.status === 'running') {
              quickBtn = `<button type="button" class="btn btn-secondary btn-sm" data-task-action="cancel" data-task-id="${id}">取消</button>`;
            } else if (t.status === 'failed' || t.status === 'cancelled') {
              quickBtn = `<button type="button" class="btn btn-secondary btn-sm" data-task-action="retry" data-task-id="${id}">重试</button>`;
            }
            return `
              <tr class="is-clickable" data-open-task="${id}">
                <td>
                  <div class="task-cell-main">
                    <div class="task-title-line">
                      <span class="task-id">#${id}</span>
                      <span class="pill-neutral pill-lab">评估</span>
                      <span class="task-title-text" title="${escapeHtml(getTaskDisplayTitle(t))}">${escapeHtml(getTaskDisplayTitle(t))}</span>
                    </div>
                  </div>
                </td>
                <td>${renderKindPill(t.kind)}</td>
                <td class="effort-cell">${renderEffortText(t.effort, t.selected)}</td>
                <td>${renderStatusBadge(t.status)}</td>
                <td class="metric-cell">${escapeHtml(formatDuration(t.ms))}</td>
                <td class="metric-cell">${escapeHtml(formatTokens(t.tokens))}</td>
                <td class="time-cell" title="${escapeHtml(formatFullTime(t.updated || t.created))}">${escapeHtml(formatTime(t.updated || t.created))}</td>
                <td>
                  <div class="row-actions">
                    ${quickBtn}
                    <button type="button" class="btn btn-secondary btn-sm" data-open-task="${id}">详情</button>
                  </div>
                </td>
              </tr>
            `;
          }).join('')}
        </tbody>
      </table>
    `;
  }

  function renderProfile() {
    const { model, profiles, jev, scheduler } = state.data;
    const modelInfo = getModelStatusInfo(model);
    const activeEfforts = getActiveEfforts();

    const infoEl = document.getElementById('profile-model-info');
    if (infoEl) {
      const pool = getPoolSummary();
      const ctxVal = Number(model.context) > 0
        ? `${formatContext(model.context)} (${Number(model.context).toLocaleString('zh-CN')})`
        : '未上报';
      infoEl.innerHTML = `
        <div class="model-kv-list">
          ${renderPoolRowsHtml(true)}
          <div class="model-kv-row">
            <span class="model-kv-key">${pool.isPool ? '默认主模型' : '模型标识'}</span>
            <span class="model-kv-val mono">${escapeHtml(model.id || '—')}</span>
          </div>
          <div class="model-kv-row">
            <span class="model-kv-key">${pool.isPool ? '主模型状态' : '当前状态'}</span>
            <span class="model-kv-val">
              <span class="badge ${modelInfo.badgeClass}">
                <span class="badge-dot"></span>${escapeHtml(modelInfo.shortLabel)}
              </span>
            </span>
          </div>
          <div class="model-kv-row">
            <span class="model-kv-key">上下文长度</span>
            <span class="model-kv-val mono">${escapeHtml(ctxVal)}</span>
          </div>
          <div class="model-kv-row">
            <span class="model-kv-key">端点 URL</span>
            <span class="model-kv-val mono" title="${escapeHtml(model.url || '')}">${escapeHtml(model.url || '—')}</span>
          </div>
          ${renderJudgeRowHtml(jev, scheduler)}
          ${renderSchedulerRowsHtml(scheduler, true)}
        </div>
        ${model.error ? `<div class="model-error-box">${escapeHtml(model.error)}</div>` : ''}
      `;
    }

    const totalSamples = profiles.reduce((sum, p) => sum + (Number(p.total) || 0), 0);
    const pill = document.getElementById('profile-sample-pill');
    if (pill) pill.textContent = `${totalSamples} 样本`;

    const barsEl = document.getElementById('profile-effort-bars');
    if (barsEl) {
      barsEl.innerHTML = renderEffortBarsHtml(profiles);
    }

    // Low sample notice
    const noticeEl = document.getElementById('profile-sample-notice');
    if (noticeEl) {
      const lowCells = profiles.filter((p) => (Number(p.total) || 0) > 0 && (Number(p.total) || 0) < LOW_SAMPLE_THRESHOLD).length;
      if (totalSamples === 0) {
        noticeEl.hidden = false;
        noticeEl.innerHTML = `
          <span>当前尚无模型档案样本，自适应路由将依赖默认启发式策略。建议先运行能力评估以建立基线。</span>
        `;
      } else if (totalSamples < activeEfforts.length * LOW_SAMPLE_THRESHOLD || lowCells > 0) {
        noticeEl.hidden = false;
        noticeEl.innerHTML = `
          <span>当前累计样本量为 <strong>${totalSamples}</strong> 条（${lowCells} 个组合样本少于 ${LOW_SAMPLE_THRESHOLD} 条），统计指标可能存在波动，仅供参考。</span>
        `;
      } else {
        noticeEl.hidden = true;
      }
    }

    // Matrix Kind x Effort
    const matrixContainer = document.getElementById('profile-matrix-container');
    if (matrixContainer) {
      if (profiles.length === 0) {
        matrixContainer.innerHTML = `
          <div class="empty-state">
            <p class="empty-title">尚未生成能力矩阵</p>
            <p class="empty-desc">运行任务或能力评估后，此处将按类型与档位汇总通过率、耗时及 Token 消耗。</p>
          </div>
        `;
      } else {
        const lookup = {};
        profiles.forEach((p) => {
          if (!p) return;
          const key = `${p.kind}::${p.effort}`;
          if (!lookup[key]) {
            lookup[key] = { total: 0, passed: 0, weightedMs: 0, tokens: 0 };
          }
          const total = Number(p.total) || 0;
          lookup[key].total += total;
          lookup[key].passed += Number(p.passed) || 0;
          lookup[key].weightedMs += (Number(p.avg_ms) || 0) * total;
          lookup[key].tokens += Number(p.tokens) || 0;
        });

        matrixContainer.innerHTML = `
          <table class="data-table matrix-table">
            <thead>
              <tr>
                <th>任务类型</th>
                ${activeEfforts.map((e) => `<th>${escapeHtml(EFFORT_LABELS[e] || e)} <span class="mono" style="font-weight:400; color: var(--ink-faint);">(${escapeHtml(e)})</span></th>`).join('')}
              </tr>
            </thead>
            <tbody>
              ${KINDS.map((kind) => `
                <tr>
                  <td><strong>${escapeHtml(KIND_LABELS[kind])}</strong> <span class="mono" style="font-size:11.5px; color:var(--ink-faint);">${escapeHtml(kind)}</span></td>
                  ${activeEfforts.map((effort) => {
                    const cell = lookup[`${kind}::${effort}`];
                    if (!cell || cell.total === 0) {
                      return `<td class="matrix-cell"><span class="matrix-empty">暂无样本</span></td>`;
                    }
                    const pct = Math.round((cell.passed / cell.total) * 100);
                    const avgMs = cell.weightedMs / cell.total;
                    const isLow = cell.total < LOW_SAMPLE_THRESHOLD;
                    return `
                      <td class="matrix-cell">
                        <div class="matrix-cell-box">
                          <div class="matrix-cell-top">
                            <span class="matrix-rate">${pct}%</span>
                            ${isLow ? '<span class="pill-neutral pill-low-sample">样本少</span>' : `<span class="matrix-sub">${cell.passed}/${cell.total}</span>`}
                          </div>
                          <div class="matrix-bar">
                            <div class="matrix-bar-fill ${pct < 60 ? 'is-warn' : ''}" style="width: ${pct}%"></div>
                          </div>
                          <div class="matrix-sub">${isLow ? `${cell.passed}/${cell.total} · ` : ''}${escapeHtml(formatDuration(avgMs))} · ${escapeHtml(formatTokens(cell.tokens))} tok</div>
                        </div>
                      </td>
                    `;
                  }).join('')}
                </tr>
              `).join('')}
            </tbody>
          </table>
        `;
      }
    }

    // Detail Table
    const detailContainer = document.getElementById('profile-detail-table');
    if (detailContainer) {
      if (profiles.length === 0) {
        detailContainer.innerHTML = `
          <div class="empty-state" style="padding: 30px 16px;">
            <p class="empty-desc">暂无档案明细记录。</p>
          </div>
        `;
      } else {
        detailContainer.innerHTML = `
          <table class="data-table">
            <thead>
              <tr>
                <th>任务类型</th>
                <th>推理档位</th>
                <th>模型</th>
                <th>通过 / 总数</th>
                <th>通过率</th>
                <th>平均耗时</th>
                <th>累计 Token</th>
                <th>样本状态</th>
              </tr>
            </thead>
            <tbody>
              ${profiles.map((p) => {
                const total = Number(p.total) || 0;
                const passed = Number(p.passed) || 0;
                const pct = total > 0 ? Math.round((passed / total) * 100) : 0;
                const isLow = total < LOW_SAMPLE_THRESHOLD;
                return `
                  <tr>
                    <td>${renderKindPill(p.kind)}</td>
                    <td>${escapeHtml(EFFORT_LABELS[p.effort] || p.effort || '—')}</td>
                    <td class="mono" style="font-size:12.5px;">${escapeHtml(p.model || model.id || '—')}</td>
                    <td class="metric-cell">${passed} / ${total}</td>
                    <td class="metric-cell"><strong>${total > 0 ? `${pct}%` : '—'}</strong></td>
                    <td class="metric-cell">${escapeHtml(formatDuration(p.avg_ms))}</td>
                    <td class="metric-cell">${escapeHtml(formatTokens(p.tokens))}</td>
                    <td>${isLow ? '<span class="pill-neutral pill-low-sample">样本较少</span>' : '<span class="badge badge-passed">可参考</span>'}</td>
                  </tr>
                `;
              }).join('')}
            </tbody>
          </table>
        `;
      }
    }
  }

  /* ---------- V2 Analytics, Escalations & Live Events ---------- */

  function formatPercent(rate) {
    if (rate === null || rate === undefined) return null;
    const n = Number(rate);
    if (!Number.isFinite(n)) return null;
    const pct = n * 100;
    return `${pct.toFixed(1).replace(/\.0$/, '')}%`;
  }

  function renderUnavailableBadge(note) {
    return `<span class="pill-neutral pill-unavailable" title="${escapeHtml(note || '未接入')}">未接入</span>`;
  }

  function renderProxyBadge(note) {
    return `<span class="pill-neutral pill-proxy" title="${escapeHtml(note || '代理指标')}">代理指标</span>`;
  }

  function buildAnalyticsParams(extra = {}) {
    const params = new URLSearchParams();
    const f = state.analytics.filters;
    if (f.project && f.project !== 'all') params.set('project', f.project);
    if (f.days && f.days !== 'all') params.set('days', f.days);
    if (f.model && f.model !== 'all') params.set('model', f.model);
    if (f.kind && f.kind !== 'all') params.set('kind', f.kind);
    Object.entries(extra).forEach(([k, v]) => {
      if (v !== null && v !== undefined && v !== '') params.set(k, String(v));
    });
    return params;
  }

  async function fetchJsonStrict(url) {
    const res = await fetch(url, { cache: 'no-store' });
    let body = {};
    try {
      body = await res.json();
    } catch (_) {
      body = {};
    }
    if (!res.ok) {
      throw new Error(body.error || `请求失败 (${res.status})`);
    }
    return body;
  }

  async function fetchAnalytics(manual = false) {
    if (state.analytics.loading) return;
    state.analytics.loading = true;
    const refreshIcon = document.getElementById('refresh-icon');
    if (manual && refreshIcon) refreshIcon.classList.add('is-spinning');

    const analyticsQs = buildAnalyticsParams().toString();
    const projOnly = state.analytics.filters.project && state.analytics.filters.project !== 'all'
      ? `project=${encodeURIComponent(state.analytics.filters.project)}`
      : '';
    const escUrl = `/api/escalations?limit=50${projOnly ? '&' + projOnly : ''}`;
    const eventsUrl = '/api/events?limit=50';
    const bufferUrl = `/api/plans/buffer${projOnly ? '?' + projOnly : ''}`;

    try {
      const [analyticsRes, escRes, eventsRes, bufferRes] = await Promise.all([
        fetchJsonStrict(`/api/analytics${analyticsQs ? '?' + analyticsQs : ''}`),
        fetchJsonStrict(escUrl),
        fetchJsonStrict(eventsUrl),
        fetchJsonStrict(bufferUrl)
      ]);
      state.analytics.data = analyticsRes;
      state.analytics.escalations = Array.isArray(escRes && escRes.escalations) ? escRes.escalations : [];
      state.analytics.escalationsOpenCount = toNonNegInt(escRes && escRes.open_count);
      state.analytics.events = Array.isArray(eventsRes && eventsRes.events) ? eventsRes.events : [];
      state.analytics.buffer = bufferRes && typeof bufferRes === 'object' ? bufferRes : null;
      state.analytics.loaded = true;
      state.analytics.error = '';
      state.analytics.lastLoadedAt = new Date();
    } catch (err) {
      state.analytics.error = err && err.message ? `加载分析数据失败：${err.message}` : '加载分析数据失败';
    } finally {
      state.analytics.loading = false;
      if (refreshIcon) refreshIcon.classList.remove('is-spinning');
      renderAnalytics();
    }
  }

  async function handleExportAnalytics(fmt) {
    const safeFmt = fmt === 'csv' ? 'csv' : 'json';
    const qs = buildAnalyticsParams({ format: safeFmt }).toString();
    const url = `/api/analytics/export?${qs}`;
    try {
      const res = await fetch(url, { cache: 'no-store' });
      if (!res.ok) {
        let errText = `导出失败 (HTTP ${res.status})`;
        try {
          const j = await res.json();
          if (j && j.error) errText = j.error;
        } catch (_) {
          // ignore
        }
        throw new Error(errText);
      }
      const blob = await res.blob();
      const disp = res.headers.get('Content-Disposition') || '';
      const match = /filename="?([^";]+)"?/i.exec(disp);
      const filename = (match && match[1]) ? match[1] : `synapse-telemetry.${safeFmt}`;
      const href = URL.createObjectURL(blob);
      const a = document.createElement('a');
      a.href = href;
      a.download = filename;
      document.body.appendChild(a);
      a.click();
      a.remove();
      window.setTimeout(() => URL.revokeObjectURL(href), 2000);
      showToast(`已导出 ${safeFmt.toUpperCase()}：${filename}`, 'success');
    } catch (err) {
      showToast(err.message || '导出失败', 'error');
    }
  }

  async function handleResolveEscalation(escId) {
    const id = Number(escId);
    if (!id) return;
    const draft = String(state.analytics.resolveDrafts[id] || '').trim();
    if (!draft) {
      showToast('请先填写处理结论或架构师指引', 'error');
      return;
    }
    const resumeTasks = Boolean(state.analytics.resolveResume[id]);
    try {
      await apiPost(`/api/escalations/${id}/resolve`, {
        resolution: draft,
        status: 'resolved',
        resume_tasks: resumeTasks
      });
      delete state.analytics.openResolveIds[id];
      delete state.analytics.resolveDrafts[id];
      delete state.analytics.resolveResume[id];
      showToast(`已解决求助工单 #${id}${resumeTasks ? '并恢复关联任务入队' : ''}`, 'success');
      await Promise.all([fetchAnalytics(false), fetchState(false)]);
    } catch (err) {
      showToast(err.message || '提交解决结论失败', 'error');
    }
  }

  function renderAnalytics() {
    syncAnalyticsFilterOptions();

    const errBanner = document.getElementById('analytics-error-banner');
    if (errBanner) {
      errBanner.textContent = state.analytics.error || '';
      errBanner.hidden = !state.analytics.error;
    }

    const metaEl = document.getElementById('analytics-meta-line');
    if (metaEl) {
      const f = state.analytics.filters;
      const activeFilters = [
        f.project !== 'all' ? `项目: ${f.project}` : '',
        f.days !== 'all' ? `近 ${f.days} 天` : '',
        f.model !== 'all' ? `模型: ${f.model}` : '',
        f.kind !== 'all' ? `类型: ${KIND_LABELS[f.kind] || f.kind}` : ''
      ].filter(Boolean);
      const syncText = state.analytics.lastLoadedAt
        ? `最近拉取 ${formatFullTime(state.analytics.lastLoadedAt.toISOString())}`
        : (state.analytics.loading ? '正在拉取真实统计...' : '点击「数据分析」或「刷新」按需加载');
      metaEl.textContent = `${syncText}${activeFilters.length ? ' · 筛选：' + activeFilters.join(' / ') : ''} · 仅展示真实测量值，未采集项显式标为「未接入」`;
    }

    const data = state.analytics.data;
    const buffer = state.analytics.buffer || state.data.buffer;
    const kpiEl = document.getElementById('analytics-kpis');
    if (!data) {
      const placeholder = state.analytics.loading
        ? '<div class="empty-state" style="padding:24px;"><p class="empty-desc">正在加载真实统计数据...</p></div>'
        : '<div class="empty-state" style="padding:24px;"><p class="empty-desc">暂无已加载的数据分析快照，点击右上角「刷新」重新获取。</p></div>';
      if (kpiEl) kpiEl.innerHTML = '';
      ['analytics-models-table', 'analytics-granularity-body', 'analytics-caching-body', 'analytics-jev-body', 'analytics-solver-body', 'analytics-plan-cost-body', 'analytics-recs-body', 'analytics-escalations-list', 'analytics-events-list']
        .forEach((id) => {
          const node = document.getElementById(id);
          if (node) node.innerHTML = placeholder;
        });
      return;
    }

    const ov = data.overview || {};
    const hi = ov.high_end_ai_calls || {};
    const localRateText = formatPercent(ov.local_independent_rate);
    const firstRateText = formatPercent(ov.first_pass_rate);
    const finalRateText = formatPercent(ov.final_pass_rate);
    const openEscCount = state.analytics.escalationsOpenCount;
    const bufReady = buffer ? toNonNegInt(buffer.ready_count) : toNonNegInt(data.planning && data.planning.ready_buffer);
    const bufTarget = buffer && buffer.target !== undefined ? toNonNegInt(buffer.target) : 10;
    const bufBlocked = buffer ? toNonNegInt(buffer.blocked_count) : toNonNegInt(data.planning && data.planning.blocked_tasks);
    const bufShortfall = buffer ? toNonNegInt(buffer.shortfall) : Math.max(0, bufTarget - bufReady);
    const bufNeedsReplenish = Boolean(buffer && buffer.needs_replenish);

    if (kpiEl) {
      kpiEl.innerHTML = `
        <div class="stat-card">
          <div class="stat-label-row">
            <span>累计任务</span>
            <span class="pill-neutral">n=${toNonNegInt(ov.total_tasks)}</span>
          </div>
          <div class="stat-value">${toNonNegInt(ov.total_tasks)}</div>
          <div class="stat-sub">工程 ${toNonNegInt(ov.engineering_tasks)} · 评估 ${toNonNegInt(ov.lab_tasks)} · 已决 ${toNonNegInt(ov.decided)}</div>
        </div>

        <div class="stat-card">
          <div class="stat-label-row">
            <span>本地独立完成率</span>
            <span class="pill-neutral">n=${toNonNegInt(ov.local_independent_n)}</span>
          </div>
          <div class="stat-value ${localRateText ? 'stat-highlight-emerald' : ''}">${localRateText ? escapeHtml(localRateText) : '<span style="font-size:18px; color:var(--ink-muted);">暂无样本</span>'}</div>
          <div class="stat-sub">本机通过 ${toNonNegInt(ov.local_passed)}/${toNonNegInt(ov.local_independent_n)} · 本机累计 ${escapeHtml(formatDuration(ov.total_local_runtime_ms))}</div>
        </div>

        <div class="stat-card">
          <div class="stat-label-row">
            <span>首次通过率</span>
            <span class="pill-neutral">n=${toNonNegInt(ov.first_pass_n)}</span>
          </div>
          <div class="stat-value">${firstRateText ? escapeHtml(firstRateText) : '<span style="font-size:18px; color:var(--ink-muted);">暂无样本</span>'}</div>
          <div class="stat-sub">非重试根任务首轮通过 ${toNonNegInt(ov.first_pass_passed)} / ${toNonNegInt(ov.first_pass_n)}</div>
        </div>

        <div class="stat-card">
          <div class="stat-label-row">
            <span>最终通过率</span>
            <span class="pill-neutral">n=${toNonNegInt(ov.final_pass_n)}</span>
          </div>
          <div class="stat-value">${finalRateText ? escapeHtml(finalRateText) : '<span style="font-size:18px; color:var(--ink-muted);">暂无样本</span>'}</div>
          <div class="stat-sub">通过 ${toNonNegInt(ov.passed)} · 失败 ${toNonNegInt(ov.failed)} · 待验收 ${toNonNegInt(ov.review)}</div>
        </div>

        <div class="stat-card">
          <div class="stat-label-row">
            <span>待处理高端 AI 求助</span>
            ${renderProxyBadge(hi.label || '代理指标：远端 Worker 调用 + 升级工单数')}
          </div>
          <div class="stat-value ${openEscCount > 0 ? 'stat-highlight-amber' : ''}">${openEscCount}</div>
          <div class="stat-sub">高端调用代理累计 ${toNonNegInt(hi.value)}（远端 ${toNonNegInt(hi.remote_worker_calls)} + 工单 ${hi.escalations === null || hi.escalations === undefined ? '未接入' : toNonNegInt(hi.escalations)}）</div>
        </div>

        <div class="stat-card">
          <div class="stat-label-row">
            <span>规划有效库存</span>
            ${bufNeedsReplenish ? '<span class="pill-neutral pill-proxy">低于水位</span>' : '<span class="pill-neutral pill-local">健康</span>'}
          </div>
          <div class="stat-value">${bufReady} <span style="font-size:15px; font-weight:500; color:var(--ink-muted);">/ ${bufTarget}</span></div>
          <div class="stat-sub">依赖阻塞 ${bufBlocked} · 缺口 ${bufShortfall}${buffer && toNonNegInt(buffer.open_requests) > 0 ? ` · 待补料请求 ${toNonNegInt(buffer.open_requests)}` : ''}</div>
        </div>
      `;
    }

    // Domain 2: Models capability table
    const modelsItems = (data.models && Array.isArray(data.models.items)) ? data.models.items : [];
    const modelsCountEl = document.getElementById('analytics-models-count');
    if (modelsCountEl) modelsCountEl.textContent = `${modelsItems.length} 个模型`;
    const modelsEl = document.getElementById('analytics-models-table');
    if (modelsEl) {
      if (!modelsItems.length) {
        modelsEl.innerHTML = '<div class="empty-state" style="padding:26px;"><p class="empty-desc">当前筛选条件下暂无模型执行记录。</p></div>';
      } else {
        modelsEl.innerHTML = `
          <table class="data-table">
            <thead>
              <tr>
                <th>模型 / Worker</th>
                <th>样本 (已决)</th>
                <th>首通率</th>
                <th>终通率</th>
                <th>平均耗时</th>
                <th>吞吐 (tok/s)</th>
                <th>上下文占用</th>
                <th>累计 Token</th>
              </tr>
            </thead>
            <tbody>
              ${modelsItems.map((m) => {
                const fp = formatPercent(m.first_pass_rate);
                const fn = formatPercent(m.final_pass_rate);
                const ctxPct = formatPercent(m.avg_context_utilization);
                const ctxHtml = ctxPct
                  ? `<span class="mono">${escapeHtml(ctxPct)}</span> <span style="font-size:11px; color:var(--ink-muted);">(n=${toNonNegInt(m.context_utilization_n)})</span>`
                  : (m.context_window ? '<span style="color:var(--ink-muted);">暂无样本</span>' : renderUnavailableBadge('未知上下文窗口，不估算'));
                const tpsHtml = m.avg_tokens_per_sec !== null && m.avg_tokens_per_sec !== undefined
                  ? `<span class="mono">${escapeHtml(String(m.avg_tokens_per_sec))}</span>`
                  : renderUnavailableBadge('无有效耗时/Token 样本');
                return `
                  <tr>
                    <td>
                      <div style="display:flex; align-items:center; gap:6px; flex-wrap:wrap;">
                        <strong class="mono" style="font-size:13px;">${escapeHtml(m.model || 'unknown')}</strong>
                        <span class="pill-neutral ${m.is_local ? 'pill-local' : 'pill-remote'}">${m.is_local ? '本机' : '远端'}</span>
                        <span class="pill-neutral mono">${escapeHtml(m.worker || 'local')}</span>
                      </div>
                    </td>
                    <td class="metric-cell">${toNonNegInt(m.n)} (${toNonNegInt(m.decided_n)})</td>
                    <td class="metric-cell">${fp ? escapeHtml(fp) : '—'}</td>
                    <td class="metric-cell"><strong>${fn ? escapeHtml(fn) : '—'}</strong></td>
                    <td class="metric-cell">${m.avg_ms !== null && m.avg_ms !== undefined ? escapeHtml(formatDuration(m.avg_ms)) : '—'}</td>
                    <td class="metric-cell">${tpsHtml}</td>
                    <td>${ctxHtml}</td>
                    <td class="metric-cell">${escapeHtml(formatTokenCount(m.total_tokens))}</td>
                  </tr>
                `;
              }).join('')}
            </tbody>
          </table>
        `;
      }
    }

    // Domain 3: Granularity distribution
    const gran = data.granularity || {};
    const granBestEl = document.getElementById('analytics-granularity-best');
    if (granBestEl) {
      if (gran.best_local_bucket) {
        granBestEl.textContent = `本机最佳粒度：${gran.best_local_bucket}`;
        granBestEl.hidden = false;
      } else {
        granBestEl.hidden = true;
      }
    }
    const granEl = document.getElementById('analytics-granularity-body');
    if (granEl) {
      const buckets = Array.isArray(gran.buckets) ? gran.buckets : [];
      if (!buckets.length) {
        granEl.innerHTML = '<div class="empty-state" style="padding:20px;"><p class="empty-desc">暂无任务粒度数据。</p></div>';
      } else {
        granEl.innerHTML = `
          <table class="analytics-mini-table">
            <thead>
              <tr>
                <th>输入规模</th>
                <th>样本 (已决)</th>
                <th>总通过率</th>
                <th>本机通过率</th>
                <th>平均耗时</th>
              </tr>
            </thead>
            <tbody>
              ${buckets.map((b) => {
                const pr = formatPercent(b.pass_rate);
                const lpr = formatPercent(b.local_pass_rate);
                const isBest = gran.best_local_bucket && gran.best_local_bucket === b.bucket;
                return `
                  <tr>
                    <td><strong class="mono">${escapeHtml(b.bucket)}</strong>${isBest ? ' <span class="pill-neutral pill-local">最佳</span>' : ''}</td>
                    <td class="mono">${toNonNegInt(b.n)} (${toNonNegInt(b.decided_n)})</td>
                    <td class="mono">${pr ? escapeHtml(pr) : '—'}</td>
                    <td class="mono">${lpr ? `${escapeHtml(lpr)} <span style="color:var(--ink-muted);">(n=${toNonNegInt(b.local_decided_n)})</span>` : '—'}</td>
                    <td class="mono">${b.avg_ms !== null && b.avg_ms !== undefined ? escapeHtml(formatDuration(b.avg_ms)) : '—'}</td>
                  </tr>
                `;
              }).join('')}
            </tbody>
          </table>
        `;
      }
    }

    // Domain 7: Three-Layer Caching (strictly separated)
    const cacheEl = document.getElementById('analytics-caching-body');
    if (cacheEl) {
      const caching = data.caching || {};
      const kv = caching.kv_prefix_cache || {};
      const dec = caching.decision_cache_hits || {};
      const art = caching.artifact_cache_hits || {};
      const kvRate = formatPercent(kv.hit_rate);
      const decRate = formatPercent(dec.hit_rate);
      const artRate = formatPercent(art.hit_rate);
      cacheEl.innerHTML = `
        <div class="analytics-cache-grid">
          <div class="analytics-cache-card">
            <div class="analytics-cache-head">
              <span class="analytics-cache-title">1. 后端 KV 前缀缓存 (KV Prefix Cache)</span>
              <span class="analytics-cache-rate">${kvRate ? escapeHtml(kvRate) : renderUnavailableBadge(kv.note || '尚无采样')}</span>
            </div>
            <div class="analytics-cache-sub mono">
              ${toNonNegInt(kv.n) > 0
                ? `命中 ${escapeHtml(formatTokenCount(kv.cached_tokens))} / 输入 ${escapeHtml(formatTokenCount(kv.prompt_tokens))} tok · 采样 ${toNonNegInt(kv.n)} 次（有效命中 ${toNonNegInt(kv.samples_with_hits)} 次）`
                : escapeHtml(kv.note || '尚无服务端真实返回 cached_tokens 的采样')}
            </div>
          </div>

          <div class="analytics-cache-card">
            <div class="analytics-cache-head">
              <span class="analytics-cache-title">2. 决策缓存 (Decision Cache)</span>
              <span class="analytics-cache-rate">${decRate ? escapeHtml(decRate) : '—'}</span>
            </div>
            <div class="analytics-cache-sub mono">
              命中 ${toNonNegInt(dec.hits)} / ${toNonNegInt(dec.n)} 任务 · 精确分类缓存 ${toNonNegInt(dec.exact_hits)} · 相似决策缓存 ${toNonNegInt(dec.similarity_hits)}
            </div>
          </div>

          <div class="analytics-cache-card">
            <div class="analytics-cache-head">
              <span class="analytics-cache-title">3. 工程结果缓存 (Artifact Cache)</span>
              <span class="analytics-cache-rate">${artRate ? escapeHtml(artRate) : '—'}</span>
            </div>
            <div class="analytics-cache-sub mono">
              回放命中 ${toNonNegInt(art.hits)} / ${toNonNegInt(art.n)} 任务 · 有效缓存条目 ${art.stored_count === null || art.stored_count === undefined ? '未接入' : toNonNegInt(art.stored_count)}
            </div>
          </div>
        </div>
      `;
    }

    // Domain 5: Scheduling & Jev
    const jevEl = document.getElementById('analytics-jev-body');
    if (jevEl) {
      const sj = data.scheduling_jev || {};
      const modes = sj.modes || {};
      const fbRate = formatPercent(sj.jev_fallback_rate);
      const qw = sj.queue_wait_ms || {};
      const fbReasons = sj.fallback_reasons || {};
      const fbEntries = Object.entries(fbReasons);
      jevEl.innerHTML = `
        <table class="analytics-mini-table">
          <thead>
            <tr>
              <th>调度模式</th>
              <th>任务数 (已决)</th>
              <th>通过率</th>
              <th>平均耗时</th>
            </tr>
          </thead>
          <tbody>
            ${['rules', 'sync', 'async'].map((mk) => {
              const m = modes[mk] || {};
              const pr = formatPercent(m.pass_rate);
              return `
                <tr>
                  <td><strong>${escapeHtml(SCHEDULER_MODE_LABELS[mk] || mk)}</strong> <span class="mono" style="color:var(--ink-faint);">${mk}</span></td>
                  <td class="mono">${toNonNegInt(m.n)} (${toNonNegInt(m.decided_n)})</td>
                  <td class="mono">${pr ? escapeHtml(pr) : '—'}</td>
                  <td class="mono">${m.avg_ms !== null && m.avg_ms !== undefined ? escapeHtml(formatDuration(m.avg_ms)) : '—'}</td>
                </tr>
              `;
            }).join('')}
          </tbody>
        </table>
        <div class="analytics-sub-block">
          <div class="model-kv-list" style="gap:8px;">
            <div class="model-kv-row" style="padding-bottom:7px;">
              <span class="model-kv-key">Jev 采用 / 回退</span>
              <span class="model-kv-val mono">${toNonNegInt(sj.jev_used_count)} / ${toNonNegInt(sj.jev_fallback_count)}${fbRate ? `（回退率 ${escapeHtml(fbRate)}）` : ''}</span>
            </div>
            <div class="model-kv-row" style="padding-bottom:7px;">
              <span class="model-kv-key">Jev 平均决策耗时</span>
              <span class="model-kv-val mono">${sj.jev_avg_ms !== null && sj.jev_avg_ms !== undefined ? `${escapeHtml(formatDuration(sj.jev_avg_ms))} (n=${toNonNegInt(sj.jev_latency_n)})` : '暂无样本'}</span>
            </div>
            <div class="model-kv-row" style="padding-bottom:7px;">
              <span class="model-kv-key">缓存亲和重排</span>
              <span class="model-kv-val mono">${toNonNegInt(sj.cache_reorders)} 次</span>
            </div>
            <div class="model-kv-row">
              <span class="model-kv-key">队列等待耗时</span>
              <span class="model-kv-val mono">${qw.avg_ms !== null && qw.avg_ms !== undefined ? `${escapeHtml(formatDuration(qw.avg_ms))} (n=${toNonNegInt(qw.n)})` : renderUnavailableBadge(qw.note || '尚无采样')}</span>
            </div>
          </div>
          ${fbEntries.length ? `
            <div class="analytics-sub-block" style="margin-top:10px; padding-top:8px;">
              <div class="analytics-pill-row">
                <span style="font-size:12px; color:var(--ink-muted);">回退原因：</span>
                ${fbEntries.map(([k, v]) => `<span class="pill-neutral">${escapeHtml(k)} ×${toNonNegInt(v)}</span>`).join('')}
              </div>
            </div>
          ` : ''}
        </div>
      `;
    }

    // Domain 6: Solver Strategies
    const solverEl = document.getElementById('analytics-solver-body');
    if (solverEl) {
      const sv = data.solver || {};
      const byStrat = Array.isArray(sv.by_strategy) ? sv.by_strategy : [];
      const errEntries = Object.entries(sv.error_breakdown || {});
      const escRate = formatPercent(sv.escalation_rate);
      if (!sv.available) {
        solverEl.innerHTML = `<div class="empty-state" style="padding:20px;"><p class="empty-desc">${escapeHtml(sv.note || '未接入 V2 Solver 数据表')}</p></div>`;
      } else {
        solverEl.innerHTML = `
          <div class="model-kv-list" style="gap:8px;">
            <div class="model-kv-row" style="padding-bottom:7px;">
              <span class="model-kv-key">总尝试 / 循环保护触发</span>
              <span class="model-kv-val mono">${sv.total_attempts === null ? renderUnavailableBadge('未接入') : toNonNegInt(sv.total_attempts)} 次 / ${sv.loop_guard_triggers === null ? renderUnavailableBadge('未接入') : `${toNonNegInt(sv.loop_guard_triggers)} 次`}</span>
            </div>
            <div class="model-kv-row" style="padding-bottom:7px;">
              <span class="model-kv-key">解决均尝试次数</span>
              <span class="model-kv-val mono">${sv.avg_attempts_per_solved_task !== null && sv.avg_attempts_per_solved_task !== undefined ? `${escapeHtml(String(sv.avg_attempts_per_solved_task))} 次 (n=${toNonNegInt(sv.solved_tasks_n)})` : '暂无样本'}</span>
            </div>
            <div class="model-kv-row">
              <span class="model-kv-key">升级工单 / 升级率</span>
              <span class="model-kv-val mono">${sv.escalation_count === null ? renderUnavailableBadge('未接入') : `${toNonNegInt(sv.escalation_count)}（待处理 ${toNonNegInt(sv.open_escalations)}）`}${escRate ? ` · ${escapeHtml(escRate)}` : ''}</span>
            </div>
          </div>
          <div class="analytics-sub-block">
            <h4 class="analytics-sub-title">按策略成功率</h4>
            ${byStrat.length ? `
              <table class="analytics-mini-table">
                <thead>
                  <tr>
                    <th>策略</th>
                    <th>尝试</th>
                    <th>成功 / 失败</th>
                    <th>成功率</th>
                    <th>均耗</th>
                  </tr>
                </thead>
                <tbody>
                  ${byStrat.map((s) => {
                    const sr = formatPercent(s.success_rate);
                    const sLabel = STRATEGY_LABELS[s.strategy] || s.strategy;
                    return `
                      <tr>
                        <td><strong>${escapeHtml(sLabel)}</strong> <span class="mono" style="font-size:11px; color:var(--ink-faint);">${escapeHtml(s.strategy)}</span></td>
                        <td class="mono">${toNonNegInt(s.attempts)}</td>
                        <td class="mono">${toNonNegInt(s.succeeded)} / ${toNonNegInt(s.failed)}</td>
                        <td class="mono">${sr ? escapeHtml(sr) : '—'}</td>
                        <td class="mono">${s.avg_ms !== null && s.avg_ms !== undefined ? escapeHtml(formatDuration(s.avg_ms)) : '—'}</td>
                      </tr>
                    `;
                  }).join('')}
                </tbody>
              </table>
            ` : '<p class="form-hint">尚无 Solver 策略尝试记录（执行任务或点击「自动求解」后将自动沉淀）。</p>'}
          </div>
          ${errEntries.length ? `
            <div class="analytics-sub-block">
              <div class="analytics-pill-row">
                <span style="font-size:12px; color:var(--ink-muted);">错误分类：</span>
                ${errEntries.map(([k, v]) => `<span class="pill-neutral mono">${escapeHtml(k)} ×${toNonNegInt(v)}</span>`).join('')}
              </div>
            </div>
          ` : ''}
        `;
      }
    }

    // Domains 4 & 8: Planning + Cost & Budget
    const pcEl = document.getElementById('analytics-plan-cost-body');
    if (pcEl) {
      const pl = data.planning || {};
      const cb = data.cost_and_budget || {};
      const localShare = formatPercent(cb.local_token_share);
      const todayUsage = Array.isArray(cb.today_worker_usage) ? cb.today_worker_usage : [];
      pcEl.innerHTML = `
        <div class="model-kv-list" style="gap:8px;">
          <div class="model-kv-row" style="padding-bottom:7px;">
            <span class="model-kv-key">活跃规划 / 累计规划</span>
            <span class="model-kv-val mono">${pl.plans_available ? `${toNonNegInt(pl.active_plans)} / ${toNonNegInt(pl.plan_count)}（补料请求 ${toNonNegInt(pl.open_plan_requests)}）` : renderUnavailableBadge('未初始化规划表')}</span>
          </div>
          <div class="model-kv-row" style="padding-bottom:7px;">
            <span class="model-kv-key">队列缓冲 / 拆分 / 失效暂停</span>
            <span class="model-kv-val mono">就绪 ${toNonNegInt(pl.ready_buffer)} · 阻塞 ${toNonNegInt(pl.blocked_tasks)} · 子任务 ${toNonNegInt(pl.subtask_count)} · 失效 ${toNonNegInt(pl.invalidated_count)}</span>
          </div>
          <div class="model-kv-row" style="padding-bottom:7px;">
            <span class="model-kv-key">本机 vs 远端 Token</span>
            <span class="model-kv-val mono">本机 ${escapeHtml(formatTokenCount(cb.local_tokens))} / 远端 ${escapeHtml(formatTokenCount(cb.remote_tokens))}${localShare ? `（本机占比 ${escapeHtml(localShare)}）` : ''}</span>
          </div>
          <div class="model-kv-row" style="padding-bottom:7px;">
            <span class="model-kv-key">API 估算费用 (USD)</span>
            <span class="model-kv-val model-kv-val-wrap">${cb.api_cost_usd === null || cb.api_cost_usd === undefined ? `${renderUnavailableBadge(cb.api_cost_note)} <span style="font-size:12px; color:var(--ink-muted);">${escapeHtml(cb.api_cost_note || '未配置单价，不估算')}</span>` : escapeHtml(String(cb.api_cost_usd))}</span>
          </div>
          <div class="model-kv-row">
            <span class="model-kv-key">本机功耗 (kWh)</span>
            <span class="model-kv-val model-kv-val-wrap">${cb.power_kwh === null || cb.power_kwh === undefined ? `${renderUnavailableBadge(cb.power_kwh_note)} <span style="font-size:12px; color:var(--ink-muted);">${escapeHtml(cb.power_kwh_note || '本机未接入功耗传感器')}</span>` : escapeHtml(String(cb.power_kwh))}</span>
          </div>
        </div>
        ${todayUsage.length ? `
          <div class="analytics-sub-block">
            <h4 class="analytics-sub-title">今日 Worker 用量 (${escapeHtml(cb.today_utc || '')})</h4>
            <table class="analytics-mini-table">
              <thead>
                <tr><th>Worker</th><th>调用</th><th>Token</th><th>日预算</th></tr>
              </thead>
              <tbody>
                ${todayUsage.map((u) => {
                  const budText = toNonNegInt(u.daily_budget) > 0
                    ? `${formatTokenCount(u.daily_budget)}${formatPercent(u.budget_utilization) ? ` (${formatPercent(u.budget_utilization)})` : ''}`
                    : '不限';
                  return `
                    <tr>
                      <td><span class="mono">${escapeHtml(u.worker)}</span> <span class="pill-neutral ${u.is_local ? 'pill-local' : 'pill-remote'}">${u.is_local ? '本机' : '远端'}</span></td>
                      <td class="mono">${toNonNegInt(u.calls)}</td>
                      <td class="mono">${escapeHtml(formatTokenCount(u.tokens))}</td>
                      <td class="mono">${escapeHtml(budText)}</td>
                    </tr>
                  `;
                }).join('')}
              </tbody>
            </table>
          </div>
        ` : ''}
      `;
    }

    // Read-Only Optimization Advisor
    const recsEl = document.getElementById('analytics-recs-body');
    if (recsEl) {
      const recs = Array.isArray(data.recommendations) ? data.recommendations : [];
      if (!recs.length) {
        recsEl.innerHTML = '<div class="empty-state" style="padding:20px;"><p class="empty-desc">暂无优化建议。</p></div>';
      } else {
        recsEl.innerHTML = `
          <div class="analytics-rec-list">
            ${recs.map((r) => {
              const sev = r.severity === 'warning' ? 'warning' : (r.severity === 'action' ? 'action' : 'info');
              const sevLabel = sev === 'warning' ? '告警' : (sev === 'action' ? '建议' : '观察');
              return `
                <div class="analytics-rec-item is-${sev}">
                  <div class="analytics-rec-head">
                    <span class="analytics-rec-title">${escapeHtml(r.title || '')}</span>
                    <div style="display:flex; gap:5px; align-items:center;">
                      <span class="pill-neutral ${sev === 'warning' ? 'pill-proxy' : (sev === 'action' ? 'pill-local' : '')}">${sevLabel}</span>
                      <span class="pill-neutral mono">n=${toNonNegInt(r.sample_count)}</span>
                    </div>
                  </div>
                  <div class="analytics-rec-body">${escapeHtml(r.suggestion || '')}</div>
                  ${r.caveat ? `<div class="analytics-rec-caveat">${escapeHtml(r.caveat)}</div>` : ''}
                </div>
              `;
            }).join('')}
          </div>
        `;
      }
    }

    renderEscalationsList();
    renderEventsList();
  }

  function renderEscalationsList() {
    const container = document.getElementById('analytics-escalations-list');
    const countEl = document.getElementById('analytics-esc-count');
    if (!container) return;

    const filterStatus = state.analytics.escStatusFilter || 'all';
    const all = Array.isArray(state.analytics.escalations) ? state.analytics.escalations : [];
    const sorted = [...all].sort((a, b) => {
      const aOpen = a.status === 'open' ? 0 : 1;
      const bOpen = b.status === 'open' ? 0 : 1;
      if (aOpen !== bOpen) return aOpen - bOpen;
      const uDiff = (Number(b.unblocks_count) || 0) - (Number(a.unblocks_count) || 0);
      if (uDiff !== 0) return uDiff;
      return (Number(b.id) || 0) - (Number(a.id) || 0);
    });
    const visible = filterStatus === 'all' ? sorted : sorted.filter((e) => e.status === filterStatus);

    if (countEl) {
      const openN = all.filter((e) => e.status === 'open').length;
      countEl.textContent = `显示 ${visible.length} / 共 ${all.length}（待处理 ${openN}）`;
    }

    if (!visible.length) {
      container.innerHTML = '<div class="empty-state" style="padding:24px;"><p class="empty-title">暂无高端 AI 求助工单</p><p class="empty-desc">当本地多策略重试或循环保护判定无法收敛时，系统会自动生成去重聚类求助单并按解除阻塞数排序。</p></div>';
      return;
    }

    container.innerHTML = `
      <div class="esc-list">
        ${visible.map((esc) => {
          const id = Number(esc.id) || 0;
          const isOpen = esc.status === 'open';
          const unblocks = toNonNegInt(esc.unblocks_count);
          const taskIds = Array.isArray(esc.task_ids) ? esc.task_ids : [];
          const rep = esc.report && typeof esc.report === 'object' ? esc.report : null;
          const prob = rep && rep.problem ? rep.problem : {};
          const aff = rep && rep.affected ? rep.affected : {};
          const reportMd = esc.report_markdown || (rep && rep.markdown) || (typeof esc.report === 'string' ? esc.report : '');
          const showResolve = Boolean(isOpen && state.analytics.openResolveIds[id]);
          const draft = state.analytics.resolveDrafts[id] || '';
          const resumeChecked = state.analytics.resolveResume[id] !== false;
          const statusBadge = isOpen
            ? '<span class="badge badge-escalated"><span class="badge-dot"></span>待处理</span>'
            : `<span class="badge badge-passed"><span class="badge-dot"></span>${escapeHtml(esc.status === 'dismissed' ? '已忽略' : '已解决')}</span>`;
          const taskButtons = taskIds.map((tid) => `<button type="button" class="parent-link-btn" data-open-task="${Number(tid)}">#${Number(tid)}</button>`).join('');
          const filesText = Array.isArray(aff.write_files) && aff.write_files.length ? `可写文件：${aff.write_files.join(', ')}` : '';
          return `
            <div class="esc-card ${isOpen ? 'is-open' : ''}">
              <div class="esc-head">
                <div class="esc-meta">
                  <span class="task-id">#${id}</span>
                  ${statusBadge}
                  <span class="pill-neutral ${unblocks > 0 ? 'pill-unblock' : ''}">解除阻塞 ${unblocks}</span>
                  ${esc.project ? `<span class="pill-neutral">${escapeHtml(esc.project)}</span>` : ''}
                  ${prob.error_type ? `<span class="pill-neutral mono">${escapeHtml(prob.error_type)}</span>` : ''}
                  ${taskButtons}
                </div>
                <div style="display:flex; align-items:center; gap:6px;">
                  <span class="time-cell" title="${escapeHtml(formatFullTime(esc.updated || esc.created))}">${escapeHtml(formatTime(esc.updated || esc.created))}</span>
                  ${reportMd ? `<button type="button" class="btn btn-secondary btn-sm" data-esc-copy="${id}">复制求助单</button>` : ''}
                  ${isOpen ? `<button type="button" class="btn btn-primary btn-sm" data-esc-toggle="${id}">${showResolve ? '收起' : '解决'}</button>` : ''}
                </div>
              </div>
              <h3 class="esc-title">${escapeHtml(esc.title || `求助工单 #${id}`)}</h3>
              ${(prob.reason || filesText) ? `<div class="esc-summary">${escapeHtml([prob.reason, filesText].filter(Boolean).join(' · '))}</div>` : ''}
              ${reportMd ? `
                <details class="esc-report-details">
                  <summary>查看聚类求助报告（最小上下文 Markdown）</summary>
                  <pre class="esc-report-pre">${escapeHtml(reportMd)}</pre>
                </details>
              ` : ''}
              ${showResolve ? `
                <div class="esc-resolve-form">
                  <textarea class="textarea" rows="3" data-esc-draft="${id}" placeholder="填写架构师结论、根因定位或下一步修改指引...">${escapeHtml(draft)}</textarea>
                  <div class="esc-resolve-foot">
                    <label class="esc-check-label">
                      <input type="checkbox" data-esc-resume="${id}" ${resumeChecked ? 'checked' : ''}>
                      <span>同时恢复关联的待求助任务重新入队</span>
                    </label>
                    <div style="display:flex; gap:6px;">
                      <button type="button" class="btn btn-secondary btn-sm" data-esc-toggle="${id}">取消</button>
                      <button type="button" class="btn btn-primary btn-sm" data-esc-submit="${id}">确认解决</button>
                    </div>
                  </div>
                </div>
              ` : ''}
              ${!isOpen && esc.resolution ? `<div class="esc-resolution-box"><strong>处理结论：</strong>${escapeHtml(esc.resolution)}</div>` : ''}
            </div>
          `;
        }).join('')}
      </div>
    `;
  }

  function renderEventsList() {
    const container = document.getElementById('analytics-events-list');
    const countEl = document.getElementById('analytics-events-count');
    if (!container) return;

    const lvlFilter = state.analytics.eventLevelFilter || 'all';
    const all = Array.isArray(state.analytics.events) ? state.analytics.events : [];
    const visible = lvlFilter === 'all' ? all : all.filter((ev) => (ev.level || 'info') === lvlFilter);

    if (countEl) {
      countEl.textContent = visible.length === all.length ? `共 ${all.length} 条` : `显示 ${visible.length} / ${all.length} 条`;
    }

    if (!visible.length) {
      container.innerHTML = '<div class="empty-state" style="padding:24px;"><p class="empty-desc">暂无匹配的实时事件日志。</p></div>';
      return;
    }

    container.innerHTML = `
      <table class="data-table">
        <thead>
          <tr>
            <th>时间</th>
            <th>级别</th>
            <th>事件类型</th>
            <th>任务</th>
            <th>Worker</th>
            <th>详情</th>
          </tr>
        </thead>
        <tbody>
          ${visible.map((ev) => {
            const lvl = ['info', 'warn', 'error', 'debug'].includes(ev.level) ? ev.level : 'info';
            const taskCell = ev.task_id !== null && ev.task_id !== undefined
              ? `<button type="button" class="parent-link-btn" data-open-task="${Number(ev.task_id)}">#${Number(ev.task_id)}</button>`
              : '—';
            return `
              <tr>
                <td class="time-cell" title="${escapeHtml(formatFullTime(ev.ts))}">${escapeHtml(formatTime(ev.ts))}</td>
                <td><span class="event-level-badge is-${lvl}">${escapeHtml(lvl)}</span></td>
                <td class="mono" style="font-size:12px; white-space:nowrap;">${escapeHtml(ev.event_type || '—')}</td>
                <td>${taskCell}</td>
                <td class="mono" style="font-size:12px;">${escapeHtml(ev.worker || '—')}</td>
                <td class="event-detail-cell">${escapeHtml(ev.detail || '—')}</td>
              </tr>
            `;
          }).join('')}
        </tbody>
      </table>
    `;
  }

  /* ---------- Detail Drawer ---------- */

  function getTaskById(id) {
    const numId = Number(id);
    return state.data.tasks.find((t) => Number(t.id) === numId) || null;
  }

  function computeTaskSignature(task) {
    return JSON.stringify([
      task.id,
      task.status,
      task.updated,
      task.selected,
      task.ms,
      task.tokens,
      task.prompt_tokens,
      task.cached_tokens,
      task.output,
      task.error,
      task.reason,
      task.evidence,
      task.model,
      task.worker,
      task.strategy,
      task.attempt_no,
      state.data.pool_mode
    ]);
  }

  function openTaskDrawer(taskId) {
    const task = getTaskById(taskId);
    if (!task) return;
    const switchingTask = state.activeDrawerTaskId !== Number(task.id);
    state.activeDrawerTaskId = Number(task.id);
    state.lastDrawerSignature = '';

    if (switchingTask) {
      const reviewInput = document.getElementById('review-evidence-input');
      const reviewErr = document.getElementById('review-error');
      if (reviewInput) reviewInput.value = '';
      if (reviewErr) reviewErr.hidden = true;
    }

    const backdrop = document.getElementById('drawer-backdrop');
    if (backdrop) backdrop.hidden = false;
    renderDrawer(true);
    if ((Number(task.context_chars) || 0) > 0 && !task.context && !state.drawerContextCache[task.id]) {
      fetch(`/api/tasks/${Number(task.id)}`, { cache: 'no-store' })
        .then((res) => (res.ok ? res.json() : null))
        .then((full) => {
          if (full && typeof full.context === 'string' && full.context) {
            state.drawerContextCache[task.id] = full.context;
            if (state.activeDrawerTaskId === Number(task.id)) {
              renderDrawer(true);
            }
          }
        })
        .catch(() => {});
    }
  }

  function closeTaskDrawer() {
    state.activeDrawerTaskId = null;
    state.lastDrawerSignature = '';
    const backdrop = document.getElementById('drawer-backdrop');
    if (backdrop) backdrop.hidden = true;
  }

  function renderDrawer(force = false) {
    if (state.activeDrawerTaskId === null) return;
    const task = getTaskById(state.activeDrawerTaskId);
    if (!task) {
      closeTaskDrawer();
      return;
    }

    const sig = computeTaskSignature(task);
    if (!force && sig === state.lastDrawerSignature) {
      return;
    }
    state.lastDrawerSignature = sig;

    const id = Number(task.id) || 0;
    const metaTop = document.getElementById('drawer-meta-top');
    const titleEl = document.getElementById('drawer-title');
    const contentEl = document.getElementById('drawer-content');
    const reviewPanel = document.getElementById('drawer-review-panel');
    const footerEl = document.getElementById('drawer-footer');

    if (metaTop) {
      const parentBtn = task.parent !== null && task.parent !== undefined
        ? `<button type="button" class="parent-link-btn" data-open-task="${Number(task.parent)}">父任务 #${Number(task.parent)}</button>`
        : '';
      const strategyPill = (task.strategy && task.strategy !== 'direct') || Number(task.attempt_no) > 1
        ? `<span class="pill-neutral mono">${escapeHtml(STRATEGY_LABELS[task.strategy] || task.strategy || 'direct')} · #${Math.max(1, Number(task.attempt_no) || 1)}</span>`
        : '';
      metaTop.innerHTML = `
        <span class="task-id">#${id}</span>
        ${renderStatusBadge(task.status)}
        ${task.lab ? '<span class="pill-neutral pill-lab">能力评估</span>' : ''}
        ${strategyPill}
        ${parentBtn}
      `;
    }

    if (titleEl) {
      titleEl.textContent = getTaskDisplayTitle(task);
    }

    // Checks parsing
    const checkLines = (task.checks || '')
      .split(/\r?\n/)
      .map((line) => line.trim())
      .filter(Boolean);
    const hasOutput = typeof task.output === 'string' && task.output.length > 0;
    const outputStr = task.output || '';

    const checksHtml = checkLines.length > 0
      ? `
        <div class="drawer-section">
          <div class="drawer-section-header">
            <h3 class="drawer-section-title">验收检查项 (${checkLines.length})</h3>
          </div>
          <ul class="checks-list">
            ${checkLines.map((line) => {
              let cls = '';
              let icon = '<svg class="check-icon" width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8"><circle cx="12" cy="12" r="8"/></svg>';
              if (hasOutput) {
                const hit = outputStr.includes(line);
                cls = hit ? 'is-hit' : 'is-miss';
                icon = hit
                  ? '<svg class="check-icon" width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><polyline points="20 6 9 17 4 12"/></svg>'
                  : '<svg class="check-icon" width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><path d="M18 6L6 18M6 6l12 12"/></svg>';
              }
              return `<li class="check-item ${cls}">${icon}<span>${escapeHtml(line)}</span></li>`;
            }).join('')}
          </ul>
        </div>
      `
      : '';

    const reasonHtml = (task.reason || '').trim()
      ? `
        <div class="drawer-section">
          <h3 class="drawer-section-title">路由说明</h3>
          <div class="reason-box">${escapeHtml(task.reason)}</div>
        </div>
      `
      : '';

    const evidenceHtml = (task.evidence || '').trim()
      ? `
        <div class="drawer-section">
          <h3 class="drawer-section-title">验收依据</h3>
          <div class="evidence-box">${escapeHtml(task.evidence)}</div>
        </div>
      `
      : '';

    const errorHtml = (task.error || '').trim()
      ? `
        <div class="drawer-section">
          <h3 class="drawer-section-title">错误信息</h3>
          <div class="error-box">${escapeHtml(task.error)}</div>
        </div>
      `
      : '';

    const outputPlaceholder = (task.status === 'queued' || task.status === 'running')
      ? '任务正在处理中，输出将在完成后自动更新...'
      : '无输出内容';

    if (contentEl) {
      const taskWorker = (state.data.workers || []).find((w) => w && w.id === task.worker);
      const taskModelDisplay = taskWorker && state.data.pool_mode === 'pool'
        ? `${taskWorker.name} (${task.model || taskWorker.model || '—'})`
        : (task.model || '—');
      contentEl.innerHTML = `
        <div class="detail-meta-grid">
          <div class="detail-meta-item">
            <span class="detail-meta-label">任务类型</span>
            <span class="detail-meta-value">${escapeHtml(KIND_LABELS[task.kind] || task.kind || '—')}</span>
          </div>
          <div class="detail-meta-item">
            <span class="detail-meta-label">推理档位</span>
            <span class="detail-meta-value">${renderEffortText(task.effort, task.selected)}</span>
          </div>
          <div class="detail-meta-item">
            <span class="detail-meta-label">所属项目</span>
            <span class="detail-meta-value" title="${escapeHtml(task.project || '')}">${escapeHtml((task.project || '').trim() || '—')}</span>
          </div>
          <div class="detail-meta-item">
            <span class="detail-meta-label">执行模型</span>
            <span class="detail-meta-value mono" title="${escapeHtml(taskModelDisplay)}">${escapeHtml(taskModelDisplay)}</span>
          </div>
          <div class="detail-meta-item">
            <span class="detail-meta-label">耗时 / Token</span>
            <span class="detail-meta-value mono">${escapeHtml(formatDuration(task.ms))} · ${escapeHtml(formatTokens(task.tokens))}</span>
          </div>
          <div class="detail-meta-item">
            <span class="detail-meta-label">更新时间</span>
            <span class="detail-meta-value mono" title="${escapeHtml(formatFullTime(task.updated || task.created))}">${escapeHtml(formatTime(task.updated || task.created))}</span>
          </div>
          ${renderTaskCacheMetaHtml(task)}
        </div>

        ${reasonHtml}
        ${errorHtml}
        ${evidenceHtml}

        ${((task.write_files && task.write_files.length) || (task.depends_on && task.depends_on.length) || task.target_function || task.test_command) ? `
        <div class="drawer-section">
          <h3 class="drawer-section-title">任务契约</h3>
          <div class="reason-box mono">${escapeHtml([
            task.target_function ? `目标函数: ${task.target_function}` : '',
            task.write_files && task.write_files.length ? `写入文件: ${task.write_files.join(', ')}` : '',
            task.depends_on && task.depends_on.length ? `依赖任务: ${task.depends_on.map((d) => '#' + d).join(', ')}` : '',
            task.test_command ? `测试命令: ${task.test_command}` : ''
          ].filter(Boolean).join('\n'))}</div>
        </div>
        ` : ''}

        <div class="drawer-section">
          <h3 class="drawer-section-title">任务指令</h3>
          <pre class="pre-box">${escapeHtml(task.prompt || '—')}</pre>
        </div>

        ${((task.context || state.drawerContextCache[task.id] || '').trim() || (Number(task.context_chars) || 0) > 0) ? `
        <div class="drawer-section">
          <h3 class="drawer-section-title">共享模块上下文 (${escapeHtml(Array.isArray(task.context_files) && task.context_files.length ? task.context_files.join(', ') : (task.context_hash ? task.context_hash.slice(0, 8) : '已附带'))})</h3>
          <pre class="pre-box">${escapeHtml((task.context || state.drawerContextCache[task.id] || '').trim() || '加载共享上下文中...')}</pre>
        </div>
        ` : ''}

        ${checksHtml}

        <div class="drawer-section">
          <div class="drawer-section-header">
            <h3 class="drawer-section-title">输出结果</h3>
            <button type="button" class="btn btn-secondary btn-sm" id="copy-output-btn" ${hasOutput ? '' : 'disabled'}>复制输出</button>
          </div>
          <pre class="output-box" id="drawer-output-pre">${hasOutput ? escapeHtml(task.output) : `<span style="color: var(--ink-faint);">${escapeHtml(outputPlaceholder)}</span>`}</pre>
        </div>
      `;
    }

    // Show/hide static review panel without disturbing its textarea
    if (reviewPanel) {
      reviewPanel.hidden = task.status !== 'review';
    }

    // Contextual footer actions
    if (footerEl) {
      const leftBtns = [];
      const rightBtns = [];

      if (task.status === 'queued') {
        leftBtns.push(`<button type="button" class="btn btn-secondary" data-task-action="pause" data-task-id="${id}">暂停任务</button>`);
        leftBtns.push(`<button type="button" class="btn btn-danger-outline" data-task-action="cancel" data-task-id="${id}">取消任务</button>`);
      }
      if (task.status === 'running') {
        leftBtns.push(`<button type="button" class="btn btn-danger-outline" data-task-action="cancel" data-task-id="${id}">取消任务</button>`);
      }
      if (task.status === 'paused' || task.status === 'escalated') {
        leftBtns.push(`<button type="button" class="btn btn-primary" data-task-action="resume" data-task-id="${id}">恢复入队</button>`);
      }
      if (task.status === 'failed' || task.status === 'cancelled') {
        leftBtns.push(`<button type="button" class="btn btn-secondary" data-task-action="retry" data-task-id="${id}">重新执行</button>`);
      }
      if (task.status === 'failed' || task.status === 'review') {
        const solveCls = task.status === 'failed' ? 'btn btn-primary' : 'btn btn-secondary';
        rightBtns.push(`<button type="button" class="${solveCls}" data-task-action="solve" data-task-id="${id}">自动求解</button>`);
      }
      if (!task.lab && hasOutput && (task.status === 'passed' || task.status === 'failed')) {
        rightBtns.push(`<button type="button" class="btn btn-primary" data-followup-task="${id}">创建后续任务</button>`);
      }

      if (leftBtns.length === 0 && rightBtns.length === 0) {
        footerEl.innerHTML = `<span style="font-size:12.5px; color:var(--ink-muted);">创建于 ${escapeHtml(formatFullTime(task.created))}</span>`;
      } else {
        footerEl.innerHTML = `
          <div class="drawer-footer-group">${leftBtns.join('')}</div>
          <div class="drawer-footer-group">${rightBtns.join('')}</div>
        `;
      }
    }
  }

  function syncEffortControls() {
    const enabled = isEffortEnabled();

    // Task modal effort selector
    const effortSelect = document.getElementById('input-effort');
    const effortHint = document.getElementById('input-effort-hint');
    if (effortSelect) {
      Array.from(effortSelect.options).forEach((opt) => {
        if (opt.value === 'auto') {
          opt.textContent = enabled ? '自适应路由 (auto)' : '服务默认 (auto)';
        } else {
          opt.disabled = !enabled;
        }
      });
      if (!enabled && effortSelect.value !== 'auto') {
        effortSelect.value = 'auto';
      }
    }
    if (effortHint) {
      effortHint.hidden = enabled;
    }

    // Lab effort segmented control
    if (!enabled) {
      state.selectedLabEffort = 'default';
    } else if (state.selectedLabEffort === 'default') {
      state.selectedLabEffort = state.lastEnabledLabEffort || 'medium';
    }

    document.querySelectorAll('#lab-effort-selector .seg-btn').forEach((btn) => {
      const eff = btn.dataset.effort;
      const isDefaultBtn = eff === 'default';
      const visible = enabled ? !isDefaultBtn : isDefaultBtn;
      btn.hidden = !visible;
      btn.disabled = !visible;
      const active = visible && eff === state.selectedLabEffort;
      btn.classList.toggle('is-active', active);
      btn.setAttribute('aria-checked', active ? 'true' : 'false');
    });

    const labDesc = document.getElementById('lab-launcher-desc');
    if (labDesc) {
      labDesc.textContent = enabled
        ? '每档各跑一道规划、编码、修复、审查和文档题。结果会影响同类任务的自动选档。'
        : '当前模型未启用推理档位，仅使用服务默认配置运行 5 项标准基准题（规划、编码、修复、审查、文档）。';
    }
    const labBtnLabel = document.getElementById('run-lab-btn-label');
    if (labBtnLabel) {
      labBtnLabel.textContent = enabled ? '运行评估套件' : '运行评估 (5项)';
    }
  }

  function renderAll() {
    syncEffortControls();
    renderConnectionBanner();
    renderSidebarStatus();
    syncAnalyticsFilterOptions();
    renderOverview();
    renderLab();
    renderProfile();
    if (state.activeDrawerTaskId !== null) {
      renderDrawer(false);
    }
  }

  /* ---------- Navigation & Modals ---------- */

  function switchView(viewName, options = {}) {
    if (!VIEW_META[viewName]) return;
    const prevView = state.activeView;
    state.activeView = viewName;
    window.scrollTo(0, 0);

    if (!options.fromHash && window.location.hash !== `#${viewName}`) {
      try {
        window.history.replaceState(null, '', `#${viewName}`);
      } catch (_) {
        // ignore history errors in restricted origins
      }
    }

    if (prevView === 'monitor' && viewName !== 'monitor') {
      window.SynapseMonitor?.deactivate();
    }

    document.querySelectorAll('.nav-item[data-view]').forEach((btn) => {
      const active = btn.dataset.view === viewName;
      btn.classList.toggle('is-active', active);
      if (active) {
        btn.setAttribute('aria-current', 'page');
      } else {
        btn.removeAttribute('aria-current');
      }
    });

    document.querySelectorAll('.view-section').forEach((sec) => {
      const active = sec.id === `view-${viewName}`;
      sec.hidden = !active;
      sec.classList.toggle('is-active', active);
    });

    const titleEl = document.getElementById('page-title');
    const subEl = document.getElementById('page-subtitle');
    if (titleEl) titleEl.textContent = VIEW_META[viewName].title;
    if (subEl) subEl.textContent = VIEW_META[viewName].subtitle;

    if (viewName === 'analytics') {
      renderAnalytics();
      fetchAnalytics(false);
    } else if (viewName === 'monitor') {
      window.SynapseMonitor?.activate();
    } else if (viewName === 'research') {
      const host = document.getElementById('research-root');
      if (host && window.SynapseResearch && typeof window.SynapseResearch.mount === 'function') {
        const mounted = window.SynapseResearch.mount(host);
        if (mounted && typeof mounted.refresh === 'function') mounted.refresh();
      }
    }

    closeMobileSidebar();
  }

  function openMobileSidebar() {
    document.getElementById('sidebar')?.classList.add('is-open');
    document.getElementById('sidebar-backdrop')?.classList.add('is-open');
  }

  function closeMobileSidebar() {
    document.getElementById('sidebar')?.classList.remove('is-open');
    document.getElementById('sidebar-backdrop')?.classList.remove('is-open');
  }

  function openTaskModal(parentTask = null) {
    state.followupParentTask = parentTask;
    const backdrop = document.getElementById('task-modal-backdrop');
    const titleEl = document.getElementById('task-modal-title');
    const banner = document.getElementById('followup-banner');
    const bannerLabel = document.getElementById('followup-banner-label');
    const formError = document.getElementById('task-form-error');
    const projectInput = document.getElementById('input-project');
    const titleInput = document.getElementById('input-title');
    const promptInput = document.getElementById('input-prompt');
    const checksInput = document.getElementById('input-checks');
    const kindSelect = document.getElementById('input-kind');
    const effortSelect = document.getElementById('input-effort');

    if (formError) formError.hidden = true;
    syncEffortControls();

    if (parentTask) {
      if (titleEl) titleEl.textContent = '创建后续任务';
      if (banner) banner.hidden = false;
      if (bannerLabel) {
        bannerLabel.textContent = `基于 #${Number(parentTask.id)}「${getTaskDisplayTitle(parentTask)}」创建后续任务（后端自动传入上下文）`;
      }
      if (projectInput) projectInput.value = parentTask.project || '';
      if (titleInput) titleInput.value = '';
      if (promptInput) promptInput.value = '';
      if (checksInput) checksInput.value = '';
      if (kindSelect) kindSelect.value = 'auto';
      if (effortSelect) effortSelect.value = 'auto';
    } else {
      if (titleEl) titleEl.textContent = '新建工程任务';
      if (banner) banner.hidden = true;
    }

    if (backdrop) backdrop.hidden = false;
    window.setTimeout(() => {
      if (promptInput && parentTask) {
        promptInput.focus();
      } else if (titleInput) {
        titleInput.focus();
      }
    }, 20);
  }

  function closeTaskModal() {
    const backdrop = document.getElementById('task-modal-backdrop');
    if (backdrop) backdrop.hidden = true;
  }

  /* ---------- Actions ---------- */

  async function handleTaskAction(taskId, action) {
    const id = Number(taskId);
    if (!id) return;
    try {
      const result = await apiPost(`/api/tasks/${id}/${action}`, {});
      let msg = '操作成功';
      if (action === 'cancel') {
        msg = `已取消任务 #${id}`;
      } else if (action === 'retry') {
        msg = `已创建重试任务 #${result.id}`;
      } else if (action === 'pause') {
        msg = `已暂停任务 #${id}`;
      } else if (action === 'resume') {
        msg = `已恢复任务 #${id} 重新入队`;
      } else if (action === 'solve') {
        if (result && result.solver_action === 'retry') {
          const strat = (result.decision && result.decision.strategy) || result.strategy || '';
          msg = `已切换策略「${STRATEGY_LABELS[strat] || strat}」创建求解任务 #${result.id}`;
        } else {
          const escId = result && result.escalation ? result.escalation.id : '';
          msg = `任务 #${id} 已升级至高端 AI 求助队列${escId ? `（工单 #${escId}）` : ''}`;
        }
      }
      showToast(msg, 'success');
      await fetchState(false);
      if (state.activeView === 'analytics') {
        fetchAnalytics(false);
      }
      if ((action === 'retry' || (action === 'solve' && result && result.solver_action === 'retry')) && state.activeDrawerTaskId === id && getTaskById(result.id)) {
        openTaskDrawer(result.id);
      }
    } catch (err) {
      showToast(err.message || '操作失败', 'error');
    }
  }

  async function handleReviewDecision(action) {
    const id = state.activeDrawerTaskId;
    if (!id) return;
    const input = document.getElementById('review-evidence-input');
    const errEl = document.getElementById('review-error');
    const approveBtn = document.getElementById('review-approve-btn');
    const rejectBtn = document.getElementById('review-reject-btn');

    const evidence = (input ? input.value : '').trim();
    if (!evidence) {
      if (errEl) {
        errEl.textContent = '请填写验收依据后再提交决定。';
        errEl.hidden = false;
      }
      if (input) input.focus();
      return;
    }

    if (errEl) errEl.hidden = true;
    if (approveBtn) approveBtn.disabled = true;
    if (rejectBtn) rejectBtn.disabled = true;

    try {
      await apiPost(`/api/tasks/${id}/${action}`, { evidence });
      if (input) input.value = '';
      showToast(action === 'approve' ? `已批准任务 #${id}` : `已驳回任务 #${id}`, 'success');
      await fetchState(false);
    } catch (err) {
      if (errEl) {
        errEl.textContent = err.message || '提交验收决定失败';
        errEl.hidden = false;
      }
    } finally {
      if (approveBtn) approveBtn.disabled = false;
      if (rejectBtn) rejectBtn.disabled = false;
    }
  }

  async function handleTaskSubmit(e) {
    e.preventDefault();
    const formError = document.getElementById('task-form-error');
    const submitBtn = document.getElementById('task-submit-btn');

    const title = (document.getElementById('input-title')?.value || '').trim();
    const project = (document.getElementById('input-project')?.value || '').trim();
    const kind = document.getElementById('input-kind')?.value || 'auto';
    const effort = document.getElementById('input-effort')?.value || 'auto';
    const prompt = (document.getElementById('input-prompt')?.value || '').trim();
    const checks = (document.getElementById('input-checks')?.value || '').trim();

    if (!prompt) {
      if (formError) {
        formError.textContent = '请填写任务指令内容。';
        formError.hidden = false;
      }
      document.getElementById('input-prompt')?.focus();
      return;
    }

    if (formError) formError.hidden = true;
    syncEffortControls();
    if (submitBtn) {
      submitBtn.disabled = true;
      submitBtn.textContent = '提交中...';
    }

    const payload = {
      prompt,
      project,
      kind,
      effort,
      checks
    };
    if (title) payload.title = title;
    if (state.followupParentTask && state.followupParentTask.id) {
      payload.parent = Number(state.followupParentTask.id);
    }

    try {
      const created = await apiPost('/api/tasks', payload);
      document.getElementById('task-form')?.reset();
      state.followupParentTask = null;
      closeTaskModal();
      showToast(created && created.id ? `已创建任务 #${created.id}` : '任务已提交', 'success');
      switchView('overview');
      await fetchState(false);
    } catch (err) {
      if (formError) {
        formError.textContent = err.message || '提交任务失败';
        formError.hidden = false;
      }
    } finally {
      if (submitBtn) {
        submitBtn.disabled = false;
        submitBtn.textContent = '提交任务';
      }
    }
  }

  async function handleRunLab() {
    const btn = document.getElementById('run-lab-btn');
    const enabled = isEffortEnabled();
    const effort = enabled ? state.selectedLabEffort : 'all';
    if (enabled && !['none', 'low', 'medium', 'high', 'all'].includes(effort)) return;

    if (btn) btn.disabled = true;
    try {
      await apiPost('/api/lab', { effort });
      const label = !enabled
        ? '服务默认 (5项)'
        : (effort === 'all' ? '全档位 (20项)' : `${EFFORT_LABELS[effort]} 档位 (5项)`);
      showToast(`已调度 ${label} 能力评估套件`, 'success');
      await fetchState(false);
    } catch (err) {
      showToast(err.message || '调度评估套件失败', 'error');
    } finally {
      if (btn) btn.disabled = false;
    }
  }

  async function handleCopyOutput() {
    const task = getTaskById(state.activeDrawerTaskId);
    if (!task || !task.output) return;
    const btn = document.getElementById('copy-output-btn');
    try {
      if (navigator.clipboard && navigator.clipboard.writeText) {
        await navigator.clipboard.writeText(task.output);
      } else {
        const ta = document.createElement('textarea');
        ta.value = task.output;
        ta.style.position = 'fixed';
        ta.style.opacity = '0';
        document.body.appendChild(ta);
        ta.select();
        document.execCommand('copy');
        ta.remove();
      }
      if (btn) {
        btn.textContent = '已复制';
        window.setTimeout(() => {
          if (btn) btn.textContent = '复制输出';
        }, 1600);
      }
    } catch (_) {
      showToast('复制失败，请手动选中文本复制', 'error');
    }
  }

  /* ---------- Event Wiring ---------- */

  function bindEvents() {
    // Sidebar nav (only view tabs; keep #providers-btn untouched)
    document.querySelectorAll('.nav-item[data-view]').forEach((btn) => {
      btn.addEventListener('click', () => switchView(btn.dataset.view));
    });

    document.getElementById('brand-link')?.addEventListener('click', (e) => {
      e.preventDefault();
      switchView('overview');
    });

    document.getElementById('goto-profile-btn')?.addEventListener('click', () => switchView('profile'));
    document.getElementById('profile-goto-lab-btn')?.addEventListener('click', () => switchView('lab'));

    // Mobile sidebar
    document.getElementById('sidebar-open-btn')?.addEventListener('click', openMobileSidebar);
    document.getElementById('sidebar-close-btn')?.addEventListener('click', closeMobileSidebar);
    document.getElementById('sidebar-backdrop')?.addEventListener('click', closeMobileSidebar);

    // Topbar buttons
    document.getElementById('refresh-btn')?.addEventListener('click', () => {
      fetchState(true);
      if (state.activeView === 'analytics') {
        fetchAnalytics(true);
      } else if (state.activeView === 'monitor') {
        window.SynapseMonitor?.refreshNow();
      }
    });
    document.getElementById('new-task-btn')?.addEventListener('click', () => openTaskModal(null));

    // Analytics view filters & exports
    document.getElementById('analytics-filter-project')?.addEventListener('change', (e) => {
      state.analytics.filters.project = e.target.value;
      fetchAnalytics(false);
    });
    document.getElementById('analytics-filter-days')?.addEventListener('change', (e) => {
      state.analytics.filters.days = e.target.value;
      fetchAnalytics(false);
    });
    document.getElementById('analytics-filter-model')?.addEventListener('change', (e) => {
      state.analytics.filters.model = e.target.value;
      fetchAnalytics(false);
    });
    document.getElementById('analytics-filter-kind')?.addEventListener('change', (e) => {
      state.analytics.filters.kind = e.target.value;
      fetchAnalytics(false);
    });
    document.getElementById('analytics-reset-btn')?.addEventListener('click', () => {
      state.analytics.filters = { project: 'all', days: 'all', model: 'all', kind: 'all' };
      ['analytics-filter-project', 'analytics-filter-days', 'analytics-filter-model', 'analytics-filter-kind'].forEach((id) => {
        const sel = document.getElementById(id);
        if (sel) sel.value = 'all';
      });
      fetchAnalytics(false);
    });
    document.getElementById('analytics-export-json-btn')?.addEventListener('click', () => handleExportAnalytics('json'));
    document.getElementById('analytics-export-csv-btn')?.addEventListener('click', () => handleExportAnalytics('csv'));
    document.getElementById('analytics-esc-status')?.addEventListener('change', (e) => {
      state.analytics.escStatusFilter = e.target.value;
      renderEscalationsList();
    });
    document.getElementById('analytics-event-level')?.addEventListener('change', (e) => {
      state.analytics.eventLevelFilter = e.target.value;
      renderEventsList();
    });

    // Preserve inline escalation resolve draft inputs
    document.addEventListener('input', (e) => {
      const ta = e.target && e.target.closest ? e.target.closest('[data-esc-draft]') : null;
      if (ta) {
        state.analytics.resolveDrafts[Number(ta.dataset.escDraft)] = ta.value;
      }
    });
    document.addEventListener('change', (e) => {
      const cb = e.target && e.target.closest ? e.target.closest('[data-esc-resume]') : null;
      if (cb) {
        state.analytics.resolveResume[Number(cb.dataset.escResume)] = cb.checked;
      }
    });

    // Task filters (never replaced by polling)
    document.getElementById('filter-search')?.addEventListener('input', (e) => {
      state.filters.search = e.target.value;
      renderTaskTable(state.data.tasks.filter((t) => !t.lab));
    });
    document.getElementById('filter-status')?.addEventListener('change', (e) => {
      state.filters.status = e.target.value;
      renderTaskTable(state.data.tasks.filter((t) => !t.lab));
    });
    document.getElementById('filter-kind')?.addEventListener('change', (e) => {
      state.filters.kind = e.target.value;
      renderTaskTable(state.data.tasks.filter((t) => !t.lab));
    });
    document.getElementById('filter-project')?.addEventListener('change', (e) => {
      state.filters.project = e.target.value;
      renderTaskTable(state.data.tasks.filter((t) => !t.lab));
    });

    // Lab selector & filters
    document.getElementById('lab-effort-selector')?.addEventListener('click', (e) => {
      const btn = e.target.closest('.seg-btn');
      if (!btn || btn.disabled || !btn.dataset.effort) return;
      state.selectedLabEffort = btn.dataset.effort;
      if (isEffortEnabled() && btn.dataset.effort !== 'default') {
        state.lastEnabledLabEffort = btn.dataset.effort;
      }
      document.querySelectorAll('#lab-effort-selector .seg-btn').forEach((b) => {
        const active = b === btn;
        b.classList.toggle('is-active', active);
        b.setAttribute('aria-checked', active ? 'true' : 'false');
      });
    });

    document.getElementById('run-lab-btn')?.addEventListener('click', handleRunLab);

    document.getElementById('lab-filter-effort')?.addEventListener('change', (e) => {
      state.labFilters.effort = e.target.value;
      renderLab();
    });
    document.getElementById('lab-filter-status')?.addEventListener('change', (e) => {
      state.labFilters.status = e.target.value;
      renderLab();
    });

    // Modal controls
    document.getElementById('task-modal-close')?.addEventListener('click', closeTaskModal);
    document.getElementById('task-modal-cancel')?.addEventListener('click', closeTaskModal);
    document.getElementById('task-modal-backdrop')?.addEventListener('click', (e) => {
      if (e.target.id === 'task-modal-backdrop') closeTaskModal();
    });
    document.getElementById('clear-followup-btn')?.addEventListener('click', () => {
      state.followupParentTask = null;
      const banner = document.getElementById('followup-banner');
      const titleEl = document.getElementById('task-modal-title');
      if (banner) banner.hidden = true;
      if (titleEl) titleEl.textContent = '新建工程任务';
    });
    document.getElementById('task-form')?.addEventListener('submit', handleTaskSubmit);

    // Drawer controls
    document.getElementById('drawer-close-btn')?.addEventListener('click', closeTaskDrawer);
    document.getElementById('drawer-backdrop')?.addEventListener('click', (e) => {
      if (e.target.id === 'drawer-backdrop') closeTaskDrawer();
    });
    document.getElementById('review-approve-btn')?.addEventListener('click', () => handleReviewDecision('approve'));
    document.getElementById('review-reject-btn')?.addEventListener('click', () => handleReviewDecision('reject'));

    // Global delegated clicks (table rows, quick actions, drawer buttons)
    document.addEventListener('click', (e) => {
      const target = e.target;

      if (target.closest('#copy-output-btn')) {
        handleCopyOutput();
        return;
      }

      const escCopyBtn = target.closest('[data-esc-copy]');
      if (escCopyBtn) {
        e.stopPropagation();
        const escId = Number(escCopyBtn.dataset.escCopy);
        const item = (state.analytics.escalations || []).find((x) => Number(x.id) === escId);
        const text = item ? (item.report_markdown || (item.report && item.report.markdown) || '') : '';
        if (text) {
          if (navigator.clipboard && navigator.clipboard.writeText) {
            navigator.clipboard.writeText(text).then(
              () => showToast(`已复制工单 #${escId} 聚类求助报告`, 'success'),
              () => showToast('复制失败，请展开手动复制', 'error')
            );
          } else {
            showToast('请展开报告后手动复制', 'default');
          }
        }
        return;
      }

      const escToggleBtn = target.closest('[data-esc-toggle]');
      if (escToggleBtn) {
        e.stopPropagation();
        const escId = Number(escToggleBtn.dataset.escToggle);
        state.analytics.openResolveIds[escId] = !state.analytics.openResolveIds[escId];
        if (state.analytics.resolveResume[escId] === undefined) {
          state.analytics.resolveResume[escId] = true;
        }
        renderEscalationsList();
        return;
      }

      const escSubmitBtn = target.closest('[data-esc-submit]');
      if (escSubmitBtn) {
        e.stopPropagation();
        handleResolveEscalation(escSubmitBtn.dataset.escSubmit);
        return;
      }

      const actionBtn = target.closest('[data-task-action]');
      if (actionBtn) {
        e.stopPropagation();
        handleTaskAction(actionBtn.dataset.taskId, actionBtn.dataset.taskAction);
        return;
      }

      const followupBtn = target.closest('[data-followup-task]');
      if (followupBtn) {
        e.stopPropagation();
        const parentTask = getTaskById(followupBtn.dataset.followupTask);
        if (parentTask) {
          closeTaskDrawer();
          openTaskModal(parentTask);
        }
        return;
      }

      const uiAction = target.closest('[data-action]');
      if (uiAction) {
        const act = uiAction.dataset.action;
        if (act === 'open-new-task') {
          openTaskModal(null);
        } else if (act === 'reset-filters') {
          state.filters = { search: '', status: 'all', kind: 'all', project: 'all' };
          const s = document.getElementById('filter-search');
          const st = document.getElementById('filter-status');
          const k = document.getElementById('filter-kind');
          const p = document.getElementById('filter-project');
          if (s) s.value = '';
          if (st) st.value = 'all';
          if (k) k.value = 'all';
          if (p) p.value = 'all';
          renderTaskTable(state.data.tasks.filter((t) => !t.lab));
        }
        return;
      }

      const openTaskEl = target.closest('[data-open-task]');
      if (openTaskEl) {
        openTaskDrawer(openTaskEl.dataset.openTask);
      }
    });

    // Escape closes modal first, then drawer
    document.addEventListener('keydown', (e) => {
      if (e.key !== 'Escape') return;
      const modalBackdrop = document.getElementById('task-modal-backdrop');
      if (modalBackdrop && !modalBackdrop.hidden) {
        closeTaskModal();
        return;
      }
      if (state.activeDrawerTaskId !== null) {
        closeTaskDrawer();
      }
    });
  }

  function init() {
    bindEvents();
    const initialHash = (window.location.hash || '').replace(/^#/, '').trim();
    if (initialHash && VIEW_META[initialHash]) {
      switchView(initialHash, { fromHash: true });
    }
    window.addEventListener('hashchange', () => {
      const hashView = (window.location.hash || '').replace(/^#/, '').trim();
      if (hashView && VIEW_META[hashView] && hashView !== state.activeView) {
        switchView(hashView, { fromHash: true });
      }
    });
    fetchState(false);
    state.pollTimer = window.setInterval(() => {
      if (!document.hidden) {
        fetchState(false);
      }
    }, POLL_INTERVAL_MS);

    document.addEventListener('visibilitychange', () => {
      if (!document.hidden) {
        fetchState(false);
      }
    });

    window.addEventListener('synapse:providers-changed', () => {
      fetchState(false);
      if (state.activeView === 'analytics') {
        fetchAnalytics(false);
      }
    });
  }

  if (document.readyState === 'loading') {
    document.addEventListener('DOMContentLoaded', init);
  } else {
    init();
  }
})();
