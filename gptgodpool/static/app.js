'use strict';
const $ = (selector) => document.querySelector(selector);
const $$ = (selector) => [...document.querySelectorAll(selector)];
const state = {
  admin: sessionStorage.getItem('gptgodpool-admin') || '',
  config: null,
  accounts: [],
  keys: [],
  page: 'overview',
  code: 'python',
  refreshing: false,
  autoCheckinEnabled: true,
  autoAgentChatEnabled: true,
  agentChatModel: 'llama-3.1-8b',
  loginAccountId: null,
  loginPollTimer: null,
  editApiKeyAccountId: null,
  onboardToken: '',
  onboardRequestedAt: 0,
  browserAssistTimer: null,
  batchAssistTimer: null,
  batchAssistLastSucceeded: 0,
  batchAssistSlotsKey: '',
  proxyPool: { count: 0, bound_count: 0, free_count: 0, exclusive: true },
};
const baseURL = location.origin + '/v1';
let toastTimer;

function text(selector, value) { $(selector).textContent = String(value); }
function escapeHTML(value) { const node = document.createElement('span'); node.textContent = String(value ?? ''); return node.innerHTML; }
function toast(message) {
  text('#toast', message);
  $('#toast').hidden = false;
  clearTimeout(toastTimer);
  toastTimer = setTimeout(() => { $('#toast').hidden = true; }, 4500);
}
async function copy(value) {
  const textVal = String(value ?? '');
  try {
    if (navigator.clipboard && window.isSecureContext) {
      await navigator.clipboard.writeText(textVal);
      toast('已复制');
      return;
    }
  } catch {}
  try {
    const ta = document.createElement('textarea');
    ta.value = textVal;
    ta.setAttribute('readonly', '');
    ta.style.position = 'fixed';
    ta.style.top = '-9999px';
    ta.style.opacity = '0';
    document.body.appendChild(ta);
    ta.focus();
    ta.select();
    const ok = document.execCommand('copy');
    document.body.removeChild(ta);
    if (ok) { toast('已复制'); return; }
  } catch {}
  window.prompt('请按 Ctrl+C 手动复制：', textVal);
}
async function api(path, options = {}) {
  const response = await fetch(path, {
    ...options,
    headers: {
      Authorization: 'Bearer ' + state.admin,
      ...(options.body ? { 'Content-Type': 'application/json' } : {}),
      ...options.headers,
    },
  });
  if (response.status === 401) {
    sessionStorage.removeItem('gptgodpool-admin');
    state.admin = '';
    showAuth();
    throw Error('管理密钥无效，请重新登录');
  }
  if (response.status === 204) return null;
  const raw = await response.text();
  let result = null;
  if (raw) {
    try { result = JSON.parse(raw); }
    catch { throw Error(`服务返回了非 JSON 响应 (HTTP ${response.status})`); }
  }
  if (!response.ok) {
    throw Error(typeof result?.detail === 'string' ? result.detail : result?.error?.message || '操作失败 (' + response.status + ')');
  }
  return result;
}
function showAuth() { if (!$('#auth-dialog').open) $('#auth-dialog').showModal(); }

function changePage(page) {
  const labels = {
    overview: ['运行总览', 'GPT-GOD 多号签到与负载均衡网关。', 'OAuth 登录后每日自动完成 God Agent 签到领取 5000 积分，请求直走官方 API 多号轮询并提供提示词函数调用。'],
    accounts: ['账号池', 'OAuth 签到、积分查询与 API Key 管理。', '每个账号分配独立设备码，支持一键签到、查积分、填写官方 API Key 及批量导入导出。'],
    connect: ['API 与多 Key', '多 Key 分发，全能力接入。', '管理多个客户端 API Key，默认使用 gemini-3.8-flash，内置提示词注入/提取式 Function Calling。'],
    logs: ['请求日志', '每次转发，都有记录。', '查看真实调用结果、所用 Key、响应耗时与账号状态。'],
  };
  if (!labels[page]) return;
  state.page = page;
  $$('[data-section]').forEach((el) => { el.hidden = el.dataset.section !== page; });
  $$('.nav-item').forEach((el) => el.classList.toggle('selected', el.dataset.page === page));
  text('#breadcrumb', labels[page][0]);
  text('#page-title', labels[page][1]);
  text('#page-description', labels[page][2]);
  if (page === 'logs') loadLogs().catch((err) => toast(err.message));
}

function fmtCredits(val) {
  if (val == null || Number.isNaN(Number(val))) return '—';
  const n = Number(val);
  return Number.isInteger(n) ? n.toLocaleString('zh-CN') : n.toFixed(1);
}

function accountTable(accounts, summary = false) {
  if (!accounts.length) {
    return `<div class="empty"><span class="empty-symbol">▤</span><h3>${state.accounts.length ? '没有匹配的账号' : '账号池还是空的'}</h3><p>${state.accounts.length ? '换个关键词试试。' : '添加一个 GPT-GOD 账号，填写官方 API Key 并通过 OAuth 登录开启每日 5000 积分自动签到。'}</p>${state.accounts.length ? '' : '<button class="button primary" data-action="open-add">＋ 添加第一个账号</button>'}</div>`;
  }
  const labels = {
    ready: 'API 可用',
    depleted: '积分不足',
    oauth_only: '仅 OAuth',
    unconfigured: '未配置',
    authorizing: '等待授权',
    expired: 'Key 失效',
    cooldown: '冷却中',
    disabled: '已停用',
  };
  return `<div class="table-wrap"><table><thead><tr><th>账号 / 设备码</th><th>状态 / Key</th><th>积分余额</th><th>签到 / Agent 首聊</th><th>并发 / 成功</th><th>操作</th></tr></thead><tbody>${accounts.slice(0, summary ? 5 : 300).map((a) => {
    const depleted = Boolean(a.credits_depleted || (a.credits != null && Number(a.credits) <= 0));
    const rawStatus = a.enabled ? a.state : 'disabled';
    const status = (rawStatus === 'ready' && depleted) ? 'depleted' : rawStatus;
    const statusCls = status === 'depleted' ? 'cooldown' : status;
    const parts = [];
    if (a.email) parts.push(a.email);
    else if (a.uid) parts.push('UID ' + a.uid);
    if (a.proxy) {
      const cleanProxy = String(a.proxy).replace(/^https?:\/\/|^socks5h?:\/\//i, '').replace(/^[^@]+@/, '');
      parts.push('代理 ' + cleanProxy);
    }
    if (a.device_id) parts.push('设备 ' + a.device_id.slice(0, 8));
    if (status === 'cooldown') {
      const rem = Math.max(0, Math.ceil(a.cooldown_until - Date.now() / 1000));
      parts.push(`${rem}s 后重试`);
    } else if (a.last_error) {
      parts.push(a.last_error.slice(0, 40));
    }
    const devTitle = a.device_id ? `设备名: ${a.device_name || ''}\nUUID: ${a.device_id}\nSHA-256: ${a.device_hash || ''}` : '';
    const keyHint = a.has_api_key ? a.api_key_preview : '未填 API Key';
    const checkinEarned = Number(a.last_checkin_credits || 0);
    const checkinMain = a.checked_in_today ? (checkinEarned > 0 ? `今日已签 (+${checkinEarned})` : '今日已签 (+0)') : (a.oauth_authorized ? '今日待签' : '未 OAuth');
    const checkinSub = a.last_checkin_date ? `上次 ${a.last_checkin_date}` : (a.last_checkin_msg || '点击 OAuth 登录后自动签');
    const agentChatDone = Boolean(a.agent_chat_done);
    const agentChatModel = a.agent_chat_model || state.agentChatModel || 'llama-3.1-8b';
    const agentChatLabel = agentChatDone
      ? `首聊已完成 (${agentChatModel})`
      : (a.oauth_authorized ? '首聊待补发' : '');
    const agentChatTitle = agentChatDone
      ? `已完成 God Agent 首聊 (${agentChatModel})${a.agent_chat_at ? '\n时间: ' + new Date(a.agent_chat_at * 1000).toLocaleString('zh-CN') : ''}${a.agent_chat_msg ? '\n状态: ' + a.agent_chat_msg : ''}`
      : (a.agent_chat_msg ? `上次失败: ${a.agent_chat_msg}` : `模拟 God Agent 客户端一次性调用 ${agentChatModel}（10 积分/次）`);
    const creditsSub = a.credits_updated_at ? `更新 ${new Date(a.credits_updated_at * 1000).toLocaleTimeString('zh-CN')}` : '未查询';
    return `<tr>
      <td class="name-cell"><div class="account-identity"><span class="account-avatar">${escapeHTML(a.name.slice(0, 1).toUpperCase())}</span><div title="${escapeHTML(devTitle)}">${escapeHTML(a.name)}<span class="secondary mono">${escapeHTML(parts.join(' · ') || '直连')}</span></div></div></td>
      <td><span class="status ${escapeHTML(statusCls)}" title="${escapeHTML(a.last_error)}">${status === 'ready' ? '<i class="status-dot green"></i>' : ''}${escapeHTML(labels[status] || status)}</span><span class="secondary mono">${escapeHTML(keyHint)}</span></td>
      <td class="mono">${escapeHTML(fmtCredits(a.credits))}<span class="secondary">${escapeHTML(creditsSub)}</span></td>
      <td class="mono" title="${escapeHTML((a.last_checkin_msg || '') + (agentChatTitle ? '\n' + agentChatTitle : ''))}">${escapeHTML(checkinMain)}<span class="secondary">${escapeHTML(checkinSub)}${agentChatLabel ? ' · ' + escapeHTML(agentChatLabel) : ''}</span></td>
      <td class="mono">${a.inflight || 0} / ${a.max_concurrency}<span class="secondary">${a.successes} 成功 / ${a.failures} 失败 · 权重 ${a.weight}</span></td>
      <td><div class="account-actions">
        <button data-action="login" data-id="${a.id}">${a.oauth_authorized ? '重连 OAuth' : 'OAuth 登录'}</button>
        <button data-action="checkin" data-id="${a.id}" ${a.oauth_authorized ? '' : 'disabled'}>签到</button>
        <button data-action="agent-chat" data-id="${a.id}" ${a.oauth_authorized ? '' : 'disabled'} title="${escapeHTML(agentChatTitle)}">${agentChatDone ? '已首聊' : 'Agent首聊'}</button>
        <button data-action="refresh-balance" data-id="${a.id}" ${a.oauth_authorized ? '' : 'disabled'}>查积分</button>
        <button data-action="edit-apikey" data-id="${a.id}">填 Key</button>
        <button data-action="test" data-id="${a.id}" ${a.has_api_key ? '' : 'disabled'}>测试</button>
        <button data-action="regen-device" data-id="${a.id}" title="${escapeHTML(devTitle)}">换设备</button>
        <button data-action="concurrency" data-id="${a.id}">改并发</button>
        <button data-action="proxy" data-id="${a.id}" title="${escapeHTML(a.proxy || '当前直连')}">改代理</button>
        <button data-action="toggle" data-id="${a.id}">${a.enabled ? '停用' : '启用'}</button>
        <button class="danger" data-action="delete" data-id="${a.id}">删除</button>
      </div></td>
    </tr>`;
  }).join('')}</tbody></table></div>`;
}

function renderKeys() {
  const wrap = $('#keys-table-wrap');
  if (!state.keys.length) { wrap.innerHTML = '<div class="muted">暂无 API Key</div>'; return; }
  wrap.innerHTML = `<div class="table-wrap"><table><thead><tr><th>名称</th><th>密钥预览</th><th>状态</th><th>累计请求</th><th>操作</th></tr></thead><tbody>${state.keys.map((k) => {
    const lastUsed = k.last_used_at ? new Date(k.last_used_at * 1000).toLocaleString('zh-CN') : '尚未使用';
    return `<tr>
      <td class="name-cell">${escapeHTML(k.name)}<span class="secondary">${escapeHTML(lastUsed)}</span></td>
      <td class="mono">${escapeHTML(k.key_preview)}</td>
      <td><span class="status ${k.enabled ? 'ready' : 'disabled'}">${k.enabled ? '启用' : '停用'}</span></td>
      <td class="mono">${k.request_count}</td>
      <td><div class="account-actions">
        <button data-key-action="copy" data-id="${k.id}">复制明文</button>
        <button data-key-action="toggle" data-id="${k.id}">${k.enabled ? '停用' : '启用'}</button>
        <button class="danger" data-key-action="delete" data-id="${k.id}">删除</button>
      </div></td>
    </tr>`;
  }).join('')}</tbody></table></div>`;
}

function renderAccounts() {
  $('#overview-accounts').innerHTML = accountTable(state.accounts, true);
  const query = $('#account-search').value.trim().toLowerCase();
  const filtered = state.accounts.filter((a) => (a.name + ' ' + a.email + ' ' + a.uid + ' ' + a.state).toLowerCase().includes(query));
  $('#all-accounts').innerHTML = accountTable(filtered);
  text('#account-summary', `${filtered.length} / ${state.accounts.length} 个账号`);
}

async function refresh() {
  if (!state.admin || state.refreshing) return;
  state.refreshing = true;
  $('#refresh-icon').classList.add('spin');
  try {
    const result = await api('/api/overview');
    state.accounts = result.accounts;
    state.keys = result.keys || [];
    state.autoCheckinEnabled = Boolean(result.auto_checkin_enabled);
    state.autoAgentChatEnabled = result.auto_agent_chat_enabled !== false;
    state.agentChatModel = result.agent_chat_model || 'llama-3.1-8b';
    state.proxyPool = result.proxy_pool || { count: 0, bound_count: 0, free_count: 0, exclusive: true };
    const ready = result.accounts.filter((a) => a.enabled && a.has_api_key && a.state === 'ready' && !a.credits_depleted && !(a.credits != null && Number(a.credits) <= 0)).length;
    const oauthCount = result.accounts.filter((a) => a.oauth_authorized).length;
    const agentChatDoneCount = result.accounts.filter((a) => a.oauth_authorized && a.agent_chat_done).length;
    const pendingAgentChat = result.accounts.filter((a) => a.enabled && a.oauth_authorized && !a.agent_chat_done).length;
    const checkedToday = result.accounts.filter((a) => a.checked_in_today).length;
    const totalCredits = result.accounts.reduce((acc, a) => acc + (Number.isFinite(Number(a.credits)) && a.credits != null ? Number(a.credits) : 0), 0);

    text('#stat-ready', ready);
    text('#stat-total', result.accounts.length);
    text('#stat-credits', fmtCredits(totalCredits));
    text('#stat-checked', checkedToday);
    text('#toggle-auto-checkin', `自动签到: ${state.autoCheckinEnabled ? '开启' : '关闭'}`);
    text('#toggle-auto-agent-chat', `自动首聊: ${state.autoAgentChatEnabled ? '开启' : '关闭'}`);
    text('#agent-chat-all', pendingAgentChat > 0 ? `补发 Agent 首聊 (${pendingAgentChat})` : '补发 Agent 首聊');
    $('#checkin-badge').innerHTML = `<span></span> 每日自动签到${state.autoCheckinEnabled ? '已开启' : '已关闭'}`;
    text('#stat-default-model', `默认 ${result.default_model || 'gemini-3.8-flash'}`);
    text('#nav-count', result.accounts.length);
    text('#pool-count', result.accounts.length + ' 个账号');
    text('#route-ready', ready + ' 个可用账号');
    text('#stat-account-note', result.accounts.length ? `${ready} 个 API 可用 · ${oauthCount} 个已 OAuth · 首聊 ${agentChatDoneCount}/${oauthCount}` : '尚未添加账号');
    text('#stat-requests', result.stats.total.toLocaleString());
    text('#stat-success-note', result.stats.total ? `${result.stats.success} 条成功 / ${result.stats.total} 条尝试` : '等待第一条请求');
    text('#stat-latency', result.stats.success ? (result.stats.avg_ms / 1000).toFixed(2) : '—');
    text('#version', 'v' + result.version);
    text('#connection-label', '服务已连接');
    $('#connection-dot').classList.add('green');
    renderAccounts();
    renderKeys();
    if (state.page === 'logs') await loadLogs();
  } catch (error) {
    text('#connection-label', '连接中断');
    if (state.admin) toast(error.message);
  } finally {
    state.refreshing = false;
    $('#refresh-icon').classList.remove('spin');
  }
}

async function loadConfig() {
  state.config = await api('/api/config');
  state.keys = state.config.keys || [];
  const models = state.config.models || [];
  const defModel = state.config.default_model || 'gemini-3.8-flash';
  text('#model-count-hint', `(${models.length} 个模型 · 默认 ${defModel})`);
  $('#model-chips').style.maxHeight = '220px';
  $('#model-chips').style.overflowY = 'auto';
  $('#model-chips').innerHTML = models.map((m) => {
    const isDef = m.id === defModel;
    const price = m.price_label || (m.credits_per_call != null ? `${m.credits_per_call} 积分/次` : '');
    const chipText = `${m.id}${isDef ? ' ★' : ''}${price ? ' · ' + price : ''}`;
    return `<span class="model-chip ${isDef ? 'default' : ''}" title="${escapeHTML(m.name || m.id)}${price ? ' · ' + escapeHTML(price) : ''}">${escapeHTML(chipText)}</span>`;
  }).join('');
  $('#playground-model').innerHTML = models.map((m) => {
    const sel = m.id === defModel ? ' selected' : '';
    const price = m.price_label || (m.credits_per_call != null ? `${m.credits_per_call} 积分/次` : '');
    const cost = price ? ` (${price})` : '';
    return `<option value="${escapeHTML(m.id)}"${sel}>${escapeHTML(m.id)}${escapeHTML(cost)}</option>`;
  }).join('');
  renderCode();
  renderKeys();
}

function renderCode() {
  text('#endpoint-label', baseURL);
  text('#config-url', baseURL);
  text('#config-key', state.keys[0]?.key_preview || 'sk-gptgod-••••');
  const model = state.config?.default_model || 'gemini-3.8-flash';
  const examples = {
    python: `from openai import OpenAI\n\nclient = OpenAI(\n    base_url="${baseURL}",\n    api_key="YOUR_GPTGODPOOL_API_KEY",\n)\n\nstream = client.chat.completions.create(\n    model="${model}",\n    messages=[{"role": "user", "content": "你好"}],\n    stream=True,\n)\nfor chunk in stream:\n    print(chunk.choices[0].delta.content or "", end="", flush=True)`,
    tools: `from openai import OpenAI\n\nclient = OpenAI(base_url="${baseURL}", api_key="YOUR_GPTGODPOOL_API_KEY")\ntools = [{\n    "type": "function",\n    "function": {\n        "name": "get_weather",\n        "parameters": {"type": "object", "properties": {"city": {"type": "string"}}, "required": ["city"]},\n    },\n}]\nresp = client.chat.completions.create(\n    model="${model}",\n    messages=[{"role": "user", "content": "查询北京天气"}],\n    tools=tools,\n    tool_choice="required",\n)\nprint(resp.choices[0].message.tool_calls)`,
    vision: `from openai import OpenAI\n\nclient = OpenAI(base_url="${baseURL}", api_key="YOUR_GPTGODPOOL_API_KEY")\nresp = client.chat.completions.create(\n    model="${model}",\n    messages=[{\n        "role": "user",\n        "content": [\n            {"type": "text", "text": "描述这张图片的内容"},\n            {"type": "image_url", "image_url": {"url": "data:image/png;base64,..."}},\n        ],\n    }],\n)\nprint(resp.choices[0].message.content)`,
    curl: `curl ${baseURL}/chat/completions \\\n  -H "Authorization: Bearer YOUR_GPTGODPOOL_API_KEY" \\\n  -H "Content-Type: application/json" \\\n  -d '{"model":"${model}","messages":[{"role":"user","content":"你好"}],"stream":true}'`,
  };
  text('#code-example', examples[state.code]);
}

async function loadLogs() {
  const result = await api('/api/logs');
  text('#log-count', result.requests.length + ' 条');
  $('#logs-empty').hidden = result.requests.length > 0;
  $('#logs-body').innerHTML = result.requests.map((log) => `<tr>
    <td class="mono" title="${escapeHTML(log.id)}">${escapeHTML(log.id.slice(0, 16))}…<span class="secondary">${escapeHTML(new Date(log.created_at * 1000).toLocaleString('zh-CN'))}</span></td>
    <td>${escapeHTML(log.account_name || '已删除账号')}</td>
    <td>${escapeHTML(log.key_name || '默认')}</td>
    <td class="mono">${escapeHTML(log.model)}</td>
    <td><span class="status ${log.status === 200 ? 'ready' : 'expired'}">${log.status}</span></td>
    <td class="mono">${(log.duration_ms / 1000).toFixed(2)}s</td>
    <td class="mono">${log.output_chars}</td>
    <td>${escapeHTML(log.error || '完成')}</td>
  </tr>`).join('');
}

function stopLoginPoll() { clearTimeout(state.loginPollTimer); state.loginPollTimer = null; }

async function pollLoginStatus() {
  if (!state.loginAccountId || !$('#login-dialog').open) return;
  try {
    const res = await api(`/api/accounts/${state.loginAccountId}/login/status`);
    const phaseMap = {
      waiting: '等待在浏览器中打开链接并确认授权…',
      scanned: '已扫描/打开页面，等待点击确认…',
      verifying: '已确认，正在保存令牌并同步积分…',
      succeeded: 'OAuth 授权成功！',
      failed: '授权失败',
      cancelled: '已取消',
    };
    text('#login-phase-label', phaseMap[res.phase] || res.phase);
    if (res.phase === 'succeeded') {
      stopLoginPoll();
      toast('OAuth 授权成功，已同步积分并加入每日签到');
      await refresh();
      return;
    }
    if (res.phase === 'failed' || res.phase === 'cancelled') {
      stopLoginPoll();
      text('#login-error', res.error || '授权未完成');
      await refresh();
      return;
    }
  } catch (err) {
    text('#login-error', err.message);
  }
  state.loginPollTimer = setTimeout(pollLoginStatus, 2000);
}

async function accountAction(action, id, button) {
  if (action === 'open-add') { $('#account-dialog').showModal(); return; }
  const account = state.accounts.find((a) => a.id === id);
  if (!account) return;
  button.disabled = true;
  try {
    if (action === 'login') {
      toast('正在向 GPT-GOD 申请 OAuth 授权链接…');
      const res = await api(`/api/accounts/${id}/login`, { method: 'POST' });
      state.loginAccountId = id;
      text('#login-account-name', account.name);
      text('#login-url-text', res.login_url);
      text('#login-code-pill', `授权码: ${res.display_code}`);
      $('#open-login-link').href = res.login_url;
      text('#login-phase-label', '等待在浏览器中确认授权…');
      text('#login-error', '');
      $('#auto-oauth-email').value = res.email || account.email || '';
      $('#auto-oauth-password').value = res.saved_password || '';
      text('#auto-oauth-pwd-hint', res.has_saved_password ? '（已自动读库填入）' : '（库中无记录，请手动输入）');
      $('#login-dialog').showModal();
      stopLoginPoll();
      state.loginPollTimer = setTimeout(pollLoginStatus, 2000);
    } else if (action === 'checkin') {
      toast(`正在为「${account.name}」执行每日签到…`);
      const res = await api(`/api/accounts/${id}/checkin`, { method: 'POST' });
      const r = res.result || {};
      const earned = Number(r.credits_earned || 0);
      toast(
        r.already_checked_in
          ? `今日已签到，当前积分 ${fmtCredits(r.credits)}`
          : earned > 0
            ? `签到成功 +${earned} 积分，当前 ${fmtCredits(r.credits)}`
            : `${r.message || '今日已签（余额未增加）'}，当前 ${fmtCredits(r.credits)}`
      );
    } else if (action === 'agent-chat') {
      let force = false;
      if (account.agent_chat_done) {
        if (!confirm(`「${account.name}」已完成过 God Agent 首聊 (${account.agent_chat_model || state.agentChatModel})，确认强制再发一次吗？（约消耗 10 积分）`)) return;
        force = true;
      }
      toast(`正在以 God Agent 客户端为「${account.name}」调用 ${state.agentChatModel}…`);
      const res = await api(`/api/accounts/${id}/agent-chat`, {
        method: 'POST',
        body: JSON.stringify({ force }),
      });
      if (res.skipped) {
        toast(`「${account.name}」已完成过 God Agent 首聊，已跳过`);
      } else {
        const r = res.result || {};
        toast(`God Agent 首聊完成 (${r.model || state.agentChatModel}) · ${((r.duration_ms || 0) / 1000).toFixed(2)}s · 余额 ${fmtCredits(res.account?.credits)}`);
      }
    } else if (action === 'refresh-balance') {
      toast(`正在查询「${account.name}」积分余额…`);
      const res = await api(`/api/accounts/${id}/refresh`, { method: 'POST' });
      toast(`当前积分余额：${fmtCredits(res.account?.credits)}`);
    } else if (action === 'edit-apikey') {
      state.editApiKeyAccountId = id;
      text('#apikey-account-name', account.name);
      $('#account-apikey-edit').value = '';
      $('#upstream-keys-list').innerHTML = '';
      text('#apikey-error', '');
      $('#apikey-dialog').showModal();
      return;
    } else if (action === 'test') {
      toast(`正在通过官方 API 测试「${account.name}」…`);
      const res = await api(`/api/accounts/${id}/test`, { method: 'POST' });
      toast(`测试通过 (${res.model}) · ${(res.duration_ms / 1000).toFixed(2)}s`);
    } else if (action === 'regen-device') {
      const res = await api(`/api/accounts/${id}/device/regenerate`, { method: 'POST' });
      toast(`已生成新设备码：${res.device_name} (${res.device_id.slice(0, 8)}…)`);
    } else if (action === 'concurrency') {
      const next = window.prompt(`设置「${account.name}」的最大并发数 (1-32)：`, String(account.max_concurrency || 2));
      if (next === null) return;
      const val = Number.parseInt(next.trim(), 10);
      if (!Number.isInteger(val) || val < 1 || val > 32) { toast('并发数必须是 1 到 32 之间的整数'); return; }
      await api(`/api/accounts/${id}`, { method: 'PATCH', body: JSON.stringify({ max_concurrency: val }) });
      toast(`已将「${account.name}」并发上限设为 ${val}`);
    } else if (action === 'proxy') {
      const next = window.prompt(`设置「${account.name}」的 HTTP/HTTPS 代理（留空改为直连）：`, account.proxy || '');
      if (next === null) return;
      await api(`/api/accounts/${id}`, { method: 'PATCH', body: JSON.stringify({ proxy: next.trim() }) });
      toast(next.trim() ? '代理已更新' : '已切换为直连');
    } else if (action === 'toggle') {
      await api(`/api/accounts/${id}`, { method: 'PATCH', body: JSON.stringify({ enabled: !account.enabled }) });
      toast(account.enabled ? '账号已停用' : '账号已启用');
    } else if (action === 'delete') {
      if (!confirm(`确认删除「${account.name}」？`)) return;
      await api(`/api/accounts/${id}`, { method: 'DELETE' });
      toast('账号已删除');
    }
    await refresh();
  } catch (error) {
    toast(error.message);
  } finally {
    button.disabled = false;
  }
}

async function keyAction(action, id, button) {
  const item = state.keys.find((k) => k.id === id);
  if (!item) return;
  button.disabled = true;
  try {
    if (action === 'copy') {
      const res = await api(`/api/keys/${id}/secret`);
      await copy(res.key);
    } else if (action === 'toggle') {
      await api(`/api/keys/${id}`, { method: 'PATCH', body: JSON.stringify({ enabled: !item.enabled }) });
      toast(item.enabled ? 'Key 已停用' : 'Key 已启用');
      await refresh();
    } else if (action === 'delete') {
      if (!confirm(`确认删除密钥「${item.name}」？`)) return;
      await api(`/api/keys/${id}`, { method: 'DELETE' });
      toast('Key 已删除');
      await refresh();
    }
  } catch (error) {
    toast(error.message);
  } finally {
    button.disabled = false;
  }
}

document.addEventListener('click', (event) => {
  const nav = event.target.closest('[data-page], [data-goto]');
  if (nav) { changePage(nav.dataset.page || nav.dataset.goto); return; }
  const closeId = event.target.closest('[data-close]')?.dataset.close;
  if (closeId) {
    if (closeId === 'login-dialog') stopLoginPoll();
    if (closeId === 'onboard-dialog') { stopBrowserAssistPoll(); stopBatchAssistPoll(); }
    document.getElementById(closeId)?.close();
    return;
  }
  const actBtn = event.target.closest('[data-action]');
  if (actBtn) { accountAction(actBtn.dataset.action, actBtn.dataset.id, actBtn); return; }
  const keyBtn = event.target.closest('[data-key-action]');
  if (keyBtn) { keyAction(keyBtn.dataset.keyAction, keyBtn.dataset.id, keyBtn); return; }
  const pickBtn = event.target.closest('[data-pick-key]');
  if (pickBtn) { $('#account-apikey-edit').value = pickBtn.dataset.pickKey; toast('已填入该官方 API Key，点击保存生效'); return; }
  const rotateBtn = event.target.closest('[data-rotate-key-id]');
  if (rotateBtn && state.editApiKeyAccountId) {
    rotateUpstreamKey(state.editApiKeyAccountId, rotateBtn.dataset.rotateKeyId, rotateBtn);
    return;
  }
  const onboardTab = event.target.closest('[data-onboard-tab]');
  if (onboardTab) {
    const tab = onboardTab.dataset.onboardTab;
    $$('[data-onboard-tab]').forEach((el) => el.classList.toggle('active', el.dataset.onboardTab === tab));
    $('#onboard-tab-concurrent').hidden = tab !== 'concurrent';
    $('#onboard-tab-pool').hidden = tab !== 'pool';
    $('#onboard-tab-batch').hidden = tab !== 'batch';
    text('#onboard-error', '');
    return;
  }
  const slotSkip = event.target.closest('[data-slot-skip]');
  if (slotSkip) {
    api(`/api/email-pool/batch-assist/slots/${slotSkip.dataset.slotSkip}/skip`, { method: 'POST' })
      .then(() => pollBatchAssistStatus())
      .catch((err) => toast(err.message));
    return;
  }
  const slotBl = event.target.closest('[data-slot-blacklist]');
  if (slotBl) {
    api(`/api/email-pool/batch-assist/slots/${slotBl.dataset.slotBlacklist}/blacklist`, { method: 'POST' })
      .then(() => { toast('已拉黑该邮箱并切换下一个'); return pollBatchAssistStatus(); })
      .catch((err) => toast(err.message));
    return;
  }
  const codeTab = event.target.closest('[data-code]');
  if (codeTab) {
    state.code = codeTab.dataset.code;
    $$('[data-code]').forEach((el) => el.classList.toggle('active', el.dataset.code === state.code));
    renderCode();
  }
});

$('#refresh').addEventListener('click', () => refresh());
$('#checkin-all').addEventListener('click', async () => {
  const btn = $('#checkin-all');
  btn.disabled = true;
  try {
    toast('正在批量执行每日签到…');
    const res = await api('/api/accounts/checkin', { method: 'POST' });
    await refresh();
    toast(`签到完成：成功 ${res.checked} · 今日已签跳过 ${res.skipped}${res.errors?.length ? ` · 失败 ${res.errors.length}` : ''}`);
  } catch (err) { toast(err.message); }
  finally { btn.disabled = false; }
});
$('#agent-chat-all').addEventListener('click', async () => {
  const btn = $('#agent-chat-all');
  btn.disabled = true;
  try {
    toast(`正在为已授权未首聊账号补发 God Agent 对话 (${state.agentChatModel})…`);
    const res = await api('/api/accounts/agent-chat', { method: 'POST', body: JSON.stringify({ force: false }) });
    await refresh();
    const errHint = res.errors?.length ? ` · 失败 ${res.errors.length}（${res.errors[0].name}: ${res.errors[0].error}）` : '';
    toast(`Agent 首聊补发完成：成功 ${res.completed} · 已完成跳过 ${res.skipped}${errHint}`);
  } catch (err) { toast(err.message); }
  finally { btn.disabled = false; }
});
$('#refresh-balances').addEventListener('click', async () => {
  const btn = $('#refresh-balances');
  btn.disabled = true;
  try {
    toast('正在批量同步积分余额…');
    const res = await api('/api/accounts/refresh', { method: 'POST' });
    await refresh();
    const errHint = res.errors?.length ? `（${res.errors.length} 个失败：${res.errors[0].name} - ${res.errors[0].error}）` : '';
    toast(`已同步 ${res.refreshed} 个账号积分${errHint}`);
  } catch (err) { toast(err.message); }
  finally { btn.disabled = false; }
});
$('#toggle-auto-checkin').addEventListener('click', async () => {
  try {
    const next = !state.autoCheckinEnabled;
    await api('/api/config', { method: 'PATCH', body: JSON.stringify({ auto_checkin_enabled: next }) });
    toast(next ? '已开启每日自动签到' : '已关闭每日自动签到');
    await refresh();
  } catch (err) { toast(err.message); }
});
$('#toggle-auto-agent-chat').addEventListener('click', async () => {
  try {
    const next = !state.autoAgentChatEnabled;
    await api('/api/config', { method: 'PATCH', body: JSON.stringify({ auto_agent_chat_enabled: next }) });
    toast(next ? `已开启自动 God Agent 首聊 (${state.agentChatModel})` : '已关闭自动 God Agent 首聊');
    await refresh();
  } catch (err) { toast(err.message); }
});
$('#refresh-models')?.addEventListener('click', async () => {
  const btn = $('#refresh-models');
  btn.disabled = true;
  try {
    const res = await api('/api/models/refresh', { method: 'POST' });
    await loadConfig();
    toast(`已同步官方模型目录：${res.count} 个模型`);
  } catch (err) { toast(err.message); }
  finally { btn.disabled = false; }
});
function syncAccountAutoProxyUI() {
  const autoBox = $('#account-auto-proxy');
  const proxyInput = $('#account-proxy');
  const pp = state.proxyPool || { count: 0, free_count: 0, exclusive: true };
  if (pp.count > 0 && pp.free_count > 0) {
    text('#account-auto-proxy-label', `从代理池自动分配（空闲 ${pp.free_count}/${pp.count}）`);
  } else if (pp.count > 0 && !pp.exclusive) {
    text('#account-auto-proxy-label', `从代理池自动分配（共 ${pp.count} · 按最少占用）`);
  } else if (pp.count > 0) {
    text('#account-auto-proxy-label', `从代理池自动分配（暂无空闲 0/${pp.count}）`);
  } else {
    text('#account-auto-proxy-label', '从代理池自动分配（未配置代理池）');
  }
  proxyInput.disabled = autoBox.checked;
  proxyInput.placeholder = autoBox.checked
    ? '保存时将自动从代理池分配空闲节点'
    : 'http://user:pass@host:port';
}

$('#account-auto-proxy').addEventListener('change', () => {
  if ($('#account-auto-proxy').checked) {
    $('#account-proxy').value = '';
  }
  syncAccountAutoProxyUI();
  if (!$('#account-auto-proxy').checked) $('#account-proxy').focus();
});

$('#add-account').addEventListener('click', () => {
  text('#account-error', '');
  $('#account-form').reset();
  const pp = state.proxyPool || { count: 0, free_count: 0, exclusive: true };
  $('#account-auto-proxy').checked = pp.count > 0 && (pp.free_count > 0 || !pp.exclusive);
  syncAccountAutoProxyUI();
  $('#account-dialog').showModal();
});
$('#open-import').addEventListener('click', () => { text('#import-error', ''); $('#import-file').value = ''; $('#import-dialog').showModal(); });
$('#create-key-btn').addEventListener('click', () => { text('#key-error', ''); $('#key-dialog').showModal(); });
$('#account-search').addEventListener('input', () => renderAccounts());
$('#copy-endpoint').addEventListener('click', () => copy(baseURL));
$('#copy-config-url').addEventListener('click', () => copy(baseURL));
$('#copy-login-url').addEventListener('click', () => copy($('#login-url-text').textContent));
$('#copy-key').addEventListener('click', async () => {
  if (!state.keys[0]) return;
  try { const res = await api(`/api/keys/${state.keys[0].id}/secret`); await copy(res.key); }
  catch (e) { toast(e.message); }
});
$('#copy-example').addEventListener('click', () => copy($('#code-example').textContent));
$('#logout').addEventListener('click', () => { sessionStorage.removeItem('gptgodpool-admin'); state.admin = ''; showAuth(); });

$('#export-accounts').addEventListener('click', async () => {
  try {
    const bundle = await api('/api/accounts/export');
    const blob = new Blob([JSON.stringify(bundle, null, 2)], { type: 'application/json' });
    const a = document.createElement('a');
    a.href = URL.createObjectURL(blob);
    a.download = `gptgodpool-accounts-${new Date().toISOString().slice(0, 10)}.json`;
    a.click();
    URL.revokeObjectURL(a.href);
    toast(`已导出 ${bundle.accounts.length} 个账号配置`);
  } catch (error) { toast(error.message); }
});
$('#import-file').addEventListener('change', async (event) => {
  const file = event.target.files?.[0];
  if (file) $('#import-json').value = await file.text();
});
$('#cancel-login-btn').addEventListener('click', async () => {
  stopLoginPoll();
  if (state.loginAccountId) await api(`/api/accounts/${state.loginAccountId}/login/cancel`, { method: 'POST' }).catch(() => {});
  $('#login-dialog').close();
  await refresh();
});

$('#fetch-upstream-keys-btn').addEventListener('click', async () => {
  if (!state.editApiKeyAccountId) return;
  text('#apikey-error', '');
  const btn = $('#fetch-upstream-keys-btn');
  btn.disabled = true;
  try {
    const res = await api(`/api/accounts/${state.editApiKeyAccountId}/apikeys`);
    const list = res.keys || [];
    if (!list.length) {
      $('#upstream-keys-list').innerHTML = '<span class="muted">该账号暂无已创建的官方 API Key，可直接点击上方「＋ 一键新建官方 Key」。</span>';
      return;
    }
    $('#upstream-keys-list').innerHTML = list.map((k) => {
      if (k.key) {
        return `<button type="button" class="model-chip" data-pick-key="${escapeHTML(k.key)}">${escapeHTML(k.name)} (${escapeHTML(k.key.slice(0, 10))}…)</button>`;
      }
      const hint = k.secret_hint || '已隐藏明文';
      return `<button type="button" class="model-chip" data-rotate-key-id="${escapeHTML(k.id)}" title="上游不回显历史密钥明文，点击可轮换生成新明文并自动绑定">${escapeHTML(k.name)} (${escapeHTML(hint)}) · 轮换并绑定</button>`;
    }).join('');
  } catch (err) {
    text('#apikey-error', err.message);
  } finally {
    btn.disabled = false;
  }
});

async function rotateUpstreamKey(accountId, keyId, btn) {
  if (!confirm('确认轮换该官方 API Key？旧密钥将失效，新密钥将自动绑定到当前账号。')) return;
  text('#apikey-error', '');
  btn.disabled = true;
  try {
    const res = await api(`/api/accounts/${accountId}/apikeys/${encodeURIComponent(keyId)}/rotate`, {
      method: 'POST',
      body: JSON.stringify({ bind: true }),
    });
    const fullKey = res.key_item?.key || '';
    $('#account-apikey-edit').value = fullKey;
    $('#apikey-dialog').close();
    toast('已轮换官方 API Key 并自动绑定到该账号');
    await refresh();
  } catch (err) {
    text('#apikey-error', err.message);
  } finally {
    btn.disabled = false;
  }
}

$('#create-upstream-key-btn').addEventListener('click', async () => {
  if (!state.editApiKeyAccountId) return;
  text('#apikey-error', '');
  const btn = $('#create-upstream-key-btn');
  btn.disabled = true;
  try {
    const title = $('#upstream-key-title').value.trim() || 'gptgodpool';
    const res = await api(`/api/accounts/${state.editApiKeyAccountId}/apikeys`, {
      method: 'POST',
      body: JSON.stringify({ title, bind: true }),
    });
    const fullKey = res.key_item?.key || '';
    $('#account-apikey-edit').value = fullKey;
    $('#apikey-dialog').close();
    toast(`已自动新建官方 API Key (${fullKey.slice(0, 10)}…) 并绑定生效`);
    await refresh();
  } catch (err) {
    text('#apikey-error', err.message);
  } finally {
    btn.disabled = false;
  }
});

$('#auto-oauth-form').addEventListener('submit', async (event) => {
  event.preventDefault();
  if (!state.loginAccountId) return;
  text('#login-error', '');
  const btn = $('#auto-oauth-submit');
  btn.disabled = true;
  stopLoginPoll();
  try {
    const res = await api(`/api/accounts/${state.loginAccountId}/auto-oauth`, {
      method: 'POST',
      body: JSON.stringify({
        email: $('#auto-oauth-email').value.trim(),
        password: $('#auto-oauth-password').value,
        auto_create_apikey: $('#auto-oauth-create-key').checked,
      }),
    });
    $('#login-dialog').close();
    toast(res.api_key_created ? '自动 OAuth 成功并已新建绑定官方 API Key' : '自动 OAuth 授权成功');
    await refresh();
  } catch (err) {
    text('#login-error', err.message);
  } finally {
    btn.disabled = false;
  }
});

async function refreshEmailPoolStats() {
  try {
    const [res, pp] = await Promise.all([api('/api/email-pool/status'), api('/api/proxy-pool')]);
    const o = res.outlook || {};
    const cfLabel = res.cloudflare_configured ? 'CF 临时邮箱已配' : 'CF 未配';
    const ppLabel = pp.count ? `代理池：空闲 ${pp.free_count} / 共 ${pp.count}${pp.exclusive ? ' (独占)' : ''}` : '代理池：未配置（直连）';
    text(
      '#onboard-pool-stats',
      `Outlook 池：总计 ${o.total || 0} · 待用 ${o.pending || 0} · 已入库 ${o.registered || 0} · 黑名单 ${o.blacklisted || 0} | ${cfLabel} | ${ppLabel}`
    );
    if (res.register_url) $('#onboard-register-link').href = res.register_url;
  } catch (err) {
    text('#onboard-pool-stats', err.message);
  }
}

function stopBrowserAssistPoll() {
  clearTimeout(state.browserAssistTimer);
  state.browserAssistTimer = null;
}

async function pollBrowserAssistStatus() {
  if (!$('#onboard-dialog').open) { stopBrowserAssistPoll(); return; }
  try {
    const res = await api('/api/email-pool/browser-assist/status');
    const box = $('#onboard-browser-status');
    box.hidden = false;
    box.textContent = `[${res.phase}] ${res.message || ''}`;
    if (res.code) {
      const pill = $('#onboard-code-result');
      pill.textContent = `验证码: ${res.code}`;
      pill.hidden = false;
    }
    const active = ['launching', 'waiting_user', 'code_filled', 'onboarding'].includes(res.phase);
    $('#onboard-cancel-browser').hidden = !active;
    $('#onboard-launch-browser').disabled = active;
    if (res.phase === 'succeeded') {
      stopBrowserAssistPoll();
      toast(`自动填表注册接入成功：${res.account?.email || res.email}`);
      await refresh();
      await refreshEmailPoolStats();
      return;
    }
    if (res.phase === 'failed' || res.phase === 'cancelled' || res.phase === 'idle') {
      stopBrowserAssistPoll();
      if (res.error) text('#onboard-error', res.error);
      return;
    }
  } catch (err) {
    text('#onboard-error', err.message);
  }
  state.browserAssistTimer = setTimeout(pollBrowserAssistStatus, 1500);
}

$('#onboard-launch-browser').addEventListener('click', async () => {
  const email = $('#onboard-email').value.trim();
  const password = $('#onboard-password').value;
  if (!email || !password) {
    text('#onboard-error', '请先点击「提取下一个待用邮箱」或填写邮箱与密码');
    return;
  }
  text('#onboard-error', '');
  const btn = $('#onboard-launch-browser');
  btn.disabled = true;
  try {
    await api('/api/email-pool/browser-assist/start', {
      method: 'POST',
      body: JSON.stringify({
        email,
        password,
        provider: $('#onboard-provider').value,
        token: state.onboardToken || '',
        use_proxy_pool: $('#onboard-use-proxy-pool').checked,
        auto_create_apikey: $('#onboard-create-key').checked,
        auto_checkin: $('#onboard-auto-checkin').checked,
      }),
    });
    $('#onboard-cancel-browser').hidden = false;
    $('#onboard-browser-status').hidden = false;
    text('#onboard-browser-status', '正在启动可见浏览器并自动填表…');
    stopBrowserAssistPoll();
    state.browserAssistTimer = setTimeout(pollBrowserAssistStatus, 1000);
  } catch (err) {
    btn.disabled = false;
    text('#onboard-error', err.message);
  }
});

$('#onboard-cancel-browser').addEventListener('click', async () => {
  stopBrowserAssistPoll();
  await api('/api/email-pool/browser-assist/cancel', { method: 'POST' }).catch(() => {});
  $('#onboard-cancel-browser').hidden = true;
  $('#onboard-launch-browser').disabled = false;
  text('#onboard-browser-status', '已取消浏览器自动填表会话');
});

function stopBatchAssistPoll() {
  clearTimeout(state.batchAssistTimer);
  state.batchAssistTimer = null;
}

function renderBatchAssist(res) {
  const running = Boolean(res.running);
  $('#batch-assist-start').disabled = running;
  $('#batch-assist-stop').hidden = !running;
  const prog = $('#batch-assist-progress');
  if (res.target_count > 0) {
    prog.hidden = false;
    prog.textContent = `进度 ${res.succeeded || 0} / ${res.target_count} · 失败 ${res.failed || 0} · 跳过 ${res.skipped || 0}`;
  }
  const summary = $('#batch-assist-summary');
  if (res.message) {
    summary.hidden = false;
    summary.textContent = `[${res.phase}] ${res.message}`;
  }
  const phaseLabel = {
    idle: '等待中',
    launching: '启动浏览器',
    waiting_captcha: '等你过图形码',
    code_filled: '已填验证码',
    submitting: '自动提交中',
    onboarding: 'OAuth+建Key',
    succeeded: '已完成',
    skipped: '已跳过',
    failed: '失败',
    done: '已结束',
  };
  const slots = res.slots || [];
  const wrap = $('#batch-assist-slots');
  if (!slots.length) {
    state.batchAssistSlotsKey = '';
    wrap.innerHTML = '';
    return;
  }
  const renderKey = JSON.stringify({ running, slots });
  if (renderKey === state.batchAssistSlotsKey) {
    return;
  }
  const prevList = wrap.querySelector('.slot-list');
  const prevScrollTop = prevList ? prevList.scrollTop : 0;
  state.batchAssistSlotsKey = renderKey;
  wrap.innerHTML = `<div class="slot-list">${slots.map((s) => {
    const badgeCls = s.phase === 'succeeded' || s.phase === 'done' ? 'ready' : s.phase === 'failed' ? 'expired' : 'cooldown';
    const canAct = running && Boolean(s.email) && !['done', 'idle', 'onboarding'].includes(s.phase);
    const pxTag = s.proxy ? `<span class="pill mono" title="${escapeHTML(s.proxy_label || s.proxy)}">${escapeHTML(s.proxy)}${s.proxy_label ? ' · ' + escapeHTML(s.proxy_label) : ''}</span>` : '';
    const codeTag = s.code ? `<span class="pill mono">验证码 ${escapeHTML(s.code)}</span>` : '';
    return `<div class="slot-card">
      <div class="slot-head">
        <div class="slot-id">
          <span class="pill mono">#${s.slot_id}</span>
          <span class="mono slot-email">${escapeHTML(s.email || '—')}</span>
          <span class="status ${badgeCls}">${escapeHTML(phaseLabel[s.phase] || s.phase)}</span>
        </div>
        <div class="slot-actions">
          <button type="button" class="button compact" data-slot-skip="${s.slot_id}" ${canAct ? '' : 'disabled'}>跳过</button>
          <button type="button" class="button compact danger" data-slot-blacklist="${s.slot_id}" ${canAct ? '' : 'disabled'}>拉黑并换下一个</button>
        </div>
      </div>
      ${pxTag || codeTag ? `<div class="slot-meta">${pxTag}${codeTag}</div>` : ''}
      ${s.message ? `<div class="slot-msg">${escapeHTML(s.message)}</div>` : ''}
    </div>`;
  }).join('')}</div>`;
  const nextList = wrap.querySelector('.slot-list');
  if (nextList && prevScrollTop > 0) {
    nextList.scrollTop = prevScrollTop;
  }
}

async function pollBatchAssistStatus() {
  if (!$('#onboard-dialog').open) { stopBatchAssistPoll(); return; }
  try {
    const res = await api('/api/email-pool/batch-assist/status');
    renderBatchAssist(res);
    if ((res.succeeded || 0) > state.batchAssistLastSucceeded) {
      state.batchAssistLastSucceeded = res.succeeded || 0;
      await refresh();
      await refreshEmailPoolStats();
    }
    if (res.running) {
      state.batchAssistTimer = setTimeout(pollBatchAssistStatus, 1200);
    } else {
      stopBatchAssistPoll();
      if (['completed', 'exhausted'].includes(res.phase)) {
        await refresh();
        await refreshEmailPoolStats();
      }
    }
  } catch (err) {
    text('#onboard-error', err.message);
    state.batchAssistTimer = setTimeout(pollBatchAssistStatus, 2500);
  }
}

$('#batch-assist-start').addEventListener('click', async () => {
  text('#onboard-error', '');
  const targetCount = Number.parseInt($('#batch-assist-target').value, 10) || 1;
  const concurrency = Number.parseInt($('#batch-assist-concurrency').value, 10) || 1;
  state.batchAssistLastSucceeded = 0;
  try {
    const res = await api('/api/email-pool/batch-assist/start', {
      method: 'POST',
      body: JSON.stringify({
        target_count: Math.max(1, Math.min(100, targetCount)),
        concurrency: Math.max(1, Math.min(6, concurrency)),
        provider: $('#batch-assist-provider').value,
        use_proxy_pool: $('#batch-assist-use-proxy-pool').checked,
        auto_submit: $('#batch-assist-auto-submit').checked,
        auto_create_apikey: $('#batch-assist-create-key').checked,
        auto_checkin: $('#batch-assist-checkin').checked,
      }),
    });
    renderBatchAssist(res);
    toast(`已启动 ${res.concurrency} 个并发浏览器窗口，目标 ${res.target_count} 个账号`);
    stopBatchAssistPoll();
    state.batchAssistTimer = setTimeout(pollBatchAssistStatus, 1000);
  } catch (err) {
    text('#onboard-error', err.message);
  }
});

$('#batch-assist-stop').addEventListener('click', async () => {
  stopBatchAssistPoll();
  try {
    const res = await api('/api/email-pool/batch-assist/stop', { method: 'POST' });
    renderBatchAssist(res);
    toast('已停止并发注册队列并关闭临时浏览器窗口');
    await refresh();
    await refreshEmailPoolStats();
  } catch (err) {
    text('#onboard-error', err.message);
  }
});

function renderProxyPool(data) {
  $('#pp-scheme').value = data.default_scheme || 'http';
  $('#pp-host').value = data.default_host || '127.0.0.1';
  $('#pp-exclusive').checked = data.exclusive !== false;
  $('#pp-raw').value = data.raw_text || '';
  text('#pp-stats', `共 ${data.count || 0} · 已绑 ${data.bound_count || 0} · 空闲 ${data.free_count || 0}`);
  const entries = data.entries || [];
  if (!entries.length) {
    $('#pp-entries-wrap').innerHTML = '<p class="muted">当前代理池为空，注册新号将走直连或全局 GPTGODPOOL_PROXY。</p>';
    return;
  }
  $('#pp-entries-wrap').innerHTML = `<div class="table-wrap"><table><thead><tr><th>代理地址</th><th>备注</th><th>绑定状态</th></tr></thead><tbody>${entries.map((e) => `<tr>
    <td class="mono">${escapeHTML(e.masked_url)}</td>
    <td>${escapeHTML(e.label || '—')}</td>
    <td><span class="status ${e.available ? 'ready' : 'cooldown'}">${e.available ? '空闲' : escapeHTML(e.bound_accounts.join(', '))}</span></td>
  </tr>`).join('')}</tbody></table></div>`;
}

$('#open-proxy-pool').addEventListener('click', async () => {
  text('#pp-error', '');
  $('#proxy-pool-dialog').showModal();
  try {
    const data = await api('/api/proxy-pool');
    renderProxyPool(data);
  } catch (err) {
    text('#pp-error', err.message);
  }
});

$('#proxy-pool-form').addEventListener('submit', async (event) => {
  event.preventDefault();
  text('#pp-error', '');
  try {
    const data = await api('/api/proxy-pool', {
      method: 'PUT',
      body: JSON.stringify({
        raw_text: $('#pp-raw').value,
        default_scheme: $('#pp-scheme').value,
        default_host: $('#pp-host').value.trim() || '127.0.0.1',
        exclusive: $('#pp-exclusive').checked,
      }),
    });
    renderProxyPool(data);
    toast(`代理池已保存：共 ${data.count} 个节点（空闲 ${data.free_count}）`);
    await refresh();
  } catch (err) {
    text('#pp-error', err.message);
  }
});

async function runProxyPoolAssign(forceReassign) {
  text('#pp-error', '');
  if (forceReassign && !confirm('确认清空全部账号现有代理，并按代理池重新 1:1 分配？')) return;
  try {
    const res = await api('/api/proxy-pool/assign', {
      method: 'POST',
      body: JSON.stringify({ force_reassign: forceReassign }),
    });
    if (res.summary) renderProxyPool(res.summary);
    await refresh();
    toast(`分配完成：已绑定 ${res.assigned} 个账号${res.skipped ? ` · 保留已有 ${res.skipped}` : ''}${res.exhausted ? ` · 空闲节点不足跳过 ${res.exhausted}` : ''}`);
  } catch (err) {
    text('#pp-error', err.message);
  }
}

$('#pp-assign-unbound').addEventListener('click', () => runProxyPoolAssign(false));
$('#pp-reassign-all').addEventListener('click', () => runProxyPoolAssign(true));

$('#open-onboard').addEventListener('click', () => {
  text('#onboard-error', '');
  $('#onboard-code-result').hidden = true;
  $('#onboard-batch-output').hidden = true;
  $('#onboard-browser-status').hidden = true;
  $('#onboard-cancel-browser').hidden = true;
  $('#onboard-launch-browser').disabled = false;
  $('#onboard-dialog').showModal();
  refreshEmailPoolStats();
  pollBatchAssistStatus();
});

$('#copy-onboard-email').addEventListener('click', () => copy($('#onboard-email').value));
$('#copy-onboard-password').addEventListener('click', () => copy($('#onboard-password').value));

$('#onboard-pick-next').addEventListener('click', async () => {
  text('#onboard-error', '');
  const btn = $('#onboard-pick-next');
  btn.disabled = true;
  try {
    const provider = $('#onboard-provider').value;
    const res = await api('/api/email-pool/next', {
      method: 'POST',
      body: JSON.stringify({ provider, generate_password: true }),
    });
    $('#onboard-email').value = res.email || '';
    $('#onboard-password').value = res.password || '';
    state.onboardToken = res.token || '';
    state.onboardRequestedAt = res.requested_at || Date.now() / 1000;
    $('#onboard-code-result').hidden = true;
    await copy(res.email || '');
    toast(`已提取待用邮箱并复制：${res.email}`);
    await refreshEmailPoolStats();
  } catch (err) {
    text('#onboard-error', err.message);
  } finally {
    btn.disabled = false;
  }
});

$('#onboard-blacklist').addEventListener('click', async () => {
  const email = $('#onboard-email').value.trim();
  if (!email) { toast('请先提取或输入邮箱'); return; }
  if (!confirm(`确认将 ${email} 加入邮箱池黑名单？`)) return;
  try {
    await api('/api/email-pool/blacklist', {
      method: 'POST',
      body: JSON.stringify({ email, reason: 'manual_ui_blacklist' }),
    });
    $('#onboard-email').value = '';
    $('#onboard-password').value = '';
    toast(`已拉黑邮箱：${email}`);
    await refreshEmailPoolStats();
  } catch (err) {
    text('#onboard-error', err.message);
  }
});

$('#onboard-poll-code').addEventListener('click', async () => {
  const email = $('#onboard-email').value.trim();
  if (!email) { text('#onboard-error', '请先提取或填入邮箱地址'); return; }
  text('#onboard-error', '');
  const btn = $('#onboard-poll-code');
  btn.disabled = true;
  toast('正在轮询邮箱等待 4 位验证码（最多 90 秒）…');
  try {
    const res = await api('/api/email-pool/poll-code', {
      method: 'POST',
      body: JSON.stringify({
        email,
        provider: $('#onboard-provider').value,
        token: state.onboardToken || '',
        timeout: 90,
        interval: 3,
        min_timestamp: state.onboardRequestedAt || 0,
      }),
    });
    const pill = $('#onboard-code-result');
    pill.textContent = `验证码: ${res.code}`;
    pill.hidden = false;
    await copy(res.code);
    toast(`已收到验证码 ${res.code} 并复制到剪贴板`);
  } catch (err) {
    text('#onboard-error', err.message);
  } finally {
    btn.disabled = false;
  }
});

$('#onboard-run-single').addEventListener('click', async () => {
  const email = $('#onboard-email').value.trim();
  const password = $('#onboard-password').value;
  if (!email || !password) { text('#onboard-error', '请先填写邮箱与密码'); return; }
  text('#onboard-error', '');
  const btn = $('#onboard-run-single');
  btn.disabled = true;
  try {
    const res = await api('/api/accounts/auto-onboard', {
      method: 'POST',
      body: JSON.stringify({
        email,
        password,
        auto_create_apikey: $('#onboard-create-key').checked,
        auto_checkin: $('#onboard-auto-checkin').checked,
      }),
    });
    toast(
      `接入成功：${res.account?.email || email} · ${res.api_key_created ? '已自动创建官方 Key' : 'OAuth 完成'} · 积分 ${fmtCredits(res.account?.credits)}`
    );
    await refresh();
    await refreshEmailPoolStats();
  } catch (err) {
    text('#onboard-error', err.message);
  } finally {
    btn.disabled = false;
  }
});

$('#onboard-run-batch').addEventListener('click', async () => {
  text('#onboard-error', '');
  const raw = $('#onboard-batch-input').value;
  const items = [];
  for (const line of raw.split(/\r?\n/)) {
    const t = line.trim();
    if (!t || t.startsWith('#')) continue;
    let email = '';
    let password = '';
    if (t.includes('----')) {
      const idx = t.indexOf('----');
      email = t.slice(0, idx).trim();
      password = t.slice(idx + 4).trim();
    } else if (t.includes(':')) {
      const idx = t.indexOf(':');
      email = t.slice(0, idx).trim();
      password = t.slice(idx + 1).trim();
    }
    if (email.includes('@') && password) {
      items.push({
        email,
        password,
        auto_create_apikey: $('#onboard-batch-create-key').checked,
        auto_checkin: $('#onboard-batch-checkin').checked,
      });
    }
  }
  if (!items.length) {
    text('#onboard-error', '未解析到有效的 email----password 或 email:password 行');
    return;
  }
  const btn = $('#onboard-run-batch');
  btn.disabled = true;
  const out = $('#onboard-batch-output');
  out.hidden = false;
  out.textContent = `正在批量接入 ${items.length} 个账号…`;
  try {
    const res = await api('/api/accounts/auto-onboard/batch', {
      method: 'POST',
      body: JSON.stringify({ items }),
    });
    out.textContent = (res.results || [])
      .map((r) => (r.status === 'success'
        ? `[OK] ${r.email} | key_created=${r.api_key_created} | credits=${r.credits ?? '-'}`
        : `[FAIL] ${r.email} | ${r.error}`))
      .join('\n');
    toast(`批量完成：成功 ${res.succeeded} · 失败 ${res.failed}`);
    await refresh();
    await refreshEmailPoolStats();
  } catch (err) {
    text('#onboard-error', err.message);
  } finally {
    btn.disabled = false;
  }
});

$('#apikey-form').addEventListener('submit', async (event) => {
  event.preventDefault();
  if (!state.editApiKeyAccountId) return;
  text('#apikey-error', '');
  try {
    await api(`/api/accounts/${state.editApiKeyAccountId}`, {
      method: 'PATCH',
      body: JSON.stringify({ api_key: $('#account-apikey-edit').value.trim() }),
    });
    $('#apikey-dialog').close();
    toast('官方 API Key 已保存');
    await refresh();
  } catch (err) { text('#apikey-error', err.message); }
});

$('#batch-concurrency').addEventListener('click', async () => {
  if (!state.accounts.length) { toast('账号池为空'); return; }
  const next = window.prompt('为全部账号批量设置单号最大并发数 (1-32)：', String(state.accounts[0]?.max_concurrency || 2));
  if (next === null) return;
  const val = Number.parseInt(next.trim(), 10);
  if (!Number.isInteger(val) || val < 1 || val > 32) { toast('并发数必须是 1 到 32 之间的整数'); return; }
  for (const acct of state.accounts) {
    await api(`/api/accounts/${acct.id}`, { method: 'PATCH', body: JSON.stringify({ max_concurrency: val }) });
  }
  await refresh();
  toast(`已将 ${state.accounts.length} 个账号并发上限设为 ${val}`);
});

$('#batch-proxy').addEventListener('click', async () => {
  if (!state.accounts.length) { toast('账号池为空'); return; }
  const next = window.prompt('为全部账号批量设置 HTTP/HTTPS 代理（留空清除代理）：', state.accounts[0]?.proxy || '');
  if (next === null) return;
  const proxy = next.trim();
  for (const acct of state.accounts) {
    await api(`/api/accounts/${acct.id}`, { method: 'PATCH', body: JSON.stringify({ proxy }) });
  }
  await refresh();
  toast(proxy ? `已为 ${state.accounts.length} 个账号设置代理` : `已清除 ${state.accounts.length} 个账号的代理`);
});

$('#auth-form').addEventListener('submit', async (event) => {
  event.preventDefault();
  text('#auth-error', '');
  state.admin = $('#admin-key').value.trim();
  try {
    await loadConfig();
    sessionStorage.setItem('gptgodpool-admin', state.admin);
    $('#auth-dialog').close();
    await refresh();
  } catch (error) {
    state.admin = '';
    text('#auth-error', error.message);
  }
});

$('#account-form').addEventListener('submit', async (event) => {
  event.preventDefault();
  text('#account-error', '');
  const autoAssignProxy = $('#account-auto-proxy').checked;
  try {
    const created = await api('/api/accounts', {
      method: 'POST',
      body: JSON.stringify({
        name: $('#account-name').value.trim(),
        api_key: $('#account-apikey').value.trim(),
        proxy: autoAssignProxy ? '' : $('#account-proxy').value.trim(),
        auto_assign_proxy: autoAssignProxy,
        weight: Number($('#account-weight').value),
        max_concurrency: Number($('#account-concurrency').value),
      }),
    });
    $('#account-dialog').close();
    $('#account-form').reset();
    const proxyHint = created?.proxy ? ` · 已绑定代理 ${created.proxy}` : '';
    toast(`账号已创建（已自动分配独立设备码${proxyHint}）`);
    await refresh();
  } catch (error) { text('#account-error', error.message); }
});

$('#import-form').addEventListener('submit', async (event) => {
  event.preventDefault();
  text('#import-error', '');
  try {
    let parsed = JSON.parse($('#import-json').value);
    if (Array.isArray(parsed)) parsed = { accounts: parsed };
    const res = await api('/api/accounts/import', { method: 'POST', body: JSON.stringify(parsed) });
    $('#import-dialog').close();
    $('#import-form').reset();
    toast(`成功导入 ${res.imported || 0} 个账号`);
    await refresh();
  } catch (error) { text('#import-error', error.message); }
});

$('#key-form').addEventListener('submit', async (event) => {
  event.preventDefault();
  text('#key-error', '');
  try {
    const res = await api('/api/keys', { method: 'POST', body: JSON.stringify({ name: $('#key-name').value.trim() }) });
    $('#key-dialog').close();
    $('#key-form').reset();
    await copy(res.key);
    toast(`已创建密钥「${res.name}」并复制到剪贴板`);
    await refresh();
  } catch (error) { text('#key-error', error.message); }
});

$('#playground-form').addEventListener('submit', async (event) => {
  event.preventDefault();
  if (!state.config || !state.keys[0]) return;
  const output = $('#playground-output');
  const sendBtn = $('#playground-send');
  output.hidden = false;
  output.textContent = '';
  sendBtn.disabled = true;
  text('#playground-status', '正在调度官方 API 账号池…');
  try {
    const keyRes = await api(`/api/keys/${state.keys[0].id}/secret`);
    const stream = $('#playground-stream').value === 'true';
    const resp = await fetch('/v1/chat/completions', {
      method: 'POST',
      headers: { Authorization: 'Bearer ' + keyRes.key, 'Content-Type': 'application/json' },
      body: JSON.stringify({
        model: $('#playground-model').value,
        messages: [{ role: 'user', content: $('#playground-input').value }],
        stream,
      }),
    });
    if (!stream) {
      const data = await resp.json();
      if (!resp.ok) throw Error(data.error?.message || '请求失败');
      output.textContent = data.choices?.[0]?.message?.content || '';
      text('#playground-status', '完成');
      await refresh();
      return;
    }
    if (!resp.ok) {
      const data = await resp.json();
      throw Error(data.error?.message || '请求失败');
    }
    const reader = resp.body.getReader();
    const decoder = new TextDecoder();
    let buf = '';
    while (true) {
      const { value, done } = await reader.read();
      if (done) break;
      buf += decoder.decode(value, { stream: true });
      const parts = buf.split('\n\n');
      buf = parts.pop() || '';
      for (const part of parts) {
        for (const line of part.split('\n')) {
          if (!line.startsWith('data: ')) continue;
          const payload = line.slice(6);
          if (payload === '[DONE]') continue;
          const json = JSON.parse(payload);
          if (json.error) throw Error(json.error.message);
          const delta = json.choices?.[0]?.delta?.content;
          if (delta) output.textContent += delta;
        }
      }
    }
    text('#playground-status', '流式完成');
    await refresh();
  } catch (error) {
    text('#playground-status', error.message);
  } finally {
    sendBtn.disabled = false;
  }
});

(async () => {
  if (!state.admin) { showAuth(); return; }
  try {
    await loadConfig();
    await refresh();
  } catch { showAuth(); }
})();
