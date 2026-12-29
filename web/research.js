/* Synapse Alpha 实验包导出 + Research Mode 离线合并分析 UI
 * window.SynapseResearch.mount(container) — 自包含、无依赖；所有动态文本均通过 textContent / DOM 构造渲染（无 innerHTML）。
 *
 * HTTP 契约（同源 loopback，JSON）：
 *  GET  /api/alpha/settings   -> {install_id, tester_alias, collection_enabled, last_export_ts, hardware:{os_name,cpu_cores,ram_gb,gpu_name,gpu_vram_gb}}
 *  POST /api/alpha/settings   {tester_alias, collection_enabled} -> 同上
 *  POST /api/alpha/clear      {} -> {ok, deleted:{...}|number}
 *  POST /api/alpha/preview    {categories:[..], project?, days?, experiment?, incremental:bool}
 *                             -> {install_id, hardware, schema_version, counts:{cat:n}, samples:{cat:[row..]}, estimated_bytes}
 *  POST /api/alpha/export     同上请求体 -> 二进制 ZIP（Content-Type: application/zip, Content-Disposition: attachment; filename="..."）
 *                             （也兼容 JSON {filename, content_base64}）
 *  POST /api/research/import  {filename, content_base64} -> {ok, package_id, install_id, duplicate_package, inserted_records, skipped_duplicates, warnings}
 *                             校验/校验和失败：HTTP 400 {error}
 *  GET  /api/research/packages -> {packages:[{package_id, install_id, tester_alias, framework_version, hardware|hardware_json, counts|counts_json, created, imported_at, source_name}]}
 *  GET  /api/research/analytics?install_id&gpu&model&framework_version&kind&scheduling_mode&experiment
 *  POST /api/research/delete  {package_id} | {install_id} | {experiment} -> {ok, deleted_packages?, deleted_records?}
 */
(() => {
  'use strict';

  const CATEGORIES = [
    ['summary', '摘要 summary'], ['tasks', '任务 tasks'], ['attempts', '尝试 attempts'],
    ['telemetry', '遥测 telemetry'], ['experiments', '实验 experiments'], ['escalations', '升级求助 escalations']
  ];
  const SCOPES = [
    ['all', '全部数据'], ['days', '最近 N 天'], ['project', '指定项目'],
    ['experiment', '指定实验'], ['incremental', '仅自上次导出以来的新增']
  ];
  const PRIVACY = ['不含源码', '不含 API 密钥', '不含完整提示词', '不含用户名与本地绝对路径', '仅随机匿名安装 ID'];
  const MODES = ['direct', 'rules', 'jev_only', 'sync', 'async', 'adaptive'];
  const MAX_IMPORT_BYTES = 30 * 1024 * 1024;
  const NA = '未上报';

  const LABELS = {
    name: '名称', mode: '调度模式', scheduling_mode: '调度模式', n: '样本数', records: '记录数', tasks: '任务数', packages: '实验包数',
    testers: '测试者数', installs: '测试者数', passed: '通过', failed: '失败', pass_rate: '通过率', first_pass_rate: '首次通过率',
    final_pass_rate: '最终通过率', success_rate: '成功率', avg_ms: '平均耗时', median_ms: '耗时中位数', p50_ms: '耗时 P50', p95_ms: '耗时 P95',
    tokens: 'Token', avg_tokens: '平均 Token', prompt_tokens: '输入 Token', cached_tokens: '缓存 Token', cache_hit_rate: '缓存命中率',
    cache_hits: '缓存命中数', kv_prefix_cache: 'KV 前缀缓存', decision_cache_hits: '决策缓存命中', artifact_cache_hits: '结果缓存命中',
    jev_used: 'Jev 采用数', jev_avg_ms: 'Jev 平均耗时', jev_ms: 'Jev 耗时', attempts: '尝试次数', avg_attempts: '平均尝试次数',
    high_end_ai: '高端 AI 调用', high_end_ai_calls: '高端 AI 调用', hie: 'HIE', hie_value: 'HIE', verified_tasks: '已验证任务',
    local_independent_rate: '本地独立完成率', model: '模型', gpu: 'GPU', kind: '任务类型', strategy: '策略', framework_version: '框架版本',
    value: '值', total: '总数', count: '数量', error_type: '错误类型', status: '状态', os_name: '系统', cpu_cores: 'CPU 核数',
    ram_gb: '内存 GB', gpu_name: 'GPU', gpu_vram_gb: '显存 GB', experiment: '实验', install_id: '安装 ID'
  };
  const label = (k) => LABELS[k] || k;

  function el(tag, props, ...kids) {
    const n = document.createElement(tag);
    if (props) for (const [k, v] of Object.entries(props)) {
      if (v == null || v === false) continue;
      if (k === 'cls') n.className = v;
      else if (k === 'text') n.textContent = v;
      else if (k.startsWith('on') && typeof v === 'function') n.addEventListener(k.slice(2), v);
      else if (k in n && k !== 'list' && k !== 'type' && k !== 'role') n[k] = v;
      else n.setAttribute(k, v === true ? '' : String(v));
    }
    for (const c of kids.flat()) if (c != null && c !== false) n.append(typeof c === 'string' || typeof c === 'number' ? document.createTextNode(String(c)) : c);
    return n;
  }

  async function api(url, body) {
    const opt = body === undefined
      ? { method: 'GET', cache: 'no-store' }
      : { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(body) };
    const res = await fetch(url, opt);
    const data = await res.json().catch(() => ({}));
    if (!res.ok) throw new Error(data.error || data.detail || data.message || `请求失败 (${res.status})`);
    return data;
  }

  const isObj = (v) => v !== null && typeof v === 'object' && !Array.isArray(v);
  const parseMaybe = (v) => {
    if (typeof v !== 'string') return v;
    try { return JSON.parse(v); } catch (_) { return null; }
  };
  const shortId = (s) => (s ? (String(s).length > 12 ? `${String(s).slice(0, 8)}…${String(s).slice(-4)}` : String(s)) : NA);

  function fmtDuration(ms) {
    if (ms < 1000) return `${Math.round(ms)} ms`;
    if (ms < 60000) return `${(ms / 1000).toFixed(1)} s`;
    return `${Math.floor(ms / 60000)}m ${Math.round((ms % 60000) / 1000)}s`;
  }
  function fmtBytes(n) {
    if (!Number.isFinite(n) || n < 0) return NA;
    if (n < 1024) return `${n} B`;
    if (n < 1048576) return `${(n / 1024).toFixed(1)} KB`;
    return `${(n / 1048576).toFixed(2)} MB`;
  }
  /** 统一格式化：null/undefined 一律显示「未上报」，绝不伪造 0。 */
  function fmt(key, v) {
    if (v === null || v === undefined || v === '') return NA;
    if (typeof v === 'boolean') return v ? '是' : '否';
    if (typeof v === 'number') {
      if (!Number.isFinite(v)) return NA;
      const k = String(key || '');
      if (/(rate|ratio|utilization)$/.test(k)) return v >= 0 && v <= 1 ? `${(v * 100).toFixed(1)}%` : `${v.toFixed(1)}%`;
      if (/(^|_)ms$/.test(k)) return fmtDuration(v);
      return Number.isInteger(v) ? v.toLocaleString('zh-CN') : v.toFixed(2);
    }
    if (typeof v === 'string') return v;
    try { const s = JSON.stringify(v); return s.length > 120 ? `${s.slice(0, 117)}...` : s; } catch (_) { return NA; }
  }

  /** 数组 / {name: obj} / {name: scalar} → 行数组 */
  function toRows(x) {
    if (Array.isArray(x)) return x.filter(isObj);
    if (!isObj(x)) return [];
    return Object.entries(x).map(([k, v]) => (isObj(v) ? { name: k, ...v } : { name: k, value: v }));
  }
  const pick = (obj, ...keys) => { for (const k of keys) if (obj && obj[k] != null) return obj[k]; return undefined; };

  function dataTable(rows, preferred, caption) {
    const present = new Set();
    rows.forEach((r) => Object.keys(r).forEach((k) => { if (r[k] === null || typeof r[k] !== 'object') present.add(k); }));
    const cols = preferred.filter((k) => present.has(k));
    for (const k of present) if (!cols.includes(k) && cols.length < 9) cols.push(k);
    if (!cols.length) cols.push('name');
    return el('div', { cls: 'rs-table-wrap', role: 'region', 'aria-label': caption, tabindex: 0 },
      el('table', { cls: 'rs-table' },
        el('caption', { cls: 'rs-sr', text: caption }),
        el('thead', null, el('tr', null, ...cols.map((k) => el('th', { scope: 'col', text: label(k) })))),
        el('tbody', null, ...rows.map((r) => el('tr', null, ...cols.map((k) => {
          const v = r[k];
          return el('td', { cls: v == null || v === '' ? 'is-na' : (typeof v === 'number' ? 'is-num' : ''), text: fmt(k, v) });
        }))))));
  }

  /** 标量字典 → KV 网格；嵌套对象展开一层 */
  function kvGrid(obj) {
    const items = [];
    const walk = (o, prefix, depth) => {
      for (const [k, v] of Object.entries(o)) {
        const key = prefix ? `${prefix}.${k}` : k;
        if (isObj(v) && depth < 1) walk(v, key, depth + 1);
        else if (!Array.isArray(v) || v.length === 0) items.push([key, k, v]);
      }
    };
    walk(obj, '', 0);
    if (!items.length) return el('p', { cls: 'rs-muted', text: NA });
    return el('dl', { cls: 'rs-kv' }, ...items.map(([key, leaf, v]) => el('div', { cls: 'rs-kv-item' },
      el('dt', { text: key.includes('.') ? `${label(key.split('.')[0])} · ${label(leaf)}` : label(key) }),
      el('dd', { cls: v == null ? 'is-na' : '', text: fmt(leaf, v) }))));
  }

  function mount(container) {
    if (!container || container.__rsMounted) return container && container.__rsMounted;
    const root = el('div', { cls: 'rs-root' });
    container.replaceChildren(root);

    let seq = 0;
    const uid = (p) => `rs-${p}-${++seq}`;

    /* ---------- 通用组件 ---------- */
    function statusBox() {
      return el('div', { cls: 'rs-status', role: 'status', 'aria-live': 'polite', hidden: true });
    }
    function setStatus(box, kind, msg) {
      box.hidden = !msg;
      box.className = `rs-status${kind ? ' is-' + kind : ''}`;
      box.textContent = msg || '';
    }
    const btn = (text, onclick, cls, extra) => el('button', { type: 'button', cls: `rs-btn${cls ? ' ' + cls : ''}`, text, onclick, ...extra });
    function field(labelText, input, hint) {
      const id = uid('f');
      input.id = id;
      return el('div', { cls: 'rs-field' }, el('label', { cls: 'rs-label', for: id, text: labelText }), input,
        hint && el('span', { cls: 'rs-hint', text: hint }));
    }
    const card = (title, desc, ...kids) => el('section', { cls: 'rs-card' },
      el('div', { cls: 'rs-card-head' }, el('h3', { cls: 'rs-card-title', text: title }), desc && el('p', { cls: 'rs-card-desc', text: desc })),
      el('div', { cls: 'rs-card-body' }, ...kids));
    function busyWrap(box, buttons, fn) {
      return async () => {
        buttons.forEach((b) => { b.disabled = true; });
        try { await fn(); } catch (e) { setStatus(box, 'err', e.message || String(e)); } finally { buttons.forEach((b) => { b.disabled = false; }); }
      };
    }

    /* ================= Alpha 面板 ================= */
    const alpha = (() => {
      const status = statusBox();
      const idOut = el('code', { cls: 'rs-code', text: NA });
      const hwOut = el('div', { cls: 'rs-kv-host' });
      const enabledIn = el('input', { type: 'checkbox', role: 'switch' });
      const aliasIn = el('input', { type: 'text', cls: 'rs-input', maxLength: 40, placeholder: '可选，例如：tester-A（请勿填写真实姓名）', autocomplete: 'off' });
      const lastExport = el('span', { cls: 'rs-muted', text: '' });
      const saveBtn = btn('保存设置', null, 'is-primary');
      const clearBtn = btn('清除已采集遥测数据', null, 'is-danger');

      const catBoxes = CATEGORIES.map(([k, t]) => ({ k, input: el('input', { type: 'checkbox', checked: true, value: k }), t }));
      const scopeSel = el('select', { cls: 'rs-select' }, ...SCOPES.map(([v, t]) => el('option', { value: v, text: t })));
      const daysIn = el('input', { type: 'number', cls: 'rs-input', min: 1, max: 3650, step: 1, value: '7' });
      const projectIn = el('input', { type: 'text', cls: 'rs-input', maxLength: 120, autocomplete: 'off' });
      const expIn = el('input', { type: 'text', cls: 'rs-input', maxLength: 120, autocomplete: 'off' });
      const daysF = field('最近天数', daysIn);
      const projF = field('项目名', projectIn);
      const expF = field('实验名', expIn);
      const previewBtn = btn('预览脱敏数据', null);
      const exportBtn = btn('下载脱敏 ZIP 实验包', null, 'is-primary');
      const uploadUrlIn = el('input', { type: 'url', cls: 'rs-input', placeholder: 'https://example.com/api/v1/upload', value: '', autocomplete: 'off' });
      const uploadTokenIn = el('input', { type: 'password', cls: 'rs-input', placeholder: '选填：研究者提供的 Alpha 上传邀请码', autocomplete: 'off' });
      const consentIn = el('input', { type: 'checkbox' });
      const uploadBtn = btn('手动上传脱敏 ZIP 至服务器', null, 'is-primary', { disabled: true });
      const previewOut = el('div', { cls: 'rs-preview', 'aria-live': 'polite' });
      let installId = '';
      consentIn.addEventListener('change', () => { uploadBtn.disabled = !consentIn.checked; });

      function syncScope() {
        const s = scopeSel.value;
        daysF.hidden = s !== 'days';
        projF.hidden = s !== 'project';
        expF.hidden = s !== 'experiment';
      }
      scopeSel.addEventListener('change', syncScope);
      syncScope();

      function applySettings(s) {
        installId = s.install_id || '';
        idOut.textContent = installId || NA;
        enabledIn.checked = s.collection_enabled !== false;
        if (document.activeElement !== aliasIn) aliasIn.value = s.tester_alias || '';
        if (document.activeElement !== uploadUrlIn) uploadUrlIn.value = s.upload_url || '';
        lastExport.textContent = s.last_export_ts ? `上次导出：${s.last_export_ts}` : '尚未导出过';
        const hw = isObj(s.hardware) ? s.hardware : {};
        hwOut.replaceChildren(Object.keys(hw).length ? kvGrid(hw) : el('p', { cls: 'rs-muted', text: NA }));
      }

      function buildFilter() {
        const categories = catBoxes.filter((c) => c.input.checked).map((c) => c.k);
        if (!categories.length) throw new Error('请至少选择一个数据类别');
        const body = { categories, incremental: scopeSel.value === 'incremental' };
        if (scopeSel.value === 'days') {
          const d = Math.round(Number(daysIn.value));
          if (!Number.isFinite(d) || d < 1 || d > 3650) throw new Error('天数需为 1–3650 的整数');
          body.days = d;
        } else if (scopeSel.value === 'project') {
          if (!projectIn.value.trim()) throw new Error('请填写项目名');
          body.project = projectIn.value.trim();
        } else if (scopeSel.value === 'experiment') {
          if (!expIn.value.trim()) throw new Error('请填写实验名');
          body.experiment = expIn.value.trim();
        }
        return body;
      }

      function renderPreview(p) {
        const counts = isObj(p.counts) ? p.counts : {};
        const samples = isObj(p.samples) ? p.samples : {};
        const total = counts.total_records != null
          ? Number(counts.total_records)
          : CATEGORIES.reduce((a, [k]) => a + (Number(counts[k]) || 0), 0);
        const blocks = [
          el('div', { cls: 'rs-preview-head' },
            el('strong', { text: `共 ${total.toLocaleString('zh-CN')} 条记录` }),
            el('span', { cls: 'rs-muted', text: `预计大小 ${p.estimated_bytes != null ? fmtBytes(Number(p.estimated_bytes)) : NA} · 格式 ${p.schema_version || NA} · 安装 ID ${shortId(p.install_id)}` })),
          el('ul', { cls: 'rs-chips', 'aria-label': '各类别记录数' }, ...CATEGORIES.map(([k]) => el('li', { cls: 'rs-chip' },
            el('span', { text: k }), el('strong', { text: counts[k] == null ? NA : String(counts[k]) }))))
        ];
        for (const [k] of CATEGORIES) {
          const rows = Array.isArray(samples[k]) ? samples[k].filter(isObj).slice(0, 3) : [];
          if (!rows.length) continue;
          blocks.push(el('div', { cls: 'rs-sample' }, el('h4', { cls: 'rs-sample-title', text: `${k} · 脱敏样例（前 ${rows.length} 行）` }), dataTable(rows, [], `${k} 脱敏样例`)));
        }
        blocks.push(el('div', { cls: 'rs-privacy' },
          el('h4', { cls: 'rs-sample-title', text: '隐私保障清单' }),
          el('ul', { cls: 'rs-checklist' }, ...PRIVACY.map((t) => el('li', null, el('span', { cls: 'rs-tick', 'aria-hidden': 'true', text: '✓' }), t)))));
        previewOut.replaceChildren(...blocks);
      }

      async function load() {
        try { applySettings(await api('/api/alpha/settings')); setStatus(status, '', ''); }
        catch (e) { setStatus(status, 'err', `读取 Alpha 设置失败：${e.message}`); }
      }

      saveBtn.addEventListener('click', busyWrap(status, [saveBtn], async () => {
        applySettings(await api('/api/alpha/settings', {
          tester_alias: aliasIn.value.trim(),
          collection_enabled: enabledIn.checked,
          upload_url: uploadUrlIn.value.trim()
        }));
        setStatus(status, 'ok', '设置已保存');
      }));
      clearBtn.addEventListener('click', busyWrap(status, [clearBtn], async () => {
        if (!window.confirm('确定清除本机已采集的遥测数据吗？\n任务历史不会受影响，但此操作无法撤销。')) return;
        const r = await api('/api/alpha/clear', {});
        const del = r.deleted;
        const n = typeof del === 'number' ? del : (isObj(del) ? Object.values(del).reduce((a, b) => a + (Number(b) || 0), 0) : null);
        previewOut.replaceChildren();
        setStatus(status, 'ok', n == null ? '已清除已采集遥测数据' : `已清除 ${n} 条已采集遥测数据`);
        await load();
      }));
      previewBtn.addEventListener('click', busyWrap(status, [previewBtn, exportBtn], async () => {
        const body = buildFilter();
        setStatus(status, 'info', '正在生成脱敏预览…');
        renderPreview(await api('/api/alpha/preview', body));
        setStatus(status, 'ok', '预览已生成；以下即为将写入实验包的全部内容类型（仅示例行，已脱敏）');
      }));
      exportBtn.addEventListener('click', busyWrap(status, [previewBtn, exportBtn], async () => {
        const body = buildFilter();
        setStatus(status, 'info', '正在打包脱敏数据…');
        const res = await fetch('/api/alpha/export', { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(body) });
        if (!res.ok) {
          const d = await res.json().catch(() => ({}));
          throw new Error(d.error || d.detail || `导出失败 (${res.status})`);
        }
        let blob, name = '';
        const disp = res.headers.get('Content-Disposition') || '';
        const m = /filename\*?=(?:UTF-8'')?"?([^";]+)"?/i.exec(disp);
        if (m) { try { name = decodeURIComponent(m[1]); } catch (_) { name = m[1]; } }
        if ((res.headers.get('Content-Type') || '').includes('application/json')) {
          const d = await res.json();
          if (!d.content_base64) throw new Error('导出响应缺少 content_base64');
          const bin = atob(d.content_base64);
          const bytes = new Uint8Array(bin.length);
          for (let i = 0; i < bin.length; i++) bytes[i] = bin.charCodeAt(i);
          blob = new Blob([bytes], { type: 'application/zip' });
          name = name || d.filename || '';
        } else {
          blob = await res.blob();
        }
        name = (name || `synapse-alpha-${new Date().toISOString().slice(0, 10)}.zip`).replace(/[\\/:*?"<>|]/g, '_');
        if (!/\.zip$/i.test(name)) name += '.zip';
        const url = URL.createObjectURL(blob);
        const a = el('a', { href: url, download: name, hidden: true });
        document.body.append(a);
        a.click();
        a.remove();
        setTimeout(() => URL.revokeObjectURL(url), 10000);
        setStatus(status, 'ok', `已生成 ${name}（${fmtBytes(blob.size)}）。请通过你选择的渠道手动发送给研究者。`);
        await load();
      }));
      uploadBtn.addEventListener('click', busyWrap(status, [previewBtn, exportBtn, uploadBtn], async () => {
        if (!consentIn.checked) throw new Error('请先勾选同意手动上传确认框');
        const body = buildFilter();
        if (!uploadUrlIn.value.trim()) throw new Error('请先填写研究服务器 HTTPS 地址');
        body.explicit_consent = true;
        body.upload_url = uploadUrlIn.value.trim();
        if (uploadTokenIn.value.trim()) body.upload_token = uploadTokenIn.value.trim();
        setStatus(status, 'info', `正在上传脱敏实验包至 ${body.upload_url}…`);
        const r = await api('/api/alpha/upload', body);
        const srv = r.server_response || {};
        const ins = srv.inserted_records != null ? `，服务器入库 ${srv.inserted_records} 条` : '';
        const dup = srv.duplicate_package ? '（该实验包此前已上传，服务端自动去重跳过）' : '';
        consentIn.checked = false;
        uploadBtn.disabled = true;
        setStatus(status, 'ok', `上传成功：${r.filename}（${fmtBytes(r.bytes)}${ins}）${dup}`);
        await load();
      }));

      const panel = el('div', { cls: 'rs-panel-inner' },
        el('div', { cls: 'rs-banner is-info' }, '默认完全离线、绝不自动后台上传。支持下载 ZIP 自行分享，或经本人明确勾选同意后手动上传至自建 HTTPS 研究服务器。'),
        status,
        card('匿名身份与采集设置', '安装 ID 为随机生成的匿名标识，不含硬件序列号、MAC、用户名或主机名。',
          el('div', { cls: 'rs-row' }, el('span', { cls: 'rs-label', text: '匿名安装 ID' }), idOut, lastExport),
          el('div', { cls: 'rs-row rs-row-top' }, el('span', { cls: 'rs-label', text: '硬件摘要（仅非识别性规格）' }), hwOut),
          el('div', { cls: 'rs-form-grid' },
            field('测试者别名（可选）', aliasIn, '用于区分多位测试者的匿名标记，不要使用真实姓名。'),
            el('div', { cls: 'rs-field' }, el('span', { cls: 'rs-label', text: '遥测采集' }),
              el('label', { cls: 'rs-check' }, enabledIn, '启用本机遥测采集（仅写入本机数据库）'))),
          el('div', { cls: 'rs-actions' }, saveBtn, clearBtn)),
        card('导出范围与分享方式', '先预览脱敏内容，再选择「离线下载 ZIP」或「手动 HTTPS 上传」。',
          el('fieldset', { cls: 'rs-fieldset' }, el('legend', { cls: 'rs-label', text: '数据类别' }),
            el('div', { cls: 'rs-checks' }, ...catBoxes.map((c) => el('label', { cls: 'rs-check' }, c.input, c.t)))),
          el('div', { cls: 'rs-form-grid' }, field('范围', scopeSel), daysF, projF, expF),
          el('div', { cls: 'rs-actions' }, previewBtn, exportBtn),
          el('div', { cls: 'rs-sub' },
            el('h4', { cls: 'rs-sub-title', text: '手动 HTTPS 上传至自建研究服务器（可选）' }),
            el('div', { cls: 'rs-form-grid' },
              field('上传地址（仅限 HTTPS）', uploadUrlIn, '默认留空，仅填写你信任的收集端地址'),
              field('上传邀请码（选填，不落盘）', uploadTokenIn, '若服务端开启了 ALPHA_UPLOAD_TOKEN，请填写此处')),
            el('label', { cls: 'rs-check' }, consentIn, '我已预览上方脱敏数据，明确同意本次手动上传至上述 HTTPS 服务器（绝不自动上传）'),
            el('div', { cls: 'rs-actions' }, uploadBtn))),
        previewOut);
      return { panel, load };
    })();

    /* ================= Research 面板 ================= */
    const research = (() => {
      const status = statusBox();
      const importStatus = statusBox();
      const fileIn = el('input', { type: 'file', accept: '.zip', multiple: true, cls: 'rs-file', 'aria-label': '选择一个或多个 Alpha 实验包 ZIP 文件' });
      const results = el('ul', { cls: 'rs-results', 'aria-live': 'polite' });
      const drop = el('div', { cls: 'rs-drop', role: 'button', tabindex: 0, 'aria-label': '拖拽 ZIP 实验包到此处，或按回车选择文件' },
        el('strong', { text: '拖拽 .zip 实验包到此处' }), el('span', { cls: 'rs-muted', text: '或点击选择（可多选）。仅本机解析，数据不会离开本机。' }));
      const fInstall = el('select', { cls: 'rs-select' }, el('option', { value: '', text: '全部测试者' }));
      const fGpu = el('input', { type: 'text', cls: 'rs-input', placeholder: '例如 RTX 4090' });
      const fModel = el('input', { type: 'text', cls: 'rs-input' });
      const fFw = el('input', { type: 'text', cls: 'rs-input', placeholder: '例如 2.1.0' });
      const fKind = el('select', { cls: 'rs-select' }, el('option', { value: '', text: '全部类型' }),
        ...['plan', 'code', 'fix', 'review', 'docs'].map((k) => el('option', { value: k, text: k })));
      const fMode = el('select', { cls: 'rs-select' }, el('option', { value: '', text: '全部调度模式' }),
        ...MODES.map((k) => el('option', { value: k, text: k })));
      const fExp = el('input', { type: 'text', cls: 'rs-input' });
      const applyBtn = btn('应用筛选', null, 'is-primary');
      const resetBtn = btn('重置', null);
      const refreshBtn = btn('刷新', null);
      const noticeHost = el('div');
      const pkgHost = el('div');
      const analyticsHost = el('div');
      let loadToken = 0;

      async function importFiles(files) {
        const list = Array.from(files || []);
        if (!list.length) return;
        setStatus(importStatus, 'info', `正在导入 ${list.length} 个文件…`);
        let ok = 0;
        for (const f of list) {
          const li = el('li', { cls: 'rs-result is-pending' }, el('strong', { text: f.name }), el('span', { text: ' 导入中…' }));
          results.prepend(li);
          const done = (cls, msg) => { li.className = `rs-result ${cls}`; li.replaceChildren(el('strong', { text: f.name }), el('span', { text: ` ${msg}` })); };
          try {
            if (!/\.zip$/i.test(f.name)) throw new Error('仅支持 .zip 文件');
            if (f.size > MAX_IMPORT_BYTES) throw new Error(`文件过大（${fmtBytes(f.size)}，上限 ${fmtBytes(MAX_IMPORT_BYTES)}）`);
            const b64 = await new Promise((resolve, reject) => {
              const fr = new FileReader();
              fr.onerror = () => reject(new Error('读取文件失败'));
              fr.onload = () => { const s = String(fr.result); resolve(s.slice(s.indexOf(',') + 1)); };
              fr.readAsDataURL(f);
            });
            const r = await api('/api/research/import', { filename: f.name, content_base64: b64 });
            const warn = Array.isArray(r.warnings) && r.warnings.length ? `；警告：${r.warnings.join('；')}` : '';
            if (r.duplicate_package) done('is-skip', `重复实验包，已跳过（跳过重复 ${r.skipped_duplicates ?? 0} 条）${warn}`);
            else { ok++; done('is-ok', `新入库 ${r.inserted_records ?? 0} 条，跳过重复 ${r.skipped_duplicates ?? 0} 条${warn}`); }
          } catch (e) {
            done('is-err', `导入失败：${e.message || e}`);
          }
        }
        setStatus(importStatus, ok ? 'ok' : '', `导入完成：${ok}/${list.length} 个文件成功入库`);
        fileIn.value = '';
        await loadAll();
      }

      drop.addEventListener('click', () => fileIn.click());
      drop.addEventListener('keydown', (e) => { if (e.key === 'Enter' || e.key === ' ') { e.preventDefault(); fileIn.click(); } });
      ['dragenter', 'dragover'].forEach((t) => drop.addEventListener(t, (e) => { e.preventDefault(); drop.classList.add('is-over'); }));
      ['dragleave', 'drop'].forEach((t) => drop.addEventListener(t, (e) => { e.preventDefault(); drop.classList.remove('is-over'); }));
      drop.addEventListener('drop', (e) => importFiles(e.dataTransfer && e.dataTransfer.files));
      fileIn.addEventListener('change', () => importFiles(fileIn.files));

      function filters() {
        const q = new URLSearchParams();
        const add = (k, v) => { if (v && v.trim()) q.set(k, v.trim()); };
        add('install_id', fInstall.value); add('gpu', fGpu.value); add('model', fModel.value); add('framework_version', fFw.value);
        add('kind', fKind.value); add('scheduling_mode', fMode.value); add('experiment', fExp.value);
        return q;
      }

      function hwText(p) {
        const hw = parseMaybe(pick(p, 'hardware', 'hardware_json'));
        if (!isObj(hw)) return NA;
        return [hw.gpu_name || hw.gpu, hw.os_name, hw.ram_gb != null ? `${hw.ram_gb}GB` : ''].filter(Boolean).join(' · ') || NA;
      }
      function countText(p) {
        const c = parseMaybe(pick(p, 'counts', 'counts_json'));
        if (!isObj(c)) return NA;
        const total = Object.values(c).reduce((a, b) => a + (Number(b) || 0), 0);
        return `${total}（${Object.entries(c).map(([k, v]) => `${k}:${v}`).join(' ')}）`;
      }

      async function doDelete(body, confirmMsg) {
        if (!window.confirm(confirmMsg)) return;
        try {
          const r = await api('/api/research/delete', body);
          const n = r.deleted_records ?? r.deleted ?? null;
          setStatus(status, 'ok', `已删除${n != null && typeof n !== 'object' ? `（${n} 条记录）` : ''}`);
          await loadAll();
        } catch (e) { setStatus(status, 'err', `删除失败：${e.message}`); }
      }

      function renderPackages(pkgs) {
        const ids = [...new Set(pkgs.map((p) => p.install_id).filter(Boolean))];
        const cur = fInstall.value;
        fInstall.replaceChildren(el('option', { value: '', text: '全部测试者' }), ...ids.map((i) => el('option', { value: i, text: shortId(i), title: i })));
        fInstall.value = ids.includes(cur) ? cur : '';
        if (!pkgs.length) {
          pkgHost.replaceChildren(el('p', { cls: 'rs-muted', text: '尚未导入任何实验包。' }));
          return;
        }
        const head = ['实验包 ID', '测试者', '框架版本', '硬件', '记录数', '创建时间', '导入时间', '来源文件', '操作'];
        pkgHost.replaceChildren(el('div', { cls: 'rs-table-wrap', role: 'region', 'aria-label': '已导入实验包', tabindex: 0 },
          el('table', { cls: 'rs-table' }, el('caption', { cls: 'rs-sr', text: '已导入实验包' }),
            el('thead', null, el('tr', null, ...head.map((h) => el('th', { scope: 'col', text: h })))),
            el('tbody', null, ...pkgs.map((p) => el('tr', null,
              el('td', { cls: 'is-mono', title: p.package_id || '', text: shortId(p.package_id) }),
              el('td', null, el('div', { text: p.tester_alias || '（无别名）' }), el('div', { cls: 'rs-muted is-mono', title: p.install_id || '', text: shortId(p.install_id) })),
              el('td', { cls: p.framework_version ? '' : 'is-na', text: p.framework_version || NA }),
              el('td', { text: hwText(p) }),
              el('td', { text: countText(p) }),
              el('td', { cls: 'is-mono', text: p.created || NA }),
              el('td', { cls: 'is-mono', text: p.imported_at || NA }),
              el('td', { text: p.source_name || NA }),
              el('td', null, el('div', { cls: 'rs-actions' },
                btn('删除此包', () => doDelete({ package_id: p.package_id }, `确定删除实验包 ${shortId(p.package_id)} 及其全部记录？`), 'is-danger is-sm'),
                btn('按测试者删除', () => doDelete({ install_id: p.install_id }, `确定删除测试者 ${shortId(p.install_id)} 的所有实验包与记录？`), 'is-danger is-sm',
                  { disabled: !p.install_id })))))))));
      }

      function section(title, ...kids) {
        return el('section', { cls: 'rs-sub' }, el('h4', { cls: 'rs-sub-title', text: title }), ...kids);
      }

      function renderAnalytics(a) {
        const out = [];
        const notice = a.comparability_notice;
        const hasWarn = isObj(notice) ? !notice.comparable : Boolean(notice);
        const noticeMsg = isObj(notice)
          ? (notice.message || (Array.isArray(notice.warnings) && notice.warnings.join('；')) || '')
          : (typeof notice === 'string' ? notice : '');
        noticeHost.replaceChildren(
          el('div', { cls: `rs-banner ${hasWarn ? 'is-warn' : 'is-info'}`, role: hasWarn ? 'alert' : null },
            el('strong', { text: hasWarn ? '跨环境对比警告：' : '跨环境对比说明：' }),
            noticeMsg || '当前筛选结果未检测到硬件或框架版本差异；仍请勿把不同模型/硬件/上下文长度的样本直接排名。'));
        if (isObj(a.overview)) out.push(section('总览', kvGrid(a.overview)));
        // 调度模式对比：固定展示 rules / sync / async / adaptive 四行
        const modeSrc = pick(a, 'scheduling_modes', 'by_scheduling_mode', 'scheduling_mode', 'scheduling');
        const modeRows = toRows(modeSrc);
        const byMode = new Map(modeRows.map((r) => [String(r.name || r.mode || r.scheduling_mode || ''), r]));
        const rows = MODES.map((m) => ({ name: m, ...(byMode.get(m) || {}), _missing: !byMode.has(m) }));
        for (const [k, r] of byMode) if (!MODES.includes(k) && k) rows.push({ name: k, ...r });
        const hasAny = rows.some((r) => !r._missing);
        out.push(section('调度模式对比（direct / rules / jev_only / sync / async / adaptive）', hasAny
          ? dataTable(rows.map((r) => { const { _missing, mode, scheduling_mode, ...rest } = r; return _missing ? { name: r.name, n: 0 } : rest; }),
            ['name', 'n', 'records', 'tasks', 'first_pass_rate', 'final_pass_rate', 'pass_rate', 'avg_ms', 'avg_tokens', 'cache_hit_rate', 'jev_used', 'jev_avg_ms'], '调度模式对比')
          : el('p', { cls: 'rs-muted', text: `当前筛选下无调度模式样本（${NA}）。` })));
        const groups = [['模型对比', 'by_model', 'models'], ['硬件对比', 'by_hardware', 'hardware'], ['任务类型', 'by_kind', 'kinds'], ['求解策略', 'by_strategy', 'strategies']];
        for (const [title, k1, k2] of groups) {
          const r = toRows(pick(a, k1, k2));
          out.push(section(title, r.length
            ? dataTable(r, ['name', 'n', 'records', 'tasks', 'first_pass_rate', 'final_pass_rate', 'pass_rate', 'avg_ms', 'avg_tokens', 'cache_hit_rate'], title)
            : el('p', { cls: 'rs-muted', text: `无样本（${NA}）` })));
        }
        const cache = pick(a, 'cache', 'caching', 'cache_metrics') || (isObj(a.overview) ? a.overview.kv_cache : null);
        const hie = pick(a, 'hie', 'high_end_ai', 'high_end') || (isObj(a.overview) && (a.overview.hie_proxy || a.overview.high_end_ai_calls)
          ? { high_end_ai_calls: a.overview.high_end_ai_calls, hie_proxy: a.overview.hie_proxy }
          : null);
        out.push(section('缓存指标（缺失值严格标注为「未上报」）', isObj(cache) ? kvGrid(cache) : el('p', { cls: 'rs-muted', text: NA })));
        out.push(section('HIE / 高端 AI 调用（HIE = 已验证任务数 / 高端 AI 调用数；缺失即「未上报」）', isObj(hie) ? kvGrid(hie) : el('p', { cls: 'rs-muted', text: NA })));
        analyticsHost.replaceChildren(...out);
      }

      async function loadAll() {
        const token = ++loadToken;
        setStatus(status, 'info', '正在加载…');
        try {
          const [pk, an] = await Promise.all([
            api('/api/research/packages'),
            api(`/api/research/analytics${filters().toString() ? '?' + filters().toString() : ''}`)
          ]);
          if (token !== loadToken) return;
          renderPackages(Array.isArray(pk) ? pk : (pk.packages || []));
          renderAnalytics(an);
          setStatus(status, '', '');
        } catch (e) {
          if (token === loadToken) setStatus(status, 'err', `加载研究数据失败：${e.message}`);
        }
      }

      applyBtn.addEventListener('click', loadAll);
      refreshBtn.addEventListener('click', loadAll);
      resetBtn.addEventListener('click', () => { fInstall.value = ''; fGpu.value = ''; fModel.value = ''; fFw.value = ''; fKind.value = ''; fMode.value = ''; fExp.value = ''; loadAll(); });

      const panel = el('div', { cls: 'rs-panel-inner' },
        el('div', { cls: 'rs-banner is-info' }, 'Research Mode 使用独立的本地研究数据库，不会写入你的任务库；所有解析均在本机离线完成。'),
        card('导入实验包', '支持一次选择多个 .zip；重复实验包与重复记录会被自动跳过，校验和不符的包会被拒绝。',
          drop, fileIn, importStatus, results),
        status,
        card('筛选条件', null,
          el('div', { cls: 'rs-form-grid is-wide' },
            field('测试者（install_id）', fInstall), field('GPU', fGpu), field('模型', fModel), field('框架版本', fFw),
            field('任务类型', fKind), field('调度模式', fMode), field('实验', fExp)),
          el('div', { cls: 'rs-actions' }, applyBtn, resetBtn, refreshBtn)),
        noticeHost,
        card('已导入实验包', null, pkgHost),
        card('合并分析', '所有指标来自测试者上报；缺失字段显示「未上报」，不做估算。', analyticsHost));
      return { panel, load: loadAll };
    })();

    /* ================= 子标签页 ================= */
    const tabs = [
      { id: 'alpha', title: 'Alpha 实验包导出（测试者端）', mod: alpha },
      { id: 'research', title: 'Research Mode（研究者端离线合并分析）', mod: research }
    ];
    const loaded = {};
    const tabEls = [];
    const panelEls = [];
    function select(i, focus) {
      tabs.forEach((t, j) => {
        const on = i === j;
        tabEls[j].setAttribute('aria-selected', on ? 'true' : 'false');
        tabEls[j].tabIndex = on ? 0 : -1;
        tabEls[j].classList.toggle('is-active', on);
        panelEls[j].hidden = !on;
      });
      if (focus) tabEls[i].focus();
      const t = tabs[i];
      if (!loaded[t.id]) { loaded[t.id] = true; t.mod.load(); }
    }
    const tablist = el('div', { cls: 'rs-tabs', role: 'tablist', 'aria-label': 'Alpha 与研究模式' });
    const base = uid('tabs');
    tabs.forEach((t, i) => {
      const tab = el('button', {
        type: 'button', cls: 'rs-tab', role: 'tab', id: `${base}-tab-${t.id}`, 'aria-controls': `${base}-panel-${t.id}`, text: t.title,
        onclick: () => select(i, false),
        onkeydown: (e) => {
          let n = null;
          if (e.key === 'ArrowRight') n = (i + 1) % tabs.length;
          else if (e.key === 'ArrowLeft') n = (i + tabs.length - 1) % tabs.length;
          else if (e.key === 'Home') n = 0;
          else if (e.key === 'End') n = tabs.length - 1;
          if (n !== null) { e.preventDefault(); select(n, true); }
        }
      });
      const pnl = el('div', { cls: 'rs-panel', role: 'tabpanel', id: `${base}-panel-${t.id}`, 'aria-labelledby': tab.id, tabindex: 0 }, t.mod.panel);
      tabEls.push(tab); panelEls.push(pnl); tablist.append(tab);
    });
    root.append(tablist, ...panelEls);
    select(0, false);

    const api_ = {
      refresh() { const i = tabEls.findIndex((t) => t.getAttribute('aria-selected') === 'true'); return tabs[i].mod.load(); },
      select: (i) => select(i, false)
    };
    container.__rsMounted = api_;
    return api_;
  }

  window.SynapseResearch = { mount };
})();
