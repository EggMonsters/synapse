/* Synapse Real-time Performance Monitor & APM UI
 * Exposes window.SynapseMonitor = { init, activate, deactivate, refreshNow, updateStateSnapshot }
 * Strict CSP compliance (default-src 'self', zero external CDN scripts, pure inline SVG charts).
 * Zero background overhead: polls GET /api/perf?sample=1 every 2500ms ONLY while activated and not paused.
 */
(() => {
  'use strict';

  const POLL_INTERVAL_MS = 2500;
  const PERF_ENDPOINT = '/api/perf?sample=1';
  const DEFAULT_TTFT_NOTE = 'TTFT: 非流式(stream=False)未采集';
  const NO_GPU_TEXT = '未检测到 NVIDIA GPU / 未接入';

  const STAGE_DEFS = [
    { key: 'queue_wait_ms', label: '排队等待', short: '排队', color: '#94a3b8' },
    { key: 'classify_ms', label: 'Jev/规则决策', short: '决策', color: '#0284c7' },
    { key: 'preflight_ms', label: '测试/预算预检', short: '预检', color: '#d97706' },
    { key: 'db_ms', label: '框架/SQLite', short: 'DB', color: '#7c3aed' },
    { key: 'gen_ms', label: '模型推理', short: '推理', color: '#059669' }
  ];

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

  const state = {
    root: null,
    initialized: false,
    active: false,
    paused: false,
    fetching: false,
    pollTimer: null,
    abortCtrl: null,
    lastPerf: null,
    lastSampleAt: null,
    error: '',
    stateSnapshot: null,
    els: {}
  };

  /* ---------- Safe Escaping & Formatting Helpers ---------- */

  function escapeHtml(value) {
    if (value === null || value === undefined) return '';
    return String(value)
      .replace(/&/g, '&amp;')
      .replace(/</g, '&lt;')
      .replace(/>/g, '&gt;')
      .replace(/"/g, '&quot;')
      .replace(/'/g, '&#39;');
  }

  function isObj(v) {
    return v !== null && typeof v === 'object' && !Array.isArray(v);
  }

  function numOrNull(v) {
    if (v === null || v === undefined || v === '') return null;
    const n = Number(v);
    return Number.isFinite(n) ? n : null;
  }

  function pickNum(obj, ...keys) {
    if (!isObj(obj)) return null;
    for (const k of keys) {
      const n = numOrNull(obj[k]);
      if (n !== null) return n;
    }
    return null;
  }

  function pickStr(obj, ...keys) {
    if (!isObj(obj)) return '';
    for (const k of keys) {
      const v = obj[k];
      if (typeof v === 'string' && v.trim()) return v.trim();
    }
    return '';
  }

  function clampPct(v) {
    const n = numOrNull(v);
    if (n === null) return 0;
    return Math.max(0, Math.min(100, n));
  }

  function fmtPct(v, digits = 1) {
    const n = numOrNull(v);
    if (n === null) return '—';
    return `${n.toFixed(digits)}%`;
  }

  function fmtMs(v) {
    const n = numOrNull(v);
    if (n === null || n < 0) return '—';
    if (n < 1000) return `${n < 10 ? n.toFixed(1) : Math.round(n)} ms`;
    if (n < 60000) return `${(n / 1000).toFixed(2)} s`;
    const mins = Math.floor(n / 60000);
    const secs = Math.round((n % 60000) / 1000);
    return `${mins}m ${secs}s`;
  }

  function fmtBytes(bytes) {
    const n = numOrNull(bytes);
    if (n === null || n < 0) return '—';
    if (n < 1024) return `${Math.round(n)} B`;
    if (n < 1048576) return `${(n / 1024).toFixed(1)} KB`;
    return `${(n / 1048576).toFixed(2)} MB`;
  }

  function fmtInt(v) {
    const n = numOrNull(v);
    if (n === null) return '—';
    return Math.round(n).toLocaleString('zh-CN');
  }

  function fmtTokens(v) {
    const n = numOrNull(v);
    if (n === null || n < 0) return '—';
    if (n >= 1000000) return `${(n / 1000000).toFixed(2)}M`;
    if (n >= 10000) return `${(n / 1000).toFixed(1)}k`;
    return Math.round(n).toLocaleString('zh-CN');
  }

  function fmtTime(ts) {
    if (ts === null || ts === undefined || ts === '') return '—';
    let d;
    if (typeof ts === 'number') {
      d = new Date(ts > 1e12 ? ts : ts * 1000);
    } else if (/^\d+(\.\d+)?$/.test(String(ts).trim())) {
      const n = Number(ts);
      d = new Date(n > 1e12 ? n : n * 1000);
    } else {
      d = new Date(String(ts));
    }
    if (!d || Number.isNaN(d.getTime())) {
      const s = String(ts);
      const m = s.match(/(\d{2}:\d{2}:\d{2})/);
      return m ? m[1] : s.slice(0, 19);
    }
    const pad = (x) => String(x).padStart(2, '0');
    return `${pad(d.getHours())}:${pad(d.getMinutes())}:${pad(d.getSeconds())}`;
  }

  /* ---------- Normalization Layer (Defensive Schema Adapter) ---------- */

  function normalizeHardware(raw) {
    const hw = isObj(raw) ? raw : {};
    const cpuObj = isObj(hw.cpu) ? hw.cpu : {};
    const ramObj = isObj(hw.ram) ? hw.ram : {};
    const gpuObj = isObj(hw.gpu) ? hw.gpu : {};

    const cpuPct = pickNum(hw, 'cpu_pct', 'cpu_util_pct', 'cpu_percent') ?? pickNum(cpuObj, 'pct', 'util_pct', 'percent');
    const cpuCores = pickNum(hw, 'cpu_cores', 'logical_cores', 'cores') ?? pickNum(cpuObj, 'cores', 'logical_cores');
    const cpuSource = pickStr(hw, 'cpu_source', 'source') || pickStr(cpuObj, 'source');

    let ramUsedMb = pickNum(hw, 'ram_used_mb') ?? pickNum(ramObj, 'used_mb');
    let ramTotalMb = pickNum(hw, 'ram_total_mb') ?? pickNum(ramObj, 'total_mb');
    const ramAvailMb = pickNum(hw, 'ram_available_mb') ?? pickNum(ramObj, 'available_mb');
    if (ramUsedMb === null) {
      const gb = pickNum(hw, 'ram_used_gb') ?? pickNum(ramObj, 'used_gb');
      if (gb !== null) ramUsedMb = gb * 1024;
    }
    if (ramTotalMb === null) {
      const gb = pickNum(hw, 'ram_total_gb') ?? pickNum(ramObj, 'total_gb');
      if (gb !== null) ramTotalMb = gb * 1024;
    }
    let ramPct = pickNum(hw, 'ram_pct', 'ram_percent') ?? pickNum(ramObj, 'pct', 'percent');
    if (ramPct === null && ramUsedMb !== null && ramTotalMb !== null && ramTotalMb > 0) {
      ramPct = (ramUsedMb / ramTotalMb) * 100;
    }

    const gpuName = pickStr(hw, 'gpu_name') || pickStr(gpuObj, 'gpu_name', 'name');
    const gpuUtilPct = pickNum(hw, 'gpu_util_pct', 'gpu_pct') ?? pickNum(gpuObj, 'gpu_util_pct', 'util_pct', 'pct');
    const vramUsedMb = pickNum(hw, 'vram_used_mb') ?? pickNum(gpuObj, 'vram_used_mb', 'memory_used_mb');
    const vramTotalMb = pickNum(hw, 'vram_total_mb') ?? pickNum(gpuObj, 'vram_total_mb', 'memory_total_mb');
    let vramPct = pickNum(hw, 'vram_pct') ?? pickNum(gpuObj, 'vram_pct', 'memory_pct');
    if (vramPct === null && vramUsedMb !== null && vramTotalMb !== null && vramTotalMb > 0) {
      vramPct = (vramUsedMb / vramTotalMb) * 100;
    }
    const powerW = pickNum(hw, 'power_w', 'gpu_power_w') ?? pickNum(gpuObj, 'power_w', 'power_draw_w');
    const tempC = pickNum(hw, 'temp_c', 'gpu_temp_c') ?? pickNum(gpuObj, 'temp_c', 'temperature_c');

    let gpuAvailable;
    if (typeof hw.gpu_available === 'boolean') gpuAvailable = hw.gpu_available;
    else if (typeof gpuObj.available === 'boolean') gpuAvailable = gpuObj.available;
    else if (typeof hw.available === 'boolean') gpuAvailable = hw.available;
    else gpuAvailable = Boolean(gpuName || gpuUtilPct !== null || vramTotalMb !== null || powerW !== null);

    return {
      cpuPct,
      cpuCores,
      cpuSource,
      ramUsedMb,
      ramTotalMb,
      ramAvailMb,
      ramPct,
      gpuAvailable,
      gpuName,
      gpuUtilPct,
      vramUsedMb,
      vramTotalMb,
      vramPct,
      powerW,
      tempC,
      osName: pickStr(hw, 'os_name', 'platform', 'os')
    };
  }

  function normalizeHistory(rawList) {
    if (!Array.isArray(rawList)) return [];
    return rawList.filter(isObj).map((pt) => {
      const gpuObj = isObj(pt.gpu) ? pt.gpu : {};
      const ramObj = isObj(pt.ram) ? pt.ram : {};
      const cpuObj = isObj(pt.cpu) ? pt.cpu : {};
      return {
        ts: pt.ts ?? pt.timestamp ?? null,
        cpuPct: pickNum(pt, 'cpu_pct', 'cpu_util_pct') ?? pickNum(cpuObj, 'pct', 'util_pct'),
        ramPct: pickNum(pt, 'ram_pct', 'ram_percent') ?? pickNum(ramObj, 'pct', 'percent'),
        gpuPct: pickNum(pt, 'gpu_util_pct', 'gpu_pct') ?? pickNum(gpuObj, 'gpu_util_pct', 'util_pct', 'pct'),
        vramPct: pickNum(pt, 'vram_pct') ?? pickNum(gpuObj, 'vram_pct', 'memory_pct'),
        powerW: pickNum(pt, 'power_w', 'gpu_power_w') ?? pickNum(gpuObj, 'power_w'),
        tempC: pickNum(pt, 'temp_c', 'gpu_temp_c') ?? pickNum(gpuObj, 'temp_c')
      };
    });
  }

  function normalizeHttpApm(raw) {
    const h = isObj(raw) ? raw : {};
    const overall = isObj(h.overall) ? h.overall : (isObj(h.summary) ? h.summary : h);
    const totalRequests = pickNum(h, 'total_requests', 'total_calls', 'total', 'count') ?? pickNum(overall, 'count', 'total_requests') ?? 0;
    const qps = pickNum(h, 'qps', 'qps_60s') ?? pickNum(overall, 'qps', 'qps_60s');
    const p50Ms = pickNum(overall, 'p50_ms') ?? pickNum(h, 'p50_ms');
    const p95Ms = pickNum(overall, 'p95_ms') ?? pickNum(h, 'p95_ms');
    const maxMs = pickNum(overall, 'max_ms') ?? pickNum(h, 'max_ms');

    const stRaw = isObj(h.api_state) ? h.api_state
      : (isObj(h.state_endpoint) ? h.state_endpoint
        : (isObj(h.state_stats) ? h.state_stats
          : (isObj(h.state_api) ? h.state_api : null)));

    let stateStats = null;
    if (stRaw) {
      const calls = pickNum(stRaw, 'calls', 'count', 'total') ?? 0;
      const hits304 = pickNum(stRaw, 'not_modified_304', 'hits_304', 'not_modified', 'count_304') ?? 0;
      let savedPct = pickNum(stRaw, 'saved_ratio_pct', 'saved_pct', 'hit_rate_pct');
      if (savedPct === null && calls > 0) savedPct = (hits304 / calls) * 100;
      stateStats = {
        calls,
        hits304,
        avgBytes: pickNum(stRaw, 'avg_bytes', 'mean_bytes'),
        lastBytes: pickNum(stRaw, 'last_bytes', 'latest_bytes'),
        savedPct
      };
    }

    const routesRaw = h.routes ?? h.by_route ?? h.per_route ?? [];
    let routes = [];
    if (Array.isArray(routesRaw)) {
      routes = routesRaw.filter(isObj).map((r) => ({
        path: pickStr(r, 'path', 'route', 'name') || '—',
        count: pickNum(r, 'count', 'calls') ?? 0,
        p50Ms: pickNum(r, 'p50_ms'),
        p95Ms: pickNum(r, 'p95_ms'),
        maxMs: pickNum(r, 'max_ms'),
        avgBytes: pickNum(r, 'avg_bytes')
      }));
    } else if (isObj(routesRaw)) {
      routes = Object.entries(routesRaw).map(([path, r]) => ({
        path,
        count: pickNum(r, 'count', 'calls') ?? 0,
        p50Ms: pickNum(r, 'p50_ms'),
        p95Ms: pickNum(r, 'p95_ms'),
        maxMs: pickNum(r, 'max_ms'),
        avgBytes: pickNum(r, 'avg_bytes')
      }));
    }
    routes.sort((a, b) => (b.count - a.count) || ((b.p95Ms || 0) - (a.p95Ms || 0)));

    return { totalRequests, qps, p50Ms, p95Ms, maxMs, stateStats, routes };
  }

  function normalizeTaskApm(raw) {
    const t = isObj(raw) ? raw : {};
    const recentRaw = Array.isArray(t.recent) ? t.recent
      : (Array.isArray(t.tasks) ? t.tasks : (Array.isArray(t.items) ? t.items : []));

    const recent = recentRaw.filter(isObj).map((item) => {
      const genMs = pickNum(item, 'gen_ms');
      const tokens = pickNum(item, 'tokens', 'completion_tokens', 'output_tokens');
      let tps = pickNum(item, 'tok_per_s', 'tokens_per_sec', 'tok_s', 'tps', 'throughput_tps');
      if (tps === null && tokens !== null && tokens > 0 && genMs !== null && genMs > 0) {
        tps = tokens / (genMs / 1000);
      }
      return {
        taskId: item.task_id ?? item.id ?? null,
        worker: pickStr(item, 'worker', 'worker_id'),
        model: pickStr(item, 'model'),
        status: pickStr(item, 'status'),
        cacheHit: Boolean(item.cache_hit),
        queue_wait_ms: pickNum(item, 'queue_wait_ms'),
        classify_ms: pickNum(item, 'classify_ms'),
        preflight_ms: pickNum(item, 'preflight_ms'),
        db_ms: pickNum(item, 'db_ms'),
        gen_ms: genMs,
        total_ms: pickNum(item, 'total_ms'),
        tokens,
        tps,
        ttft_ms: pickNum(item, 'ttft_ms')
      };
    });

    const summaryRaw = isObj(t.summary) ? t.summary : t;
    const stagesObj = isObj(summaryRaw.stages) ? summaryRaw.stages : (isObj(t.stages) ? t.stages : null);
    const stageAvgMap = isObj(summaryRaw.stage_avg_ms) ? summaryRaw.stage_avg_ms : (isObj(t.stage_avg_ms) ? t.stage_avg_ms : null);
    const stagePctMap = isObj(summaryRaw.stage_pct) ? summaryRaw.stage_pct : (isObj(t.stage_pct) ? t.stage_pct : null);
    const stagesArr = Array.isArray(t.stages) ? t.stages : (Array.isArray(summaryRaw.stages) ? summaryRaw.stages : null);

    const stages = STAGE_DEFS.map((def) => {
      let avgMs = null;
      let pct = null;

      if (stagesObj && isObj(stagesObj[def.key])) {
        avgMs = pickNum(stagesObj[def.key], 'avg_ms', 'mean_ms', 'ms');
        pct = pickNum(stagesObj[def.key], 'pct', 'share_pct', 'ratio_pct');
      } else if (stagesObj && numOrNull(stagesObj[def.key]) !== null) {
        avgMs = numOrNull(stagesObj[def.key]);
      }

      if (avgMs === null && stageAvgMap) avgMs = pickNum(stageAvgMap, def.key);
      if (pct === null && stagePctMap) pct = pickNum(stagePctMap, def.key);

      if (stagesArr) {
        const found = stagesArr.find((s) => isObj(s) && (s.key === def.key || s.stage === def.key || s.name === def.key));
        if (found) {
          if (avgMs === null) avgMs = pickNum(found, 'avg_ms', 'mean_ms', 'ms');
          if (pct === null) pct = pickNum(found, 'pct', 'share_pct', 'ratio_pct');
        }
      }

      if (avgMs === null) {
        const directKey = `avg_${def.key}`;
        avgMs = pickNum(summaryRaw, directKey, def.key);
      }

      // Compute average from recent samples if summary doesn't provide it
      if (avgMs === null && recent.length > 0) {
        const vals = recent.map((r) => r[def.key]).filter((v) => v !== null && v >= 0);
        if (vals.length > 0) {
          avgMs = vals.reduce((a, b) => a + b, 0) / vals.length;
        }
      }

      return { ...def, avgMs, pct };
    });

    const sumAvgMs = stages.reduce((acc, s) => acc + (s.avgMs !== null && s.avgMs > 0 ? s.avgMs : 0), 0);
    if (sumAvgMs > 0) {
      stages.forEach((s) => {
        if (s.pct === null) {
          s.pct = s.avgMs !== null && s.avgMs > 0 ? (s.avgMs / sumAvgMs) * 100 : 0;
        }
      });
    }

    const rawNote = pickStr(t, 'ttft_note') || pickStr(summaryRaw, 'ttft_note');
    const ttftNote = rawNote
      ? (rawNote.toUpperCase().includes('TTFT') ? rawNote : `TTFT: ${rawNote}`)
      : DEFAULT_TTFT_NOTE;

    const sampleCount = pickNum(t, 'count', 'total_tasks', 'samples') ?? pickNum(summaryRaw, 'count', 'samples') ?? recent.length;
    const avgTotalMs = pickNum(summaryRaw, 'avg_total_ms', 'total_avg_ms') ?? (sumAvgMs > 0 ? sumAvgMs : null);
    const avgTps = pickNum(summaryRaw, 'avg_tok_per_s', 'avg_tok_s', 'avg_tps') ?? (() => {
      const vals = recent.map((r) => r.tps).filter((v) => v !== null && v > 0);
      return vals.length ? vals.reduce((a, b) => a + b, 0) / vals.length : null;
    })();

    return { stages, recent, ttftNote, sampleCount, avgTotalMs, avgTps };
  }

  function normalizeExtra(rawExtra, stateSnap) {
    const ex = isObj(rawExtra) ? rawExtra : {};
    const snap = isObj(stateSnap) ? stateSnap : {};

    // Workers live
    const workersRaw = Array.isArray(ex.workers_live) ? ex.workers_live
      : (Array.isArray(ex.workers) ? ex.workers
        : (Array.isArray(snap.workers) ? snap.workers : []));

    const workers = workersRaw.filter(isObj).map((w, idx) => ({
      name: pickStr(w, 'name', 'id', 'worker_id', 'label') || `worker-${idx + 1}`,
      model: pickStr(w, 'model', 'model_id'),
      enabled: w.enabled !== false,
      online: Boolean(w.online),
      active: Math.max(0, Math.floor(pickNum(w, 'active', 'active_slots', 'in_flight', 'running') ?? 0)),
      concurrency: Math.max(1, Math.floor(pickNum(w, 'concurrency', 'max_concurrency', 'slots') ?? 1)),
      cooldown: Math.max(0, Math.floor(pickNum(w, 'cooldown', 'cooldown_sec', 'cooldown_remaining') ?? 0)),
      dailyTokens: Math.max(0, Math.floor(pickNum(w, 'daily_tokens', 'tokens_today', 'used_tokens') ?? 0)),
      dailyBudget: Math.max(0, Math.floor(pickNum(w, 'daily_budget', 'token_budget', 'budget') ?? 0)),
      error: pickStr(w, 'error')
    }));

    // Cache health
    const ch = isObj(ex.cache_health) ? ex.cache_health : null;
    let cacheHealth = null;
    if (ch) {
      const valid = pickNum(ch, 'valid', 'valid_count', 'active', 'fresh');
      const stale = pickNum(ch, 'stale', 'invalidated', 'stale_count', 'invalid_count', 'source_changed', 'expired');
      let total = pickNum(ch, 'total', 'total_entries', 'entries');
      if (total === null && (valid !== null || stale !== null)) {
        total = (valid ?? 0) + (stale ?? 0);
      }
      cacheHealth = {
        valid,
        stale,
        total,
        hits: pickNum(ch, 'hits', 'hit_count', 'artifact_cache_hits'),
        hitRatePct: pickNum(ch, 'hit_rate_pct', 'hit_rate')
      };
    }

    // Queue summary
    let qs = isObj(ex.queue_summary) ? ex.queue_summary : null;
    if (!qs && Array.isArray(snap.tasks)) {
      const counts = { queued: 0, running: 0, paused: 0, escalated: 0, review: 0, passed: 0, failed: 0 };
      snap.tasks.forEach((tk) => {
        const st = isObj(tk) ? tk.status : '';
        if (st in counts) counts[st] += 1;
      });
      if (numOrNull(snap.escalations_open) !== null && snap.escalations_open > counts.escalated) {
        counts.escalated = snap.escalations_open;
      }
      qs = counts;
    }
    const queueSummary = qs ? {
      ready: pickNum(qs, 'ready', 'queued', 'pending') ?? 0,
      running: pickNum(qs, 'running', 'active') ?? 0,
      paused: pickNum(qs, 'paused') ?? 0,
      escalated: pickNum(qs, 'escalated', 'escalations_open', 'help') ?? 0,
      review: pickNum(qs, 'review'),
      passed: pickNum(qs, 'passed'),
      failed: pickNum(qs, 'failed')
    } : null;

    // Recent events (top 15)
    const eventsRaw = Array.isArray(ex.recent_events) ? ex.recent_events
      : (Array.isArray(ex.events) ? ex.events
        : (Array.isArray(snap.events) ? snap.events : []));
    const events = eventsRaw.filter(isObj).slice(0, 15).map((ev) => ({
      ts: ev.ts ?? ev.created_at ?? ev.time ?? ev.timestamp ?? null,
      level: (pickStr(ev, 'level', 'severity') || 'info').toLowerCase(),
      type: pickStr(ev, 'event_type', 'type', 'kind') || 'event',
      taskId: ev.task_id ?? null,
      worker: pickStr(ev, 'worker', 'worker_id'),
      message: pickStr(ev, 'message', 'summary', 'detail', 'text') || '—'
    }));

    return { workers, cacheHealth, queueSummary, events };
  }

  /* ---------- Pure Native Inline SVG Line Chart Renderer ---------- */

  function buildPolyline(points, xFn, yFn) {
    const segments = [];
    let current = [];
    points.forEach((pt, idx) => {
      if (pt !== null && Number.isFinite(pt)) {
        current.push([xFn(idx), yFn(pt)]);
      } else if (current.length) {
        segments.push(current);
        current = [];
      }
    });
    if (current.length) segments.push(current);
    return segments;
  }

  function renderSvgTrendChart({
    history,
    series,
    emptyText,
    emptySub,
    rightAxis = null,
    height = 196
  }) {
    if (!history.length) {
      return `
        <div class="mon-chart-empty">
          <div>${escapeHtml(emptyText)}</div>
          ${emptySub ? `<div class="mon-chart-empty-sub">${escapeHtml(emptySub)}</div>` : ''}
        </div>
      `;
    }

    const W = 560;
    const H = height;
    const padL = 38;
    const padR = rightAxis ? 44 : 18;
    const padT = 14;
    const padB = 26;
    const plotW = W - padL - padR;
    const plotH = H - padT - padB;
    const n = history.length;

    const xFor = (i) => (n <= 1 ? padL + plotW / 2 : padL + (i / (n - 1)) * plotW);
    const yPct = (v) => padT + plotH - (clampPct(v) / 100) * plotH;

    let rightMax = 100;
    if (rightAxis) {
      const vals = history.map((pt) => pt[rightAxis.field]).filter((v) => v !== null && Number.isFinite(v) && v >= 0);
      const rawMax = vals.length ? Math.max(...vals) : 0;
      rightMax = Math.max(50, Math.ceil((rawMax * 1.15) / 50) * 50);
    }
    const yRight = (v) => {
      const clamped = Math.max(0, Math.min(rightMax, v));
      return padT + plotH - (clamped / rightMax) * plotH;
    };

    const gridTicks = [0, 25, 50, 75, 100];
    const gridSvg = gridTicks.map((tick) => {
      const y = yPct(tick).toFixed(1);
      const rightLabel = rightAxis
        ? `<text x="${W - padR + 6}" y="${(Number(y) + 3.5).toFixed(1)}" fill="#a1a1aa" font-size="10" text-anchor="start" font-family="ui-monospace, monospace">${Math.round((tick / 100) * rightMax)}${escapeHtml(rightAxis.unit || '')}</text>`
        : '';
      return `
        <line x1="${padL}" y1="${y}" x2="${W - padR}" y2="${y}" stroke="#ededef" stroke-width="1"/>
        <text x="${padL - 6}" y="${(Number(y) + 3.5).toFixed(1)}" fill="#a1a1aa" font-size="10" text-anchor="end" font-family="ui-monospace, monospace">${tick}%</text>
        ${rightLabel}
      `;
    }).join('');

    // X-axis time markers (start / middle / end)
    const timeIdxs = n === 1 ? [0] : (n === 2 ? [0, 1] : [0, Math.floor((n - 1) / 2), n - 1]);
    const timeSvg = timeIdxs.map((idx, pos) => {
      const x = xFor(idx).toFixed(1);
      const anchor = n === 1 ? 'middle' : (pos === 0 ? 'start' : (pos === timeIdxs.length - 1 ? 'end' : 'middle'));
      const label = fmtTime(history[idx].ts);
      return `<text x="${x}" y="${H - 6}" fill="#a1a1aa" font-size="10" text-anchor="${anchor}" font-family="ui-monospace, monospace">${escapeHtml(label)}</text>`;
    }).join('');

    let hasAnyValue = false;
    const curvesSvg = series.map((s) => {
      const vals = history.map((pt) => pt[s.field]);
      const yFn = s.axis === 'right' ? yRight : yPct;
      const segs = buildPolyline(vals, xFor, yFn);
      if (!segs.length) return '';
      hasAnyValue = true;

      const dashAttr = s.dashed ? ' stroke-dasharray="5 3"' : '';
      const paths = segs.map((pts) => {
        if (pts.length === 1) {
          const [cx, cy] = pts[0];
          return `<circle cx="${cx.toFixed(1)}" cy="${cy.toFixed(1)}" r="3.5" fill="${escapeHtml(s.color)}" stroke="#ffffff" stroke-width="1.5"/>`;
        }
        const polyPts = pts.map(([x, y]) => `${x.toFixed(1)},${y.toFixed(1)}`).join(' ');
        let area = '';
        if (s.fillArea) {
          const firstX = pts[0][0].toFixed(1);
          const lastX = pts[pts.length - 1][0].toFixed(1);
          const baseY = (padT + plotH).toFixed(1);
          area = `<polygon points="${firstX},${baseY} ${polyPts} ${lastX},${baseY}" fill="${escapeHtml(s.color)}" fill-opacity="0.08"/>`;
        }
        const last = pts[pts.length - 1];
        return `
          ${area}
          <polyline fill="none" stroke="${escapeHtml(s.color)}" stroke-width="2" stroke-linejoin="round" stroke-linecap="round"${dashAttr} points="${polyPts}"/>
          <circle cx="${last[0].toFixed(1)}" cy="${last[1].toFixed(1)}" r="3.4" fill="${escapeHtml(s.color)}" stroke="#ffffff" stroke-width="1.5"/>
        `;
      }).join('');
      return paths;
    }).join('');

    if (!hasAnyValue) {
      return `
        <div class="mon-chart-empty">
          <div>${escapeHtml(emptyText)}</div>
          ${emptySub ? `<div class="mon-chart-empty-sub">${escapeHtml(emptySub)}</div>` : ''}
        </div>
      `;
    }

    const singleNote = n === 1
      ? `<text x="${padL + plotW / 2}" y="${padT + 14}" fill="#a1a1aa" font-size="10.5" text-anchor="middle">已采集 1 个点，下次采样后自动连线</text>`
      : '';

    return `
      <div class="mon-svg-wrap">
        <svg class="mon-svg" viewBox="0 0 ${W} ${H}" role="img" aria-label="${escapeHtml(emptyText)}">
          ${gridSvg}
          <line x1="${padL}" y1="${padT}" x2="${padL}" y2="${padT + plotH}" stroke="#e4e4e7" stroke-width="1"/>
          ${rightAxis ? `<line x1="${W - padR}" y1="${padT}" x2="${W - padR}" y2="${padT + plotH}" stroke="#e4e4e7" stroke-width="1"/>` : ''}
          ${curvesSvg}
          ${singleNote}
          ${timeSvg}
        </svg>
      </div>
    `;
  }

  /* ---------- Skeleton & UI Mounting ---------- */

  function buildSkeleton(root) {
    root.innerHTML = `
      <div class="mon-root">
        <!-- Top Sampling Control Toolbar -->
        <div class="mon-toolbar">
          <div class="mon-toolbar-top">
            <div class="mon-toolbar-status">
              <span class="mon-status-pill" id="mon-status-pill">
                <span class="mon-dot"></span>
                <span id="mon-status-text">待机</span>
              </span>
              <span class="mon-meta-chip" id="mon-freq-chip">采样频率：2.5s（仅当前视图）</span>
              <span class="mon-meta-chip" id="mon-last-ts">上次采样：—</span>
            </div>
            <div class="mon-toolbar-actions">
              <button type="button" class="mon-btn" id="mon-toggle-pause-btn">暂停采样</button>
              <button type="button" class="mon-btn mon-btn-primary" id="mon-refresh-btn">
                <svg class="mon-btn-icon" id="mon-refresh-icon" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">
                  <path d="M21 12a9 9 0 1 1-2.64-6.36"/>
                  <path d="M21 3v6h-6"/>
                </svg>
                <span>立即采样</span>
              </button>
            </div>
          </div>
          <div class="mon-hw-bar" id="mon-hw-bar">
            <span class="mon-hw-item"><span class="mon-hw-k">硬件概要</span><span class="mon-hw-v">等待首次采样...</span></span>
          </div>
        </div>

        <div class="mon-error-banner" id="mon-error-banner" hidden role="alert"></div>

        <!-- Module 1: Hardware KPIs & SVG Trend Charts -->
        <section class="mon-section" aria-label="实时硬件监控">
          <div class="mon-section-head">
            <h2 class="mon-section-title">实时硬件监控</h2>
            <span class="mon-section-sub">按需采样 · 离开本视图自动停轮询，后台零消耗</span>
          </div>
          <div class="mon-kpi-grid" id="mon-kpi-grid"></div>
          <div class="mon-charts-grid">
            <div class="mon-card" id="mon-chart-cpu-card"></div>
            <div class="mon-card" id="mon-chart-gpu-card"></div>
          </div>
        </section>

        <!-- Module 2: Framework & Communication APM -->
        <section class="mon-section" aria-label="框架与通信开销拆解">
          <div class="mon-section-head">
            <h2 class="mon-section-title">框架与通信开销拆解（APM）</h2>
            <span class="mon-section-sub">HTTP 轮询成本与单任务各阶段真实耗时剖析</span>
          </div>
          <div class="mon-apm-grid">
            <div class="mon-card" id="mon-http-apm-card"></div>
            <div class="mon-card" id="mon-task-apm-card"></div>
          </div>
        </section>

        <!-- Module 3: Workers, Cache Health, Queue & Live Events -->
        <section class="mon-section" aria-label="实时槽位与系统健康">
          <div class="mon-section-head">
            <h2 class="mon-section-title">实时 Worker 槽位、缓存健康与事件流</h2>
            <span class="mon-section-sub">并发槽位、日预算水位、缓存有效性与最近 15 条事件</span>
          </div>
          <div class="mon-live-grid">
            <div class="mon-card" id="mon-workers-card"></div>
            <div class="mon-side-stack">
              <div class="mon-card" id="mon-cache-card"></div>
              <div class="mon-card" id="mon-queue-card"></div>
            </div>
          </div>
          <div class="mon-card" id="mon-events-card"></div>
        </section>
      </div>
    `;

    state.els = {
      statusPill: root.querySelector('#mon-status-pill'),
      statusText: root.querySelector('#mon-status-text'),
      lastTs: root.querySelector('#mon-last-ts'),
      togglePauseBtn: root.querySelector('#mon-toggle-pause-btn'),
      refreshBtn: root.querySelector('#mon-refresh-btn'),
      refreshIcon: root.querySelector('#mon-refresh-icon'),
      hwBar: root.querySelector('#mon-hw-bar'),
      errorBanner: root.querySelector('#mon-error-banner'),
      kpiGrid: root.querySelector('#mon-kpi-grid'),
      chartCpuCard: root.querySelector('#mon-chart-cpu-card'),
      chartGpuCard: root.querySelector('#mon-chart-gpu-card'),
      httpApmCard: root.querySelector('#mon-http-apm-card'),
      taskApmCard: root.querySelector('#mon-task-apm-card'),
      workersCard: root.querySelector('#mon-workers-card'),
      cacheCard: root.querySelector('#mon-cache-card'),
      queueCard: root.querySelector('#mon-queue-card'),
      eventsCard: root.querySelector('#mon-events-card')
    };

    state.els.togglePauseBtn.addEventListener('click', () => {
      state.paused = !state.paused;
      if (state.paused) {
        stopTimer();
      } else if (state.active) {
        startTimer();
        fetchPerf();
      }
      renderToolbarStatus();
    });

    state.els.refreshBtn.addEventListener('click', () => {
      refreshNow();
    });
  }

  /* ---------- Render Functions ---------- */

  function renderToolbarStatus() {
    if (!state.initialized) return;
    const { statusPill, statusText, lastTs, togglePauseBtn, refreshBtn, refreshIcon, errorBanner } = state.els;

    statusPill.classList.remove('is-live', 'is-paused', 'is-error');
    if (state.error) {
      statusPill.classList.add('is-error');
      statusText.textContent = '采样异常';
    } else if (!state.active) {
      statusPill.classList.add('is-paused');
      statusText.textContent = '后台待机';
    } else if (state.paused) {
      statusPill.classList.add('is-paused');
      statusText.textContent = '已暂停';
    } else {
      statusPill.classList.add('is-live');
      statusText.textContent = '采样中';
    }

    togglePauseBtn.textContent = state.paused ? '恢复采样' : '暂停采样';
    refreshBtn.disabled = state.fetching;
    refreshIcon.classList.toggle('is-spinning', state.fetching);
    lastTs.textContent = `上次采样：${state.lastSampleAt ? fmtTime(state.lastSampleAt) : '—'}`;

    if (state.error) {
      errorBanner.hidden = false;
      errorBanner.textContent = `性能采样失败：${state.error}`;
    } else {
      errorBanner.hidden = true;
      errorBanner.textContent = '';
    }
  }

  function renderHardwareBar(hw, historyLen) {
    const items = [];
    if (hw.osName) items.push(['系统', hw.osName]);
    items.push(['CPU', hw.cpuCores !== null ? `${hw.cpuCores} 核${hw.cpuSource ? ` (${hw.cpuSource})` : ''}` : '未上报']);
    items.push(['内存', hw.ramTotalMb !== null ? `${(hw.ramTotalMb / 1024).toFixed(1)} GB` : '未上报']);
    items.push(['GPU', hw.gpuAvailable ? (hw.gpuName || 'NVIDIA GPU') : '未检测到 NVIDIA GPU']);
    items.push(['历史窗口', `${historyLen} / 120 点`]);

    state.els.hwBar.innerHTML = items.map(([k, v], idx) => `
      ${idx > 0 ? '<span class="mon-hw-sep" aria-hidden="true">|</span>' : ''}
      <span class="mon-hw-item">
        <span class="mon-hw-k">${escapeHtml(k)}</span>
        <span class="mon-hw-v">${escapeHtml(v)}</span>
      </span>
    `).join('');
  }

  function meterTone(pct, baseClass) {
    if (pct >= 90) return 'is-danger';
    if (pct >= 75) return 'is-warn';
    return baseClass;
  }

  function renderHardwareKpis(hw) {
    // 1. CPU
    const cpuPctNum = hw.cpuPct;
    const cpuSub = hw.cpuCores !== null
      ? `${hw.cpuCores} 逻辑核${hw.cpuSource ? ` · ${hw.cpuSource}` : ''}`
      : (hw.cpuSource || '等待采样');

    // 2. RAM
    const ramUsedGb = hw.ramUsedMb !== null ? (hw.ramUsedMb / 1024).toFixed(1) : null;
    const ramTotalGb = hw.ramTotalMb !== null ? (hw.ramTotalMb / 1024).toFixed(1) : null;
    const ramSub = ramUsedGb !== null && ramTotalGb !== null
      ? `${ramUsedGb} / ${ramTotalGb} GB`
      : '内存总量未上报';

    // 3. GPU Util
    const gpuAvailable = hw.gpuAvailable;
    const gpuUtilSub = gpuAvailable ? (hw.gpuName || 'NVIDIA GPU') : NO_GPU_TEXT;

    // 4. VRAM
    const vramSub = gpuAvailable
      ? (hw.vramUsedMb !== null && hw.vramTotalMb !== null
        ? `${Math.round(hw.vramUsedMb).toLocaleString('zh-CN')} / ${Math.round(hw.vramTotalMb).toLocaleString('zh-CN')} MB`
        : '显存未上报')
      : NO_GPU_TEXT;

    // 5. GPU Power & Temp
    let tempBadge = '<span class="mon-kpi-badge">未接入</span>';
    if (gpuAvailable && hw.tempC !== null) {
      const cls = hw.tempC >= 82 ? 'is-hot' : (hw.tempC >= 70 ? 'is-warn' : 'is-ok');
      const lbl = hw.tempC >= 82 ? '高温' : (hw.tempC >= 70 ? '温热' : '正常');
      tempBadge = `<span class="mon-kpi-badge ${cls}">${lbl}</span>`;
    } else if (gpuAvailable) {
      tempBadge = '<span class="mon-kpi-badge">在线</span>';
    }

    state.els.kpiGrid.innerHTML = `
      <div class="mon-kpi-card">
        <div class="mon-kpi-top">
          <span class="mon-kpi-label">CPU 占用率</span>
          <span class="mon-kpi-badge">${hw.cpuCores !== null ? `${escapeHtml(hw.cpuCores)} 核` : 'CPU'}</span>
        </div>
        <div class="mon-kpi-val">${escapeHtml(fmtPct(cpuPctNum))}</div>
        <div class="mon-meter"><div class="mon-meter-fill ${meterTone(cpuPctNum ?? 0, 'is-cpu')}" style="width:${clampPct(cpuPctNum)}%"></div></div>
        <div class="mon-kpi-sub" title="${escapeHtml(cpuSub)}">${escapeHtml(cpuSub)}</div>
      </div>

      <div class="mon-kpi-card">
        <div class="mon-kpi-top">
          <span class="mon-kpi-label">系统内存 (RAM)</span>
          <span class="mon-kpi-badge">${ramTotalGb !== null ? `${escapeHtml(ramTotalGb)} GB` : 'RAM'}</span>
        </div>
        <div class="mon-kpi-val">${escapeHtml(fmtPct(hw.ramPct))}</div>
        <div class="mon-meter"><div class="mon-meter-fill ${meterTone(hw.ramPct ?? 0, 'is-ram')}" style="width:${clampPct(hw.ramPct)}%"></div></div>
        <div class="mon-kpi-sub" title="${escapeHtml(ramSub)}">${escapeHtml(ramSub)}</div>
      </div>

      <div class="mon-kpi-card ${gpuAvailable ? '' : 'is-unavailable'}">
        <div class="mon-kpi-top">
          <span class="mon-kpi-label">GPU 利用率</span>
          <span class="mon-kpi-badge ${gpuAvailable ? 'is-ok' : ''}">${gpuAvailable ? 'NVIDIA' : '未接入'}</span>
        </div>
        <div class="mon-kpi-val ${gpuAvailable ? '' : 'is-muted'}">${gpuAvailable ? escapeHtml(fmtPct(hw.gpuUtilPct)) : '未接入'}</div>
        <div class="mon-meter"><div class="mon-meter-fill ${meterTone(hw.gpuUtilPct ?? 0, 'is-gpu')}" style="width:${gpuAvailable ? clampPct(hw.gpuUtilPct) : 0}%"></div></div>
        <div class="mon-kpi-sub" title="${escapeHtml(gpuUtilSub)}">${escapeHtml(gpuUtilSub)}</div>
      </div>

      <div class="mon-kpi-card ${gpuAvailable ? '' : 'is-unavailable'}">
        <div class="mon-kpi-top">
          <span class="mon-kpi-label">显存 (VRAM)</span>
          <span class="mon-kpi-badge">${gpuAvailable && hw.vramTotalMb !== null ? `${escapeHtml((hw.vramTotalMb / 1024).toFixed(1))} GB` : '未接入'}</span>
        </div>
        <div class="mon-kpi-val ${gpuAvailable ? '' : 'is-muted'}">${gpuAvailable ? escapeHtml(fmtPct(hw.vramPct)) : '未接入'}</div>
        <div class="mon-meter"><div class="mon-meter-fill ${meterTone(hw.vramPct ?? 0, 'is-vram')}" style="width:${gpuAvailable ? clampPct(hw.vramPct) : 0}%"></div></div>
        <div class="mon-kpi-sub" title="${escapeHtml(vramSub)}">${escapeHtml(vramSub)}</div>
      </div>

      <div class="mon-kpi-card ${gpuAvailable ? '' : 'is-unavailable'}">
        <div class="mon-kpi-top">
          <span class="mon-kpi-label">GPU 功耗 &amp; 温度</span>
          ${tempBadge}
        </div>
        <div class="mon-kpi-val ${gpuAvailable ? '' : 'is-muted'}">
          ${gpuAvailable
            ? `<span class="mon-kpi-val-split"><span>${hw.powerW !== null ? escapeHtml(hw.powerW.toFixed(1)) : '—'}<span class="mon-kpi-val-unit"> W</span></span><span>${hw.tempC !== null ? escapeHtml(Math.round(hw.tempC)) : '—'}<span class="mon-kpi-val-unit"> °C</span></span></span>`
            : '未接入'}
        </div>
        <div class="mon-meter"><div class="mon-meter-fill ${hw.tempC !== null && hw.tempC >= 82 ? 'is-danger' : 'is-power'}" style="width:${gpuAvailable && hw.tempC !== null ? clampPct(hw.tempC) : 0}%"></div></div>
        <div class="mon-kpi-sub" title="${escapeHtml(gpuAvailable ? 'nvidia-smi 实时功耗与核心温度' : NO_GPU_TEXT)}">${escapeHtml(gpuAvailable ? '功耗(W) · 核心温度(°C)' : NO_GPU_TEXT)}</div>
      </div>
    `;
  }

  function renderCharts(hw, history) {
    const latest = history.length ? history[history.length - 1] : null;
    const latestCpu = latest && latest.cpuPct !== null ? latest.cpuPct : hw.cpuPct;
    const latestRam = latest && latest.ramPct !== null ? latest.ramPct : hw.ramPct;
    const latestGpu = latest && latest.gpuPct !== null ? latest.gpuPct : hw.gpuUtilPct;
    const latestVram = latest && latest.vramPct !== null ? latest.vramPct : hw.vramPct;
    const latestPower = latest && latest.powerW !== null ? latest.powerW : hw.powerW;
    const latestTemp = latest && latest.tempC !== null ? latest.tempC : hw.tempC;

    // Chart A: CPU % & RAM %
    state.els.chartCpuCard.innerHTML = `
      <div class="mon-card-head">
        <div>
          <h3 class="mon-card-title">CPU 与内存实时趋势</h3>
          <p class="mon-card-desc">最近 ${history.length} 次采样（0–100%）</p>
        </div>
        <div class="mon-legend">
          <span class="mon-legend-item">
            <span class="mon-swatch" style="background:#059669"></span>
            <span>CPU</span>
            <span class="mon-legend-val">${escapeHtml(fmtPct(latestCpu))}</span>
          </span>
          <span class="mon-legend-item">
            <span class="mon-swatch" style="background:#2563eb"></span>
            <span>RAM</span>
            <span class="mon-legend-val">${escapeHtml(fmtPct(latestRam))}</span>
          </span>
        </div>
      </div>
      <div class="mon-card-body">
        ${renderSvgTrendChart({
          history,
          series: [
            { field: 'cpuPct', color: '#059669', fillArea: true },
            { field: 'ramPct', color: '#2563eb', fillArea: false }
          ],
          emptyText: '暂无 CPU / 内存历史采样数据',
          emptySub: '保持采样开启，系统将每 2.5 秒自动追加曲线点'
        })}
      </div>
    `;

    // Chart B: GPU % & VRAM % & Power (W)
    const gpuEmptyText = hw.gpuAvailable
      ? '暂无 GPU / 显存历史采样数据'
      : NO_GPU_TEXT;
    const gpuEmptySub = hw.gpuAvailable
      ? '等待下一次 nvidia-smi 采样点进入历史窗口'
      : '当前主机未发现可用 nvidia-smi 或无 NVIDIA 独立显卡';

    state.els.chartGpuCard.innerHTML = `
      <div class="mon-card-head">
        <div>
          <h3 class="mon-card-title">GPU / 显存 / 功耗实时趋势</h3>
          <p class="mon-card-desc">左轴百分比（%），右轴功耗（W）${latestTemp !== null ? ` · 当前 ${Math.round(latestTemp)}°C` : ''}</p>
        </div>
        <div class="mon-legend">
          <span class="mon-legend-item">
            <span class="mon-swatch" style="background:#0d9488"></span>
            <span>GPU</span>
            <span class="mon-legend-val">${hw.gpuAvailable ? escapeHtml(fmtPct(latestGpu)) : '—'}</span>
          </span>
          <span class="mon-legend-item">
            <span class="mon-swatch" style="background:#7c3aed"></span>
            <span>VRAM</span>
            <span class="mon-legend-val">${hw.gpuAvailable ? escapeHtml(fmtPct(latestVram)) : '—'}</span>
          </span>
          <span class="mon-legend-item">
            <span class="mon-swatch is-dashed" style="color:#d97706"></span>
            <span>功耗</span>
            <span class="mon-legend-val">${hw.gpuAvailable && latestPower !== null ? `${escapeHtml(latestPower.toFixed(1))}W` : '—'}</span>
          </span>
        </div>
      </div>
      <div class="mon-card-body">
        ${hw.gpuAvailable
          ? renderSvgTrendChart({
              history,
              series: [
                { field: 'gpuPct', color: '#0d9488', fillArea: true, axis: 'left' },
                { field: 'vramPct', color: '#7c3aed', fillArea: false, axis: 'left' },
                { field: 'powerW', color: '#d97706', fillArea: false, dashed: true, axis: 'right' }
              ],
              rightAxis: { field: 'powerW', unit: 'W' },
              emptyText: gpuEmptyText,
              emptySub: gpuEmptySub
            })
          : `<div class="mon-chart-empty"><div>${escapeHtml(gpuEmptyText)}</div><div class="mon-chart-empty-sub">${escapeHtml(gpuEmptySub)}</div></div>`}
      </div>
    `;
  }

  function renderHttpApm(http) {
    const qpsText = http.qps !== null ? http.qps.toFixed(2) : '—';
    const st = http.stateStats;
    const savedPct = st && st.savedPct !== null ? st.savedPct : null;

    const stateBoxHtml = st
      ? `
        <div class="mon-state-box">
          <div class="mon-state-box-head">
            <span class="mon-state-box-title">/api/state 轮询与 304 Not Modified 节流</span>
            <span class="mon-pill is-ok">省流率 ${escapeHtml(fmtPct(savedPct))}</span>
          </div>
          <div class="mon-state-metrics">
            <div>
              <div class="mon-state-metric-k">调用次数</div>
              <div class="mon-state-metric-v">${escapeHtml(fmtInt(st.calls))}</div>
            </div>
            <div>
              <div class="mon-state-metric-k">304 命中</div>
              <div class="mon-state-metric-v">${escapeHtml(fmtInt(st.hits304))}</div>
            </div>
            <div>
              <div class="mon-state-metric-k">平均报文</div>
              <div class="mon-state-metric-v">${escapeHtml(fmtBytes(st.avgBytes))}</div>
            </div>
            <div>
              <div class="mon-state-metric-k">最近报文</div>
              <div class="mon-state-metric-v">${escapeHtml(fmtBytes(st.lastBytes))}</div>
            </div>
          </div>
          <div class="mon-meter"><div class="mon-meter-fill is-cpu" style="width:${clampPct(savedPct)}%"></div></div>
        </div>
      `
      : `
        <div class="mon-state-box">
          <div class="mon-state-box-head">
            <span class="mon-state-box-title">/api/state 轮询与 304 Not Modified 节流</span>
            <span class="mon-pill">暂无样本</span>
          </div>
          <div class="mon-kpi-sub">等待 /api/state 请求记录进入统计窗口</div>
        </div>
      `;

    const routesHtml = http.routes.length
      ? `
        <div class="mon-table-wrap">
          <table class="mon-table">
            <thead>
              <tr>
                <th>路由</th>
                <th class="mon-th-num">请求数</th>
                <th class="mon-th-num">P50</th>
                <th class="mon-th-num">P95</th>
                <th class="mon-th-num">Max</th>
                <th class="mon-th-num">均值大小</th>
              </tr>
            </thead>
            <tbody>
              ${http.routes.map((r) => `
                <tr>
                  <td class="mon-mono" title="${escapeHtml(r.path)}">${escapeHtml(r.path)}</td>
                  <td class="mon-num">${escapeHtml(fmtInt(r.count))}</td>
                  <td class="mon-num">${escapeHtml(fmtMs(r.p50Ms))}</td>
                  <td class="mon-num">${escapeHtml(fmtMs(r.p95Ms))}</td>
                  <td class="mon-num">${escapeHtml(fmtMs(r.maxMs))}</td>
                  <td class="mon-num">${escapeHtml(fmtBytes(r.avgBytes))}</td>
                </tr>
              `).join('')}
            </tbody>
          </table>
        </div>
      `
      : '<div class="mon-empty-inline">暂无 HTTP 路由耗时记录</div>';

    state.els.httpApmCard.innerHTML = `
      <div class="mon-card-head">
        <div>
          <h3 class="mon-card-title">HTTP 接口开销（APM）</h3>
          <p class="mon-card-desc">本机控制服务延迟分布与按路由明细</p>
        </div>
        <span class="mon-meta-chip">累计 ${escapeHtml(fmtInt(http.totalRequests))} 次请求</span>
      </div>
      <div class="mon-card-body">
        <div class="mon-mini-stats">
          <div class="mon-mini-stat">
            <span class="mon-mini-k">近 60s QPS</span>
            <span class="mon-mini-v">${escapeHtml(qpsText)}</span>
          </div>
          <div class="mon-mini-stat">
            <span class="mon-mini-k">整体 P50</span>
            <span class="mon-mini-v">${escapeHtml(fmtMs(http.p50Ms))}</span>
          </div>
          <div class="mon-mini-stat">
            <span class="mon-mini-k">整体 P95</span>
            <span class="mon-mini-v">${escapeHtml(fmtMs(http.p95Ms))}</span>
          </div>
          <div class="mon-mini-stat">
            <span class="mon-mini-k">最大 Max</span>
            <span class="mon-mini-v">${escapeHtml(fmtMs(http.maxMs))}</span>
          </div>
        </div>
        ${stateBoxHtml}
        ${routesHtml}
      </div>
    `;
  }

  function statusPillClass(st) {
    if (st === 'passed') return 'is-ok';
    if (st === 'failed' || st === 'escalated') return 'is-err';
    if (st === 'running') return 'is-info';
    if (st === 'review' || st === 'paused') return 'is-warn';
    return '';
  }

  function renderTaskApm(taskApm) {
    const hasStageData = taskApm.stages.some((s) => s.pct !== null && s.pct > 0);
    const barSegs = hasStageData
      ? taskApm.stages
          .filter((s) => s.pct !== null && s.pct > 0)
          .map((s) => {
            const w = Math.max(0.5, Math.min(100, s.pct));
            return `<div class="mon-stack-seg" style="width:${w.toFixed(2)}%;background:${escapeHtml(s.color)}" title="${escapeHtml(s.label)}: ${escapeHtml(fmtMs(s.avgMs))} (${escapeHtml(fmtPct(s.pct))})"></div>`;
          }).join('')
      : '';

    const stageItems = taskApm.stages.map((s) => `
      <div class="mon-stage-item">
        <div class="mon-stage-head">
          <span class="mon-swatch" style="background:${escapeHtml(s.color)}"></span>
          <span>${escapeHtml(s.short)}</span>
        </div>
        <div class="mon-stage-val">${escapeHtml(fmtMs(s.avgMs))}</div>
        <div class="mon-stage-pct">${s.pct !== null ? escapeHtml(fmtPct(s.pct)) : '—'}</div>
      </div>
    `).join('');

    const recentHtml = taskApm.recent.length
      ? `
        <div class="mon-table-wrap">
          <table class="mon-table">
            <thead>
              <tr>
                <th>任务</th>
                <th>Worker / 模型</th>
                <th>状态</th>
                <th class="mon-th-num">排队</th>
                <th class="mon-th-num">决策</th>
                <th class="mon-th-num">预检</th>
                <th class="mon-th-num">DB</th>
                <th class="mon-th-num">推理</th>
                <th class="mon-th-num">吞吐</th>
              </tr>
            </thead>
            <tbody>
              ${taskApm.recent.map((r) => {
                const who = [r.worker, r.model].filter(Boolean).join(' · ') || '—';
                const statusLabel = STATUS_LABELS[r.status] || r.status || '—';
                const tpsText = r.tps !== null ? `${r.tps.toFixed(1)} tok/s` : '—';
                return `
                  <tr>
                    <td class="mon-mono">${r.taskId !== null ? `#${escapeHtml(r.taskId)}` : '—'}</td>
                    <td title="${escapeHtml(who)}">${escapeHtml(who.length > 26 ? `${who.slice(0, 24)}…` : who)}</td>
                    <td>
                      <span class="mon-pill ${statusPillClass(r.status)}">${escapeHtml(statusLabel)}</span>
                      ${r.cacheHit ? '<span class="mon-pill is-ok">缓存</span>' : ''}
                    </td>
                    <td class="mon-num">${escapeHtml(fmtMs(r.queue_wait_ms))}</td>
                    <td class="mon-num">${escapeHtml(fmtMs(r.classify_ms))}</td>
                    <td class="mon-num">${escapeHtml(fmtMs(r.preflight_ms))}</td>
                    <td class="mon-num">${escapeHtml(fmtMs(r.db_ms))}</td>
                    <td class="mon-num">${escapeHtml(fmtMs(r.gen_ms))}</td>
                    <td class="mon-num">${escapeHtml(tpsText)}</td>
                  </tr>
                `;
              }).join('')}
            </tbody>
          </table>
        </div>
      `
      : '<div class="mon-empty-inline">暂无任务阶段拆解样本（执行任务后自动展示）</div>';

    state.els.taskApmCard.innerHTML = `
      <div class="mon-card-head">
        <div>
          <h3 class="mon-card-title">单任务阶段耗时拆解</h3>
          <p class="mon-card-desc">排队 · Jev/规则决策 · 测试/预算预检 · 框架/SQLite · 模型推理</p>
        </div>
        <span class="mon-meta-chip">
          样本 ${escapeHtml(fmtInt(taskApm.sampleCount))}${taskApm.avgTps !== null ? ` · 均速 ${escapeHtml(taskApm.avgTps.toFixed(1))} tok/s` : ''}
        </span>
      </div>
      <div class="mon-card-body">
        <div class="mon-stack-wrap">
          <div class="mon-stack-bar" role="img" aria-label="任务各阶段平均耗时占比">
            ${barSegs}
          </div>
          <div class="mon-stage-grid">
            ${stageItems}
          </div>
        </div>
        ${recentHtml}
        <div class="mon-card-note">
          <span>${escapeHtml(taskApm.ttftNote)}</span>
          <span>平均总耗时：<strong>${escapeHtml(fmtMs(taskApm.avgTotalMs))}</strong></span>
        </div>
      </div>
    `;
  }

  function renderWorkers(workers) {
    const enabled = workers.filter((w) => w.enabled);
    const onlineCount = enabled.filter((w) => w.online && w.cooldown === 0).length;
    const totalActive = enabled.reduce((s, w) => s + w.active, 0);
    const totalConc = enabled.reduce((s, w) => s + w.concurrency, 0);

    const listHtml = workers.length
      ? `
        <div class="mon-worker-list">
          ${workers.map((w) => {
            let pillClass = '';
            let pillLabel = '离线';
            if (!w.enabled) {
              pillLabel = '已禁用';
            } else if (w.cooldown > 0) {
              pillClass = 'is-warn';
              pillLabel = `冷却 ${w.cooldown}s`;
            } else if (w.dailyBudget > 0 && w.dailyTokens >= w.dailyBudget) {
              pillClass = 'is-err';
              pillLabel = '已达日预算';
            } else if (w.online) {
              pillClass = 'is-ok';
              pillLabel = '在线';
            } else if (w.error) {
              pillClass = 'is-warn';
              pillLabel = '探测异常';
            }

            const slotCap = Math.min(w.concurrency, 12);
            const pills = Array.from({ length: slotCap }, (_, i) =>
              `<span class="mon-slot-pill ${i < w.active ? 'is-busy' : ''}"></span>`
            ).join('') + (w.concurrency > 12 ? `<span class="mon-kpi-sub">+${w.concurrency - 12}</span>` : '');

            const hasBudget = w.dailyBudget > 0;
            const budgetPct = hasBudget ? Math.min(100, (w.dailyTokens / w.dailyBudget) * 100) : 0;
            const budgetTone = budgetPct >= 95 ? 'is-danger' : (budgetPct >= 80 ? 'is-warn' : 'is-cpu');
            const budgetText = hasBudget
              ? `${fmtTokens(w.dailyTokens)} / ${fmtTokens(w.dailyBudget)} (${budgetPct.toFixed(0)}%)`
              : `今日已用 ${fmtTokens(w.dailyTokens)} · 无上限`;

            return `
              <div class="mon-worker-item">
                <div class="mon-worker-head">
                  <div class="mon-worker-id">
                    <span class="mon-worker-name">${escapeHtml(w.name)}</span>
                    ${w.model ? `<span class="mon-worker-model" title="${escapeHtml(w.model)}">${escapeHtml(w.model)}</span>` : ''}
                  </div>
                  <span class="mon-pill ${pillClass}" title="${escapeHtml(w.error || pillLabel)}">${escapeHtml(pillLabel)}</span>
                </div>
                <div class="mon-worker-metrics">
                  <div class="mon-slot-box">
                    <div class="mon-slot-row">
                      <span>并发槽位</span>
                      <span class="mon-mono">${escapeHtml(w.active)} / ${escapeHtml(w.concurrency)}</span>
                    </div>
                    <div class="mon-slot-pills">${pills}</div>
                  </div>
                  <div class="mon-budget-box">
                    <div class="mon-slot-row">
                      <span>今日 Token 预算</span>
                      <span class="mon-mono">${escapeHtml(budgetText)}</span>
                    </div>
                    <div class="mon-meter">
                      <div class="mon-meter-fill ${budgetTone}" style="width:${hasBudget ? clampPct(budgetPct) : 0}%"></div>
                    </div>
                  </div>
                </div>
              </div>
            `;
          }).join('')}
        </div>
      `
      : '<div class="mon-empty-inline">暂无实时 Worker 槽位数据（未接入或未配置 Worker 池）</div>';

    state.els.workersCard.innerHTML = `
      <div class="mon-card-head">
        <div>
          <h3 class="mon-card-title">实时 Worker 并发槽位与预算</h3>
          <p class="mon-card-desc">活跃槽位（active / concurrency）、状态与今日 Token 水位</p>
        </div>
        <span class="mon-meta-chip">在线 ${escapeHtml(onlineCount)}/${escapeHtml(enabled.length)} · 槽位 ${escapeHtml(totalActive)}/${escapeHtml(totalConc)}</span>
      </div>
      <div class="mon-card-body">
        ${listHtml}
      </div>
    `;
  }

  function renderCacheHealth(cacheHealth) {
    if (!cacheHealth) {
      state.els.cacheCard.innerHTML = `
        <div class="mon-card-head">
          <div>
            <h3 class="mon-card-title">工程结果缓存有效性</h3>
            <p class="mon-card-desc">源码指纹校验 · 有效缓存 vs 变更失效</p>
          </div>
          <span class="mon-pill">未接入</span>
        </div>
        <div class="mon-card-body">
          <div class="mon-empty-inline">暂无工程结果缓存健康数据</div>
        </div>
      `;
      return;
    }

    const valid = cacheHealth.valid ?? 0;
    const stale = cacheHealth.stale ?? 0;
    const total = cacheHealth.total ?? (valid + stale);
    const validPct = total > 0 ? (valid / total) * 100 : null;

    state.els.cacheCard.innerHTML = `
      <div class="mon-card-head">
        <div>
          <h3 class="mon-card-title">工程结果缓存有效性</h3>
          <p class="mon-card-desc">源码变更自动失效追踪</p>
        </div>
        <span class="mon-meta-chip">有效率 ${validPct !== null ? escapeHtml(fmtPct(validPct, 0)) : '—'}</span>
      </div>
      <div class="mon-card-body">
        <div class="mon-cache-stats">
          <div class="mon-cache-box is-valid">
            <span class="mon-kpi-label">有效缓存</span>
            <span class="mon-cache-num">${escapeHtml(fmtInt(valid))}</span>
          </div>
          <div class="mon-cache-box is-stale">
            <span class="mon-kpi-label">源码变更失效</span>
            <span class="mon-cache-num">${escapeHtml(fmtInt(stale))}</span>
          </div>
        </div>
        <div class="mon-meter">
          <div class="mon-meter-fill is-cpu" style="width:${validPct !== null ? clampPct(validPct) : 0}%"></div>
        </div>
        <div class="mon-kpi-sub">
          总条目：${escapeHtml(fmtInt(total))}${cacheHealth.hits !== null ? ` · 累计命中 ${escapeHtml(fmtInt(cacheHealth.hits))} 次` : ''}
        </div>
      </div>
    `;
  }

  function renderQueueSummary(qs) {
    if (!qs) {
      state.els.queueCard.innerHTML = `
        <div class="mon-card-head">
          <div>
            <h3 class="mon-card-title">实时队列状态</h3>
            <p class="mon-card-desc">就绪 · 运行 · 暂停 · 求助</p>
          </div>
        </div>
        <div class="mon-card-body">
          <div class="mon-empty-inline">暂无队列计数数据</div>
        </div>
      `;
      return;
    }

    const extras = [];
    if (qs.review !== null) extras.push(`待验收 ${fmtInt(qs.review)}`);
    if (qs.passed !== null) extras.push(`已通过 ${fmtInt(qs.passed)}`);
    if (qs.failed !== null) extras.push(`已失败 ${fmtInt(qs.failed)}`);

    state.els.queueCard.innerHTML = `
      <div class="mon-card-head">
        <div>
          <h3 class="mon-card-title">实时队列状态</h3>
          <p class="mon-card-desc">${extras.length ? escapeHtml(extras.join(' · ')) : '核心调度槽位实时分布'}</p>
        </div>
      </div>
      <div class="mon-card-body">
        <div class="mon-queue-grid">
          <div class="mon-queue-tile">
            <span class="mon-queue-num">${escapeHtml(fmtInt(qs.ready))}</span>
            <span class="mon-queue-lbl">就绪排队</span>
          </div>
          <div class="mon-queue-tile is-running">
            <span class="mon-queue-num">${escapeHtml(fmtInt(qs.running))}</span>
            <span class="mon-queue-lbl">运行中</span>
          </div>
          <div class="mon-queue-tile is-paused">
            <span class="mon-queue-num">${escapeHtml(fmtInt(qs.paused))}</span>
            <span class="mon-queue-lbl">已暂停</span>
          </div>
          <div class="mon-queue-tile is-escalated">
            <span class="mon-queue-num">${escapeHtml(fmtInt(qs.escalated))}</span>
            <span class="mon-queue-lbl">待求助</span>
          </div>
        </div>
      </div>
    `;
  }

  function renderEvents(events) {
    const levelPill = (lvl) => {
      if (lvl === 'error' || lvl === 'critical') return ['is-err', 'ERROR'];
      if (lvl === 'warn' || lvl === 'warning') return ['is-warn', 'WARN'];
      return ['is-info', 'INFO'];
    };

    const bodyHtml = events.length
      ? `
        <div class="mon-event-list">
          ${events.map((ev) => {
            const [cls, tag] = levelPill(ev.level);
            const prefix = ev.taskId !== null ? `[#${ev.taskId}] ` : '';
            const workerTag = ev.worker ? ` (${ev.worker})` : '';
            const fullMsg = `${prefix}${ev.message}${workerTag}`;
            return `
              <div class="mon-event-row">
                <span class="mon-event-time">${escapeHtml(fmtTime(ev.ts))}</span>
                <span class="mon-pill ${cls}">${tag}</span>
                <span class="mon-event-type" title="${escapeHtml(ev.type)}">${escapeHtml(ev.type)}</span>
                <span class="mon-event-msg" title="${escapeHtml(fullMsg)}">${escapeHtml(fullMsg)}</span>
              </div>
            `;
          }).join('')}
        </div>
      `
      : '<div class="mon-empty-inline">暂无实时事件记录</div>';

    state.els.eventsCard.innerHTML = `
      <div class="mon-card-head">
        <div>
          <h3 class="mon-card-title">实时事件流（最近 15 条）</h3>
          <p class="mon-card-desc">任务调度、缓存失效、模型回退与异常追踪</p>
        </div>
        <span class="mon-meta-chip">${escapeHtml(events.length)} 条</span>
      </div>
      <div class="mon-card-body">
        ${bodyHtml}
      </div>
    `;
  }

  function renderAll() {
    if (!state.initialized) return;
    const perf = isObj(state.lastPerf) ? state.lastPerf : {};
    const hw = normalizeHardware(perf.hardware);
    const history = normalizeHistory(perf.history);
    const httpApm = normalizeHttpApm(perf.http_apm);
    const taskApm = normalizeTaskApm(perf.task_apm);
    const extra = normalizeExtra(perf.extra, state.stateSnapshot);

    renderToolbarStatus();
    renderHardwareBar(hw, history.length);
    renderHardwareKpis(hw);
    renderCharts(hw, history);
    renderHttpApm(httpApm);
    renderTaskApm(taskApm);
    renderWorkers(extra.workers);
    renderCacheHealth(extra.cacheHealth);
    renderQueueSummary(extra.queueSummary);
    renderEvents(extra.events);
  }

  /* ---------- Polling & Lifecycle Control ---------- */

  function stopTimer() {
    if (state.pollTimer !== null) {
      clearInterval(state.pollTimer);
      state.pollTimer = null;
    }
  }

  function startTimer() {
    stopTimer();
    if (!state.active || state.paused) return;
    state.pollTimer = setInterval(() => {
      if (!state.active || state.paused) {
        stopTimer();
        return;
      }
      fetchPerf();
    }, POLL_INTERVAL_MS);
  }

  async function fetchPerf() {
    if (!state.initialized && !init()) return null;
    if (state.fetching) return null;

    state.fetching = true;
    renderToolbarStatus();

    const ctrl = typeof AbortController !== 'undefined' ? new AbortController() : null;
    state.abortCtrl = ctrl;

    try {
      const res = await fetch(PERF_ENDPOINT, {
        method: 'GET',
        cache: 'no-store',
        signal: ctrl ? ctrl.signal : undefined
      });
      const data = await res.json().catch(() => null);
      if (!res.ok) {
        const msg = (isObj(data) && (data.error || data.detail || data.message)) || `HTTP ${res.status}`;
        throw new Error(msg);
      }
      if (!isObj(data)) {
        throw new Error('性能接口返回格式异常');
      }
      state.lastPerf = data;
      state.lastSampleAt = data.ts ?? Date.now();
      state.error = '';
      renderAll();
      return data;
    } catch (err) {
      if (err && err.name === 'AbortError') return null;
      state.error = (err && err.message) ? String(err.message) : '请求失败';
      renderToolbarStatus();
      return null;
    } finally {
      if (state.abortCtrl === ctrl) state.abortCtrl = null;
      state.fetching = false;
      renderToolbarStatus();
    }
  }

  function resolveContainer(target) {
    if (target && target.nodeType === 1) return target;
    if (typeof target === 'string') return document.querySelector(target);
    return document.getElementById('monitor-root');
  }

  function init(container) {
    const el = resolveContainer(container);
    if (!el) return false;
    if (state.initialized && state.root === el) return true;

    state.root = el;
    buildSkeleton(el);
    state.initialized = true;
    renderAll();
    return true;
  }

  function activate() {
    if (!state.initialized) init();
    state.active = true;
    renderToolbarStatus();
    if (!state.paused) {
      startTimer();
      fetchPerf();
    } else if (state.initialized) {
      renderAll();
    }
  }

  function deactivate() {
    state.active = false;
    stopTimer();
    if (state.abortCtrl) {
      try { state.abortCtrl.abort(); } catch (_) { /* ignore */ }
      state.abortCtrl = null;
    }
    state.fetching = false;
    renderToolbarStatus();
  }

  function refreshNow() {
    if (!state.initialized && !init()) return Promise.resolve(null);
    return fetchPerf();
  }

  function updateStateSnapshot(snapshot) {
    state.stateSnapshot = isObj(snapshot) ? snapshot : null;
    // Zero background DOM work: only re-render live Module 3 cards if currently active.
    if (state.active && state.initialized) {
      const perf = isObj(state.lastPerf) ? state.lastPerf : {};
      const extra = normalizeExtra(perf.extra, state.stateSnapshot);
      renderWorkers(extra.workers);
      renderCacheHealth(extra.cacheHealth);
      renderQueueSummary(extra.queueSummary);
      renderEvents(extra.events);
    }
  }

  window.SynapseMonitor = {
    init,
    activate,
    deactivate,
    refreshNow,
    updateStateSnapshot
  };

  // Auto-init DOM skeleton when ready, WITHOUT starting polling (waits for activate()).
  if (document.readyState === 'loading') {
    document.addEventListener('DOMContentLoaded', () => {
      init();
    }, { once: true });
  } else {
    init();
  }
})();
