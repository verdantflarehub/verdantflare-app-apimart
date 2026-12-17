const { appSDK: sdk, dashboardHost: bridge } = window.$wujie?.props || {};
if (Boolean(window.$wujie)) {
  document.documentElement.dataset.wujie = '1';
}

const $ = s => document.querySelector(s);
const $$ = s => Array.from(document.querySelectorAll(s));
const esc = v => String(v ?? '').replace(/[&<>"']/g, c => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c]));
const money = (v, unit) => v == null ? '未知' : `${esc(v)} ${esc(unit || '单位未知')}`;

const authLabels = { pending_verification: '待验证', active: '已验证', invalid: '授权失效', unavailable: '检查暂不可用' };
const states = {
  acceptance_unknown: '受理待确认',
  queued: '已提交',
  in_queue: '排队中',
  in_progress: '生成中',
  running: '生成中',
  completed: '已完成',
  failed: '失败',
  rejected: '未受理',
  canceled: '已取消',
};
const reasons = {
  image_safety: '安全审查拒答',
  upstream_failed: '上游执行失败',
  no_image_returned: '未返回图像',
  upstream_timeout: '生成轮询超时',
  upstream_transport_error: '上游网络异常',
  upstream_http_error: '上游请求拒绝',
  proxy_unavailable: '代理不可用',
  invalid_image_response: '图像解码失败',
};

const ACTIVE_STATES = new Set(['acceptance_unknown', 'queued', 'in_queue', 'in_progress', 'running']);
const FAILED_STATES = new Set(['failed', 'rejected', 'canceled']);
const SPEED_COSTS = { relax: '$0.041', fast: '$0.056', turbo: '$0.112' };
const SPEED_LABELS = { relax: 'Relax', fast: 'Fast', turbo: 'Turbo' };
const THUMB_CONCURRENCY = 6;

let activePage = 'works'; // 'works' | 'studio' | 'manage'
let manageSub = 'accounts'; // 'accounts' | 'ledger'
let proxyItems = [], proxyLoadError = false;
let accounts = [], editor = null;

// Ledger (渠道管理 -> 调用结算日志) state
let search = '', filter = 'all', offset = 0, total = 0, logs = null;
let accountFilter = '', fromDate = '', toDate = '', media = '';

// Works & Studio workbench state
let worksItems = [];
let worksSearchText = '', worksModel = 'all', worksMode = 'all', worksStateTab = 'all';
let cleanCandidates = [], cleanupSnapshot = [], cleanupBusy = false, worksCleanNoticeText = '';
let studioMode = 'generate'; // 'generate' | 'edit'
let selectedModel = 'midjourney-v9';
let selectedAccountId = '';
let selectedRatio = '16:9';
let selectedSpeed = 'fast';
let rawOn = true;
let hdOn = true;
let thinkingOn = false;
let defaultProjectId = '';
let projectIdTouched = false;
let studioRefs = []; // Array of { artifact_id?, input_id?, source_call_id?, output_idx?, data_url?, thumb }
let activeWorkId = null;
let stageView = 'quad'; // 'quad' | 'single'
let selectedCellIdx = 0; // 0..3
let studioHydratedOnce = false;
let submittingStudio = false;
let imageMcpSsotReady = true;
let uploadingRef = false;
let pollTimer = null;
const mediaCache = new Map();
const thumbCache = new Map();
const thumbInFlight = new Set();
const thumbFailed = new Set();
const thumbQueue = [];
let activeThumbWorkers = 0;
let mediaLoadToken = 0;

let disposed = false, visible = true, busy = false, composing = false, deleting = null, operation = null;
let controller, timer, searchTimer, worksSearchTimer, generation = 0, returnFocus = null, readFailures = 0;
const subscriptions = [], events = new AbortController(), views = new Map();

const blank = () => ({
  name: '', url: 'https://api.apimart.ai', proxy: 'none', status: 'active', default: true,
  concurrentLimit: 4, tier: '', note: '', observed: '', gateway: null, gatewayUnit: 'USD',
  remainCredits: null, usedBalance: null, gatewayObserved: '',
});
const backoffNote = () => '';
const TICKS = [1, 4, 10, 15, 20];
const clampConcurrency = v => {
  const n = Math.round(Number(v));
  return Number.isFinite(n) ? Math.min(20, Math.max(1, n)) : 4;
};
const tickStyle = v => `left: calc(8px + (100% - 16px) * ${((v - 1) / 19).toFixed(6)});`;

function concurrencyScale(cur, accountId) {
  const curVal = clampConcurrency(cur);
  return `<div class="concurrency-scale" aria-hidden="true">${TICKS.map(t => `<span class="concurrency-tick${curVal === t ? ' active' : ''}" ${accountId ? `data-tick-account="${esc(accountId)}"` : 'data-form-tick="1"'} data-tick-val="${t}" style="${tickStyle(t)}">${t}</span>`).join('')}</div>`;
}

function concurrencyControl(cur, accountId) {
  const v = clampConcurrency(cur);
  return accountId
    ? `<div class="concurrency-control" data-overview-concurrency="${esc(accountId)}"><div class="concurrency-track-col"><input type="range" class="concurrency-slider" min="1" max="20" step="1" value="${v}" data-concurrency-range="${esc(accountId)}" aria-label="同时出图数滑块（1 到 20）">${concurrencyScale(v, accountId)}</div><span class="concurrency-num-wrap"><input type="number" class="concurrency-num-input" min="1" max="20" step="1" value="${v}" data-concurrency-number="${esc(accountId)}" aria-label="同时出图数数值（1 到 20）"><span>张</span></span></div>`
    : `<div class="concurrency-control" data-form-concurrency="1"><div class="concurrency-track-col"><input type="range" class="concurrency-slider" min="1" max="20" step="1" value="${v}" data-form-concurrency-range aria-label="同时出图数滑块（1 到 20）">${concurrencyScale(v, '')}</div><span class="concurrency-num-wrap"><input type="number" name="concurrent_limit" class="concurrency-num-input" min="1" max="20" step="1" value="${v}" data-form-concurrency-number aria-label="同时出图数数值（1 到 20）"><span>张</span></span></div>`;
}

function localTime(value) {
  if (!value) return '';
  const d = new Date(value);
  return new Date(d.getTime() - d.getTimezoneOffset() * 60000).toISOString().slice(0, 16);
}

function accountView(a) {
  const r = a.registration || {}, g = a.gateway_observation;
  return {
    ...a,
    id: a.account_id,
    url: a.api_url,
    proxy: a.proxy.mode === 'direct' ? 'none' : a.proxy.proxy_id,
    proxyRevision: a.proxy.revision,
    concurrentLimit: clampConcurrency(r.concurrent_limit ?? 4),
    tier: r.membership_tier || '',
    observed: localTime(r.observed_at),
    note: r.note || '',
    gateway: g?.remaining ?? g?.balance ?? null,
    gatewayUnit: g?.unit || 'USD',
    remainCredits: g?.remain_credits ?? null,
    usedBalance: g?.used_balance ?? null,
    gatewayObserved: localTime(g?.observed_at),
    auth: authLabels[a.authorization_state] || '待检查',
  };
}

function proxyLabel(a) {
  if (a.proxy === 'none') return '不使用';
  const p = proxyItems.find(p => p.proxy_id === a.proxy);
  if (!p) return proxyLoadError ? '代理信息暂不可用' : '代理已不可用';
  return p.name + (p.revision !== a.proxyRevision ? '（配置已变更）' : p.status !== 'active' || (p.expires_at && Date.parse(p.expires_at) <= Date.now()) ? '（暂不可用）' : '');
}

function proxyValue(a) { return a.proxy === 'none' ? 'none' : `${a.proxy}:${a.proxyRevision}`; }

function selectedProxy(value) {
  if (value === 'none') return { mode: 'direct' };
  const [proxy_id, raw, ...extra] = String(value || '').split(':');
  const revision = Number(raw);
  if (extra.length || !/^[0-9a-f-]{36}$/.test(proxy_id) || !Number.isSafeInteger(revision) || revision < 1) {
    throw new Error('proxy_unavailable');
  }
  return { mode: 'proxy', proxy_id, revision };
}

function proxyOptions(a) {
  const selected = proxyValue(a);
  let found = selected === 'none';
  const options = proxyItems.map(p => {
    const value = `${p.proxy_id}:${p.revision}`, chosen = value === selected;
    const expired = p.expires_at && Date.parse(p.expires_at) <= Date.now();
    const unavailable = p.status !== 'active' || expired;
    found ||= chosen;
    return `<option value="${esc(value)}" ${chosen ? 'selected' : ''} ${unavailable && !chosen ? 'disabled' : ''}>${esc(p.name)}${unavailable ? '（暂不可用）' : ''}</option>`;
  }).join('');
  return `<option value="none" ${selected === 'none' ? 'selected' : ''}>不使用</option>` + options + (found ? '' : `<option value="${esc(selected)}" selected>当前代理（暂不可用）</option>`);
}

function resize() {
  const appEl = $('#app');
  if (!appEl || !bridge?.resize) return;
  const rawH = Math.ceil(appEl.getBoundingClientRect().height);
  const h = activePage === 'studio'
    ? Math.min(Math.max(480, window.innerHeight - 56), rawH)
    : rawH;
  bridge.resize(h);
}

const MANAGE_ACTION_ERROR_CODES = new Set([
  'account_required',
  'account_disabled',
  'authorization_not_verified',
  'proxy_unavailable',
  'quota_exhausted',
  'budget_exceeded',
  'daily_limit_reached',
]);

function notice(text) {
  if (disposed) return;
  const el = $('#message');
  if (!el) return;
  el.textContent = text;
  el.hidden = !text;
  resize();
}

function showSubmitFeedback(message, code = '', isError = true) {
  const el = $('#submitFeedback');
  if (!el) return;
  if (!message) {
    el.hidden = true;
    el.innerHTML = '';
    el.classList.remove('is-error');
    resize();
    return;
  }
  el.hidden = false;
  el.classList.toggle('is-error', Boolean(isError));
  const actionHtml = MANAGE_ACTION_ERROR_CODES.has(code)
    ? `<button type="button" class="submit-feedback-action" data-page="manage">前往渠道管理处理 →</button>`
    : '';
  el.innerHTML = `<div class="submit-feedback-head">
    <span>${esc(message)}</span>
    <button type="button" class="submit-feedback-close" data-close-feedback="1" aria-label="关闭提示">×</button>
  </div>${actionHtml}`;
  resize();
}

async function call(method, path, body, signal) {
  const r = await sdk.app.request({ method, path, ...(body === undefined ? {} : { body }) }, { signal });
  if (r.status < 200 || r.status >= 300) {
    const e = new Error(r.data?.code?.toLowerCase() || r.data?.error || 'request_failed');
    e.status = r.status;
    throw e;
  }
  return r.data;
}

function errorText(e) {
  const map = {
    revision_conflict: '资料已被更新，请重新读取后编辑。',
    proxy_unavailable: '所选代理暂不可用，请核对代理状态后重试。',
    invalid_account_request: '请检查连接配置及登记格式。',
    idempotency_conflict: '提交内容冲突，请刷新后重试。',
    account_required: '尚未配置可用默认账号，请先在「渠道管理」中新建并验证账号。',
    account_disabled: '所选计费账号已停用，请启用账号或切换其他账号。',
    authorization_not_verified: '计费账号尚未完成鉴权验证，请在「渠道管理」点击刷新余额与鉴权。',
    capability_not_supported: '当前模型不支持该操作模式（Midjourney v9 仅支持创建图像）。',
    unsupported_parameter: '包含当前模型不支持的参数组合，请检查高级参数或提示词后缀。',
    invalid_references: '参考图数量或格式不符合要求（编辑图像需提供 1～4 张参考图）。',
    invalid_prompt: '请输入有效的提示词（1～16000 字）。',
    invalid_image: '上传的图像格式无效，仅支持 PNG / JPEG / WebP。',
    quota_exhausted: '预算上限低于单次生成预估费用，请调高预算或切换速度档位。',
    budget_exceeded: '已超出账号设定的累计预算上限。',
    daily_limit_reached: '已达到账号设定的今日调用次数上限。',
    request_too_large: '上传图片体积过大，请使用较小尺寸图片重试。',
    invalid_cleanup_request: '清理请求参数无效，请刷新作品列表后重试。',
  };
  return map[e?.message] || '操作结果未确认，请重新读取核对；未自动重复提交。';
}

function shortModel(modelId) {
  return String(modelId || 'midjourney-v8.2').replace(/^midjourney-/, '');
}

function workAction(item) {
  return (item?.action === 'edit' || item?.operation === 'edit' || item?.operation === 'image.edit')
    ? 'edit'
    : 'generate';
}

function workCostLabel(item) {
  if (item?.settlement?.amount != null) return `$${item.settlement.amount}`;
  if (item?.settlement_amount != null) return `$${item.settlement_amount}`;
  if (item?.estimated_cost != null) return `$${item.estimated_cost}`;
  if (item?.budget?.amount != null) return `$${item.budget.amount}`;
  const sp = String(item?.params?.speed || 'fast').toLowerCase();
  return SPEED_COSTS[sp] || '$0.056';
}

function currentProjectId() {
  return ($('#projectIdInput')?.value || '').trim() || defaultProjectId || '';
}

function syncProjectIdFromData(data) {
  const inferred = String(
    data?.default_project_id || worksItems.find(w => w?.project_id)?.project_id || ''
  ).trim();
  if (!inferred) return;
  defaultProjectId = inferred;
  const inp = $('#projectIdInput');
  if (inp && (!projectIdTouched || !inp.value.trim())) {
    inp.value = inferred;
  }
}

function workThumbKey(w) {
  return String(w?.artifact_id || w?.call_id || w?.task_id || '').trim();
}

function getWorkThumb(w) {
  if (!w) return '';
  if (w.thumb_data_url) return w.thumb_data_url;
  const aid = String(w.artifact_id || '').trim();
  if (aid && thumbCache.has(aid)) return thumbCache.get(aid);
  const cid = String(w.call_id || w.task_id || '').trim();
  if (cid && thumbCache.has(cid)) return thumbCache.get(cid);
  return '';
}

function applyCachedThumbs(items) {
  for (const w of items || []) {
    const cached = getWorkThumb(w);
    if (cached && !w.thumb_data_url) w.thumb_data_url = cached;
  }
}

function patchDomThumbnail(keys, dataUrl) {
  for (const key of keys) {
    if (!key) continue;
    for (const cardThumb of $$('.card-thumb[data-thumb-key]')) {
      if (cardThumb.dataset.thumbKey === key) {
        const ph = cardThumb.querySelector('.thumb-placeholder');
        if (ph) {
          const img = document.createElement('img');
          img.src = dataUrl;
          img.alt = cardThumb.dataset.thumbAlt || key;
          img.loading = 'lazy';
          ph.replaceWith(img);
        }
      }
    }
    for (const filmEl of $$('.film-thumb[data-thumb-key]')) {
      if (filmEl.dataset.thumbKey === key && !filmEl.querySelector('img')) {
        const img = document.createElement('img');
        img.src = dataUrl;
        img.alt = key;
        filmEl.innerHTML = '';
        filmEl.append(img);
      }
    }
    for (const histEl of $$('.hist-pick[data-thumb-key]')) {
      if (histEl.dataset.thumbKey === key && !histEl.querySelector('img')) {
        const img = document.createElement('img');
        img.src = dataUrl;
        img.alt = key;
        histEl.innerHTML = '';
        histEl.append(img);
      }
    }
    for (const refEl of $$('.ref-tile[data-ref-thumb-key]')) {
      if (refEl.dataset.refThumbKey === key && !refEl.querySelector('img')) {
        const ph = refEl.querySelector('.thumb-placeholder');
        const img = document.createElement('img');
        img.src = dataUrl;
        img.alt = refEl.dataset.refAlt || key;
        if (ph) ph.replaceWith(img);
        else refEl.prepend(img);
      }
    }
  }
}

function pumpThumbQueue() {
  if (disposed) return;
  while (activeThumbWorkers < THUMB_CONCURRENCY && thumbQueue.length > 0) {
    const job = thumbQueue.shift();
    if (!job || thumbInFlight.has(job.key)) continue;
    if (thumbCache.has(job.key)) continue;
    thumbInFlight.add(job.key);
    activeThumbWorkers++;
    (async () => {
      try {
        const payload = {
          kind: 'output',
          thumb: true,
          ...(job.call_id ? { call_id: job.call_id } : {}),
          ...(job.artifact_id ? { artifact_id: job.artifact_id } : {}),
        };
        const res = await call('POST', '/calls/media', payload);
        if (disposed || !res?.data_url) return;
        const keys = Array.from(new Set([job.key, job.artifact_id, job.call_id, res.artifact_id].filter(Boolean)));
        for (const k of keys) thumbCache.set(k, res.data_url);
        for (const w of worksItems) {
          if ((job.artifact_id && w.artifact_id === job.artifact_id) || (job.call_id && w.call_id === job.call_id)) {
            w.thumb_data_url = res.data_url;
          }
        }
        for (const r of studioRefs) {
          if (!r.thumb && ((r.artifact_id && keys.includes(r.artifact_id)) || (r.source_call_id && keys.includes(r.source_call_id)))) {
            r.thumb = res.data_url;
          }
        }
        patchDomThumbnail(keys, res.data_url);
        if (activePage === 'studio' && activeWorkId && keys.includes(activeWorkId)) {
          const curW = worksItems.find(x => x.call_id === activeWorkId);
          const isSingle = Number(curW?.output_count || 1) <= 1 || stageView === 'single';
          const imgEl = $('#singleStageImg');
          const phEl = $('#stagePlaceholder');
          if (isSingle && imgEl && imgEl.hidden && !mediaCache.has(stageMediaKey(activeWorkId, selectedCellIdx, false))) {
            if (phEl) phEl.hidden = true;
            imgEl.src = res.data_url;
            imgEl.hidden = false;
          }
        }
      } catch {
        thumbFailed.add(job.key);
      } finally {
        thumbInFlight.delete(job.key);
        activeThumbWorkers = Math.max(0, activeThumbWorkers - 1);
        pumpThumbQueue();
      }
    })();
  }
}

function enqueueThumbLoads(items) {
  for (const w of items || []) {
    if (!w || w.state !== 'completed' || getWorkThumb(w)) continue;
    const key = workThumbKey(w);
    if (!key || thumbInFlight.has(key) || thumbFailed.has(key)) continue;
    if (!thumbQueue.some(q => q.key === key)) {
      thumbQueue.push({
        key,
        artifact_id: String(w.artifact_id || '').trim(),
        call_id: String(w.call_id || w.task_id || '').trim(),
      });
    }
  }
  pumpThumbQueue();
}

function enqueueArtifactThumb(artifactId) {
  const aid = String(artifactId || '').trim();
  if (!aid || thumbCache.has(aid) || thumbInFlight.has(aid) || thumbFailed.has(aid)) return;
  if (!thumbQueue.some(q => q.key === aid)) {
    thumbQueue.push({ key: aid, artifact_id: aid, call_id: '' });
  }
  pumpThumbQueue();
}

function stageMediaKey(callId, idx = 0, thumb = false) {
  return `${callId}:${idx}:${thumb ? 1 : 0}`;
}

function makeWorkRef(w, outputIdx = 0) {
  const cachedThumb = mediaCache.get(stageMediaKey(w.call_id, outputIdx, true))?.data_url
    || mediaCache.get(stageMediaKey(w.call_id, outputIdx, false))?.data_url
    || (outputIdx === 0 ? (getWorkThumb(w) || mediaCache.get(w.call_id)?.data_url || '') : '');
  if (outputIdx > 0) {
    return { source_call_id: w.call_id, output_idx: outputIdx, thumb: cachedThumb };
  }
  const aid = String(w.artifact_id || '').trim();
  const ref = aid
    ? { artifact_id: aid, source_call_id: w.call_id, thumb: cachedThumb }
    : { source_call_id: w.call_id, thumb: cachedThumb };
  if (!cachedThumb) enqueueThumbLoads([w]);
  return ref;
}

function formatWorkTime(iso) {
  if (!iso) return '';
  const d = new Date(iso);
  if (Number.isNaN(d.getTime())) return '';
  const nowDate = new Date();
  const hhmm = d.toLocaleTimeString('zh-CN', { hour: '2-digit', minute: '2-digit', hour12: false });
  if (d.toDateString() === nowDate.toDateString()) return `今天 ${hhmm}`;
  const mm = String(d.getMonth() + 1).padStart(2, '0');
  const dd = String(d.getDate()).padStart(2, '0');
  return `${mm}-${dd} ${hhmm}`;
}

function updateHeaderUI() {
  $('#pageWorks').hidden = activePage !== 'works';
  $('#pageStudio').hidden = activePage !== 'studio';
  $('#pageManage').hidden = activePage !== 'manage';

  $$('.page-tab').forEach(btn => {
    const on = btn.dataset.page === activePage;
    btn.classList.toggle('active', on);
    btn.setAttribute('aria-selected', on ? 'true' : 'false');
  });

  const bc = $('#appBreadcrumb');
  if (bc) {
    if (activePage === 'manage' && editor) {
      bc.innerHTML = `<a href="#/apps/apimart/manage" data-route="/manage">APIMart</a><span aria-hidden="true">/</span><a href="#/apps/apimart/manage" data-route="/manage">渠道管理</a><span aria-hidden="true">/</span><span aria-current="page">${editor === 'new' ? '新建连接' : '编辑账号'}</span>`;
    } else {
      const label = activePage === 'works' ? '我的作品' : activePage === 'studio' ? '创建与编辑' : '渠道管理';
      bc.innerHTML = `<span>APIMart</span><span aria-hidden="true">/</span><span aria-current="page">${label}</span>`;
    }
  }

  const doneCount = worksItems.filter(w => w.state === 'completed').length;
  const badge = $('#worksCountBadge');
  if (badge) badge.textContent = String(doneCount);

  if (activePage === 'manage') {
    const subHeader = $('#manageSubHeader');
    if (subHeader) subHeader.hidden = Boolean(editor);
    $$('#manageSubTabs .sub-tab').forEach(b => b.classList.toggle('active', b.dataset.msub === manageSub));
    const newBtn = $('#manageNewAccountBtn');
    if (newBtn) newBtn.hidden = manageSub !== 'accounts';
  }
  resize();
}

/* ==================== PAGE 1: 我的作品 ==================== */
function setWorksCleanNotice(text) {
  worksCleanNoticeText = text || '';
  const el = $('#worksCleanNotice');
  if (el) {
    el.textContent = worksCleanNoticeText;
    el.hidden = !worksCleanNoticeText;
  }
}

function isRunningWork(w) {
  return ACTIVE_STATES.has(w.state) && w.cleanup_kind !== 'review';
}

function filteredWorks() {
  const q = worksSearchText.trim().toLowerCase();
  return worksItems.filter(w => {
    if (w.gallery_hidden) return false;
    if (worksModel !== 'all' && w.model_id !== worksModel) return false;
    if (worksMode !== 'all' && workAction(w) !== worksMode) return false;
    if (worksStateTab === 'completed' && w.state !== 'completed') return false;
    if (worksStateTab === 'active' && !isRunningWork(w)) return false;
    if (worksStateTab === 'review' && w.cleanup_kind !== 'review') return false;
    if (worksStateTab === 'failed' && !FAILED_STATES.has(w.state)) return false;
    if (q) {
      const hay = `${w.task_id || ''} ${w.call_id || ''} ${w.prompt || ''} ${w.model_id || ''}`.toLowerCase();
      if (!hay.includes(q)) return false;
    }
    return true;
  });
}

function cleanupSelection() {
  const dlg = $('#cleanup-dialog');
  if (!dlg) return [];
  const checkedKinds = new Set(
    Array.from(dlg.querySelectorAll('input[type="checkbox"]:checked')).map(c => c.value)
  );
  return cleanupSnapshot.filter(item => checkedKinds.has(item.kind));
}

function syncCleanupDialogUI() {
  const confirmBtn = $('#cleanupConfirmBtn');
  if (!confirmBtn) return;
  const n = cleanupSelection().length;
  confirmBtn.disabled = n === 0 || cleanupBusy;
  confirmBtn.textContent = cleanupBusy ? '正在核对…' : `确认清理（${n}）`;
}

function openCleanupDialog() {
  const dlg = $('#cleanup-dialog');
  if (!dlg || !cleanCandidates.length || cleanupBusy) return;
  cleanupSnapshot = cleanCandidates.slice(0, 200).map(w => ({
    call_id: w.call_id,
    task_id: w.task_id,
    kind: w.cleanup_kind,
  }));
  const reviewCount = cleanupSnapshot.filter(t => t.kind === 'review').length;
  const failedCount = cleanupSnapshot.filter(t => t.kind === 'failed').length;
  if ($('#cleanupReviewCount')) $('#cleanupReviewCount').textContent = `${reviewCount} 项`;
  if ($('#cleanupFailedCount')) $('#cleanupFailedCount').textContent = `${failedCount} 项`;
  dlg.querySelectorAll('input[type="checkbox"]').forEach(c => {
    const count = c.value === 'review' ? reviewCount : failedCount;
    c.disabled = count === 0;
    c.checked = count > 0;
  });
  syncCleanupDialogUI();
  dlg.showModal();
}

async function applyWorksCleanup() {
  const dlg = $('#cleanup-dialog');
  const items = cleanupSelection();
  if (!dlg || !items.length || cleanupBusy || disposed) return;
  cleanupBusy = true;
  if ($('#cleanupCancelBtn')) $('#cleanupCancelBtn').disabled = true;
  dlg.querySelectorAll('input[type="checkbox"]').forEach(c => { c.disabled = true; });
  if ($('#worksCleanOpenBtn')) $('#worksCleanOpenBtn').disabled = true;
  syncCleanupDialogUI();
  let message = '清理结果未确认，请刷新后核对。';
  try {
    const res = await call('POST', '/calls/cleanup', { items });
    if (res && Number.isInteger(res.removed)) {
      message = `已找回 ${res.recovered} 张图片，移出 ${res.removed} 条记录，保留 ${res.kept} 条记录。`;
      await load();
      if (readFailures > 0) message += ' 列表更新失败，请刷新。';
    }
  } catch {
    // A lost response can follow a successful conditional write.
  } finally {
    cleanupBusy = false;
    if ($('#cleanupCancelBtn')) $('#cleanupCancelBtn').disabled = false;
    if (dlg.open) dlg.close();
    setWorksCleanNotice(message);
    renderWorks();
  }
}

function renderWorks() {
  const visibleWorks = worksItems.filter(w => !w.gallery_hidden);
  const countAll = visibleWorks.length;
  const countDone = visibleWorks.filter(w => w.state === 'completed').length;
  const countActive = visibleWorks.filter(isRunningWork).length;
  const countReview = visibleWorks.filter(w => w.cleanup_kind === 'review').length;
  const countFailed = visibleWorks.filter(w => FAILED_STATES.has(w.state)).length;

  if ($('#wCountAll')) $('#wCountAll').textContent = String(countAll);
  if ($('#wCountDone')) $('#wCountDone').textContent = String(countDone);
  if ($('#wCountActive')) $('#wCountActive').textContent = String(countActive);
  if ($('#wCountReview')) $('#wCountReview').textContent = String(countReview);
  if ($('#wCountFailed')) $('#wCountFailed').textContent = String(countFailed);
  if ($('#worksCountBadge')) $('#worksCountBadge').textContent = String(countDone);

  $$('#worksStatusChips .status-chip').forEach(chip => {
    chip.classList.toggle('active', chip.dataset.wstate === worksStateTab);
  });

  const cleanNoticeEl = $('#worksCleanNotice');
  if (cleanNoticeEl) {
    cleanNoticeEl.textContent = worksCleanNoticeText;
    cleanNoticeEl.hidden = !worksCleanNoticeText;
  }

  const grid = $('#worksGrid');
  if (!grid) return;
  const list = filteredWorks();
  cleanCandidates = list.filter(w => w.cleanup_kind === 'review' || w.cleanup_kind === 'failed');
  if ($('#worksCleanOpenBtn')) {
    $('#worksCleanOpenBtn').disabled = cleanCandidates.length === 0 || cleanupBusy;
  }

  if (!list.length) {
    grid.innerHTML = `<div class="empty" style="grid-column:1/-1">
      <h2>${visibleWorks.length ? '没有匹配筛选条件的作品' : '暂无 APIMart 渠道作品'}</h2>
      <p>${visibleWorks.length ? '请调整模型、模式或状态筛选条件后重试。' : '通过 Image MCP 或本工作台「创建与编辑」提交的生成成片将自动汇聚于此。'}</p>
      <button type="button" class="btn primary" data-goto-studio>+ 前往创建与编辑</button>
    </div>`;
    resize();
    return;
  }

  grid.innerHTML = list.map(w => {
    const ratio = w.params?.aspect_ratio || '1:1';
    const srcLabel = w.source === 'studio_ui' ? 'UI 创作' : 'Image MCP';
    const cost = workCostLabel(w);
    const isDone = w.state === 'completed';
    const isReview = w.cleanup_kind === 'review';
    const isActive = isRunningWork(w);
    const statusClass = isDone ? '' : FAILED_STATES.has(w.state) ? 'danger' : 'warn';
    const statusLabelText = isReview ? '待核对' : (states[w.state] || w.state);
    const errReason = reasons[w.reason_code] || (typeof w.error === 'object' && w.error ? w.error.message : '') || statusLabelText;

    let thumbInner = '';
    const thumbUrl = getWorkThumb(w);
    const tKey = workThumbKey(w);
    if (thumbUrl) {
      thumbInner = `<img src="${esc(thumbUrl)}" alt="${esc(w.prompt || w.task_id)}" loading="lazy">`;
    } else if (isDone && tKey && !thumbFailed.has(tKey)) {
      thumbInner = `<div class="thumb-placeholder"><span class="spinner"></span><span>加载缩略图…</span></div>`;
    } else if (isActive) {
      thumbInner = `<div class="thumb-placeholder"><span class="spinner"></span><span>${esc(states[w.state] || '生成中')}…</span></div>`;
    } else if (isReview) {
      thumbInner = `<div class="thumb-placeholder"><span>等待核对结果</span></div>`;
    } else {
      thumbInner = `<div class="thumb-placeholder"><span>${esc(errReason)}</span></div>`;
    }

    return `<article class="gallery-card" data-work-open="${esc(w.call_id)}">
      <div class="card-thumb" data-thumb-key="${esc(tKey)}" data-thumb-alt="${esc(w.prompt || w.task_id)}">
        ${thumbInner}
        <span class="pill-overlay pill-status ${statusClass}">${esc(statusLabelText)}</span>
        <span class="pill-overlay pill-model num">${esc(shortModel(w.model_id))} · ${esc(ratio)}</span>
        <span class="pill-overlay pill-cost num">${esc(cost)} · ${esc(srcLabel)}</span>
        ${isDone ? `<button type="button" class="card-hover-edit" data-work-edit="${esc(w.call_id)}">✎ 编辑此图</button>` : ''}
      </div>
      <div class="card-body">
        <div class="card-prompt">${esc(w.prompt || '（历史调用未记录提示词）')}</div>
        <div class="card-foot num"><span>${esc(w.task_id)}</span><span>${esc(formatWorkTime(w.created_at))}</span></div>
      </div>
    </article>`;
  }).join('');
  enqueueThumbLoads(list);
  resize();
}

/* ==================== PAGE 2: 创建与编辑 ==================== */
function renderAccountSelector() {
  const sel = $('#accountSelect');
  if (!sel) return;
  const activeAccounts = accounts.filter(a => a.status === 'active');
  if (!activeAccounts.length) {
    sel.innerHTML = `<option value="">默认启用账号</option>`;
    selectedAccountId = '';
    return;
  }
  const def = activeAccounts.find(a => a.default) || activeAccounts[0];
  if (!selectedAccountId || !activeAccounts.some(a => a.id === selectedAccountId)) {
    selectedAccountId = def.id;
  }
  sel.innerHTML = activeAccounts.map(a =>
    `<option value="${esc(a.id)}" ${a.id === selectedAccountId ? 'selected' : ''}>${esc(a.name)}${a.default ? '（默认）' : ''}</option>`
  ).join('');
}


// Private styles use Studio's session-bound SDK. No credentials or generated tasks here.
function mountStyleLibrary({ read, write, sync, fields, project, apiMart, active, hydrate }) {
  const el = id => document.getElementById(id);
  const dialog = el("stylesDialog");
  const editor = el("styleEditor");
  const kind = el("styleKind");
  const intent = el("editKind");
  const iw = el("imageWeight");
  const message = text => { el("styleMessage").textContent = text; };
  const guard = fn => async event => {
    try { await fn(event); } catch (error) { message(error.message || "读取失败，请重试"); }
  };
  const request = async (action, body) => {
    const result = await sdk.app.request({ method:"POST", path:"/image/styles/" + action, body });
    if (result.status !== 200 || !result.data) {
      const code = result.data?.code;
      if (code === "version_conflict") throw Error("已有更新，请刷新列表后重新编辑 · v" + result.data.current_version);
      if (code === "style_library_write_disabled") throw Error("风格库当前只读");
      throw Error(code || "风格库暂不可用");
    }
    return result.data;
  };
  let previous, editing, cursor, revision = 0, styles = [], seed = null, assets = [], saving = false;
  const values = () => Object.fromEntries(Object.entries(fields).map(([k,id]) => [k, el(id).value]));
  const setValues = data => {
    for (const [k,id] of Object.entries(fields)) if (k in data) el(id).value = data[k] ?? "";
  };
  const original = () => read().studioMode === "edit" && intent.value === "edit";
  const asset = r => ({ artifact_id:r.artifact_id || r.artifactId, source_project_id:r.source_project_id || project() });
  const controlled = r => {
    const ref = asset(r);
    if (!ref.source_project_id || !ref.artifact_id || r.unavailable) throw Error("请先替换缺失图片或上传到项目");
    return ref;
  };
  const recipe = () => {
    const d = read(), v = values();
    return { model:d.selectedModel, ar:d.selectedRatio, speed:d.selectedSpeed, raw:d.rawOn,
      hd:d.hdOn, thinking:d.thinkingOn && !original() && d.selectedModel === "midjourney-v9",
      images:d.studioMode === "edit" ? d.studioRefs.slice(original() ? 1 : 0).map(controlled) : [],
      styles:d.studioMode === "edit" ? styles.map(r => ({...controlled(r),weight:r.weight})) : [],
      profile:v.profile || null, sref:v.sref || null, negative_prompt:v.negative_prompt,
      iw:d.studioMode === "edit" && iw.value !== "" ? Number(iw.value) : null, sw:Number(v.sw || 100),
      stylize:Number(v.stylize || 100), chaos:Number(v.chaos || 0), weird:Number(v.weird || 0), seed };
  };
  function apply(item) {
    const d = read();
    const before = snapshot();
    const savedEdit = drafts.edit;
    if (item.kind === "profile" || item.kind === "sref") setValues({[item.kind]:item.code});
    if (item.kind === "image") {
      if (item.unavailable) throw Error("风格图已失权，请重新选择");
      if (styles.some(r => r.artifact_id === item.artifact_id)) throw Error("已添加这张风格图");
      if (styles.length >= 4) throw Error("风格图已满 4 张");
      if (d.studioMode !== "edit") intent.value = "generate";
      styles.push({...controlled(item),weight:50});
      write({...d,studioMode:"edit"});
    }
    if (item.kind === "combo") {
      const c = item.combo;
      const base = original() ? d.studioRefs.slice(0,1) : [];
      if (original() && !base.length && c.images.length) throw Error("请先选择底图，或切到参考生成");
      if (base.length + c.images.length > 4) throw Error("保留底图后最多 4 张，请调整组合");
      if (d.studioMode !== "edit" && (c.images.length || c.styles.length)) intent.value = "generate";
      const refs = c.images.map(r => ({...r,artifactId:r.artifact_id,preview:thumb(r.artifact_id),thumb:thumb(r.artifact_id)}));
      write({selectedModel:c.model,selectedRatio:c.ar,selectedSpeed:c.speed,rawOn:c.raw,hdOn:c.hd,
        thinkingOn:c.thinking,studioMode:refs.length || c.styles.length ? "edit" : d.studioMode,
        studioRefs:base.concat(refs)});
      setValues(c);
      styles = c.styles.map(r => ({...r}));
      seed = c.seed;
      iw.value = c.iw ?? "";
    }
    if (d.studioMode !== read().studioMode) {
      drafts[d.studioMode] = before;
      before.savedEdit = savedEdit;
    }
    previous = before;
    dialog.close();
    sync();
  }
  function thumb(id) {
    return /^art-[a-f0-9]{16}$/.test(id) ? "/apps/image/artifacts/" + id + "/thumbnail" : "";
  }
  function button(parent, label, action) {
    const b = document.createElement("button");
    b.type = "button";
    b.textContent = label;
    b.onclick = guard(action);
    parent.append(b);
    return b;
  }
  function render() {
    const d = read(), edit = original(), isEdit = d.studioMode === "edit";
    const v9 = d.selectedModel === "midjourney-v9";
    document.querySelectorAll(".vf-models button").forEach(b => b.setAttribute("aria-pressed",String(b.dataset.model === d.selectedModel)));
    el("editIntent").hidden = !isEdit;
    el("styleUndo").hidden = !previous;
    iw.max = d.selectedModel === "midjourney-niji-8" ? "2" : "3";
    iw.hidden = !apiMart && !iw.value;
    const missing = d.studioRefs.some(r => r.unavailable) || styles.some(r => r.unavailable);
    el("routeHint").textContent = [
      edit && v9 ? "V9 → V8.2 Edit · Thinking 已关闭" : apiMart && v9 ? "APIMart V9 待验证，暂不可提交" : "",
      isEdit && missing ? "缺少参考图，请移除或替换" : "",
      isEdit && styles.length ? "风格参考 · 逐图权重提交，效果待上游验证" : ""
    ].filter(Boolean).join(" · ");
    const slots = el("styleSlots");
    slots.replaceChildren();
    if (isEdit) styles.forEach((r,i) => {
      const row = document.createElement("div");
      row.className = "vf-row";
      row.textContent = r.unavailable ? "缺失风格图" : "风格图 " + (i+1);
      if (r.artifact_id) {
        const img = document.createElement("img");
        img.onerror = () => img.replaceWith("无预览"); img.src = thumb(r.artifact_id);
        img.width = img.height = 36;
        row.append(img);
      }
      const range = document.createElement("input"), label = document.createElement("span");
      range.type = "range"; range.min = "1"; range.max = "100"; range.value = r.weight;
      range.setAttribute("aria-label","相对权重");
      range.oninput = () => { r.weight = Number(range.value); label.textContent = r.weight + "%"; };
      range.oninput();
      row.append(range,label);
      button(row,"移除",() => { styles.splice(i,1); sync(); });
      slots.append(row);
    });
    return v9 && !edit;
  }
  function route() {
    const d = read(), isEdit = d.studioMode === "edit", edit = original();
    const model = edit && d.selectedModel === "midjourney-v9" ? "midjourney-v8.2" : d.selectedModel;
    const params = {};
    if (seed != null) params.seed = seed;
    if (/--(?:v|niji|iw)\b/i.test(el("promptInput").value)) throw Error("请使用面板设置版本与 IW");
    if (isEdit) {
      if (d.studioRefs.some(r => r.unavailable || (r.source_project_id && r.source_project_id !== project())))
        throw Error("请移除缺失图片或切回来源项目");
      if (styles.length) {
        params.style_references = styles.map(r => {
          const ref = controlled(r);
          if (ref.source_project_id !== project()) throw Error("请切回风格图来源项目");
          return {artifact_id:ref.artifact_id, weight:r.weight};
        });
        params.sw = Number(values().sw || 100);
      }
      if (iw.value !== "" || iw.validity.badInput) {
        if (!apiMart || !iw.checkValidity() || d.studioRefs.length <= Number(edit)) throw Error("当前渠道或图片参考不支持此 IW");
        params.iw = Number(iw.value);
      }
    }
    if (apiMart && model === "midjourney-v9") throw Error("APIMart V9 待验证，请手动选择其他模型");
    return {model, action:edit ? "edit" : "generate", params};
  }

  function edit(item) {
    editing = item;
    editor.reset();
    editor.hidden = false;
    kind.value = item?.kind || el("styleFilter").value || "profile";
    kind.disabled = !!item;
    el("styleName").value = item?.name || "";
    el("styleTags").value = item?.tags.join(", ") || "";
    el("styleNotes").value = item?.notes || "";
    assets = [...read().studioRefs,...styles].filter(r => !r.unavailable && asset(r).artifact_id);
    el("styleImage").replaceChildren(new Option("选择已上传图片",""));
    el("styleCover").replaceChildren(new Option(item ? "保留封面" : "默认封面",""),new Option("清空封面","clear"));
    assets.forEach((r,i) => {
      for (const id of ["styleImage","styleCover"]) el(id).add(new Option("图 " + (i+1) + " · " + asset(r).artifact_id,i));
    });
    kind.onchange();
    message("");
  }
  kind.onchange = () => {
    el("styleCode").hidden = !["profile","sref"].includes(kind.value);
    el("styleCode").disabled = !!editing;
    el("styleCode").value = editing?.code || values()[kind.value] || "";
    el("styleImage").hidden = !!editing || kind.value !== "image";
    el("replaceRecipe").hidden = !editing || kind.value !== "combo";
  };
  let pending;
  async function save(item, data) {
    if (saving) return;
    const payload = item ? {id:item.id,expected_version:item.version,patch:data} : {item:data};
    const key = JSON.stringify(payload);
    if (pending?.key !== key) pending = {key,operation_id:crypto.randomUUID()};
    saving = true;
    try {
      const result = await request(item ? "update" : "create",{...payload,operation_id:pending.operation_id});
      pending = null;
      editor.hidden = true;
      await list();
      if (result.created === false) message("该代码已收藏，原条目未修改");
    } finally { saving = false; }
  }
  editor.onsubmit = guard(async event => {
    event.preventDefault();
    const data = {name:el("styleName").value.trim(),notes:el("styleNotes").value,
      tags:el("styleTags").value.split(/[,，]/).map(t => t.trim()).filter(Boolean)};
    const cover = el("styleCover").value;
    if (cover) {
      const ref = cover === "clear" ? null : controlled(assets[cover]);
      data.cover_artifact_id = ref?.artifact_id ?? null;
      data.cover_source_project_id = ref?.source_project_id ?? null;
    }
    if (!editing) {
      data.kind = kind.value;
      if (data.kind === "image") {
        const r = assets[el("styleImage").value];
        if (!r) throw Error("请先在编辑图像中上传，再选择图片");
        Object.assign(data,controlled(r));
      } else if (data.kind !== "combo") data.code = el("styleCode").value.trim();
    }
    if (kind.value === "combo" && (!editing || el("recipeCheck").checked)) data.combo = recipe();
    await save(editing,data);
  });
  async function list(more=false) {
    const seq = ++revision, cards = el("styleCards");
    message("正在读取…");
    const result = await request("list",{kind:el("styleFilter").value || null, q:el("styleQuery").value,
      starred:el("styleStars").checked || null,cursor:more ? cursor : null});
    if (seq !== revision) return;
    cursor = result.next_cursor;
    el("styleMore").hidden = !cursor;
    if (!more) cards.replaceChildren();
    for (const item of result.items) {
      const card = document.createElement("article");
      const title = document.createElement("strong"), desc = document.createElement("small");
      title.textContent = item.name;
      desc.textContent = [item.kind,item.code,...item.tags,item.notes].filter(Boolean).join(" · ");
      const cover = thumb(item.cover_artifact_id || item.artifact_id);
      if (item.cover_unavailable || item.unavailable) card.append("图片不可用 · ");
      else if (cover) {
        const img = document.createElement("img");
        img.onerror = () => img.replaceWith("封面暂不可用 · "); img.src = cover; img.alt = "风格封面"; card.append(img);
      }
      card.append(title,desc);
      const row = document.createElement("div");
      row.className = "vf-row";
      button(row,"应用",async () => apply(await request("get",{id:item.id})));
      button(row,"编辑",() => edit(item));
      button(row,item.starred ? "★" : "☆",() => save(item,{starred:!item.starred})).setAttribute("aria-label","切换收藏");
      card.append(row);
      cards.append(card);
    }
    message(cards.childElementCount ? "" : "暂无匹配风格");
  }
  el("styleOpen").onclick = guard(async () => {
    editor.hidden = true;
    dialog.showModal();
    await list();
  });
  el("styleNew").onclick = () => edit(null);
  el("styleExit").onclick = () => dialog.close();
  el("styleCancel").onclick = () => { editor.hidden = true; };
  el("styleMore").onclick = guard(() => list(true));
  for (const id of ["styleFilter","styleStars","styleQuery"]) el(id).oninput = guard(() => list());
  function snapshot() {
    return structuredClone({d:read(), values:values(), styles, seed, iw:iw.value, intent:intent.value,
      prompt:el("promptInput").value, project:el("projectIdInput")?.value});
  }
  function resume(draft) {
    write(draft.d);
    setValues(draft.values);
    styles = draft.styles;
    seed = draft.seed;
    iw.value = draft.iw;
    intent.value = draft.intent;
    el("promptInput").value = draft.prompt;
    if (el("projectIdInput")) el("projectIdInput").value = draft.project || "";
  }
  const drafts = {};
  function switchMode(target) {
    const current = read();
    if (target === current.studioMode) return;
    drafts[current.studioMode] = snapshot();
    if (drafts[target]) resume(drafts[target]);
    else {
      write({...current,studioMode:target,selectedModel:"midjourney-v9",studioRefs:[],thinkingOn:false});
      styles = [];
      seed = null;
      iw.value = "";
      intent.value = "generate";
    }
    previous = null;
  }
  function remember() {
    previous = snapshot();
    drafts[previous.d.studioMode] = previous;
  }
  const historyActions = document.createElement("div");
  historyActions.className = "vf-row";
  document.querySelector(".stage-topbar").append(historyActions);
  function reuse(label, fn) {
    button(historyActions,label,() => {
      const work = active();
      if (!work) return;
      remember();
      fn(work);
      sync();
    }).className = "btn";
  }
  reuse("使用提示词", work => { el("promptInput").value = work.prompt || ""; });
  function historyStyles(work) {
    return (work.params?.style_references || []).map(r => ({...r,
      source_project_id:r.source_project_id || work.project_id || work.call?.project_id || "",
      unavailable:!r.artifact_id || !(r.source_project_id || work.project_id || work.call?.project_id)}));
  }
  reuse("使用风格", work => {
    const p = work.params || {};
    setValues({sref:Array.isArray(p.sref) ? p.sref.join(" ") : p.sref,sw:p.sw ?? "",profile:p.personalize});
    styles = historyStyles(work);
    if (styles.length && read().studioMode !== "edit") {
      intent.value = "generate";
      write({...read(),studioMode:"edit"});
    }
  });
  reuse("复用全部", work => hydrate(work));
  function stageChanged() { historyActions.hidden = !active(); }
  stageChanged();
  el("styleUndo").onclick = () => {
    if ("savedEdit" in previous) drafts.edit = previous.savedEdit;
    resume(previous);
    previous = null;
    sync();
  };
  document.querySelectorAll(".vf-models button").forEach(b => {
    b.onclick = () => { write({...read(),selectedModel:b.dataset.model}); sync(); };
  });
  intent.onchange = sync;
  if (sdk?.app?.request) request("list",{limit:1}).then(() => { el("styleOpen").hidden = false; }).catch(() => {});
  return { render, original, route, remember, switchMode, stageChanged, restore(edit,p={},work={}) {
    intent.value = edit ? "edit" : "generate";
    styles = historyStyles({...work,params:p});
    iw.value = p.iw ?? "";
    seed = p.seed ?? null;
  }};
}

const library = mountStyleLibrary({
  active: () => worksItems.find(w => w.call_id === activeWorkId), hydrate: hydrateWorkToStudio,
  read: () => ({studioMode,selectedModel,selectedRatio,selectedSpeed,rawOn,thinkingOn,studioRefs,hdOn}),
  write: d => { ( {studioMode,selectedModel,selectedRatio,selectedSpeed,rawOn,thinkingOn,studioRefs,hdOn} = d ); },
  project: currentProjectId,
  fields: {profile:"paramPersonalize",sref:"paramSref",sw:"paramSw",negative_prompt:"paramNo",stylize:"paramStylize",chaos:"paramChaos",weird:"paramWeird"},
  sync: syncStudioUI, apiMart:true
});
function syncStudioUI() {
  const isEdit = studioMode === 'edit';
  $('#modeCreateBtn')?.classList.toggle('active', !isEdit);
  $('#modeEditBtn')?.classList.toggle('active', isEdit);

  renderAccountSelector();
  document.getElementById("modelSelect").value = selectedModel;
  const isV9 = library.render();
  const pillThinking = $('#pillThinking');
  if (pillThinking) {
    pillThinking.hidden = !isV9;
    pillThinking.classList.toggle('on', isV9 && thinkingOn);
  }
  $('#pillRaw')?.classList.toggle('on', rawOn);
  $('#pillHd')?.classList.toggle('on', hdOn);

  if ($('#refBox')) $('#refBox').hidden = !isEdit;
  if (!isEdit && $('#historyDrawer')) $('#historyDrawer').hidden = true;
  if ($('#refTitle')) {
    $('#refTitle').textContent = `编辑参考图 (${studioRefs.length}/4)`;
  }
  if ($('#promptTitle')) $('#promptTitle').textContent = isEdit ? '编辑指令' : '提示词';
  const promptEl = $('#promptInput');
  if (promptEl) {
    promptEl.placeholder = isEdit
      ? '描述参考图片的电影光影、色彩风格或局部细节修改指令（支持粘贴剪贴板图片）…'
      : '描述画面主体、构图、镜头焦段、光影氛围与材质细节…';
  }
  if ($('#ratioLabel')) $('#ratioLabel').textContent = selectedRatio;
  if ($('#speedLabel')) $('#speedLabel').textContent = SPEED_LABELS[selectedSpeed] || 'Fast';
  $$('#popRatio .ratio-mini').forEach(b => b.classList.toggle('active', b.dataset.ratio === selectedRatio));
  $$('#popSpeed .ratio-mini').forEach(b => b.classList.toggle('active', b.dataset.speed === selectedSpeed));

  const submitBtn = $('#submitBtn');
  const busySubmit = submittingStudio || uploadingRef;
  if (submitBtn) submitBtn.disabled = busySubmit || !imageMcpSsotReady;
  if ($('#submitSpinner')) $('#submitSpinner').hidden = !busySubmit || !imageMcpSsotReady;
  if ($('#submitLabel')) {
    $('#submitLabel').textContent = !imageMcpSsotReady
      ? 'Image MCP 未就绪，已禁止直连提交'
      : submittingStudio
      ? '正在提交任务…'
      : uploadingRef
        ? '正在上传参考图…'
        : (isEdit ? '生成 4 候选编辑图像' : '生成 4 候选图像');
  }
  if ($('#ctaPrice')) $('#ctaPrice').textContent = SPEED_COSTS[selectedSpeed] || '$0.056';
  if ($('#clearRefsBtn')) $('#clearRefsBtn').hidden = !isEdit || studioRefs.length === 0;

  if (isEdit) {
    const tiles = [];
    if (studioRefs.length < 4) {
      tiles.push(`<button type="button" class="ref-tile add-tile" id="tileAddBtn" title="本地上传参考图">${uploadingRef ? '…' : '＋'}</button>`);
    }
    studioRefs.forEach((ref, i) => {
      const tag = i === 0 && library.original() ? '@底图' : `@图片${i + 1}`;
      const rKey = String(ref.artifact_id || ref.source_call_id || '').trim();
      const mediaHtml = ref.thumb
        ? `<img src="${esc(ref.thumb)}" alt="${tag}">`
        : `<div class="thumb-placeholder"><span class="spinner" style="width:14px;height:14px"></span></div>`;
      tiles.push(`<div class="ref-tile" data-ref-thumb-key="${esc(rKey)}" data-ref-alt="${tag}">
        ${mediaHtml}
        <span class="ref-tag-badge">${tag}</span>
        <button type="button" class="ref-del" data-del-ref="${i}" aria-label="移除 ${tag}">×</button>
      </div>`);
    });
    if ($('#refTiles')) $('#refTiles').innerHTML = tiles.join('');

    if ($('#mentionChips')) {
      $('#mentionChips').innerHTML = studioRefs.map((_, i) => {
        const tag = i === 0 && library.original() ? '@底图' : `@图片${i + 1}`;
        return `<button type="button" class="mention-chip" data-mention="${tag}">+ ${tag}</button>`;
      }).join('');
    }
  } else {
    if ($('#refTiles')) $('#refTiles').innerHTML = '';
    if ($('#mentionChips')) $('#mentionChips').innerHTML = '';
  }

  const completedWorks = worksItems.filter(w => !w.gallery_hidden && w.state === 'completed');
  if ($('#historyDrawerGrid')) {
    const pickSlice = completedWorks.slice(0, 24);
    $('#historyDrawerGrid').innerHTML = pickSlice.length
      ? pickSlice.map(w => {
          const tUrl = getWorkThumb(w);
          const tKey = workThumbKey(w);
          return `<div class="hist-pick" data-pick-work="${esc(w.call_id)}" data-thumb-key="${esc(tKey)}" title="${esc(w.prompt || w.task_id)}">${tUrl ? `<img src="${esc(tUrl)}" alt="${esc(w.task_id)}">` : `<div class="thumb-placeholder">…</div>`}</div>`;
        }).join('')
      : `<div style="grid-column:1/-1;font-size:11px;color:var(--muted);padding:6px 0">暂无已出图作品可选</div>`;
    if (isEdit && !$('#historyDrawer')?.hidden) enqueueThumbLoads(pickSlice);
  }

  const pVal = promptEl?.value || '';
  if ($('#promptCount')) $('#promptCount').textContent = `${pVal.length} / 16000`;
}

async function fetchStageCandidate(work, idx, thumb) {
  const key = stageMediaKey(work.call_id, idx, thumb);
  if (mediaCache.has(key)) return mediaCache.get(key);
  const res = await call('POST', '/calls/media', {
    call_id: work.call_id,
    ...(idx === 0 && work.artifact_id ? { artifact_id: work.artifact_id } : {}),
    kind: 'output',
    idx,
    thumb,
  });
  mediaCache.set(key, res);
  if (idx === 0 && !thumb) mediaCache.set(work.call_id, res);
  return res;
}

function updateDownloadLink(dlBtn, work, idx, res) {
  if (!dlBtn || !res?.data_url) return;
  const ext = res.mime_type === 'image/webp' ? 'webp' : res.mime_type === 'image/jpeg' ? 'jpg' : 'png';
  dlBtn.href = res.data_url;
  dlBtn.download = `apimart-${work.task_id}-${idx + 1}.${ext}`;
  dlBtn.removeAttribute('aria-disabled');
}

function parseAspectRatioValue(ratioText) {
  const m = String(ratioText || '').trim().match(/^(\d+(?:\.\d+)?)\s*:\s*(\d+(?:\.\d+)?)$/);
  if (!m) return 1;
  const w = Number(m[1]), h = Number(m[2]);
  return (w > 0 && h > 0) ? (w / h) : 1;
}

function stepSingleCandidate(delta) {
  const work = worksItems.find(w => w.call_id === activeWorkId && w.state === 'completed');
  if (!work) return;
  const outCount = Math.max(1, Math.min(4, Number(work.output_count || 1)));
  if (outCount <= 1) return;
  selectedCellIdx = (selectedCellIdx + delta + outCount) % outCount;
  stageView = 'single';
  renderStage();
}

async function ensureStageMedia(work) {
  const wrapEl = $('#singleStageWrap');
  const imgEl = $('#singleStageImg');
  const prevBtn = $('#singlePrevBtn');
  const nextBtn = $('#singleNextBtn');
  const dotsEl = $('#singleStageDots');
  const quadBox = $('#quadBox');
  const phEl = $('#stagePlaceholder');
  const dlBtn = $('#downloadBtn');
  const contBtn = $('#continueEditBtn');
  const viewSwitch = $('#stageViewSwitch');
  if (!wrapEl || !imgEl || !quadBox || !phEl || !dlBtn || !contBtn) return;

  if ($('#selCellNum')) $('#selCellNum').textContent = String(selectedCellIdx + 1);
  if ($('#editCellNum')) $('#editCellNum').textContent = String(selectedCellIdx + 1);
  $('#viewQuadBtn')?.classList.toggle('active', stageView === 'quad');
  $('#viewSingleBtn')?.classList.toggle('active', stageView === 'single');

  if (!work) {
    wrapEl.hidden = true;
    quadBox.hidden = true;
    phEl.hidden = false;
    if (viewSwitch) viewSwitch.hidden = true;
    phEl.innerHTML = `<p class="stage-empty-title">在左侧输入提示词即可开始创作</p>
      <p class="stage-empty-sub">支持 Midjourney v9 / v8.2 / Niji 8，产出的 4 宫格候选将在此处居中呈现</p>`;
    contBtn.disabled = true;
    dlBtn.setAttribute('aria-disabled', 'true');
    dlBtn.removeAttribute('href');
    return;
  }

  const p = work.params || {};
  const ratio = p.aspect_ratio || '1:1';
  const spLabel = SPEED_LABELS[String(p.speed || 'fast').toLowerCase()] || 'Fast';
  const cost = workCostLabel(work);
  const flags = [p.raw ? 'Raw' : '', p.hd ? 'HD' : '', p.thinking ? 'Thinking' : ''].filter(Boolean).join(' · ');
  $('#stageMeta').textContent = `${work.model_id} · ${ratio} · ${spLabel} (${cost})${flags ? ' · ' + flags : ''} · ${work.task_id}`;

  if (ACTIVE_STATES.has(work.state)) {
    wrapEl.hidden = true;
    quadBox.hidden = true;
    phEl.hidden = false;
    if (viewSwitch) viewSwitch.hidden = true;
    phEl.innerHTML = `<div class="stage-spinner" aria-hidden="true"></div>
      <p class="stage-empty-title">${esc(states[work.state] || '正在生成 4 张候选图')}…</p>
      <p class="stage-empty-sub">任务号 ${esc(work.task_id)} · 系统正每 3 秒自动同步生成进度，出图后将自动呈现候选成片</p>
      <div class="stage-loading-grid" aria-hidden="true">
        <div class="stage-loading-cell"></div>
        <div class="stage-loading-cell"></div>
        <div class="stage-loading-cell"></div>
        <div class="stage-loading-cell"></div>
      </div>`;
    contBtn.disabled = true;
    dlBtn.setAttribute('aria-disabled', 'true');
    dlBtn.removeAttribute('href');
    return;
  }

  if (FAILED_STATES.has(work.state)) {
    const errMsg = (typeof work.error === 'object' && work.error ? work.error.message : '') || reasons[work.reason_code] || '上游执行未完成';
    wrapEl.hidden = true;
    quadBox.hidden = true;
    phEl.hidden = false;
    if (viewSwitch) viewSwitch.hidden = true;
    phEl.innerHTML = `<p class="stage-empty-title">任务未出图（${esc(states[work.state] || work.state)}）</p>
      <p class="stage-empty-sub">${esc(errMsg)}</p>`;
    contBtn.disabled = true;
    dlBtn.setAttribute('aria-disabled', 'true');
    dlBtn.removeAttribute('href');
    return;
  }

  const outCount = Math.max(1, Math.min(4, Number(work.output_count || 1)));
  if (selectedCellIdx >= outCount) selectedCellIdx = 0;
  if ($('#selCellNum')) $('#selCellNum').textContent = String(selectedCellIdx + 1);
  if ($('#editCellNum')) $('#editCellNum').textContent = String(selectedCellIdx + 1);
  if (viewSwitch) viewSwitch.hidden = outCount <= 1;
  const effectiveView = outCount > 1 ? stageView : 'single';
  $('#viewQuadBtn')?.classList.toggle('active', effectiveView === 'quad');
  $('#viewSingleBtn')?.classList.toggle('active', effectiveView === 'single');
  contBtn.disabled = false;

  const token = ++mediaLoadToken;
  if (effectiveView === 'quad') {
    wrapEl.hidden = true;
    phEl.hidden = true;
    quadBox.hidden = false;
    const cellAr = parseAspectRatioValue(ratio);
    const cols = cellAr < 0.85 ? outCount : 2;
    const rows = cellAr < 0.85 ? 1 : Math.ceil(outCount / 2);
    quadBox.style.setProperty('--quad-cols', String(cols));
    quadBox.style.setProperty('--quad-rows', String(rows));
    quadBox.style.setProperty('--quad-ar', String((cellAr * cols) / rows));
    const indices = Array.from({ length: outCount }, (_, i) => i);
    quadBox.innerHTML = indices.map(i => {
      const fullRes = mediaCache.get(stageMediaKey(work.call_id, i, false));
      const thumbRes = mediaCache.get(stageMediaKey(work.call_id, i, true));
      const src = fullRes?.data_url || thumbRes?.data_url || (i === 0 ? getWorkThumb(work) : '');
      return `<div class="quad-cell ${i === selectedCellIdx ? 'active' : ''}" data-cell-idx="${i}">
        ${src ? `<img src="${esc(src)}" alt="候选 #${i + 1}">` : `<span class="spinner" aria-hidden="true"></span>`}
        <span class="quad-idx num">#${i + 1}</span>
      </div>`;
    }).join('');

    const selFull = mediaCache.get(stageMediaKey(work.call_id, selectedCellIdx, false));
    if (selFull) {
      updateDownloadLink(dlBtn, work, selectedCellIdx, selFull);
    } else {
      dlBtn.setAttribute('aria-disabled', 'true');
      dlBtn.removeAttribute('href');
    }

    await Promise.all(indices.map(async i => {
      try {
        const res = await fetchStageCandidate(work, i, true);
        if (disposed || token !== mediaLoadToken) return;
        const cell = quadBox.querySelector(`[data-cell-idx="${i}"]`);
        if (cell && res?.data_url) {
          cell.innerHTML = `<img src="${esc(res.data_url)}" alt="候选 #${i + 1}"><span class="quad-idx num">#${i + 1}</span>`;
        }
      } catch {
        // Ignore individual cell fetch error
      }
    }));

    if (disposed || token !== mediaLoadToken) return;
    try {
      const fullSel = await fetchStageCandidate(work, selectedCellIdx, false);
      if (disposed || token !== mediaLoadToken) return;
      updateDownloadLink(dlBtn, work, selectedCellIdx, fullSel);
    } catch {
      const fallback = mediaCache.get(stageMediaKey(work.call_id, selectedCellIdx, true))
        || (selectedCellIdx === 0 && getWorkThumb(work) ? { data_url: getWorkThumb(work), mime_type: 'image/webp' } : null);
      if (fallback) updateDownloadLink(dlBtn, work, selectedCellIdx, fallback);
    }
    return;
  }

  quadBox.hidden = true;
  const showNav = outCount > 1;
  if (prevBtn) prevBtn.hidden = !showNav;
  if (nextBtn) nextBtn.hidden = !showNav;
  if (dotsEl) {
    dotsEl.hidden = !showNav;
    dotsEl.innerHTML = showNav
      ? Array.from({ length: outCount }, (_, i) =>
          `<button type="button" class="stage-single-dot num ${i === selectedCellIdx ? 'active' : ''}" data-single-dot="${i}">#${i + 1}</button>`
        ).join('')
      : '';
  }

  const cachedFull = mediaCache.get(stageMediaKey(work.call_id, selectedCellIdx, false));
  if (cachedFull) {
    phEl.hidden = true;
    imgEl.src = cachedFull.data_url;
    wrapEl.hidden = false;
    updateDownloadLink(dlBtn, work, selectedCellIdx, cachedFull);
    return;
  }

  const cachedThumb = mediaCache.get(stageMediaKey(work.call_id, selectedCellIdx, true))?.data_url
    || (selectedCellIdx === 0 ? getWorkThumb(work) : '');
  if (cachedThumb) {
    phEl.hidden = true;
    imgEl.src = cachedThumb;
    wrapEl.hidden = false;
  } else {
    wrapEl.hidden = true;
    phEl.hidden = false;
    phEl.innerHTML = `<span class="spinner"></span><p class="stage-empty-sub">正在读取候选 #${selectedCellIdx + 1} 高清原图…</p>`;
  }

  try {
    const res = await fetchStageCandidate(work, selectedCellIdx, false);
    if (disposed || token !== mediaLoadToken) return;
    phEl.hidden = true;
    imgEl.src = res.data_url;
    wrapEl.hidden = false;
    updateDownloadLink(dlBtn, work, selectedCellIdx, res);
  } catch {
    if (disposed || token !== mediaLoadToken) return;
    if (cachedThumb) {
      updateDownloadLink(dlBtn, work, selectedCellIdx, { data_url: cachedThumb, mime_type: 'image/webp' });
    }
  }
}

function renderFilmstrip() {
  const strip = $('#filmstrip');
  if (!strip) return;
  const candidates = worksItems.filter(w =>
    !w.gallery_hidden && (w.state === 'completed' || isRunningWork(w))
  ).slice(0, 16);
  if (!candidates.length) {
    strip.innerHTML = `<span style="font-size:11.5px;color:var(--muted)">暂无历史记录</span>`;
    return;
  }
  strip.innerHTML = candidates.map(w => {
    const tUrl = getWorkThumb(w);
    const tKey = workThumbKey(w);
    return `
    <div class="film-thumb ${w.call_id === activeWorkId ? 'active' : ''} ${isRunningWork(w) ? 'is-running' : ''}" data-film-id="${esc(w.call_id)}" data-thumb-key="${esc(tKey)}" title="${esc(w.prompt || w.task_id)}">
      ${tUrl ? `<img src="${esc(tUrl)}" alt="${esc(w.task_id)}">` : `<span>${isRunningWork(w) ? '生成中' : esc(shortModel(w.model_id))}</span>`}
    </div>
  `;
  }).join('');
  enqueueThumbLoads(candidates);
}

function renderStage() {
  library.stageChanged();
  const work = worksItems.find(w => w.call_id === activeWorkId) || null;
  renderFilmstrip();
  void ensureStageMedia(work);
}

function hydrateWorkToStudio(work, forceEditWithOutput = false) {
  if (!work) return;
  activeWorkId = work.call_id;
  selectedCellIdx = 0;
  stageView = Number(work.output_count || 1) > 1 ? 'quad' : 'single';
  const p = work.params || {};
  studioMode = forceEditWithOutput ? 'edit' : workAction(work);
  selectedModel = work.model_id || 'midjourney-v8.2';
  library.restore(studioMode === "edit",p,work);
  if (p.style_references?.length) studioMode = "edit";
  if (p.reference_artifact_ids?.length) studioMode = "edit";
  selectedModel = p.selected_model || selectedModel;

  if (work.project_id && $('#projectIdInput')) {
    $('#projectIdInput').value = work.project_id;
  }
  selectedRatio = p.aspect_ratio || '16:9';
  selectedSpeed = String(p.speed || 'fast').toLowerCase();
  if (!SPEED_COSTS[selectedSpeed]) selectedSpeed = 'fast';
  rawOn = Boolean(p.raw);
  hdOn = Boolean(p.hd);
  thinkingOn = selectedModel === 'midjourney-v9' && Boolean(p.thinking);

  if ($('#promptInput')) $('#promptInput').value = work.prompt || '';
  if ($('#paramStylize')) $('#paramStylize').value = p.stylize ?? '';
  if ($('#paramWeird')) $('#paramWeird').value = p.weird ?? '';
  if ($('#paramChaos')) $('#paramChaos').value = p.chaos ?? '';
  if ($('#paramSref')) $('#paramSref').value = Array.isArray(p.sref) ? p.sref.join(' ') : (p.sref ?? '');
  if ($('#paramSw')) $('#paramSw').value = p.sw ?? '';
  if ($('#paramNo')) $('#paramNo').value = p.negative_prompt ?? '';
  if ($('#paramPersonalize')) $('#paramPersonalize').value = p.personalize ?? '';

  showSubmitFeedback('');
  if (forceEditWithOutput) {
    studioRefs = (work.artifact_id || work.call_id) ? [makeWorkRef(work)] : [];
  } else if (studioMode === 'edit' && (p.source_artifact_id || (Array.isArray(p.reference_artifact_ids) && p.reference_artifact_ids.length))) {
    const aids = [p.source_artifact_id, ...(p.reference_artifact_ids || [])].filter(Boolean).slice(0, 4);
    studioRefs = aids.map(aid => ({ artifact_id: aid, thumb: thumbCache.get(aid) || '' }));
    aids.forEach(aid => enqueueArtifactThumb(aid));
  } else if (studioMode === 'edit' && Array.isArray(work.input_thumbs) && work.input_thumbs.length) {
    studioRefs = work.input_thumbs.slice(0, 4).map(u => ({ data_url: u, thumb: u }));
  } else {
    studioRefs = [];
  }

  syncStudioUI();
  renderStage();
}

function toggleParamDrawer(which) {
  const map = { ratio: 'popRatio', speed: 'popSpeed', adv: 'popAdv' };
  const pills = { ratio: 'pillRatio', speed: 'pillSpeed', adv: 'pillAdv' };
  Object.keys(map).forEach(k => {
    const el = document.getElementById(map[k]);
    const pill = document.getElementById(pills[k]);
    if (!el || !pill) return;
    const nextOpen = (k === which) ? el.hidden : false;
    el.hidden = !nextOpen;
    pill.classList.toggle('open', nextOpen);
  });
}

async function compressImageFile(file) {
  const bitmapUrl = URL.createObjectURL(file);
  try {
    const img = await new Promise((resolve, reject) => {
      const el = new Image();
      el.onload = () => resolve(el);
      el.onerror = () => reject(new Error('invalid_image'));
      el.src = bitmapUrl;
    });
    const steps = [
      { maxEdge: 2048, mime: 'image/webp', q: 0.85 },
      { maxEdge: 2048, mime: 'image/jpeg', q: 0.82 },
      { maxEdge: 1600, mime: 'image/jpeg', q: 0.76 },
      { maxEdge: 1280, mime: 'image/jpeg', q: 0.70 },
    ];
    for (const step of steps) {
      const scale = Math.min(1, step.maxEdge / Math.max(img.naturalWidth || 1, img.naturalHeight || 1));
      const w = Math.max(1, Math.round((img.naturalWidth || 1) * scale));
      const h = Math.max(1, Math.round((img.naturalHeight || 1) * scale));
      const canvas = document.createElement('canvas');
      canvas.width = w;
      canvas.height = h;
      const ctx = canvas.getContext('2d');
      ctx.drawImage(img, 0, 0, w, h);
      let dataUrl = canvas.toDataURL(step.mime, step.q);
      if (!dataUrl.startsWith(`data:${step.mime}`)) {
        dataUrl = canvas.toDataURL('image/jpeg', step.q);
      }
      if (dataUrl.length <= 860000) return dataUrl;
    }
    throw new Error('request_too_large');
  } finally {
    URL.revokeObjectURL(bitmapUrl);
  }
}

async function uploadReferenceFiles(files) {
  const list = Array.from(files || []).filter(f => f && /^image\/(png|jpeg|webp)$/i.test(f.type));
  if (!list.length || studioRefs.length >= 4 || uploadingRef) return;
  const remaining = 4 - studioRefs.length;
  uploadingRef = true;
  syncStudioUI();
  try {
    for (const file of list.slice(0, remaining)) {
      const dataUrl = await compressImageFile(file);
      const pid = currentProjectId();
      const staged = await call('POST', '/calls/inputs', {
        data_url: dataUrl,
        filename: file.name || 'reference.webp',
        ...(pid ? { project_id: pid } : {}),
      });
      if (staged.project_id && !defaultProjectId) {
        syncProjectIdFromData({ default_project_id: staged.project_id });
      }
      if (staged.artifact_id && staged.thumb_data_url) {
        thumbCache.set(staged.artifact_id, staged.thumb_data_url);
      }
      if (studioRefs.length < 4) {
        studioRefs.push({
          ...(staged.artifact_id ? { artifact_id: staged.artifact_id } : {}),
          input_id: staged.input_id,
          thumb: staged.thumb_data_url,
        });
      }
    }
    notice('');
  } catch (e) {
    notice(errorText(e));
  } finally {
    uploadingRef = false;
    syncStudioUI();
  }
}

async function submitStudioGeneration() {
  if (submittingStudio || uploadingRef || disposed) return;
  if (!imageMcpSsotReady) {
    notice('Image MCP SSOT 未就绪，已禁止绕过 Image MCP 直连提交。', true);
    return;
  }
  const promptText = ($('#promptInput')?.value || '').trim();
  showSubmitFeedback('');
  if (!promptText) {
    const msg = '请先输入提示词或编辑指令。';
    notice(msg);
    showSubmitFeedback(msg, '', false);
    $('#promptInput')?.focus();
    return;
  }
  let execution;
  try { execution = library.route(); }
  catch (error) { notice(error.message); showSubmitFeedback(error.message, "UNSUPPORTED_PARAMETER", true); return; }
  if (studioMode === "edit" && studioRefs.length < 1 && (execution.action === "edit" || !execution.params.style_references?.length)) {
    const msg = '编辑图像模式至少需要添加 1 张参考底图（可本地上传、粘贴图片或从我的作品选入）。';
    notice(msg);
    showSubmitFeedback(msg, '', false);
    return;
  }

  const params = {
    aspect_ratio: selectedRatio,
    speed: selectedSpeed,
    raw: rawOn,
    hd: hdOn,
  };
  if (execution.model === 'midjourney-v9' && thinkingOn) {
    params.thinking = true;
  }
  const vStylize = ($('#paramStylize')?.value || '').trim();
  const vWeird = ($('#paramWeird')?.value || '').trim();
  const vChaos = ($('#paramChaos')?.value || '').trim();
  const vSref = ($('#paramSref')?.value || '').trim();
  const vSw = ($('#paramSw')?.value || '').trim();
  const vNo = ($('#paramNo')?.value || '').trim();
  const vPers = ($('#paramPersonalize')?.value || '').trim();
  if (vStylize !== '') params.stylize = Number(vStylize);
  if (vWeird !== '') params.weird = Number(vWeird);
  if (vChaos !== '') params.chaos = Number(vChaos);
  if (vSref !== '') params.sref = vSref;
  if (vSw !== '' && vSref !== '') params.sw = Number(vSw);
  if (vNo !== '') params.negative_prompt = vNo;
  if (vPers !== '') params.personalize = vPers;
  Object.assign(params,execution.params);

  const inputs = studioMode === 'edit'
    ? studioRefs.slice(0, 4).map(r => {
        if (r.output_idx != null && r.source_call_id) return { source_call_id: r.source_call_id, output_idx: r.output_idx };
        if (r.artifact_id) return { artifact_id: r.artifact_id };
        if (r.input_id) return { input_id: r.input_id };
        if (r.source_call_id) return { source_call_id: r.source_call_id };
        return { data_url: r.data_url || r.thumb };
      })
    : [];
  const pid = currentProjectId();

  submittingStudio = true;
  syncStudioUI();
  try {
    const res = await call('POST', '/calls/submit', {
      operation_id: crypto.randomUUID(),
      ...(pid ? { project_id: pid } : {}),
      account_id: selectedAccountId || null,
      model_id: execution.model,
      selected_model: selectedModel,
      action: execution.action,
      prompt: promptText,
      params,
      inputs,
    });
    notice('');
    activeWorkId = res.call_id;
    selectedCellIdx = 0;
    stageView = 'quad';
    const optimistic = {
      call_id: res.call_id,
      task_id: res.task_id,
      project_id: res.project_id || pid || defaultProjectId,
      artifact_id: '',
      model_id: execution.model,
      selected_model: selectedModel,
      action: execution.action,
      operation: studioMode === 'edit' ? 'image.edit' : 'image.generate',
      state: res.state || 'queued',
      prompt: promptText,
      params,
      source: 'studio_ui',
      thumb_data_url: null,
      input_thumbs: studioMode === 'edit' ? studioRefs.map(r => r.thumb).filter(Boolean) : [],
      gallery_hidden: false,
      cleanup_kind: '',
      budget: { amount: null, unit: 'USD' },
      settlement: { amount: null, unit: 'USD' },
      created_at: new Date().toISOString(),
    };
    worksItems = [optimistic, ...worksItems.filter(w => w.call_id !== res.call_id)];
    renderWorks();
    renderStage();
    scheduleActivePoll();
  } catch (e) {
    const msg = errorText(e);
    notice(msg);
    showSubmitFeedback(msg, e?.message || '', true);
  } finally {
    submittingStudio = false;
    syncStudioUI();
  }
}

function scheduleActivePoll() {
  clearTimeout(pollTimer);
  if (disposed || !visible) return;
  const hasActive = worksItems.some(isRunningWork);
  if (!hasActive) return;
  pollTimer = setTimeout(async () => {
    if (disposed || !visible) return;
    try {
      const data = await call('POST', '/calls/search', { limit: 100, offset: 0, exclude_hidden: true });
      if (disposed) return;
      worksItems = data.items || [];
      applyCachedThumbs(worksItems);
      syncProjectIdFromData(data);
      renderWorks();
      if (activePage === 'studio') {
        syncStudioUI();
        renderStage();
      }
    } catch {
      // Keep quiet during background status poll
    }
    scheduleActivePoll();
  }, 3000);
}

/* ==================== PAGE 3: 渠道管理 (100% 完整保留既有能力) ==================== */
function pager() {
  return `<div class="actions g-space"><button type="button" data-prev ${offset === 0 ? 'disabled' : ''}>上一页</button><span>${total ? offset + 1 : 0}–${Math.min(offset + 50, total)} / ${total}</span><button type="button" data-next ${offset + 50 >= total ? 'disabled' : ''}>下一页</button></div>`;
}

function logView() {
  if (!logs) return '<div class="skeleton sk-bar" role="status" aria-label="正在读取"></div>';
  const s = logs.summary;
  const sum = v => v.unknown_count ? (v.amount == null ? '未知' : money(v.amount, v.unit) + '（部分未知）') : money(v.amount, v.unit);
  return `<div class="context"><h2>调用日志汇总</h2></div><div class="toolbar"><div class="filters log-filters"><input id="search" aria-label="搜索日志" placeholder="搜索任务、提示词或模型" value="${esc(search)}"><select id="filter" aria-label="调用状态"><option value="all">全部状态</option>${Object.entries(states).map(([k, v]) => `<option value="${k}" ${filter === k ? 'selected' : ''}>${v}</option>`).join('')}</select><select id="account-filter" aria-label="日志账号"><option value="">全部账号</option>${logs.accounts.map(a => `<option value="${esc(a.account_id)}" ${accountFilter === a.account_id ? 'selected' : ''}>${esc(a.name)}${a.status === 'archived' ? '（已删除）' : ''}</option>`).join('')}</select><label>开始日期<input id="from-date" type="date" value="${esc(fromDate)}"></label><label>结束日期<input id="to-date" type="date" value="${esc(toDate)}"></label><select id="media" aria-label="媒体类型"><option value="">全部媒体</option>${Object.entries({ image: '图片', video: '视频', music: '音乐', speech: '语音' }).map(([k, v]) => `<option value="${k}" ${media === k ? 'selected' : ''}>${v}</option>`).join('')}</select><button type="button" data-reload>刷新</button></div></div><div class="ledger-summary"><span>当前任务：<b>${s.task_count}次</b></span><span>预算：<b>${sum(s.budget)}</b></span><span>结算：<b>${sum(s.settlement)}</b></span></div><div class="table-wrap"><table class="log-table"><colgroup><col class="log-task"><col class="log-account"><col class="log-media"><col class="log-model"><col class="log-state"><col class="log-duration"><col class="log-money"><col class="log-money"></colgroup><thead><tr><th>调用时间／任务</th><th>账号</th><th>媒体／操作</th><th>模型</th><th>状态</th><th>耗时</th><th><span class="budget-tooltip" tabindex="0" aria-describedby="budget-help">预算金额 ⓘ<span id="budget-help" role="tooltip">生成前估算</span></span></th><th>结算金额</th></tr></thead><tbody>${logs.items.map(r => {
    const errMsg = typeof r.error === 'object' && r.error ? r.error.message : r.error;
    const reasonText = reasons[r.reason_code] || r.reason_code || '';
    return `<tr><td>${esc(new Date(r.created_at).toLocaleString('zh-CN'))}<small>${esc(r.task_id)}</small></td><td>${esc(r.account_name || '历史账号')}${r.account_status === 'archived' ? '<small>账号已删除</small>' : ''}</td><td>图片<small>${r.operation === 'edit' ? '编辑' : '生成'}</small></td><td>${esc(r.model_id)}</td><td title="${esc(errMsg || reasonText)}"><span class="badge ${r.state === 'completed' ? '' : ['failed', 'rejected'].includes(r.state) ? 'danger' : 'warn'}">${esc(states[r.state] || r.state)}</span>${reasonText ? `<small>${esc(reasonText)}</small>` : ''}${errMsg ? `<small class="muted">${esc(String(errMsg).slice(0, 80))}</small>` : ''}</td><td class="num">${r.duration_seconds == null ? '—' : esc(r.duration_seconds) + 's'}</td><td class="num">${money(r.budget.amount, r.budget.unit)}</td><td class="num">${r.settlement.amount == null ? (['completed', 'failed', 'rejected'].includes(r.state) ? '未知' : '待结算') : money(r.settlement.amount, r.settlement.unit)}</td></tr>`;
  }).join('') || '<tr><td colspan="8">没有匹配的调用日志。</td></tr>'}</tbody></table></div>`;
}

function form() {
  const a = editor === 'new' ? blank() : (accounts.find(x => x.id === editor) || blank());
  const fresh = editor === 'new';
  return `<div class="context"><div><h2 id="editor-title" tabindex="-1">${fresh ? '新建连接' : '编辑账号'}</h2></div><button type="button" class="btn" data-route="/manage">← 返回账号列表</button></div><form id="edit-form" class="g-form"><section data-vf="Card" class="card"><h3>连接配置</h3><div class="g-form-stack"><label>API URL <small>必填（默认 https://api.apimart.ai）</small><input name="url" type="url" required value="${esc(a.url || 'https://api.apimart.ai')}" placeholder="https://api.apimart.ai"></label><label>API Key <small>${fresh ? '必填' : '已配置，留空保留'}</small><input name="key" type="password" ${fresh ? 'required' : ''} autocomplete="new-password" placeholder="${fresh ? '输入 API Key' : '留空保留已配置 Key'}"></label><label>Proxy <small>可选（默认直连）</small><select name="proxy" required>${proxyOptions(a)}</select>${proxyLoadError ? '<small>代理列表暂不可用，已保留原选择。</small>' : ''}</label></div></section><details data-vf="Card" class="card" id="registration" open><summary>按次计费账号信息 <span class="muted">选填</span></summary><div class="g-form-grid"><label>显示名称<input name="name" value="${esc(a.name)}" placeholder="例如 APIMart Gold（留空自动命名）"></label><label>同时出图数 / 最大并发（1～20）${concurrencyControl(a.concurrentLimit ?? 4, '')}</label><label>会员等级<input name="tier" value="${esc(a.tier)}" placeholder="例如 Gold / Platinum / Diamond"></label><label class="g-full">备注<input name="note" value="${esc(a.note)}" placeholder="按次积分计费，无月费"></label><label class="c-check"><input type="checkbox" name="default" value="yes" ${a.default ? 'checked' : ''}> 设为默认账号</label></div></details><p id="form-error" class="g-error" role="alert" hidden></p><div class="actions g-form-actions"><button type="button" class="btn" data-route="/manage">取消</button><button data-vf="Button" class="primary" type="submit">${fresh ? '创建' : '保存'}</button></div></form>`;
}

function list() {
  if (editor) return form();
  const rows = accounts.filter(a => a.status !== 'deleted');
  return `<div class="context"><div><h2>账号概览</h2><p class="subline">${rows.length} 个账号 · 按次积分计费</p></div></div><div class="g-account-list">${rows.map(a => `<section data-vf="Card" class="card"><div class="section-head"><div><h2>${esc(a.name)}${a.default ? ' <span data-vf="Pill" class="badge">默认</span>' : ''} <span data-vf="Pill" class="badge account-status ${a.status === 'active' ? '' : 'warn'}">${a.status === 'active' ? '启用' : '停用'}</span></h2><p class="subline">${esc(a.auth)} · Proxy：${esc(proxyLabel(a))} · 出图并发：同时出 ${clampConcurrency(a.concurrentLimit ?? 4)} 图（最大 20）</p></div><div class="actions"><button type="button" data-vf="Button" class="g-icon-button" data-update="${esc(a.id)}" title="${a.updating ? '刷新中…' : '刷新余额与鉴权'}" aria-label="刷新" aria-busy="${!!a.updating}" ${a.updating ? 'aria-disabled="true"' : ''}><svg viewBox="0 0 24 24" aria-hidden="true" fill="none" stroke="currentColor" stroke-width="1.7" stroke-linecap="round" stroke-linejoin="round"><path d="M20 7v5h-5M4 17v-5h5"/><path d="M6.1 6.1A8 8 0 0 1 20 12M4 12a8 8 0 0 0 13.9 5.9"/></svg></button><button type="button" data-vf="Button" class="g-icon-button" data-edit="${esc(a.id)}" title="编辑" aria-label="编辑"><svg viewBox="0 0 24 24" aria-hidden="true" fill="none" stroke="currentColor" stroke-width="1.7" stroke-linecap="round" stroke-linejoin="round"><path d="m16 3 5 5-12 12-6 1 1-6Z M13 6l5 5"/></svg></button><button type="button" data-vf="Button" class="g-icon-button" data-toggle="${esc(a.id)}" title="${a.status === 'active' ? '停用账号' : '启用账号'}" aria-label="${a.status === 'active' ? '停用账号' : '启用账号'}"><svg viewBox="0 0 24 24" aria-hidden="true" fill="none" stroke="currentColor" stroke-width="1.7" stroke-linecap="round" stroke-linejoin="round">${a.status === 'active' ? '<rect x="6" y="4" width="4" height="16" rx="1"/><rect x="14" y="4" width="4" height="16" rx="1"/>' : '<path d="m8 4 12 8-12 8Z"/>'}</svg></button><button type="button" data-vf="Button" class="g-icon-button quiet danger" data-delete="${esc(a.id)}" title="删除" aria-label="删除"><svg viewBox="0 0 24 24" aria-hidden="true" fill="none" stroke="currentColor" stroke-width="1.7" stroke-linecap="round" stroke-linejoin="round"><path d="M3 6h18M9 6V3h6v3M5 6l1 15h12l1-15M10 10v7M14 10v7"/></svg></button></div></div>${a.status === 'disabled' ? '<p class="note">已停用：不接收新任务，已有任务与日志保留。</p>' : ''}<div class="c-facts"><div><small>同时出图数 / 最大并发（1～20）</small>${concurrencyControl(a.concurrentLimit ?? 4, a.id)}<small class="sub muted">当前生效：同时出 ${clampConcurrency(a.concurrentLimit ?? 4)} 图 · Image MCP 动态同步</small></div><div><small>会员等级</small><strong class="num">${esc(a.tier || '未登记')}</strong></div><div><small>剩余余额</small><strong class="num">${money(a.gateway, a.gatewayUnit)}</strong></div><div><small>剩余积分（Credits）</small><strong class="num">${a.remainCredits == null ? '待刷新' : esc(a.remainCredits)}</strong></div><div><small>已用余额</small><strong class="num">${a.usedBalance == null ? '待刷新' : money(a.usedBalance, a.gatewayUnit)}</strong></div></div><div class="g-account-footer"><small>${a.note ? esc(a.note) : '按次积分计费 · 支持 Midjourney v9 / v8.2 / Niji 8'}</small><small>${a.gatewayObserved ? '余额观测：' + esc(a.gatewayObserved.replace('T', ' ')) : '点右上角刷新按钮验证 Key 与余额'}</small></div>${a.update ? `<p class="note" role="status">${esc(a.update)}</p>` : ''}${backoffNote('update:' + a.id)}</section>`).join('') || '<div class="empty"><h2>还没有账号</h2><button type="button" data-vf="Button" class="primary" data-new>＋ 新建</button></div>'}</div>`;
}

function renderManage() {
  if (disposed) return;
  const el = document.activeElement, id = el?.id;
  let caret;
  try { caret = el?.selectionStart; } catch {}
  updateHeaderUI();
  if (activePage !== 'manage') return;
  $('#content').innerHTML = editor ? form() : (manageSub === 'ledger' ? logView() : list()) + pager();
  if (id) {
    const next = document.getElementById(id);
    next?.focus({ preventScroll: true });
    if (caret != null) { try { next.setSelectionRange(caret, caret); } catch {} }
  }
  resize();
}

function render() {
  if (disposed) return;
  updateHeaderUI();
  if (activePage === 'works') {
    renderWorks();
  } else if (activePage === 'studio') {
    syncStudioUI();
    renderStage();
  } else {
    renderManage();
  }
  resize();
}

function logFilters() {
  const result = {};
  if (accountFilter) result.account_id = accountFilter;
  if (media) result.media = media;
  if (fromDate) result.created_from = new Date(fromDate + 'T00:00:00').toISOString();
  if (toDate) {
    const end = new Date(toDate + 'T00:00:00');
    end.setDate(end.getDate() + 1);
    result.created_before = end.toISOString();
  }
  return result;
}

async function load() {
  if (disposed || !visible || editor || busy) return;
  clearTimeout(timer);
  controller?.abort();
  controller = new AbortController();
  const current = ++generation;

  try {
    if (activePage === 'manage' && manageSub === 'ledger') {
      const data = await call(
        'POST', '/calls/search',
        { search, offset, limit: 50, ...logFilters(), ...(filter === 'all' ? {} : { state: filter }) },
        controller.signal,
      );
      if (disposed || !visible || current !== generation) return;
      readFailures = 0;
      total = data.total;
      logs = data;
      renderManage();
      notice('');
    } else if (activePage === 'manage') {
      const results = await Promise.allSettled([
        call('POST', '/accounts/search', { offset, limit: 50 }, controller.signal),
        call('GET', '/proxies', undefined, controller.signal),
        call('POST', '/calls/search', { limit: 100, offset: 0, exclude_hidden: true }, controller.signal),
      ]);
      if (results[0].status === 'rejected') throw results[0].reason;
      if (disposed || !visible || current !== generation) return;
      proxyLoadError = results[1].status === 'rejected';
      proxyItems = proxyLoadError ? [] : results[1].value.items;
      readFailures = 0;
      const accData = results[0].value;
      if (typeof accData.image_mcp_ssot === 'boolean') imageMcpSsotReady = accData.image_mcp_ssot;
      total = accData.total;
      accounts = accData.items.map(accountView);
      if (results[2].status === 'fulfilled') {
        worksItems = results[2].value.items || [];
        applyCachedThumbs(worksItems);
        syncProjectIdFromData(results[2].value);
      }
      renderManage();
      notice('');
    } else {
      const results = await Promise.allSettled([
        call('POST', '/calls/search', { limit: 100, offset: 0, exclude_hidden: true }, controller.signal),
        call('POST', '/accounts/search', { offset: 0, limit: 50 }, controller.signal),
      ]);
      if (results[0].status === 'rejected') throw results[0].reason;
      if (disposed || !visible || current !== generation) return;
      readFailures = 0;
      worksItems = results[0].value.items || [];
      applyCachedThumbs(worksItems);
      syncProjectIdFromData(results[0].value);
      if (results[1].status === 'fulfilled') {
        if (typeof results[1].value?.image_mcp_ssot === 'boolean') imageMcpSsotReady = results[1].value.image_mcp_ssot;
        accounts = results[1].value.items.map(accountView);
      }
      if (!studioHydratedOnce && worksItems.length) {
        studioHydratedOnce = true;
        const firstValid = worksItems.find(w => !w.gallery_hidden && (w.state === 'completed' || isRunningWork(w)));
        activeWorkId = firstValid ? firstValid.call_id : null;
      } else if (activeWorkId && !worksItems.some(w => w.call_id === activeWorkId)) {
        const fallback = worksItems.find(w => !w.gallery_hidden && (w.state === 'completed' || isRunningWork(w)));
        activeWorkId = fallback ? fallback.call_id : null;
      }
      render();
      notice('');
      scheduleActivePoll();
    }
  } catch (e) {
    if (e.name !== 'AbortError' && !disposed && visible && current === generation) {
      readFailures++;
      notice(readFailures <= 3 ? '读取失败，已保留上次数据，稍后重试。' : '读取失败，自动重试已停止。已保留上次数据。');
      const retry = document.createElement('button');
      retry.type = 'button';
      retry.dataset.reload = '';
      retry.textContent = '重试';
      $('#message').append(retry);
    }
  }
  if (!disposed && visible && !editor && current === generation && readFailures <= 3) {
    timer = setTimeout(load, readFailures ? 5000 * 2 ** (readFailures - 1) * (.85 + Math.random() * .3) : 30000);
  }
}

async function navigate(path) {
  if (sdk?.navigation?.request) {
    await sdk.navigation.request({ target: 'app', path });
  } else {
    await route({ path });
  }
}

async function switchPage(nextPage, subTab) {
  const pathMap = {
    works: '/',
    studio: '/studio',
    manage: subTab === 'ledger' ? '/log' : '/manage',
  };
  await navigate(pathMap[nextPage] || '/');
}

async function route(value) {
  controller?.abort();
  clearTimeout(timer);
  ++generation;
  readFailures = 0;

  if (!editor && activePage === 'manage') {
    views.set(manageSub, { search, filter, offset, accountFilter, fromDate, toDate, media, scroll: window.scrollY });
  }

  const path = value?.path || '/';
  const match = path.match(/^\/accounts\/(new|[0-9a-f-]+)(?:\/edit)?$/);
  editor = match ? match[1] : null;

  if (editor) {
    activePage = 'manage';
    manageSub = 'accounts';
    operation = crypto.randomUUID();
    const proxyGeneration = generation;
    try {
      const result = await call('GET', '/proxies');
      if (disposed || proxyGeneration !== generation) return;
      proxyItems = result.items;
      proxyLoadError = false;
    } catch {
      if (disposed || proxyGeneration !== generation) return;
      proxyItems = [];
      proxyLoadError = true;
    }
    if (editor !== 'new') {
      const current = ++generation;
      try {
        const a = accountView(await call('GET', '/accounts/' + encodeURIComponent(editor)));
        if (disposed || current !== generation) return;
        accounts = accounts.filter(x => x.id !== a.id);
        accounts.push(a);
      } catch (e) {
        notice(errorText(e));
        return;
      }
    }
    renderManage();
    $('#editor-title')?.focus();
    return;
  }

  if (path === '/studio' || path === '/create') {
    activePage = 'studio';
  } else if (path === '/log') {
    activePage = 'manage';
    manageSub = 'ledger';
  } else if (path === '/manage' || path === '/accounts') {
    activePage = 'manage';
    manageSub = 'accounts';
  } else {
    activePage = 'works';
  }

  if (activePage === 'manage') {
    const saved = views.get(manageSub) || { search: '', filter: 'all', offset: 0, accountFilter: '', fromDate: '', toDate: '', media: '', scroll: 0 };
    ({ search, filter, offset, accountFilter, fromDate, toDate, media } = saved);
    $('#content').innerHTML = '<div class="skeleton sk-bar" role="status" aria-label="正在读取"></div>';
    updateHeaderUI();
    await load();
    if (disposed) return;
    window.scrollTo(0, saved.scroll);
    if (returnFocus) {
      $(returnFocus)?.focus({ preventScroll: true });
      returnFocus = null;
    }
    return;
  }

  updateHeaderUI();
  render();
  await load();
}

async function mutate(action, id, extra) {
  if (busy) return;
  const a = accounts.find(x => x.id === id);
  if (!a) return;
  busy = true;
  let failed = false;
  try {
    if (action === 'update') {
      const r = await call('POST', `/accounts/${id}/refresh`, {});
      accounts = accounts.map(x => x.id === id ? accountView(r.account) : x);
      renderManage();
      notice(r.balance_status === 'observed'
        ? '网关额度已更新，会员登记保持不变。'
        : `${authLabels[r.authorization_state] || '检查暂不可用'}；保留已有额度观测和会员登记。`);
    } else if (action === 'concurrency') {
      const limit = clampConcurrency(extra);
      const r = await call('PATCH', `/accounts/${id}`, {
        expected_revision: a.revision,
        registration: { ...(a.registration || {}), concurrent_limit: limit },
      });
      accounts = accounts.map(x => x.id === id ? accountView(r) : x);
      renderManage();
      notice(`已将「${a.name}」同时出图数设为 ${limit} 张（范围 1～20，Image MCP 动态同步生效）。`);
    } else {
      await call(action === 'delete' ? 'DELETE' : 'PATCH', `/accounts/${id}`, {
        expected_revision: a.revision,
        ...(action === 'toggle' ? { status: a.status === 'active' ? 'disabled' : 'active' } : {}),
      });
    }
  } catch (e) {
    failed = true;
    notice(errorText(e));
  } finally {
    busy = false;
    if (!failed && !['update', 'concurrency'].includes(action)) await load();
  }
}

function previewConcurrency(id, rawVal) {
  const a = accounts.find(x => x.id === id);
  if (!a) return;
  const val = clampConcurrency(rawVal);
  a.concurrentLimit = val;
  const r = $(`input[data-concurrency-range="${id}"]`), n = $(`input[data-concurrency-number="${id}"]`);
  if (r && r.value !== String(val)) r.value = String(val);
  if (n && document.activeElement !== n) n.value = String(val);
  r?.closest('.concurrency-control')?.querySelectorAll('.concurrency-tick').forEach(el => el.classList.toggle('active', Number(el.dataset.tickVal) === val));
  const sec = r?.closest('section.card');
  const subline = sec?.querySelector('.section-head .subline');
  if (subline) subline.textContent = `${a.auth} · Proxy：${proxyLabel(a)} · 出图并发：同时出 ${val} 图（最大 20）`;
  const sub = r?.closest('.c-facts > div')?.querySelector('.sub');
  if (sub) sub.textContent = `当前生效：同时出 ${val} 图 · Image MCP 动态同步`;
}

function syncFormConcurrency(rawVal, clampInput) {
  const val = clampConcurrency(rawVal);
  const r = $('[data-form-concurrency-range]'), n = $('[data-form-concurrency-number]');
  if (r) r.value = String(val);
  if (n && (clampInput || document.activeElement !== n)) n.value = String(val);
  r?.closest('.concurrency-control')?.querySelectorAll('.concurrency-tick').forEach(el => el.classList.toggle('active', Number(el.dataset.tickVal) === val));
}

async function save(event) {
  event.preventDefault();
  if (busy || composing || !visible || disposed) return;
  const data = new FormData(event.target), fresh = editor === 'new';
  const existing = accounts.find(a => a.id === editor);
  const key = String(data.get('key') || '');
  $('[name=key]').value = '';
  busy = true;
  const submit = event.target.querySelector('[type=submit]');
  submit.disabled = true;
  try {
    const proxy = selectedProxy(data.get('proxy'));
    let revision = existing?.revision;
    if (!fresh && (key || data.get('url') !== existing.url || data.get('proxy') !== proxyValue(existing))) {
      const r = await call('PUT', `/accounts/${editor}/credential`, {
        ...(key ? { api_key: key } : {}),
        api_url: String(data.get('url')),
        proxy,
        expected_revision: revision,
      });
      revision = r.account.revision;
      existing.revision = revision;
      existing.url = r.account.api_url;
      existing.proxy = r.account.proxy.mode === 'direct' ? 'none' : r.account.proxy.proxy_id;
      existing.proxyRevision = r.account.proxy.revision;
    }
    const registration = {
      concurrent_limit: clampConcurrency(data.get('concurrent_limit') ?? 4),
      membership_tier: String(data.get('tier') || '').trim(),
      note: String(data.get('note') || '').trim(),
    };
    if (registration.membership_tier || registration.note) {
      registration.observed_at = new Date().toISOString();
    }
    const payload = {
      name: String(data.get('name') || '').trim() || 'APIMart 账号',
      status: fresh ? 'active' : existing.status,
      default: data.get('default') === 'yes',
      registration,
    };
    if (fresh) {
      await call('POST', '/accounts', { ...payload, operation_id: operation, api_url: data.get('url'), api_key: key, proxy });
    } else {
      await call('PATCH', `/accounts/${editor}`, { ...payload, expected_revision: revision });
    }
    busy = false;
    await navigate('/manage');
  } catch (e) {
    notice(errorText(e));
  } finally {
    busy = false;
    if (submit.isConnected) submit.disabled = false;
  }
}

function dispose() {
  disposed = true;
  ++generation;
  clearTimeout(timer);
  clearTimeout(searchTimer);
  clearTimeout(worksSearchTimer);
  clearTimeout(pollTimer);
  controller?.abort();
  events.abort();
  subscriptions.forEach(fn => fn?.());
}

if (!sdk?.app?.request || !sdk?.navigation || !bridge) {
  notice('请从 Studio 打开 APIMart。');
} else {
  const context = sdk.context.get();
  const identity = c => [c.stationId, c.installationId, c.organizationId, c.userId].join(':');
  document.documentElement.dataset.theme = sdk.theme.get();
  subscriptions.push(sdk.theme.subscribe(t => { document.documentElement.dataset.theme = t; }));
  subscriptions.push(sdk.context.subscribe(c => { if (identity(c) !== identity(context)) dispose(); }));
  subscriptions.push(sdk.navigation.subscribe(route));
  subscriptions.push(sdk.lifecycle.subscribe(e => {
    if (e === 'destroy') dispose();
    if (e === 'hidden') {
      visible = false;
      controller?.abort();
      clearTimeout(timer);
      clearTimeout(pollTimer);
    }
    if (e === 'active') {
      visible = true;
      void load();
      scheduleActivePoll();
    }
  }));

  document.addEventListener('compositionstart', () => { composing = true; }, { signal: events.signal });
  document.addEventListener('compositionend', e => {
    composing = false;
    if (e.target.id === 'search') {
      search = e.target.value;
      offset = 0;
      void load();
    } else if (e.target.id === 'worksSearch') {
      worksSearchText = e.target.value;
      setWorksCleanNotice('');
      renderWorks();
    }
  }, { signal: events.signal });

  document.addEventListener('submit', e => {
    if (e.target.id === 'edit-form') void save(e);
  }, { signal: events.signal });

  document.addEventListener('dblclick', e => {
    const cell = e.target.closest('[data-cell-idx]');
    if (cell) {
      selectedCellIdx = Number(cell.dataset.cellIdx);
      stageView = 'single';
      renderStage();
    }
  }, { signal: events.signal });

  document.addEventListener('keydown', e => {
    if (disposed || !visible || activePage !== 'studio' || stageView !== 'single') return;
    const tag = (e.target?.tagName || '').toLowerCase();
    if (tag === 'input' || tag === 'textarea' || tag === 'select' || e.target?.isContentEditable) return;
    if (e.key === 'ArrowLeft') {
      e.preventDefault();
      stepSingleCandidate(-1);
    } else if (e.key === 'ArrowRight') {
      e.preventDefault();
      stepSingleCandidate(1);
    }
  }, { signal: events.signal });

  document.addEventListener('paste', e => {
    if (disposed || !visible || activePage !== 'studio' || studioMode !== 'edit') return;
    const items = Array.from(e.clipboardData?.items || []);
    const imgFiles = items.filter(it => it.kind === 'file' && /^image\/(png|jpeg|webp)$/i.test(it.type)).map(it => it.getAsFile()).filter(Boolean);
    if (imgFiles.length) {
      e.preventDefault();
      void uploadReferenceFiles(imgFiles);
    }
  }, { signal: events.signal });

  document.addEventListener('input', e => {
    if (e.target.id === 'worksSearch' && !composing) {
      worksSearchText = e.target.value;
      setWorksCleanNotice('');
      clearTimeout(worksSearchTimer);
      worksSearchTimer = setTimeout(renderWorks, 120);
      return;
    }
    if (e.target.id === 'projectIdInput') {
      projectIdTouched = true;
      return;
    }
    if (e.target.id === 'promptInput') {
      const pVal = e.target.value || '';
      if ($('#promptCount')) $('#promptCount').textContent = `${pVal.length} / 16000`;
      return;
    }
    if (e.target.id === 'search' && !composing) {
      search = e.target.value;
      offset = 0;
      clearTimeout(searchTimer);
      searchTimer = setTimeout(load, 250);
      return;
    }
    if (e.target.dataset?.concurrencyRange) {
      const id = e.target.dataset.concurrencyRange, n = $(`input[data-concurrency-number="${id}"]`);
      if (n) n.value = e.target.value;
      previewConcurrency(id, e.target.value);
      return;
    }
    if (e.target.dataset?.concurrencyNumber && e.target.value !== '') {
      const v = Number(e.target.value);
      if (Number.isFinite(v) && v >= 1 && v <= 20) previewConcurrency(e.target.dataset.concurrencyNumber, v);
      return;
    }
    if (e.target.hasAttribute?.('data-form-concurrency-range')) {
      syncFormConcurrency(e.target.value, true);
      return;
    }
    if (e.target.hasAttribute?.('data-form-concurrency-number') && e.target.value !== '') {
      const v = Number(e.target.value);
      if (Number.isFinite(v) && v >= 1 && v <= 20) syncFormConcurrency(v, false);
    }
  }, { signal: events.signal });

  document.addEventListener('change', e => {
    if (e.target.closest?.('#cleanup-dialog')) {
      syncCleanupDialogUI();
      return;
    }
    const id = e.target.id, v = e.target.value;
    if (id === 'worksModelFilter') { worksModel = v; setWorksCleanNotice(''); renderWorks(); return; }
    if (id === 'worksModeFilter') { worksMode = v; setWorksCleanNotice(''); renderWorks(); return; }
    if (id === 'modelSelect') { selectedModel = v; syncStudioUI(); return; }
    if (id === 'accountSelect') { selectedAccountId = v; return; }
    if (id === 'localFileInput') {
      const files = e.target.files;
      if (files?.length) void uploadReferenceFiles(files);
      e.target.value = '';
      return;
    }
    if (e.target.dataset?.concurrencyRange) {
      void mutate('concurrency', e.target.dataset.concurrencyRange, e.target.value);
      return;
    }
    if (e.target.dataset?.concurrencyNumber) {
      const c = clampConcurrency(e.target.value);
      e.target.value = String(c);
      void mutate('concurrency', e.target.dataset.concurrencyNumber, c);
      return;
    }
    if (e.target.hasAttribute?.('data-form-concurrency-number')) {
      syncFormConcurrency(e.target.value, true);
      return;
    }
    if (!['filter', 'account-filter', 'from-date', 'to-date', 'media'].includes(id)) return;
    if (id === 'filter') filter = v;
    if (id === 'account-filter') accountFilter = v;
    if (id === 'from-date') fromDate = v;
    if (id === 'to-date') toDate = v;
    if (id === 'media') media = v;
    offset = 0;
    void load();
  }, { signal: events.signal });

  document.addEventListener('click', async e => {
    if (disposed || !visible) return;

    // Lightbox open / close
    if (e.target.id === 'singleStageImg' && e.target.src) {
      const dlg = $('#lightbox-dialog');
      if (dlg) {
        $('#lightboxImg').src = e.target.src;
        $('#lightboxCaption').textContent = $('#stageMeta')?.textContent || '';
        dlg.showModal();
      }
      return;
    }
    if (e.target.id === 'closeLightboxBtn' || e.target.id === 'lightbox-dialog') {
      $('#lightbox-dialog')?.close();
      return;
    }

    // Top-level 3-page navigation
    const pageBtn = e.target.closest('[data-page]');
    if (pageBtn) {
      await switchPage(pageBtn.dataset.page, manageSub);
      return;
    }
    if (e.target.closest('#goStudioBtn') || e.target.closest('[data-goto-studio]')) {
      await switchPage('studio');
      return;
    }
    if (e.target.closest('#jumpWorksBtn')) {
      await switchPage('works');
      return;
    }
    if (e.target.closest('#worksCleanOpenBtn')) {
      openCleanupDialog();
      return;
    }
    if (e.target.closest('#cleanupCancelBtn')) {
      if (!cleanupBusy) $('#cleanup-dialog')?.close();
      return;
    }
    if (e.target.closest('#cleanupConfirmBtn')) {
      await applyWorksCleanup();
      return;
    }
    if (e.target.closest('#worksReloadBtn')) {
      readFailures = 0;
      thumbFailed.clear();
      setWorksCleanNotice('');
      await load();
      return;
    }

    // Works status filter chip
    const wStateBtn = e.target.closest('[data-wstate]');
    if (wStateBtn) {
      worksStateTab = wStateBtn.dataset.wstate;
      setWorksCleanNotice('');
      renderWorks();
      return;
    }

    // Works card hover "✎ 编辑此图"
    const editWorkBtn = e.target.closest('[data-work-edit]');
    if (editWorkBtn) {
      e.stopPropagation();
      const w = worksItems.find(x => x.call_id === editWorkBtn.dataset.workEdit);
      if (w) {
        library.remember();
        hydrateWorkToStudio(w, true);
        await switchPage('studio');
      }
      return;
    }

    // Works card click -> open in Studio & hydrate
    const openWorkCard = e.target.closest('[data-work-open]');
    if (openWorkCard) {
      const w = worksItems.find(x => x.call_id === openWorkCard.dataset.workOpen);
      if (w) {
        { activeWorkId = w.call_id; selectedCellIdx = 0; renderStage(); }
        await switchPage('studio');
      }
      return;
    }

    if (e.target.closest('[data-close-feedback]')) {
      showSubmitFeedback('');
      return;
    }

    // Studio mode tabs (创建图像 | 编辑图像)
    const modeBtn = e.target.closest('[data-mode]');
    if (modeBtn) {
      showSubmitFeedback('');
      library.switchMode(modeBtn.dataset.mode);
      syncStudioUI();
      return;
    }

    // Studio mutually exclusive parameter drawers
    const popBtn = e.target.closest('[data-pop]');
    if (popBtn) {
      toggleParamDrawer(popBtn.dataset.pop);
      return;
    }
    const ratioBtn = e.target.closest('[data-ratio]');
    if (ratioBtn) {
      selectedRatio = ratioBtn.dataset.ratio;
      syncStudioUI();
      return;
    }
    const speedBtn = e.target.closest('[data-speed]');
    if (speedBtn) {
      selectedSpeed = speedBtn.dataset.speed;
      syncStudioUI();
      return;
    }
    if (e.target.closest('#pillRaw')) { rawOn = !rawOn; syncStudioUI(); return; }
    if (e.target.closest('#pillHd')) { hdOn = !hdOn; syncStudioUI(); return; }
    if (e.target.closest('#pillThinking')) { thinkingOn = !thinkingOn; syncStudioUI(); return; }

    // Reference image upload / pick / delete / mention
    if (e.target.closest('#tileAddBtn')) {
      $('#localFileInput')?.click();
      return;
    }
    if (e.target.closest('#openHistoryDrawerBtn')) {
      const d = $('#historyDrawer');
      if (d) {
        d.hidden = !d.hidden;
        if (!d.hidden) {
          const completedWorks = worksItems.filter(w => !w.gallery_hidden && w.state === 'completed').slice(0, 24);
          enqueueThumbLoads(completedWorks);
        }
      }
      resize();
      return;
    }
    if (e.target.closest('#clearRefsBtn')) {
      studioRefs = [];
      syncStudioUI();
      return;
    }
    if (e.target.closest('#clearPromptBtn')) {
      if ($('#promptInput')) $('#promptInput').value = '';
      syncStudioUI();
      return;
    }
    const pickWork = e.target.closest('[data-pick-work]');
    if (pickWork && studioRefs.length < 4) {
      const w = worksItems.find(x => x.call_id === pickWork.dataset.pickWork);
      if (w && w.state === 'completed') {
        studioRefs.push(makeWorkRef(w));
        syncStudioUI();
      }
      return;
    }
    const delRef = e.target.closest('[data-del-ref]');
    if (delRef) {
      studioRefs.splice(Number(delRef.dataset.delRef), 1);
      syncStudioUI();
      return;
    }
    const mention = e.target.closest('[data-mention]');
    if (mention) {
      const ta = $('#promptInput');
      if (ta) {
        const token = mention.dataset.mention;
        const prefix = ta.value && !/\s$/.test(ta.value) ? ' ' : '';
        ta.value = `${ta.value}${prefix}${token} `;
        ta.focus();
        syncStudioUI();
      }
      return;
    }

    // Studio submit & stage actions & filmstrip
    const cell = e.target.closest('[data-cell-idx]');
    if (cell) {
      selectedCellIdx = Number(cell.dataset.cellIdx);
      renderStage();
      return;
    }
    const sview = e.target.closest('[data-sview]');
    if (sview) {
      stageView = sview.dataset.sview;
      renderStage();
      return;
    }
    if (e.target.closest('#singlePrevBtn')) {
      stepSingleCandidate(-1);
      return;
    }
    if (e.target.closest('#singleNextBtn')) {
      stepSingleCandidate(1);
      return;
    }
    const sdot = e.target.closest('[data-single-dot]');
    if (sdot) {
      selectedCellIdx = Number(sdot.dataset.singleDot);
      stageView = 'single';
      renderStage();
      return;
    }
    if (e.target.closest('#submitBtn')) {
      await submitStudioGeneration();
      return;
    }
    if (e.target.closest('#continueEditBtn')) {
      const cur = worksItems.find(w => w.call_id === activeWorkId && w.state === 'completed');
      if (cur) {
        library.remember();
        studioMode = 'edit';
        library.restore(true);
        studioRefs = [makeWorkRef(cur, selectedCellIdx)];
        syncStudioUI();
      }
      return;
    }
    const film = e.target.closest('[data-film-id]');
    if (film) {
      const w = worksItems.find(x => x.call_id === film.dataset.filmId);
      if (w) { activeWorkId = w.call_id; selectedCellIdx = 0; renderStage(); }
      return;
    }

    // Manage sub-tabs (账号与并发 | 调用结算日志)
    const msub = e.target.closest('[data-msub]');
    if (msub) {
      await switchPage('manage', msub.dataset.msub);
      return;
    }

    // Concurrency scale ticks
    const tick = e.target.closest?.('.concurrency-tick');
    if (tick && !busy) {
      if (tick.dataset.tickAccount) {
        previewConcurrency(tick.dataset.tickAccount, tick.dataset.tickVal);
        await mutate('concurrency', tick.dataset.tickAccount, tick.dataset.tickVal);
        return;
      }
      if (tick.dataset.formTick) {
        syncFormConcurrency(tick.dataset.tickVal, true);
        return;
      }
    }

    const el = e.target.closest('button,a');
    if (!el || busy) return;
    if (el.dataset.route !== undefined) {
      e.preventDefault();
      await navigate(el.dataset.route);
      return;
    }
    if (el.hasAttribute('data-new')) {
      returnFocus = '[data-new]';
      await navigate('/accounts/new');
      return;
    }
    if (el.dataset.edit) {
      returnFocus = `[data-edit="${el.dataset.edit}"]`;
      await navigate(`/accounts/${el.dataset.edit}/edit`);
      return;
    }
    if (el.dataset.update) await mutate('update', el.dataset.update);
    if (el.dataset.toggle) await mutate('toggle', el.dataset.toggle);
    if (el.dataset.delete) {
      deleting = el.dataset.delete;
      $('#archive-dialog').showModal();
    }
    if (el.hasAttribute('data-close')) $('#archive-dialog').close();
    if (el.id === 'confirm-archive') {
      $('#archive-dialog').close();
      await mutate('delete', deleting);
    }
    if (el.hasAttribute('data-reload')) {
      readFailures = 0;
      await load();
    }
    if (el.hasAttribute('data-prev')) {
      offset = Math.max(0, offset - 50);
      await load();
    }
    if (el.hasAttribute('data-next')) {
      offset += 50;
      await load();
    }
  }, { signal: events.signal });

  $('#cleanup-dialog')?.addEventListener('cancel', e => {
    if (cleanupBusy) e.preventDefault();
  }, { signal: events.signal });

  window.addEventListener('offline', () => {
    notice('网络已断开，表单内容已保留。恢复连接后请手动保存。');
  }, { signal: events.signal });

  const observer = new ResizeObserver(resize);
  observer.observe($('#app'));
  subscriptions.push(() => observer.disconnect());
  bridge.ready();
  void route(sdk.navigation.get());
}
