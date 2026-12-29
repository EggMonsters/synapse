(() => {
  'use strict';
  const MODE_LABEL = {
    async: '完整混合 · 异步预判 (async)',
    sync: '完整混合 · 同步决策 (sync)',
    rules: '默认 · Python 规则 (rules)',
    jev_only: '实验 · 仅 Jev 决策 (jev_only)',
    direct: '实验 · 无中间层直连 (direct)'
  };
  const POOL_LABEL = { single: '单 Worker 模式', pool: '异构并行池 (pool)' };
  const STRATEGY_LABEL = { LOCAL_FIRST: '极限节省默认 (LOCAL_FIRST)', BALANCED: '均衡 (BALANCED)', FAST: '极速 (FAST)' };
  let state = null, editor = null, limitsEditor = null, busy = false;
  let dialog, statusEl, rolesEl, listEl, formWrap, poolSel, stratSel, modeSel, lookIn, timeIn, highBudIn, localOnlyIn, saveSetBtn;

  function el(tag, props, ...kids) {
    const n = document.createElement(tag);
    if (props) for (const [k, v] of Object.entries(props)) {
      if (v == null || v === false) continue;
      if (k === 'cls') n.className = v;
      else if (k === 'text') n.textContent = v;
      else if (k.startsWith('on')) n.addEventListener(k.slice(2), v);
      else if (k in n && k !== 'list' && k !== 'type') n[k] = v;
      else n.setAttribute(k, v === true ? '' : String(v));
    }
    for (const c of kids) if (c != null && c !== false) n.append(typeof c === 'string' ? document.createTextNode(c) : c);
    return n;
  }

  async function api(url, body) {
    const opt = body === undefined
      ? { method: 'GET' }
      : { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(body) };
    const res = await fetch(url, opt);
    const data = await res.json().catch(() => ({}));
    if (!res.ok) throw new Error(data.error || data.detail || data.message || `请求失败 (${res.status})`);
    return data;
  }

  function setStatus(kind, msg) {
    statusEl.hidden = !msg;
    statusEl.className = `pv-status${kind ? ' is-' + kind : ''}`;
    statusEl.textContent = msg || '';
  }

  const findById = id => (state && state.providers || []).find(p => p.id === id) || null;

  function syncSettings() {
    if (!state) return;
    if (poolSel) poolSel.value = state.pool_mode || 'single';
    if (stratSel) stratSel.value = state.strategy_mode || 'LOCAL_FIRST';
    modeSel.value = state.mode || 'rules';
    lookIn.value = String(state.lookahead ?? 4);
    timeIn.value = String(state.timeout ?? 5);
    if (highBudIn) highBudIn.value = String(state.high_end_daily_budget ?? 0);
    if (localOnlyIn) localOnlyIn.value = Array.isArray(state.local_only_projects) ? state.local_only_projects.join(', ') : '';
  }

  function notifyDashboard() {
    window.dispatchEvent(new CustomEvent('synapse:providers-changed'));
  }

  async function runBusy(fn) {
    if (busy) return;
    busy = true;
    render();
    try { await fn(); }
    catch (e) { setStatus('err', e.message || String(e)); }
    finally { busy = false; render(); }
  }

  const selectConfig = (patch, okMsg) => runBusy(async () => {
    state = await api('/api/providers/select', patch);
    if (limitsEditor) {
      const updated = findById(limitsEditor.id);
      limitsEditor = updated ? { ...updated } : null;
      renderEditor();
    }
    syncSettings();
    setStatus('ok', okMsg);
    notifyDashboard();
  });

  function testPayload(payload, label) {
    setStatus('info', `正在测试「${label}」（发送一次小型推理请求）...`);
    return runBusy(async () => {
      const res = await api('/api/providers/test', payload);
      setStatus('ok', `测试成功：${res.message || '连接正常'}`);
    });
  }

  const btn = (text, onclick, extra) => el('button', { type: 'button', cls: 'pv-btn', text, onclick, ...extra });

  function renderRoles() {
    rolesEl.replaceChildren();
    if (!state) return;
    const w = findById(state.worker);
    const isPool = state.pool_mode === 'pool';
    const stratKey = state.strategy_mode || 'LOCAL_FIRST';
    const localOnlyCount = Array.isArray(state.local_only_projects) ? state.local_only_projects.length : 0;
    const highBudget = Number(state.high_end_daily_budget) || 0;
    const chatProviders = (state.providers || []).filter(p => p.protocol === 'chat' && p.url);
    const enabledWorkers = chatProviders.filter(p => p.enabled !== false);
    const isDirect = state.mode === 'direct';
    const isJevOnly = state.mode === 'jev_only';
    const isRules = state.mode === 'rules' || state.judge === 'rules';
    const noJudge = isRules || isDirect;
    const j = noJudge ? null : findById(state.judge);
    const policyParts = [STRATEGY_LABEL[stratKey] || stratKey];
    if (highBudget > 0) policyParts.push(`云端上限 ${highBudget}/天`);
    if (localOnlyCount > 0) policyParts.push(`本地隐私项目 ${localOnlyCount} 个`);
    rolesEl.append(
      el('div', { cls: 'pv-role-card' },
        el('div', { cls: 'pv-role-top' },
          el('span', { cls: 'pv-role-label', text: '生成模型 (Execution / Worker)' }),
          el('span', { cls: 'pv-tag is-worker', text: POOL_LABEL[state.pool_mode || 'single'] || 'Chat' })),
        el('div', { cls: 'pv-role-name', text: isPool ? `并行池已启用 ${enabledWorkers.length} 个 Worker` : (w && w.url ? w.name : '请先新增生成端点') }),
        el('div', { cls: 'pv-role-meta', text: isPool ? (enabledWorkers.map(p => `${p.name}(并发${p.concurrency || 1})`).join(' + ') || '请在下方启用至少一个 Chat 端点') : (w && w.url ? `${w.model || '自动发现'} · ${w.url}` : '请从下方列表选择一个 Chat 端点') }),
        el('div', { cls: 'pv-role-policy', text: policyParts.join(' · ') }),
        isPool
          ? el('div', { cls: 'pv-role-actions' },
            btn('切回单模型', () => {
              const target = (w && w.enabled !== false) ? w : (enabledWorkers[0] || w);
              const patch = { pool_mode: 'single' };
              if (target && target.id && target.id !== state.worker) patch.worker = target.id;
              selectConfig(patch, `已切回单模型模式，当前使用「${target ? target.name : '主生成模型'}」（对后续任务生效）`);
            }, { disabled: busy }))
          : (chatProviders.length > 1 && el('div', { cls: 'pv-role-hint', text: '点击下方其他 Chat 端点的「加入并行启用」可一键同时启用多个模型' }))),
      el('div', { cls: 'pv-role-card' },
        el('div', { cls: 'pv-role-top' },
          el('span', { cls: 'pv-role-label', text: '决策模型 (Decision / Judge)' }),
          el('span', { cls: 'pv-tag is-judge', text: MODE_LABEL[state.mode] || state.mode })),
        el('div', { cls: 'pv-role-name', text: isDirect ? '无中间层（直连生成模型）' : (isRules ? 'Python 规则引擎（跳过 Jev）' : (isJevOnly ? `${j ? j.name : state.judge || 'Jev'}（仅 Jev，跳过 Python 规则/缓存）` : (j ? j.name : state.judge || '未配置'))) }),
        el('div', { cls: 'pv-role-meta', text: isDirect ? 'direct 实验模式：跳过 Python 规则/缓存/记忆与 Jev，裸调生成模型' : (isRules ? 'rules 实验模式：仅使用 Python 中间层，不调用 Jev/Chat 决策' : (isJevOnly ? 'jev_only 实验模式：仅由 Jev 独立决策，跳过 Python 规则回退、缓存与记忆' : (j ? `${j.protocol.toUpperCase()}${j.model ? ' · ' + j.model : ''} · ${j.url}` : '请从下方选择决策端点'))) }),
        !isRules && el('div', { cls: 'pv-role-actions' },
          btn('切回仅 Python 规则', () => selectConfig({ mode: 'rules' }, '已切换为仅 Python 中间层模式 (rules)（对后续任务生效）'), { disabled: busy })))
    );
  }

  function renderList() {
    listEl.replaceChildren();
    const list = ((state && state.providers) || []).filter(p => p.url);
    if (!list.length) return void listEl.append(el('div', { cls: 'pv-empty', text: '暂无已保存的 API 端点，请点击右上角「新增 API」。' }));
    const isPool = state.pool_mode === 'pool';
    const primaryWorker = list.find(item => item.id === state.worker);
    const enabledChatWorkers = list.filter(item => item.protocol === 'chat' && item.url && item.enabled !== false);
    for (const p of list) {
      const isChat = p.protocol === 'chat';
      const isWorker = state.worker === p.id;
      const isJudge = !['rules', 'direct'].includes(state.mode) && state.judge === p.id;
      const isEnabled = isChat && p.enabled !== false;
      const isOnlyEnabled = isPool && isEnabled && enabledChatWorkers.length <= 1;
      const isActiveWorker = isChat && (isPool ? isEnabled : isWorker);
      const active = isWorker || isJudge;
      const deleteBlocked = active || isOnlyEnabled;

      let primaryControl = null;
      if (isChat) {
        if (!isPool) {
          if (isWorker) {
            primaryControl = el('span', {
              cls: 'pv-state-tag is-worker',
              text: '主生成',
              title: '当前单模型模式下的主生成端点'
            });
          } else if (primaryWorker) {
            const primaryLabel = primaryWorker.name;
            primaryControl = btn('加入并行启用', () => {
              const limits = { [p.id]: { enabled: true } };
              if (state.worker && primaryWorker && primaryWorker.protocol === 'chat') {
                limits[state.worker] = { enabled: true };
              }
              selectConfig(
                { pool_mode: 'pool', worker_limits: limits },
                `已开启并行池，同时启用「${primaryLabel}」与「${p.name}」（对后续任务生效）`
              );
            }, {
              cls: 'pv-btn pv-btn-pool',
              disabled: busy,
              title: `一键开启并行池，同时启用「${primaryLabel}」与「${p.name}」`
            });
          }
        } else if (isEnabled) {
          primaryControl = btn('并行中 ✓', () => selectConfig(
            { worker_limits: { [p.id]: { enabled: false } } },
            `已停用「${p.name}」的并行池调度（对后续任务生效）`
          ), {
            cls: 'pv-btn pv-btn-pool-active',
            disabled: busy || isOnlyEnabled,
            'aria-pressed': 'true',
            title: isOnlyEnabled
              ? '至少需保留 1 个启用中的并行 Worker（如需单模型请点击上方「切回单模型」）'
              : `点击将「${p.name}」移出当前并行池`
          });
        } else {
          primaryControl = btn('启用并行', () => selectConfig(
            { worker_limits: { [p.id]: { enabled: true } } },
            `已将「${p.name}」加入并行池启用（对后续任务生效）`
          ), {
            cls: 'pv-btn pv-btn-pool',
            disabled: busy,
            'aria-pressed': 'false',
            title: `点击启用「${p.name}」参与并行池调度`
          });
        }
      }

      const mainActions = [];
      if (isChat) {
        if (!isPool) {
          if (!isWorker) {
            mainActions.push(btn('设为主生成', () => selectConfig({ worker: p.id }, `已将「${p.name}」设为主生成模型（对后续任务生效）`), { disabled: busy }));
          }
        } else {
          mainActions.push(btn(isWorker ? '当前默认主模型' : '设为默认主模型', () => selectConfig({ worker: p.id }, `已将「${p.name}」设为默认主模型（对后续任务生效）`), {
            disabled: busy || isWorker,
            title: isWorker ? '当前默认主模型（用于能力评估及单模型回退）' : '设为默认主模型（用于能力评估及单模型回退）'
          }));
        }
        mainActions.push(btn('资源限额', () => openLimitsEditor(p), { disabled: busy, title: '配置该 Worker 在并行池中的并发数、超时、日预算和上下文上限' }));
      }
      mainActions.push(
        btn(isJudge ? '当前决策' : '设为决策', () => selectConfig({ judge: p.id, mode: 'async' }, `已将「${p.name}」设为决策模型并启用异步模式（对后续任务生效）`), { disabled: busy || isJudge }),
        btn('测试', () => testPayload({ id: p.id, name: p.name, protocol: p.protocol, url: p.url, model: p.model || '', effort: !!p.effort }, p.name), { disabled: busy, title: '将发送一次小型推理请求验证连通性' })
      );

      const manageActions = [];
      if (p.builtin) {
        manageActions.push(btn('复制', () => openEditor({ name: `${p.name} (副本)`, protocol: p.protocol, url: p.url, model: p.model || '', effort: !!p.effort, has_key: false, concurrency: p.concurrency || 1, timeout: p.timeout || 420, daily_budget: p.daily_budget || 0, context_limit: p.context_limit || 0 }), { disabled: busy }));
      } else {
        manageActions.push(
          btn('编辑', () => openEditor({ ...p }), { disabled: busy }),
          btn('删除', () => {
            if (!window.confirm(`确定删除端点「${p.name}」？`)) return;
            runBusy(async () => {
              state = await api('/api/providers/delete', { id: p.id });
              if (editor && editor.id === p.id) editor = null;
              if (limitsEditor) {
                const updated = findById(limitsEditor.id);
                limitsEditor = updated ? { ...updated } : null;
                renderEditor();
              }
              syncSettings();
              setStatus('ok', `已删除端点「${p.name}」`);
              notifyDashboard();
            });
          }, {
            cls: 'pv-btn pv-btn-danger',
            disabled: busy || deleteBlocked,
            title: active ? '正在使用中的端点不可删除' : (isOnlyEnabled ? '并行池中唯一启用的端点不可删除' : '删除此端点')
          })
        );
      }

      const limitTags = isChat ? [
        el('span', { cls: 'pv-tag', text: `并发 ${p.concurrency || 1}` }),
        p.daily_budget > 0 && el('span', { cls: 'pv-tag', text: `日预算 ${p.daily_budget}` }),
        p.enabled === false && el('span', { cls: 'pv-tag is-key', text: '池中已停用' })
      ].filter(Boolean) : [];

      listEl.append(el('div', { cls: `pv-item${isActiveWorker ? ' is-active-worker' : ''}` },
        el('div', { cls: 'pv-item-head' },
          el('div', { cls: 'pv-item-main' },
            el('div', { cls: 'pv-item-title' },
              el('span', { cls: 'pv-item-name', text: p.name }),
              el('span', { cls: 'pv-tag', text: p.protocol === 'jev' ? 'Jev · 仅决策' : 'Chat · 生成/决策' }),
              p.builtin && el('span', { cls: 'pv-tag', text: '内置' }),
              p.has_key && el('span', { cls: 'pv-tag is-key', text: '已配密钥' }),
              isChat && p.effort && el('span', { cls: 'pv-tag', text: '推理强度' }),
              ...limitTags,
              isChat && isPool && isWorker && el('span', { cls: 'pv-tag is-worker', text: '默认主模型' }),
              isJudge && el('span', { cls: 'pv-tag is-judge', text: '决策中' })),
            el('div', { cls: 'pv-item-meta', text: `${p.url}${p.model ? ' · ' + p.model : ''}` })),
          primaryControl && el('div', { cls: 'pv-item-primary' }, primaryControl)),
        el('div', { cls: 'pv-item-bar' },
          el('div', { cls: 'pv-actions' }, ...mainActions),
          el('div', { cls: 'pv-actions pv-actions-manage' }, ...manageActions))));
    }
  }

  function openEditor(data) {
    limitsEditor = null;
    editor = data;
    renderEditor();
    formWrap.scrollIntoView({ behavior: 'smooth', block: 'nearest' });
  }

  function openLimitsEditor(p) {
    editor = null;
    limitsEditor = { ...p };
    renderEditor();
    formWrap.scrollIntoView({ behavior: 'smooth', block: 'nearest' });
  }

  function renderEditor() {
    formWrap.replaceChildren();
    formWrap.hidden = !editor && !limitsEditor;
    if (limitsEditor) {
      const p = limitsEditor;
      const isPool = state && state.pool_mode === 'pool';
      const enabledCount = ((state && state.providers) || []).filter(item => item.protocol === 'chat' && item.url && item.enabled !== false).length;
      const lockEnabled = isPool && p.enabled !== false && enabledCount <= 1;
      const enIn = el('input', { type: 'checkbox', checked: p.enabled !== false, disabled: lockEnabled });
      const concIn = el('input', { cls: 'pv-input', type: 'number', min: 1, max: 16, step: 1, value: String(p.concurrency || 1) });
      const toIn = el('input', { cls: 'pv-input', type: 'number', min: 10, max: 600, step: 10, value: String(p.timeout || 420) });
      const budIn = el('input', { cls: 'pv-input', type: 'number', min: 0, max: 100000000, step: 1000, value: String(p.daily_budget || 0) });
      const ctxIn = el('input', { cls: 'pv-input', type: 'number', min: 0, max: 2000000, step: 1024, value: String(p.context_limit || 0) });
      formWrap.append(
        el('div', { cls: 'pv-section-head' }, el('h3', { cls: 'pv-section-title', text: `Worker 资源限额：${p.name}` })),
        el('form', {
          cls: 'pv-form',
          onsubmit: e => {
            e.preventDefault();
            const patch = {
              enabled: lockEnabled ? true : enIn.checked,
              concurrency: Math.max(1, Math.min(16, Math.round(Number(concIn.value) || 1))),
              timeout: Math.max(10, Math.min(600, Math.round(Number(toIn.value) || 420))),
              daily_budget: Math.max(0, Math.round(Number(budIn.value) || 0)),
              context_limit: Math.max(0, Math.round(Number(ctxIn.value) || 0))
            };
            runBusy(async () => {
              state = await api('/api/providers/select', { worker_limits: { [p.id]: patch } });
              limitsEditor = null;
              syncSettings();
              setStatus('ok', `已更新「${p.name}」的并发与预算限额`);
              notifyDashboard();
            });
          }
        },
          el('div', { cls: 'pv-form-grid' },
            el('label', { cls: 'pv-field' }, el('span', { cls: 'pv-label', text: '最大并发数 (1-16)' }), concIn),
            el('label', { cls: 'pv-field' }, el('span', { cls: 'pv-label', text: '单次超时秒数 (10-600)' }), toIn),
            el('label', { cls: 'pv-field' }, el('span', { cls: 'pv-label', text: '每日 Token 预算（0 为不限）' }), budIn),
            el('label', { cls: 'pv-field' }, el('span', { cls: 'pv-label', text: '上下文窗口上限（0 为自动探测）' }), ctxIn)),
          el('label', { cls: 'pv-check' }, enIn, lockEnabled ? '允许该端点参与异构并行池调度（当前为唯一启用 Worker，不可停用）' : '允许该端点参与异构并行池调度 (pool 模式)'),
          el('div', { cls: 'pv-form-foot' },
            el('span', { cls: 'pv-section-hint', text: '单机 GPU 建议并发设为 1，云端 API 可设为 2-8。' }),
            el('div', { cls: 'pv-form-btns' },
              el('button', { type: 'button', cls: 'pv-btn', disabled: busy, text: '取消', onclick: () => { limitsEditor = null; renderEditor(); } }),
              el('button', { type: 'submit', cls: 'pv-btn pv-btn-primary', disabled: busy, text: '保存限额' })))));
      return;
    }
    if (!editor) return;
    const isEdit = !!editor.id, isChat = editor.protocol !== 'jev';
    const nameIn = el('input', { cls: 'pv-input', type: 'text', required: true, value: editor.name || '', placeholder: '例如：本机生成 / 云端审查' });
    const protoSel = el('select', {
      cls: 'pv-select',
      onchange: () => {
        editor = { ...editor, name: nameIn.value, protocol: protoSel.value, url: urlIn.value, model: modelIn.value, effort: effortIn.checked };
        renderEditor();
      }
    },
      el('option', { value: 'chat', text: 'OpenAI 兼容 Chat（生成/决策）', selected: isChat }),
      el('option', { value: 'jev', text: 'Jev 协议（仅决策模型）', selected: !isChat }));
    const urlIn = el('input', { cls: 'pv-input', type: 'url', required: true, value: editor.url || '', placeholder: isChat ? '例如：https://api.example.com/v1' : '例如：https://judge.example.com' });
    const modelIn = el('input', { cls: 'pv-input', type: 'text', required: isChat, value: editor.model || '', placeholder: isChat ? '获取模型或手动填写 ID' : 'Jev 协议选填' });
    const keyIn = el('input', { cls: 'pv-input', type: 'password', autocomplete: 'off', placeholder: isEdit && editor.has_key ? '留空保留已保存密钥，输入则覆盖' : '选填，不会在界面回显' });
    const keyEnvIn = el('input', { cls: 'pv-input', type: 'text', value: editor.key_env || '', placeholder: '跨平台可选，例如 SYNAPSE_KEY_WORK' });
    const memoryIn = el('input', { type: 'checkbox', checked: !!editor.project_memory });
    const choices = el('select', { cls: 'pv-select', hidden: true, onchange: () => { modelIn.value = choices.value; } });
    const fetchModels = el('button', { type: 'button', cls: 'pv-btn', text: '获取模型', onclick: async () => {
      fetchModels.disabled = true;
      try {
        const payload = buildPayload(true);
        const data = await api('/api/providers/models', payload);
        if (urlIn.value.trim() !== payload.url) return;
        choices.replaceChildren(el('option', { value: '', text: '请选择模型' }),
          ...data.models.map(id => el('option', { value: id, text: id })));
        modelIn.value = data.models.length === 1 ? data.models[0] : '';
        choices.value = modelIn.value;
        choices.hidden = data.models.length < 2;
        setStatus('ok', data.models.length === 1 ? '已填入唯一模型' : '此端点有多个模型，请选择一个');
      } catch (err) { setStatus('err', err.message); }
      finally { fetchModels.disabled = false; }
    }});
    urlIn.addEventListener('input', () => { choices.hidden = true; });
    const effortIn = el('input', { type: 'checkbox', checked: !!editor.effort });
    const clearKeyIn = el('input', { type: 'checkbox', onchange: () => { keyIn.disabled = keyEnvIn.disabled = clearKeyIn.checked; if (clearKeyIn.checked) keyIn.value = ''; } });

    function buildPayload(listing = false) {
      const name = nameIn.value.trim(), url = urlIn.value.trim(), model = modelIn.value.trim(), protocol = protoSel.value;
      if (!name) throw new Error('请填写端点名称');
      if (!url) throw new Error('请填写端点 URL');
      if (!listing && protocol === 'chat' && !model) throw new Error('Chat 协议必须填写模型名称');
      const p = { name, protocol, url, model, effort: protocol === 'chat' && effortIn.checked };
      if (isEdit) p.id = editor.id;
      p.project_memory = isChat && memoryIn.checked;
      p.key_env = clearKeyIn.checked ? '' : keyEnvIn.value.trim();
      if (isEdit && editor.has_key && clearKeyIn.checked) p.clear_key = true;
      else if (keyIn.value.trim()) p.key = keyIn.value.trim();
      return p;
    }

    formWrap.append(
      el('div', { cls: 'pv-section-head' }, el('h3', { cls: 'pv-section-title', text: isEdit ? `编辑端点：${editor.name}` : '新增 API 端点' })),
      el('form', {
        cls: 'pv-form',
        onsubmit: e => {
          e.preventDefault();
          let payload;
          try { payload = buildPayload(); } catch (err) { return setStatus('err', err.message); }
          runBusy(async () => {
            state = await api('/api/providers/save', payload);
            editor = null;
            syncSettings();
            setStatus('ok', `已保存端点「${payload.name}」，请在卡片上选择生成或决策角色`);
            notifyDashboard();
          });
        }
      },
        el('div', { cls: 'pv-form-grid' },
          el('label', { cls: 'pv-field' }, el('span', { cls: 'pv-label', text: '名称 *' }), nameIn),
          el('label', { cls: 'pv-field' }, el('span', { cls: 'pv-label', text: '协议类型' }), protoSel),
          el('label', { cls: 'pv-field' }, el('span', { cls: 'pv-label', text: isChat ? 'Base URL（以 /v1 结尾）*' : 'Jev 服务地址 *' }), urlIn),
          el('label', { cls: 'pv-field' }, el('span', { cls: 'pv-label', text: isChat ? '模型名称 *' : '模型名称（选填）' }), modelIn, isChat && fetchModels, isChat && choices),
          el('label', { cls: 'pv-field' }, el('span', { cls: 'pv-label', text: 'API 密钥（不回显）' }), keyIn),
          el('label', { cls: 'pv-field' }, el('span', { cls: 'pv-label', text: '密钥环境变量名（与手填密钥二选一，需配套 _URL）' }), keyEnvIn),
          isChat && el('div', { cls: 'pv-field' },
            el('span', { cls: 'pv-label', text: '推理参数' }),
            el('label', { cls: 'pv-check' }, effortIn, '启用 reasoning_effort（仅端点支持时勾选）'))),
        isChat && el('label', { cls: 'pv-check' }, memoryIn, '允许附加同项目验收历史（仅限可信的本机回环端点）'),
        isEdit && editor.has_key && el('label', { cls: 'pv-check' }, clearKeyIn, '清除已保存的 API 密钥'),
        el('div', { cls: 'pv-form-foot' },
          el('span', { cls: 'pv-section-hint', text: '提示：测试连接会发送一次小型推理请求。' }),
          el('div', { cls: 'pv-form-btns' },
            el('button', { type: 'button', cls: 'pv-btn', disabled: busy, text: '取消', onclick: () => { editor = null; renderEditor(); } }),
            el('button', {
              type: 'button', cls: 'pv-btn', disabled: busy, text: '测试连接（小型推理）',
              onclick: () => { try { const p = buildPayload(); testPayload(p, p.name); } catch (err) { setStatus('err', err.message); } }
            }),
            el('button', { type: 'submit', cls: 'pv-btn pv-btn-primary', disabled: busy, text: isEdit ? '保存修改' : '创建端点' })))));
  }

  function render() {
    if (!dialog) return;
    if (saveSetBtn) saveSetBtn.disabled = busy;
    renderRoles();
    renderList();
    if (!editor && !limitsEditor) renderEditor();
    else formWrap.querySelectorAll('button').forEach(b => { b.disabled = busy; });
  }

  function ensureDialog() {
    if (dialog) return;
    statusEl = el('div', { cls: 'pv-status', role: 'status', 'aria-live': 'polite', hidden: true });
    rolesEl = el('div', { cls: 'pv-roles' });
    listEl = el('div', { cls: 'pv-list' });
    formWrap = el('section', { cls: 'pv-section', hidden: true });
    poolSel = el('select', { cls: 'pv-select' },
      el('option', { value: 'single', text: '单 Worker (single)' }),
      el('option', { value: 'pool', text: '异构并行池 (pool)' }));
    stratSel = el('select', { cls: 'pv-select' },
      el('option', { value: 'LOCAL_FIRST', text: '极限节省默认 (LOCAL_FIRST)' }),
      el('option', { value: 'BALANCED', text: '均衡 (BALANCED)' }),
      el('option', { value: 'FAST', text: '极速 (FAST)' }));
    modeSel = el('select', { cls: 'pv-select' },
      el('option', { value: 'async', text: '完整混合 · 异步预判 (async)' }),
      el('option', { value: 'sync', text: '完整混合 · 同步决策 (sync)' }),
      el('option', { value: 'rules', text: '默认 · Python 规则 (rules)' }),
      el('option', { value: 'jev_only', text: '实验 · 仅 Jev 决策 (jev_only)' }),
      el('option', { value: 'direct', text: '实验 · 无中间层直连 (direct)' }));
    lookIn = el('input', { cls: 'pv-input', type: 'number', min: 1, max: 8, step: 1 });
    timeIn = el('input', { cls: 'pv-input', type: 'number', min: 1, max: 60, step: 1 });
    highBudIn = el('input', { cls: 'pv-input', type: 'number', min: 0, max: 10000, step: 1, placeholder: '0 表示不限' });
    localOnlyIn = el('input', { cls: 'pv-input', type: 'text', placeholder: '例如：CoreAuth, PrivateApp（逗号分隔）' });
    saveSetBtn = el('button', {
      type: 'button', cls: 'pv-btn pv-btn-primary', text: '应用设置',
      onclick: () => {
        const seen = new Set();
        const localOnlyProjects = [];
        for (const raw of (localOnlyIn.value || '').split(/[,，;\n]+/)) {
          const name = raw.trim();
          if (name && !seen.has(name) && localOnlyProjects.length < 100) {
            seen.add(name);
            localOnlyProjects.push(name);
          }
        }
        const patch = {
          pool_mode: poolSel.value,
          strategy_mode: stratSel.value,
          mode: modeSel.value,
          lookahead: Math.max(1, Math.min(8, Math.round(Number(lookIn.value) || 4))),
          timeout: Math.max(1, Math.min(60, Math.round(Number(timeIn.value) || 5))),
          high_end_daily_budget: Math.max(0, Math.min(10000, Math.round(Number(highBudIn.value) || 0))),
          local_only_projects: localOnlyProjects
        };
        if (patch.pool_mode === 'pool' && state && state.worker) {
          const anyEnabled = (state.providers || []).some(p => p.protocol === 'chat' && p.url && p.enabled !== false);
          if (!anyEnabled) patch.worker_limits = { [state.worker]: { enabled: true } };
        }
        selectConfig(patch, 'Worker、策略模式与调度设置已更新（对后续任务生效）');
      }
    });
    dialog = el('dialog', {
      id: 'pv-dialog', cls: 'pv-dialog', 'aria-labelledby': 'pv-title',
      onclick: e => { if (e.target === dialog) dialog.close(); }
    },
      el('div', { cls: 'pv-header' },
        el('div', null,
          el('h2', { id: 'pv-title', cls: 'pv-title', text: '模型与 API 管理' }),
          el('p', { cls: 'pv-subtitle', text: '独立配置生成模型、异构并行 Worker 池与决策调度参数' })),
        el('button', { type: 'button', cls: 'pv-close', 'aria-label': '关闭弹窗', text: '×', onclick: () => dialog.close() })),
      el('div', { cls: 'pv-body' },
        el('div', { cls: 'pv-notice', text: '提示：切换生成模型、并行池或决策模型仅影响后续新任务；配置外部 API 端点时，任务内容与上下文将发送至对应外部服务。' }),
        statusEl,
        rolesEl,
        el('section', { cls: 'pv-section' },
          el('div', { cls: 'pv-section-head' },
            el('h3', { cls: 'pv-section-title', text: '执行池、策略模式与调度参数' }),
            el('span', { cls: 'pv-section-hint', text: 'LOCAL_FIRST 优先本机执行；本地隐私项目严格禁止发往云端 API' })),
          el('div', { cls: 'pv-settings-wrap' },
            el('div', { cls: 'pv-settings' },
              el('label', { cls: 'pv-field' }, el('span', { cls: 'pv-label', text: 'Worker 模式' }), poolSel),
              el('label', { cls: 'pv-field' }, el('span', { cls: 'pv-label', text: '策略模式' }), stratSel),
              el('label', { cls: 'pv-field' }, el('span', { cls: 'pv-label', text: '决策模式' }), modeSel),
              el('label', { cls: 'pv-field' }, el('span', { cls: 'pv-label', text: '预判窗口 (1-8)' }), lookIn),
              el('label', { cls: 'pv-field' }, el('span', { cls: 'pv-label', text: '超时秒数 (1-60)' }), timeIn)),
            el('div', { cls: 'pv-settings-extra' },
              el('label', { cls: 'pv-field' }, el('span', { cls: 'pv-label', text: '高端日调用上限（0 不限）' }), highBudIn),
              el('label', { cls: 'pv-field' }, el('span', { cls: 'pv-label', text: '本地隐私项目（逗号分隔，禁止发往云端）' }), localOnlyIn),
              saveSetBtn))),
        el('section', { cls: 'pv-section' },
          el('div', { cls: 'pv-section-head' },
            el('div', null,
              el('h3', { cls: 'pv-section-title', text: '已保存端点' }),
              el('span', { cls: 'pv-section-hint', text: '点「加入并行启用」可一键同时启用多个 Chat 模型；并行模式下可直接开关各端点，或点「资源限额」配置并发与预算' })),
            el('button', {
              type: 'button', cls: 'pv-btn pv-btn-primary', text: '+ 新增 API',
              onclick: () => openEditor({ name: '', protocol: 'chat', url: '', model: '', effort: false, has_key: false })
            })),
          listEl),
        formWrap));
    document.body.append(dialog);
    dialog.addEventListener('close', () => {
      editor = null;
      limitsEditor = null;
      renderEditor();
    });
  }

  function init() {
    const btn = document.getElementById('providers-btn');
    if (!btn) return;
    btn.addEventListener('click', () => {
      ensureDialog();
      setStatus('', '');
      editor = null;
      limitsEditor = null;
      if (!dialog.open) dialog.showModal();
      runBusy(async () => {
        state = await api('/api/providers');
        syncSettings();
        if (!state.providers.some(p => p.protocol === 'chat' && p.url)) {
          openEditor({ name: '', protocol: 'chat', url: '', model: '', effort: false });
          setStatus('ok', '首次使用请填入端点名称和地址，获取或手填模型 ID，保存后点击「设为主生成」。');
        }
      });
    });
  }

  if (document.readyState === 'loading') document.addEventListener('DOMContentLoaded', init);
  else init();
})();
