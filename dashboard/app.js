/**
 * DGZX 2025 · 东莞中学莞城本部数字重建协作平台
 * Pure Vanilla ES Module · Zero-Build CAD & Mission Control UI
 */

const STORAGE_KEYS = {
  token: 'dgzx_hub_token',
  baseUrl: 'dgzx_hub_base_url',
  reviewer: 'dgzx_reviewer_name',
};

const STAGE_META = {
  evidence_scout: { label: '全网/公众号补证', short: 'evidence_scout' },
  geometry_fit: { label: '点云几何拟合', short: 'geometry_fit' },
  astra_model: { label: '6.3 Astra 建模', short: 'astra_model' },
  diagnose_render: { label: '投影叠加诊断', short: 'diagnose_render' },
  blind_critic: { label: '独立盲审复核', short: 'blind_critic' },
  github_check: { label: 'GitHub PR 检查', short: 'github_check' },
};

const SOURCE_META = {
  wechat_mp: { label: '微信公众号', cls: 'badge-ok' },
  web_search: { label: '全网检索', cls: 'badge-accent' },
  aerial: { label: '本地航拍', cls: 'badge-mono' },
  alumni_upload: { label: '校友实拍', cls: 'badge-astra' },
  official_doc: { label: '官方图纸/公文', cls: 'badge-warn' },
};

const STATUS_META = {
  pending: { label: '待认领', cls: 'badge-warn' },
  queued: { label: '排队中', cls: 'badge-warn' },
  running: { label: '运行中', cls: 'badge-accent' },
  in_progress: { label: '重建中', cls: 'badge-accent' },
  done: { label: '已完成', cls: 'badge-ok' },
  verified: { label: '已核验', cls: 'badge-ok' },
  approved: { label: '已通过', cls: 'badge-ok' },
  review: { label: '待复核', cls: 'badge-warn' },
  failed: { label: '失败', cls: 'badge-danger' },
  blocked: { label: '已阻塞', cls: 'badge-danger' },
  rejected: { label: '已驳回', cls: 'badge-danger' },
  needs_datum_check: { label: '基准告警', cls: 'badge-warn' },
  needs_evidence: { label: '待补证', cls: 'badge-warn' },
};

const state = {
  activeTab: 'overview',
  health: null,
  overview: null,
  buildings: [],
  workers: [],
  tasks: [],
  evidence: [],
  pendingCaptures: [],
  pendingCapturesAvailable: true,
  submissions: [],
  selectedBuildingCode: null,
  evidenceViewMode: 'grid',
  ws: null,
  wsStatus: 'connecting', // 'ws' | 'poll' | 'offline'
  wsPaused: false,
  wsReconnectAttempt: 0,
  wsReconnectTimer: null,
  pollTimer: null,
  refreshDebounceTimer: null,
  liveLogs: [],
  mapTransform: { scale: 1, tx: 0, ty: 0 },
  mapProjection: null,
  mapDrag: null,
  loading: false,
};

// ============================================================================
// DOM & Formatting Helpers
// ============================================================================

const $ = (id) => document.getElementById(id);

function escapeHtml(str) {
  if (str === null || str === undefined) return '';
  return String(str)
    .replace(/&/g, '&amp;')
    .replace(/</g, '&lt;')
    .replace(/>/g, '&gt;')
    .replace(/"/g, '&quot;')
    .replace(/'/g, '&#39;');
}

function getBaseUrl() {
  const raw = (localStorage.getItem(STORAGE_KEYS.baseUrl) || '').trim();
  return raw.replace(/\/+$/, '');
}

function getToken() {
  return (localStorage.getItem(STORAGE_KEYS.token) || '').trim();
}

function getReviewer() {
  return (localStorage.getItem(STORAGE_KEYS.reviewer) || 'maintainer').trim() || 'maintainer';
}

function apiUrl(path) {
  const base = getBaseUrl();
  if (!path.startsWith('/')) path = '/' + path;
  return base ? `${base}${path}` : path;
}

function assetUrl(shaOrUrl) {
  if (!shaOrUrl) return '';
  if (shaOrUrl.startsWith('http://') || shaOrUrl.startsWith('https://') || shaOrUrl.startsWith('/')) {
    return shaOrUrl.startsWith('/') ? apiUrl(shaOrUrl) : shaOrUrl;
  }
  return apiUrl(`/api/assets/${encodeURIComponent(shaOrUrl)}`);
}

function extractList(data, fallbackKeys = ['items', 'data']) {
  if (Array.isArray(data)) return data;
  if (data && typeof data === 'object') {
    for (const k of fallbackKeys) {
      if (Array.isArray(data[k])) return data[k];
    }
  }
  return [];
}

function fmtNum(val, digits = 2, suffix = '') {
  if (val === null || val === undefined || Number.isNaN(Number(val))) return '—';
  return `${Number(val).toFixed(digits)}${suffix}`;
}

function fmtSigned(val, digits = 2, suffix = '') {
  if (val === null || val === undefined || Number.isNaN(Number(val))) return '—';
  const n = Number(val);
  return `${n >= 0 ? '+' : ''}${n.toFixed(digits)}${suffix}`;
}

function fmtTime(iso) {
  if (!iso) return '—';
  const d = new Date(iso);
  if (Number.isNaN(d.getTime())) return String(iso).slice(0, 19);
  const pad = (n) => String(n).padStart(2, '0');
  return `${pad(d.getMonth() + 1)}-${pad(d.getDate())} ${pad(d.getHours())}:${pad(d.getMinutes())}:${pad(d.getSeconds())}`;
}

function fmtShortClock(iso) {
  const d = iso ? new Date(iso) : new Date();
  if (Number.isNaN(d.getTime())) return '--:--:--';
  return d.toTimeString().slice(0, 8);
}

function fmtLeaseCountdown(iso) {
  if (!iso) return '—';
  const target = new Date(iso).getTime();
  if (Number.isNaN(target)) return '—';
  const diffSec = Math.floor((target - Date.now()) / 1000);
  if (diffSec <= 0) return '已过期';
  const mins = Math.floor(diffSec / 60);
  const secs = diffSec % 60;
  return `${String(mins).padStart(2, '0')}:${String(secs).padStart(2, '0')}`;
}

function hasDatumWarning(b) {
  if (!b) return false;
  if (b.datum_warning) return true;
  if (b.datum_shift_m !== null && b.datum_shift_m !== undefined && Math.abs(Number(b.datum_shift_m)) >= 0.25) {
    return true;
  }
  return false;
}

function renderStatusBadge(status) {
  const key = String(status || 'pending').toLowerCase();
  const meta = STATUS_META[key] || { label: status || '未知', cls: '' };
  return `<span class="badge ${meta.cls}">${escapeHtml(meta.label)}</span>`;
}

function renderStageBadge(stage) {
  const key = String(stage || 'unknown');
  const meta = STAGE_META[key] || { label: key, short: key };
  return `<span class="badge badge-mono stage-${escapeHtml(key)}" title="${escapeHtml(meta.short)}">${escapeHtml(meta.label)}</span>`;
}

// ============================================================================
// Toast Notification System (Sonner-inspired, pauses on hover/hidden tab)
// ============================================================================

function showToast(message, type = 'info', durationMs = 4200) {
  const stack = $('toast-stack');
  if (!stack) return;

  const toast = document.createElement('div');
  toast.className = `toast toast-${type}`;
  toast.innerHTML = `
    <div>${escapeHtml(message)}</div>
    <button class="toast-close" type="button" aria-label="关闭通知">✕</button>
  `;

  let remaining = durationMs;
  let timer = null;
  let startedAt = Date.now();

  const dismiss = () => {
    if (timer) clearTimeout(timer);
    toast.classList.add('is-leaving');
    setTimeout(() => toast.remove(), 200);
  };

  const startTimer = () => {
    startedAt = Date.now();
    timer = setTimeout(dismiss, remaining);
  };

  const pauseTimer = () => {
    if (timer) clearTimeout(timer);
    remaining = Math.max(400, remaining - (Date.now() - startedAt));
  };

  toast.querySelector('.toast-close').addEventListener('click', dismiss);
  toast.addEventListener('mouseenter', pauseTimer);
  toast.addEventListener('mouseleave', startTimer);

  stack.appendChild(toast);
  while (stack.children.length > 5) {
    stack.firstElementChild.remove();
  }
  startTimer();
}

// ============================================================================
// HTTP API Client
// ============================================================================

async function apiRequest(path, options = {}) {
  const headers = {
    Accept: 'application/json',
    ...(options.headers || {}),
  };
  const token = getToken();
  if (token) {
    headers.Authorization = `Bearer ${token}`;
  }
  if (options.body && !(options.body instanceof FormData) && !headers['Content-Type']) {
    headers['Content-Type'] = 'application/json';
  }

  const res = await fetch(apiUrl(path), {
    ...options,
    headers,
  });

  if (!res.ok) {
    let detail = `HTTP ${res.status}`;
    try {
      const errData = await res.json();
      if (typeof errData.detail === 'string') {
        detail = errData.detail;
      } else if (Array.isArray(errData.detail)) {
        detail = errData.detail.map((d) => `${(d.loc || []).join('.')}: ${d.msg}`).join('; ');
      } else if (errData.message) {
        detail = errData.message;
      }
    } catch {
      // keep status text
    }
    if (res.status === 401 || res.status === 403) {
      detail = `鉴权失败 (${res.status})：请点击右上角「令牌」配置有效 DGZX_TOKEN。${detail}`;
    }
    throw new Error(detail);
  }

  const ct = res.headers.get('content-type') || '';
  if (ct.includes('application/json')) {
    return res.json();
  }
  return res.text();
}

// ============================================================================
// Data Fetching & Synchronization
// ============================================================================

async function refreshAll({ silent = false } = {}) {
  if (state.loading && silent) return;
  state.loading = true;

  try {
    const [healthRes, overviewRes, buildingsRes, workersRes, tasksRes, evidenceRes, submissionsRes, pendingCapRes] =
      await Promise.allSettled([
        apiRequest('/api/health'),
        apiRequest('/api/overview'),
        apiRequest('/api/buildings'),
        apiRequest('/api/workers'),
        apiRequest('/api/tasks'),
        apiRequest('/api/evidence'),
        apiRequest('/api/submissions'),
        apiRequest('/api/evidence/pending-captures'),
      ]);

    let anySuccess = false;

    if (healthRes.status === 'fulfilled') {
      state.health = healthRes.value;
      anySuccess = true;
    }
    if (overviewRes.status === 'fulfilled') {
      state.overview = overviewRes.value;
      anySuccess = true;
    }
    if (buildingsRes.status === 'fulfilled') {
      state.buildings = extractList(buildingsRes.value, ['buildings', 'items']);
      anySuccess = true;
    } else if (state.overview?.buildings) {
      state.buildings = state.overview.buildings;
    }

    // Prefer overview.buildings when it carries richer aggregated stats, else merge
    if (state.overview?.buildings?.length) {
      state.buildings = state.overview.buildings;
    }

    if (workersRes.status === 'fulfilled') {
      state.workers = extractList(workersRes.value, ['workers', 'items']);
      anySuccess = true;
    }
    if (tasksRes.status === 'fulfilled') {
      state.tasks = extractList(tasksRes.value, ['tasks', 'items']);
      anySuccess = true;
    }
    if (evidenceRes.status === 'fulfilled') {
      state.evidence = extractList(evidenceRes.value, ['evidence', 'items']);
      anySuccess = true;
    }
    if (submissionsRes.status === 'fulfilled') {
      state.submissions = extractList(submissionsRes.value, ['submissions', 'items']);
      anySuccess = true;
    }
    if (pendingCapRes.status === 'fulfilled') {
      state.pendingCapturesAvailable = true;
      state.pendingCaptures = extractList(pendingCapRes.value, ['items']);
    } else {
      state.pendingCapturesAvailable = false;
      state.pendingCaptures = [];
    }

    if (!anySuccess) {
      updateConnectionPill('offline', 'Hub 无法连接');
      if (!silent) showToast('无法连接到 DGZX Hub 后端，请确认服务已启动', 'err');
    } else if (state.wsStatus !== 'ws') {
      updateConnectionPill('poll', '轮询同步中');
    }

    // Auto-select first building with datum warning or first building on initial load
    if (!state.selectedBuildingCode && state.buildings.length > 0) {
      const flagged = state.buildings.find((b) => hasDatumWarning(b));
      state.selectedBuildingCode = (flagged || state.buildings[0]).code;
    }

    syncBuildingSelectOptions();
    renderAll();
  } catch (err) {
    if (!silent) showToast(`同步失败：${err.message}`, 'err');
  } finally {
    state.loading = false;
  }
}

function scheduleDebouncedRefresh() {
  if (state.refreshDebounceTimer) clearTimeout(state.refreshDebounceTimer);
  state.refreshDebounceTimer = setTimeout(() => {
    refreshAll({ silent: true });
  }, 320);
}

// ============================================================================
// WebSocket /ws/live with Auto-Reconnect & Polling Fallback
// ============================================================================

function updateConnectionPill(mode, text) {
  state.wsStatus = mode;
  const pill = $('conn-pill');
  const label = $('conn-text');
  if (!pill || !label) return;
  pill.classList.remove('is-ws', 'is-poll', 'is-offline');
  pill.classList.add(mode === 'ws' ? 'is-ws' : mode === 'poll' ? 'is-poll' : 'is-offline');
  label.textContent = text;
}

function appendLiveLog(eventType, summary, tone = 'info', timestamp = null) {
  const entry = {
    time: fmtShortClock(timestamp),
    type: eventType || 'event',
    summary: summary || '',
    tone,
  };
  state.liveLogs.unshift(entry);
  if (state.liveLogs.length > 180) {
    state.liveLogs.length = 180;
  }
  if (!state.wsPaused) {
    renderLiveLog();
  }
}

function renderLiveLog() {
  const el = $('live-log');
  if (!el) return;
  if (state.liveLogs.length === 0) {
    el.innerHTML = '<div class="log-line log-muted">暂无实时事件，等待节点心跳或任务调度…</div>';
    return;
  }
  el.innerHTML = state.liveLogs
    .map(
      (item) => `
      <div class="log-line is-${escapeHtml(item.tone)}">
        <span style="color:var(--text-muted)">[${escapeHtml(item.time)}]</span>
        <span style="color:var(--cyan)">${escapeHtml(item.type)}</span>
        <span>${escapeHtml(item.summary)}</span>
      </div>`
    )
    .join('');
}

function startPolling(intervalMs) {
  if (state.pollTimer) clearInterval(state.pollTimer);
  state.pollTimer = setInterval(() => {
    if (!document.hidden) {
      refreshAll({ silent: true });
    }
  }, intervalMs);
}

function connectWebSocket() {
  if (state.ws) {
    try {
      state.ws.onclose = null;
      state.ws.close();
    } catch {
      // ignore
    }
    state.ws = null;
  }

  let wsUrl;
  const base = getBaseUrl();
  if (base) {
    const u = new URL(base);
    u.protocol = u.protocol === 'https:' ? 'wss:' : 'ws:';
    u.pathname = `${u.pathname.replace(/\/+$/, '')}/ws/live`;
    wsUrl = u.toString();
  } else {
    const proto = window.location.protocol === 'https:' ? 'wss:' : 'ws:';
    wsUrl = `${proto}//${window.location.host}/ws/live`;
  }

  const token = getToken();
  if (token) {
    const sep = wsUrl.includes('?') ? '&' : '?';
    wsUrl = `${wsUrl}${sep}token=${encodeURIComponent(token)}`;
  }

  const endpointEl = $('ws-endpoint-label');
  if (endpointEl) endpointEl.textContent = wsUrl.replace(/token=[^&]+/, 'token=***');

  let socket;
  try {
    socket = new WebSocket(wsUrl);
  } catch {
    updateConnectionPill('poll', '轮询模式');
    startPolling(10000);
    return;
  }

  state.ws = socket;

  socket.onopen = () => {
    state.wsReconnectAttempt = 0;
    updateConnectionPill('ws', 'WS 实时连接');
    appendLiveLog('ws.connected', '已建立实时状态广播流 /ws/live', 'ok');
    // Keep gentle 30s background reconciliation even while WS is open
    startPolling(30000);
  };

  socket.onmessage = (evt) => {
    let msg;
    try {
      msg = JSON.parse(evt.data);
    } catch {
      appendLiveLog('ws.raw', String(evt.data), 'info');
      return;
    }

    const evType = msg.event_type || msg.type || msg.event || 'hub.update';
    const summary =
      msg.summary ||
      msg.payload?.summary ||
      msg.message ||
      (msg.entity_id ? `${msg.entity_type || ''} ${msg.entity_id}`.trim() : msg.campus_name || JSON.stringify(msg.payload || msg).slice(0, 120));

    let tone = 'info';
    if (/fail|reject|error|expired|blocked/i.test(evType)) tone = 'err';
    else if (/warn|datum|claim|review/i.test(evType)) tone = 'warn';
    else if (/done|approve|complete|verified|register|connected/i.test(evType)) tone = 'ok';

    if (evType !== 'pong') {
      appendLiveLog(evType, summary, tone, msg.created_at || msg.ts || msg.timestamp);
    }

    if (!['ping', 'pong', 'connected', 'heartbeat_ack'].includes(evType)) {
      scheduleDebouncedRefresh();
    }
  };

  socket.onerror = () => {
    // onclose will handle reconnect
  };

  socket.onclose = () => {
    state.ws = null;
    updateConnectionPill('poll', '轮询回退中');
    startPolling(10000);

    const delay = Math.min(20000, 1500 * Math.pow(1.7, state.wsReconnectAttempt));
    state.wsReconnectAttempt += 1;
    appendLiveLog('ws.reconnect', `连接断开，${(delay / 1000).toFixed(1)}s 后自动重连（已启用 10s 轮询）`, 'warn');

    if (state.wsReconnectTimer) clearTimeout(state.wsReconnectTimer);
    state.wsReconnectTimer = setTimeout(connectWebSocket, delay);
  };
}

// ============================================================================
// Rendering: Header, KPI Strip, Health & Recent Events
// ============================================================================

function renderAll() {
  renderHeaderAndKpi();
  renderCampusMap();
  renderBuildingRibbon();
  renderBuildingDrawer();
  renderHealthPanel();
  renderOverviewEvents();
  renderWorkers();
  renderTasks();
  renderPendingCaptures();
  renderEvidence();
  renderSubmissions();
}

function renderHeaderAndKpi() {
  const ov = state.overview;
  const stats = ov?.stats || {};

  if (ov?.baseline_year) {
    $('hdr-baseline-year').textContent = `${ov.baseline_year} 现状基线`;
  }
  if (ov?.baseline_id) {
    $('hdr-baseline-id').textContent = ov.baseline_id;
  }

  // Buildings & Coverage
  const totalBuildings = stats.buildings_total ?? state.buildings.length;
  const doneBuildings = state.buildings.filter((b) => (b.coverage_pct || 0) >= 80 || b.status === 'verified' || b.status === 'done').length;
  const avgCov =
    stats.avg_coverage_pct !== undefined
      ? Number(stats.avg_coverage_pct)
      : state.buildings.length
        ? state.buildings.reduce((acc, b) => acc + Number(b.coverage_pct || 0), 0) / state.buildings.length
        : 0;
  const datumWarnCount = state.buildings.filter((b) => hasDatumWarning(b)).length;

  $('kpi-buildings-ratio').textContent = `${doneBuildings} / ${totalBuildings} 栋达标`;
  $('kpi-coverage-avg').textContent = `${avgCov.toFixed(1)}%`;
  $('kpi-buildings-sub').textContent = datumWarnCount > 0 ? `含 ${datumWarnCount} 处 ΔZ 基准警告` : `全校 ${totalBuildings} 栋目标建档`;
  $('kpi-coverage-bar').style.width = `${Math.max(0, Math.min(100, avgCov))}%`;

  // Workers
  const onlineWorkers = stats.workers_online ?? state.workers.filter((w) => w.status !== 'offline').length;
  const totalWorkers = stats.workers_total ?? state.workers.length;
  const astraWorkers = state.workers.filter(
    (w) => w.status !== 'offline' && String(w.model_name || '').toLowerCase().includes('astra')
  ).length;
  $('kpi-workers-online').textContent = String(onlineWorkers);
  $('kpi-workers-sub').textContent = `Astra 在线 ${astraWorkers} · 总注册 ${totalWorkers}`;

  // Tasks
  const pendingT = stats.tasks_pending ?? state.tasks.filter((t) => t.status === 'pending').length;
  const runningT = stats.tasks_running ?? state.tasks.filter((t) => t.status === 'running').length;
  const blockedT = stats.tasks_blocked ?? state.tasks.filter((t) => t.status === 'blocked').length;
  const doneT = stats.tasks_done ?? state.tasks.filter((t) => t.status === 'done').length;
  $('kpi-tasks-active').textContent = String(pendingT + runningT);
  $('kpi-tasks-done').textContent = `已完成 ${doneT}`;
  $('kpi-tasks-sub').textContent = `待领 ${pendingT} · 运行 ${runningT} · 阻塞 ${blockedT}`;
  $('tab-count-tasks').textContent = String(pendingT + runningT);

  // Evidence
  const evTotal = stats.evidence_total ?? state.evidence.length;
  const evVerified = stats.evidence_verified ?? state.evidence.filter((e) => e.campus_verified).length;
  const aerialCnt = state.evidence.filter((e) => e.source_type === 'aerial').length;
  const wxCnt = state.evidence.filter((e) => e.source_type === 'wechat_mp').length;
  const webCnt = state.evidence.filter((e) => !['aerial', 'wechat_mp'].includes(e.source_type)).length;
  $('kpi-evidence-verified').textContent = String(evVerified);
  $('kpi-evidence-total').textContent = `总入池 ${evTotal}`;
  $('kpi-evidence-sub').textContent = `航拍 ${aerialCnt} · 公众号 ${wxCnt} · 全网 ${webCnt}`;
  $('tab-count-evidence').textContent = String(evTotal);

  // Submissions
  const subPending = stats.submissions_pending ?? state.submissions.filter((s) => s.status === 'pending').length;
  const subApproved = stats.submissions_approved ?? state.submissions.filter((s) => s.status === 'approved').length;
  $('kpi-submissions-pending').textContent = String(subPending);
  $('kpi-submissions-sub').textContent = subPending > 0 ? `已合入 ${subApproved} · 点击立即盲审` : `已合入 ${subApproved} · 暂无待审版本`;
  const subCountEl = $('tab-count-submissions');
  subCountEl.textContent = String(subPending);
  subCountEl.classList.toggle('has-items', subPending > 0);
  $('kpi-card-submissions').classList.toggle('has-pending', subPending > 0);

  // Datum HUD
  const datum = ov?.datum_summary || {};
  const baseZ = datum.roof_base_z_m ?? datum.base_z ?? datum.roof_base_z ?? 32.14;
  const unit = datum.unit || 'METRIC';
  const camsMeta = datum.cameras_registered ? ` · ${datum.cameras_registered} 机位` : '';
  const ptsMeta = datum.points3d_count ? ` · ${Number(datum.points3d_count).toLocaleString()} 点云` : '';
  $('map-datum-badge').textContent = `DATUM: ${unit} · BASE_Z ${baseZ}m${camsMeta}${ptsMeta}`;
}

function renderHealthPanel() {
  const h = state.health;
  const grid = $('health-grid');
  const badge = $('health-status-badge');
  if (!h) {
    badge.textContent = '离线';
    badge.className = 'badge badge-mono badge-danger';
    grid.innerHTML = `<div class="health-item"><span class="health-item-k">状态</span><span class="health-item-v">等待 /api/health 响应</span></div>`;
    return;
  }

  badge.textContent = h.data_ready ? '数据与引擎就绪' : '部分就绪';
  badge.className = `badge badge-mono ${h.data_ready ? 'badge-ok' : 'badge-warn'}`;

  const revShort = (h.revision || []).map((r) => String(r).slice(0, 10)).join(' / ') || '未计算';
  const items = [
    { k: 'Hub 版本 / 鉴权', v: `v${h.version || '0.1'} · ${h.allow_local_dashboard ? '本地直连允许' : '强制 Bearer'}` },
    { k: '摄影测量修订哈希', v: revShort },
    { k: 'Codex CLI (gpt-6.3-astra)', v: h.codex_exe ? `已发现 · ${h.codex_exe.split(/[\\/]/).slice(-2).join('/')}` : '未检测到 codex.exe' },
    { k: 'Blender / pycolmap', v: `${h.blender_exe ? 'Blender 5.3 就绪' : '未检测到 Blender'} · pycolmap ${h.pycolmap_available ? 'OK' : '未挂载'}` },
  ];

  grid.innerHTML = items
    .map(
      (it) => `
      <div class="health-item">
        <span class="health-item-k">${escapeHtml(it.k)}</span>
        <span class="health-item-v mono" title="${escapeHtml(it.v)}">${escapeHtml(it.v)}</span>
      </div>`
    )
    .join('');
}

function renderOverviewEvents() {
  const container = $('overview-recent-events');
  const events = state.overview?.recent_events || [];
  if (!events.length) {
    container.innerHTML = `<div class="empty-state compact"><p class="empty-desc">暂无审计事件记录</p></div>`;
    return;
  }
  container.innerHTML = events
    .slice(0, 8)
    .map(
      (ev) => `
      <div class="mini-event-row">
        <span class="mini-event-time mono">${escapeHtml(fmtShortClock(ev.created_at))}</span>
        <span class="badge badge-mono">${escapeHtml(ev.event_type)}</span>
        <span class="mini-event-msg" title="${escapeHtml(ev.summary)}">${escapeHtml(ev.summary || `${ev.entity_type} ${ev.entity_id}`)}</span>
      </div>`
    )
    .join('');
}

// ============================================================================
// Interactive 2D SVG Campus Map (东莞中学莞城本部)
// ============================================================================

function getBuildingPolygonPoints(b) {
  if (Array.isArray(b.polygon) && b.polygon.length >= 3) {
    return b.polygon.map((pt) => [Number(pt[0]), Number(pt[1])]).filter((pt) => Number.isFinite(pt[0]) && Number.isFinite(pt[1]));
  }
  if (b.world_bbox && typeof b.world_bbox === 'object') {
    const xmin = Number(b.world_bbox.xmin ?? b.world_bbox.x_min ?? b.world_bbox.min_x);
    const xmax = Number(b.world_bbox.xmax ?? b.world_bbox.x_max ?? b.world_bbox.max_x);
    const ymin = Number(b.world_bbox.ymin ?? b.world_bbox.y_min ?? b.world_bbox.min_y);
    const ymax = Number(b.world_bbox.ymax ?? b.world_bbox.y_max ?? b.world_bbox.max_y);
    if ([xmin, xmax, ymin, ymax].every(Number.isFinite)) {
      return [
        [xmin, ymin],
        [xmax, ymin],
        [xmax, ymax],
        [xmin, ymax],
      ];
    }
  }
  return [];
}

function computePolygonCentroid(pts) {
  if (!pts.length) return [0, 0];
  let sx = 0;
  let sy = 0;
  for (const [x, y] of pts) {
    sx += x;
    sy += y;
  }
  return [sx / pts.length, sy / pts.length];
}

function buildMapProjection(buildings, mapBounds) {
  const W = 900;
  const H = 580;
  const PAD = 58;

  let minX = Infinity;
  let maxX = -Infinity;
  let minY = Infinity;
  let maxY = -Infinity;

  for (const b of buildings) {
    for (const [x, y] of getBuildingPolygonPoints(b)) {
      if (x < minX) minX = x;
      if (x > maxX) maxX = x;
      if (y < minY) minY = y;
      if (y > maxY) maxY = y;
    }
  }

  // Respect explicit svg_viewbox or map_bounds if provided
  if (mapBounds && typeof mapBounds === 'object') {
    if (Array.isArray(mapBounds.svg_viewbox) && mapBounds.svg_viewbox.length === 4) {
      const [vx, vy, vw, vh] = mapBounds.svg_viewbox.map(Number);
      if ([vx, vy, vw, vh].every(Number.isFinite) && vw > 0 && vh > 0) {
        minX = vx;
        maxX = vx + vw;
        minY = vy;
        maxY = vy + vh;
      }
    } else {
      const bMinX = Number(mapBounds.xmin ?? mapBounds.x_min ?? mapBounds.min_x);
      const bMaxX = Number(mapBounds.xmax ?? mapBounds.x_max ?? mapBounds.max_x);
      const bMinY = Number(mapBounds.ymin ?? mapBounds.y_min ?? mapBounds.min_y);
      const bMaxY = Number(mapBounds.ymax ?? mapBounds.y_max ?? mapBounds.max_y);
      if ([bMinX, bMaxX, bMinY, bMaxY].every(Number.isFinite)) {
        minX = Number.isFinite(minX) ? Math.min(minX, bMinX) : bMinX;
        maxX = Number.isFinite(maxX) ? Math.max(maxX, bMaxX) : bMaxX;
        minY = Number.isFinite(minY) ? Math.min(minY, bMinY) : bMinY;
        maxY = Number.isFinite(maxY) ? Math.max(maxY, bMaxY) : bMaxY;
      }
    }
  }

  if (!Number.isFinite(minX) || maxX <= minX || maxY <= minY) {
    minX = -140;
    maxX = 160;
    minY = -190;
    maxY = 160;
  }

  // Determine whether Y increases upward (world metric) or downward (normalized screen coords)
  const isWorldMetric =
    mapBounds?.y_up === true ||
    mapBounds?.coord_system === 'world_metric' ||
    minX < 0 ||
    minY < 0;
  const yUp = mapBounds?.y_up === false ? false : isWorldMetric;

  const spanX = Math.max(1e-3, maxX - minX);
  const spanY = Math.max(1e-3, maxY - minY);
  const scale = Math.min((W - PAD * 2) / spanX, (H - PAD * 2) / spanY);
  const offsetX = (W - spanX * scale) / 2;
  const offsetY = (H - spanY * scale) / 2;

  const toSvg = (x, y) => {
    const sx = offsetX + (x - minX) * scale;
    const sy = yUp ? H - (offsetY + (y - minY) * scale) : offsetY + (y - minY) * scale;
    return [sx, sy];
  };

  const fromSvg = (sx, sy) => {
    const x = minX + (sx - offsetX) / scale;
    const y = yUp ? minY + (H - sy - offsetY) / scale : minY + (sy - offsetY) / scale;
    return [x, y];
  };

  return { W, H, minX, maxX, minY, maxY, yUp, isWorldMetric, scale, toSvg, fromSvg };
}

function getBuildingColors(b) {
  const warn = hasDatumWarning(b);
  const cov = Number(b.coverage_pct || 0);
  const status = String(b.status || '').toLowerCase();

  if (warn) {
    return { fill: '#f59e0b', fillOpacity: 0.24, stroke: '#fbbf24' };
  }
  if (cov >= 80 || status === 'verified' || status === 'done') {
    return { fill: '#22c55e', fillOpacity: 0.22, stroke: '#4ade80' };
  }
  if (b.tasks_running > 0 || cov > 0 || status === 'in_progress' || status === 'running') {
    return { fill: '#38bdf8', fillOpacity: 0.22, stroke: '#38bdf8' };
  }
  return { fill: '#64748b', fillOpacity: 0.18, stroke: '#94a3b8' };
}

function renderCampusMap() {
  const svg = $('campus-svg');
  const emptyEl = $('map-empty');
  if (!svg) return;

  const drawable = state.buildings.filter((b) => getBuildingPolygonPoints(b).length >= 3);
  if (!drawable.length) {
    svg.innerHTML = '';
    emptyEl.classList.remove('is-hidden');
    return;
  }
  emptyEl.classList.add('is-hidden');

  const proj = buildMapProjection(drawable, state.overview?.map_bounds);
  state.mapProjection = proj;

  const showDatum = $('map-toggle-datum')?.checked ?? true;
  const showLabels = $('map-toggle-labels')?.checked ?? true;

  const { scale, tx, ty } = state.mapTransform;

  // Build CAD coordinate grid
  const gridLines = [];
  const stepX = proj.maxX - proj.minX > 120 ? 50 : proj.maxX - proj.minX > 30 ? 10 : 0.2;
  const stepY = proj.maxY - proj.minY > 120 ? 50 : proj.maxY - proj.minY > 30 ? 10 : 0.2;

  const startX = Math.ceil(proj.minX / stepX) * stepX;
  for (let x = startX; x <= proj.maxX + 1e-6; x += stepX) {
    const [sx1, sy1] = proj.toSvg(x, proj.minY);
    const [sx2, sy2] = proj.toSvg(x, proj.maxY);
    const major = Math.abs(x) < 1e-6 || Math.round(x / stepX) % 2 === 0;
    gridLines.push(
      `<line x1="${sx1.toFixed(1)}" y1="${sy1.toFixed(1)}" x2="${sx2.toFixed(1)}" y2="${sy2.toFixed(1)}" class="${major ? 'svg-grid-major' : 'svg-grid-minor'}" />`
    );
    gridLines.push(
      `<text x="${sx1.toFixed(1)}" y="${(proj.H - 18).toFixed(1)}" class="svg-axis-label" text-anchor="middle">${proj.isWorldMetric ? `${Math.round(x)}m` : Number(x.toFixed(1))}</text>`
    );
  }

  const startY = Math.ceil(proj.minY / stepY) * stepY;
  for (let y = startY; y <= proj.maxY + 1e-6; y += stepY) {
    const [sx1, sy1] = proj.toSvg(proj.minX, y);
    const [sx2, sy2] = proj.toSvg(proj.maxX, y);
    const major = Math.abs(y) < 1e-6 || Math.round(y / stepY) % 2 === 0;
    gridLines.push(
      `<line x1="${sx1.toFixed(1)}" y1="${sy1.toFixed(1)}" x2="${sx2.toFixed(1)}" y2="${sy2.toFixed(1)}" class="${major ? 'svg-grid-major' : 'svg-grid-minor'}" />`
    );
    gridLines.push(
      `<text x="16" y="${(sy1 + 3).toFixed(1)}" class="svg-axis-label">${proj.isWorldMetric ? `${Math.round(y)}m` : Number(y.toFixed(1))}</text>`
    );
  }

  // Subtle campus axial road & zone guides (supports both world-metric and 0..100 normalized maps)
  let campusGuides = '';
  if (proj.isWorldMetric && proj.minY < -20 && proj.maxY > 20) {
    const [rx1, ry1] = proj.toSvg(proj.minX, 6);
    const [rx2, ry2] = proj.toSvg(proj.maxX, -6);
    const topY = Math.min(ry1, ry2);
    const hRoad = Math.abs(ry2 - ry1);
    campusGuides = `
      <rect x="${rx1.toFixed(1)}" y="${topY.toFixed(1)}" width="${(rx2 - rx1).toFixed(1)}" height="${hRoad.toFixed(1)}" class="svg-campus-road" />
      <text x="${(rx1 + 12).toFixed(1)}" y="${(topY + hRoad / 2 + 3).toFixed(1)}" class="svg-axis-label">校内主干道轴线 (Y ≈ 0m)</text>
    `;
  } else if (!proj.isWorldMetric && proj.maxY <= 105 && proj.maxY >= 60) {
    const roadY = Number(state.overview?.map_bounds?.road_y_pct ?? 46.5);
    const roadName = state.overview?.map_bounds?.road_name || '东正路';
    const [rx1, ry1] = proj.toSvg(Math.max(0, proj.minX + 2), roadY - 3.2);
    const [rx2, ry2] = proj.toSvg(Math.min(100, proj.maxX - 2), roadY + 3.2);
    const topY = Math.min(ry1, ry2);
    const hRoad = Math.abs(ry2 - ry1);
    const [nx, ny] = proj.toSvg(proj.minX + 4, Math.max(3, proj.minY + 4));
    const [sx, sy] = proj.toSvg(proj.minX + 4, Math.min(97, proj.maxY - 3));
    campusGuides = `
      <rect x="${rx1.toFixed(1)}" y="${topY.toFixed(1)}" width="${(rx2 - rx1).toFixed(1)}" height="${hRoad.toFixed(1)}" class="svg-campus-road" />
      <text x="${(rx1 + 10).toFixed(1)}" y="${(topY + hRoad / 2 + 3).toFixed(1)}" class="svg-axis-label">${escapeHtml(roadName)} 62 号中轴通道</text>
      <text x="${nx.toFixed(1)}" y="${ny.toFixed(1)}" class="svg-axis-label">NORTH ZONE · 北区教学与历史建筑群</text>
      <text x="${sx.toFixed(1)}" y="${sy.toFixed(1)}" class="svg-axis-label">SOUTH ZONE · 南区体育馆与运动场宿舍区</text>
    `;
  }

  // Render buildings
  const polyMarkup = drawable
    .map((b) => {
      const pts = getBuildingPolygonPoints(b);
      const svgPts = pts.map(([x, y]) => proj.toSvg(x, y));
      const ptsAttr = svgPts.map(([x, y]) => `${x.toFixed(1)},${y.toFixed(1)}`).join(' ');

      let labelCoord;
      if (Array.isArray(b.label_pos) && b.label_pos.length >= 2 && Number.isFinite(Number(b.label_pos[0]))) {
        labelCoord = proj.toSvg(Number(b.label_pos[0]), Number(b.label_pos[1]));
      } else {
        labelCoord = computePolygonCentroid(svgPts);
      }

      const [lx, ly] = labelCoord;
      const colors = getBuildingColors(b);
      const selected = b.code === state.selectedBuildingCode;
      const warn = hasDatumWarning(b);
      const cov = Number(b.coverage_pct || 0).toFixed(0);
      const displayName = b.short_name || b.name || b.code;

      let datumPill = '';
      if (showDatum && warn) {
        const dzText =
          b.datum_shift_m !== null && b.datum_shift_m !== undefined
            ? `⚠ ${fmtSigned(b.datum_shift_m, 2, 'm')} ΔZ`
            : '⚠ 基准警告';
        const pillW = Math.max(76, dzText.length * 6.4);
        datumPill = `
          <g class="svg-datum-pill" transform="translate(${lx.toFixed(1)}, ${(ly - 22).toFixed(1)})">
            <rect x="${(-pillW / 2).toFixed(1)}" y="-9" width="${pillW.toFixed(1)}" height="17" rx="3" />
            <text y="3">${escapeHtml(dzText)}</text>
          </g>`;
      }

      const cornerNodes = selected
        ? svgPts
            .map(
              ([vx, vy]) =>
                `<circle cx="${vx.toFixed(1)}" cy="${vy.toFixed(1)}" r="3.4" fill="#38bdf8" stroke="#090f16" stroke-width="1.2" />`
            )
            .join('')
        : '';

      return `
        <g class="svg-building-group ${selected ? 'is-selected' : ''}" data-building-code="${escapeHtml(b.code)}" tabindex="0" role="button" aria-label="${escapeHtml(b.name)} 覆盖率 ${cov}%">
          <polygon
            class="svg-building-poly"
            points="${ptsAttr}"
            fill="${warn ? 'url(#hatch-datum)' : colors.fill}"
            fill-opacity="${colors.fillOpacity}"
            stroke="${colors.stroke}"
          />
          ${cornerNodes}
          ${
            showLabels
              ? `<text class="svg-building-label" x="${lx.toFixed(1)}" y="${(ly - 2).toFixed(1)}">${escapeHtml(displayName)}</text>
                 <text class="svg-building-sub" x="${lx.toFixed(1)}" y="${(ly + 12).toFixed(1)}">${escapeHtml(b.code)} · ${cov}%</text>`
              : ''
          }
          ${datumPill}
        </g>`;
    })
    .join('');

  svg.innerHTML = `
    <defs>
      <pattern id="hatch-datum" width="8" height="8" patternUnits="userSpaceOnUse" patternTransform="rotate(45)">
        <rect width="8" height="8" fill="#f59e0b" fill-opacity="0.30" />
        <line x1="0" y1="0" x2="0" y2="8" stroke="#fbbf24" stroke-width="2" stroke-opacity="0.55" />
      </pattern>
    </defs>
    <g id="svg-pan-zoom-layer" transform="translate(${tx.toFixed(1)}, ${ty.toFixed(1)}) scale(${scale.toFixed(3)})">
      <g class="svg-grid-layer">${gridLines.join('')}</g>
      <g class="svg-guides-layer">${campusGuides}</g>
      <g class="svg-buildings-layer">${polyMarkup}</g>
    </g>
  `;
}

function renderBuildingRibbon() {
  const ribbon = $('building-ribbon');
  if (!ribbon) return;
  if (!state.buildings.length) {
    ribbon.innerHTML = '<span class="field-hint">尚无建筑数据</span>';
    return;
  }
  ribbon.innerHTML = state.buildings
    .map((b) => {
      const selected = b.code === state.selectedBuildingCode;
      const warn = hasDatumWarning(b);
      return `
        <button type="button" class="ribbon-chip ${selected ? 'is-selected' : ''} ${warn ? 'has-datum-warn' : ''}" data-select-building="${escapeHtml(b.code)}">
          <span class="mono" style="color:var(--cyan)">${escapeHtml(b.code)}</span>
          <span>${escapeHtml(b.short_name || b.name)}</span>
          <span class="mono" style="color:var(--text-muted)">${Number(b.coverage_pct || 0).toFixed(0)}%</span>
          ${warn ? '<span style="color:var(--amber)" title="存在 ΔZ 基准警告">⚠</span>' : ''}
        </button>`;
    })
    .join('');
}

function renderBuildingDrawer() {
  const body = $('drawer-body');
  const codeEl = $('drawer-code');
  const nameEl = $('drawer-name');
  const subEl = $('drawer-subtitle');
  const clearBtn = $('drawer-clear-btn');

  const b = state.buildings.find((item) => item.code === state.selectedBuildingCode);
  if (!b) {
    codeEl.textContent = 'SELECT';
    nameEl.textContent = '建筑几何与证据检查器';
    subEl.textContent = '在左侧平面图点击建筑查看实时精度与控制操作';
    clearBtn.classList.add('is-hidden');
    body.innerHTML = `
      <div class="empty-state compact">
        <div class="empty-icon">⌖</div>
        <p class="empty-title">请选择一栋建筑</p>
        <p class="empty-desc">点击平面图多边形或下方快捷标签，即可检视点云保留集残差、ΔZ 高程警告并派发 Astra 任务。</p>
      </div>`;
    return;
  }

  codeEl.textContent = b.code;
  nameEl.textContent = b.name;
  subEl.textContent = `${b.zone || '莞城本部'} · 目标年代 ${b.target_era || '2025'} · ${b.description || '三维建筑重建单元'}`;
  clearBtn.classList.remove('is-hidden');

  const warn = hasDatumWarning(b);
  const cov = Number(b.coverage_pct || 0);
  const holdoutMed = b.holdout_median_m;
  const holdoutP90 = b.holdout_p90_m;
  const deltaZ = b.datum_shift_m;

  const datumBanner = warn
    ? `
      <div class="datum-alert-banner">
        <span class="datum-alert-icon">⚠</span>
        <div>
          <div class="datum-alert-title">系统高程基准漂移告警（${deltaZ !== null && deltaZ !== undefined ? `${fmtSigned(deltaZ, 2, 'm')} ΔZ` : '需复核基准'}）</div>
          <div>${escapeHtml(
            b.datum_warning ||
              `拟合高程 ${fmtNum(b.fitted_z, 2, 'm')} 与精修 03 基线 ${fmtNum(b.base_z, 2, 'm')} 存在系统偏移，严禁直接微调相机掩饰误差。`
          )}</div>
        </div>
      </div>`
    : '';

  const objs = (b.blender_objects || []).length ? b.blender_objects.join('、') : '待关联 Blender 对象';
  const cams = (b.camera_refs || []).length ? b.camera_refs.join(', ') : '自动筛选航拍机位';

  body.innerHTML = `
    <div style="display:flex;align-items:center;justify-content:space-between;gap:8px;flex-wrap:wrap;">
      <div style="display:flex;align-items:center;gap:6px;">
        ${renderStatusBadge(b.status)}
        <span class="badge badge-mono">${escapeHtml(b.target_era || '2025')} 现状</span>
      </div>
      <span class="mono" style="font-size:11.5px;color:var(--text-muted)">更新于 ${escapeHtml(fmtTime(b.updated_at))}</span>
    </div>

    ${datumBanner}

    <div>
      <div style="display:flex;justify-content:space-between;font-size:12px;margin-bottom:4px;">
        <span style="color:var(--text-secondary)">几何重建与核验覆盖率</span>
        <span class="mono" style="font-weight:650;color:var(--cyan)">${cov.toFixed(1)}%</span>
      </div>
      <div class="kpi-meter">
        <div class="kpi-meter-fill" style="width:${Math.max(0, Math.min(100, cov))}%"></div>
      </div>
    </div>

    <div class="metric-grid-2">
      <div class="metric-tile">
        <span class="metric-tile-label">点云保留集残差 (Median)</span>
        <span class="metric-tile-value mono ${holdoutMed !== null && holdoutMed !== undefined ? (holdoutMed <= 0.08 ? 'is-ok' : 'is-warn') : ''}">${fmtNum(holdoutMed, 3, ' m')}</span>
      </div>
      <div class="metric-tile">
        <span class="metric-tile-label">保留集 P90 分位误差</span>
        <span class="metric-tile-value mono ${holdoutP90 !== null && holdoutP90 !== undefined ? (holdoutP90 <= 0.35 ? 'is-ok' : 'is-danger') : ''}">${fmtNum(holdoutP90, 3, ' m')}</span>
      </div>
      <div class="metric-tile">
        <span class="metric-tile-label">高程漂移 ΔZ</span>
        <span class="metric-tile-value mono ${warn ? 'is-warn' : ''}">${fmtSigned(deltaZ, 2, ' m')}</span>
      </div>
      <div class="metric-tile">
        <span class="metric-tile-label">已核验 / 全部证据</span>
        <span class="metric-tile-value mono">
          <button type="button" class="btn btn-ghost btn-xs mono" data-jump-evidence="${escapeHtml(b.code)}" style="padding:1px 6px;">
            ${b.evidence_verified_count ?? 0} / ${b.evidence_count ?? 0} 条 →
          </button>
        </span>
      </div>
    </div>

    <dl class="drawer-meta-list">
      <div class="drawer-meta-row">
        <dt>活跃算力节点</dt>
        <dd class="mono">${escapeHtml(b.active_worker_name || b.active_worker_id || '空闲（等待认领）')}</dd>
      </div>
      <div class="drawer-meta-row">
        <dt>基准 / 拟合高程</dt>
        <dd class="mono">${fmtNum(b.base_z, 2, 'm')} → ${fmtNum(b.fitted_z, 2, 'm')}</dd>
      </div>
      <div class="drawer-meta-row">
        <dt>任务分布</dt>
        <dd class="mono">运行 ${b.tasks_running ?? 0} · 待领 ${b.tasks_pending ?? 0} · 完成 ${b.tasks_done ?? 0}</dd>
      </div>
      <div class="drawer-meta-row">
        <dt>Blender 对象</dt>
        <dd>${escapeHtml(objs)}</dd>
      </div>
      <div class="drawer-meta-row">
        <dt>核对参考机位</dt>
        <dd class="mono">${escapeHtml(cams)}</dd>
      </div>
      ${
        b.metrics?.caveat
          ? `<div class="drawer-meta-row">
               <dt>建模约束</dt>
               <dd style="color:#fcd34d">${escapeHtml(b.metrics.caveat)}</dd>
             </div>`
          : ''
      }
    </dl>

    <div class="drawer-actions">
      <button type="button" class="btn btn-primary" data-quick-action="astra_model" data-building="${escapeHtml(b.code)}">
        <span>派发 6.3 Astra 自动建模</span>
        <span class="mono">astra_model →</span>
      </button>
      <button type="button" class="btn btn-secondary" data-quick-action="evidence_request" data-building="${escapeHtml(b.code)}">
        <span>触发全网/公众号补证</span>
        <span class="mono">evidence_scout →</span>
      </button>
      <button type="button" class="btn btn-ghost" data-quick-action="diagnose_render" data-building="${escapeHtml(b.code)}">
        <span>生成投影叠加诊断图</span>
        <span class="mono">diagnose_render →</span>
      </button>
    </div>
  `;
}

// ============================================================================
// Rendering: Workers Fleet & Task Queue
// ============================================================================

function renderWorkers() {
  const grid = $('worker-grid');
  const badge = $('fleet-summary-badge');
  if (!grid) return;

  const online = state.workers.filter((w) => w.status !== 'offline').length;
  badge.textContent = `${online} 在线 / ${state.workers.length} 总计`;

  if (!state.workers.length) {
    grid.innerHTML = `
      <div class="empty-state" style="grid-column: 1 / -1;">
        <div class="empty-icon">⬡</div>
        <p class="empty-title">暂无已注册校友算力节点</p>
        <p class="empty-desc">在本地或校友终端运行 <code>start_worker.ps1</code> / <code>python -m dgzx_hub.worker_cli</code> 即可自动接入 <code>gpt-6.3-astra</code> 与本地 GPU。</p>
        <button type="button" class="btn btn-secondary btn-sm" id="btn-empty-open-join">打开一键接入指南</button>
      </div>`;
    $('btn-empty-open-join')?.addEventListener('click', () => openModal('modal-join'));
    return;
  }

  grid.innerHTML = state.workers
    .map((w) => {
      const status = String(w.status || 'offline').toLowerCase();
      const ledCls = status === 'working' ? 'led-working' : status === 'online' ? 'led-online' : 'led-offline';
      const statusText = status === 'working' ? '执行中' : status === 'online' ? '在线空闲' : '已离线';
      const caps = (w.capabilities || [])
        .map((c) => `<span class="badge badge-mono">${escapeHtml(c)}</span>`)
        .join('');
      const gpuLabel = w.gpu_name ? `${w.gpu_name}${w.vram_gb ? ` · ${Number(w.vram_gb).toFixed(0)}GB` : ''}` : 'CPU / 未上报 GPU';

      return `
        <article class="worker-card is-${escapeHtml(status)}">
          <div class="worker-top">
            <div>
              <div class="worker-name">
                <span class="led ${ledCls}" aria-hidden="true"></span>
                <span>${escapeHtml(w.name || w.worker_id)}</span>
              </div>
              <div class="mono" style="font-size:11px;color:var(--text-muted);margin-top:2px;">
                ${escapeHtml(w.worker_id)}${w.hostname ? ` @ ${escapeHtml(w.hostname)}` : ''}
              </div>
            </div>
            <span class="badge ${status === 'working' ? 'badge-accent' : status === 'online' ? 'badge-ok' : ''}">${statusText}</span>
          </div>

          <div class="worker-specs">
            <span class="badge badge-astra">${escapeHtml(w.model_name || 'gpt-6.3-astra')}</span>
            <span class="badge badge-mono">${escapeHtml(gpuLabel)}</span>
            <span class="badge badge-mono">已完成 ${w.tasks_completed ?? 0}</span>
          </div>

          <div class="worker-task-box">
            <div class="worker-task-row">
              <span style="color:var(--text-muted)">当前任务</span>
              <span class="mono" style="color:var(--text-primary)">${escapeHtml(w.current_task_title || w.current_task_id || '待命中')}</span>
            </div>
            <div class="worker-task-row">
              <span style="color:var(--text-muted)">租约倒计时</span>
              <span class="mono" style="color:${w.current_lease_expires_at ? 'var(--amber)' : 'var(--text-muted)'}" data-lease-exp="${escapeHtml(w.current_lease_expires_at || '')}">
                ${fmtLeaseCountdown(w.current_lease_expires_at)}
              </span>
            </div>
            <div class="worker-task-row">
              <span style="color:var(--text-muted)">最近心跳</span>
              <span class="mono">${escapeHtml(fmtTime(w.last_seen_at))}</span>
            </div>
          </div>

          ${caps ? `<div style="display:flex;flex-wrap:wrap;gap:4px;">${caps}</div>` : ''}
        </article>`;
    })
    .join('');
}

function renderTasks() {
  const tbody = $('tasks-tbody');
  if (!tbody) return;

  const fBuilding = $('task-filter-building')?.value || '';
  const fStage = $('task-filter-stage')?.value || '';
  const fStatus = $('task-filter-status')?.value || '';
  const fSearch = ($('task-filter-search')?.value || '').trim().toLowerCase();

  const filtered = state.tasks.filter((t) => {
    if (fBuilding && t.building_code !== fBuilding) return false;
    if (fStage && t.stage !== fStage) return false;
    if (fStatus && t.status !== fStatus) return false;
    if (fSearch) {
      const hay = `${t.id} ${t.code || ''} ${t.building_code} ${t.title} ${t.assigned_worker_id || ''} ${t.progress_message || ''}`.toLowerCase();
      if (!hay.includes(fSearch)) return false;
    }
    return true;
  });

  if (!filtered.length) {
    tbody.innerHTML = `<tr><td colspan="6" class="table-empty">当前筛选条件下暂无任务，可点击右上角「+ 新建任务」入队。</td></tr>`;
    return;
  }

  tbody.innerHTML = filtered
    .map((t) => {
      const pct = Number(t.progress_pct || 0);
      const leaseHtml = t.lease_expires_at
        ? `<div class="mono" style="font-size:11px;color:var(--amber)">租约 <span data-lease-exp="${escapeHtml(t.lease_expires_at)}">${fmtLeaseCountdown(t.lease_expires_at)}</span></div>`
        : '';

      return `
        <tr>
          <td>
            <div class="task-title-cell">
              <span class="task-title-main">${escapeHtml(t.title)}</span>
              <span class="task-title-sub mono">${escapeHtml(t.code || t.id)} · ${escapeHtml(t.building_code)} · P${t.priority ?? 50}</span>
            </div>
          </td>
          <td>${renderStageBadge(t.stage)}</td>
          <td>${renderStatusBadge(t.status)}</td>
          <td>
            <div class="mono" style="font-size:12px;">${escapeHtml(t.assigned_worker_id || '未认领')}</div>
            ${leaseHtml}
          </td>
          <td style="min-width:150px;">
            <div style="display:flex;align-items:center;gap:8px;">
              <div class="kpi-meter" style="flex:1;margin:0;">
                <div class="kpi-meter-fill" style="width:${Math.max(0, Math.min(100, pct))}%"></div>
              </div>
              <span class="mono" style="font-size:11px;color:var(--text-secondary)">${pct.toFixed(0)}%</span>
            </div>
            ${t.progress_message ? `<div style="font-size:11px;color:var(--text-muted);margin-top:3px;">${escapeHtml(t.progress_message)}</div>` : ''}
          </td>
          <td class="mono" style="font-size:11.5px;color:var(--text-muted);white-space:nowrap;">${escapeHtml(fmtTime(t.updated_at))}</td>
        </tr>`;
    })
    .join('');
}

// ============================================================================
// Rendering: Evidence Pool & WeChat Feed
// ============================================================================

const ERA_LABEL_MAP = {
  verified_2025: '2025 现状',
  current_2025: '2025 现状',
  '2025': '2025 现状',
  construction_phase_2020_2022: '施工期历史 (2020–2022)',
  pre_2021_demolished_old_bldg: '历史旧照 (2021年前旧楼)',
  pre_2025_south_field_renovation: '南区改造前旧照 (2025前)',
  historical: '历史旧照',
  uncertain_era: '待核验年代',
  unknown: '待核验年代',
};

function formatEraLabel(ev) {
  const rawLabel = String(ev.era_label || '').trim();
  const metaMatch = String(ev.metadata?.era_match || '').trim();
  const rawEra = String(ev.era || '').trim();

  if (rawLabel && ERA_LABEL_MAP[rawLabel]) return ERA_LABEL_MAP[rawLabel];
  if (rawLabel && !/^[a-z0-9_]+$/i.test(rawLabel)) return rawLabel;
  if (metaMatch && ERA_LABEL_MAP[metaMatch]) return ERA_LABEL_MAP[metaMatch];
  if (rawEra && ERA_LABEL_MAP[rawEra]) return ERA_LABEL_MAP[rawEra];
  return rawLabel || rawEra || (isHistoricalEra(ev) ? '历史旧照' : '2025 现状');
}

function isHistoricalEra(ev) {
  const combined = `${ev.era || ''} ${ev.era_label || ''} ${ev.metadata?.era_match || ''}`;
  return /pre_2021|construction_phase|pre_2025|demolished|hist|old|历史|施工|改造前/i.test(combined);
}

function isHttpUrl(url) {
  return typeof url === 'string' && /^https?:\/\//i.test(url.trim());
}

function renderPendingCaptures() {
  const listEl = $('pending-captures-list');
  const badgeEl = $('pending-captures-badge');
  if (!listEl || !badgeEl) return;

  if (!state.pendingCapturesAvailable) {
    badgeEl.textContent = '路由未挂载';
    badgeEl.className = 'badge badge-mono';
    listEl.innerHTML = `<div class="empty-state compact"><p class="empty-desc">后端未挂载 <code>dgzx_hub.evidence.router</code>，暂无法读取待人工保存队列。</p></div>`;
    return;
  }

  const items = state.pendingCaptures || [];
  badgeEl.textContent = `${items.length} 条待存`;
  badgeEl.className = `badge badge-mono ${items.length > 0 ? 'badge-warn' : 'badge-ok'}`;

  if (!items.length) {
    listEl.innerHTML = `
      <div class="empty-state compact">
        <p class="empty-title">暂无待人工保存快照</p>
        <p class="empty-desc">当微信推文触发 <code>wappoc_appmsgcaptcha</code> 验证拦截时，会自动记录于此，无须绕过验证码。</p>
      </div>`;
    return;
  }

  listEl.innerHTML = items
    .map((item) => {
      const url = item.url || item.source_url || '';
      const bCode = item.building_code || 'CAMPUS';
      const reason = item.reason || item.status || 'awaiting_human_snapshot';
      const ts = item.recorded_at || item.created_at || item.ts || '';
      return `
        <div class="pending-capture-item">
          <div class="pending-capture-top">
            <div style="display:flex;align-items:center;gap:6px;flex-wrap:wrap;">
              <span class="badge badge-mono">${escapeHtml(bCode)}</span>
              <span class="badge badge-warn">${escapeHtml(reason)}</span>
            </div>
            <span class="mono" style="font-size:11px;color:var(--text-muted)">${escapeHtml(fmtTime(ts))}</span>
          </div>
          ${
            isHttpUrl(url)
              ? `<a class="pending-capture-url mono" href="${escapeHtml(url)}" target="_blank" rel="noopener noreferrer">${escapeHtml(url)} ↗</a>`
              : `<span class="mono" style="font-size:11px;color:var(--text-secondary)">${escapeHtml(url || '未知链接')}</span>`
          }
          ${item.note ? `<div style="font-size:11px;color:var(--text-muted)">${escapeHtml(item.note)}</div>` : ''}
        </div>`;
    })
    .join('');
}

function renderEvidence() {
  const container = $('evidence-container');
  const countBadge = $('evidence-count-badge');
  if (!container) return;

  const fBuilding = $('ev-filter-building')?.value || '';
  const fSource = $('ev-filter-source')?.value || '';
  const fEra = $('ev-filter-era')?.value || '';
  const fLevel = $('ev-filter-level')?.value || '';
  const fVerifiedOnly = $('ev-filter-verified')?.checked || false;
  const fSearch = ($('ev-filter-search')?.value || '').trim().toLowerCase();

  const filtered = state.evidence.filter((ev) => {
    if (fBuilding && ev.building_code !== fBuilding) return false;
    if (fSource && ev.source_type !== fSource) return false;
    if (fEra === '2025' && isHistoricalEra(ev)) return false;
    if (fEra === 'historical' && !isHistoricalEra(ev)) return false;
    if (fLevel && String(ev.level || 1) !== fLevel) return false;
    if (fVerifiedOnly && !ev.campus_verified) return false;
    if (fSearch) {
      const hay = `${ev.title} ${ev.article_title || ''} ${ev.caption || ''} ${ev.building_code} ${ev.source_name || ''} ${ev.asset_sha256 || ''}`.toLowerCase();
      if (!hay.includes(fSearch)) return false;
    }
    return true;
  });

  countBadge.textContent = `${filtered.length} / ${state.evidence.length} 条证据`;

  if (!filtered.length) {
    container.className = 'evidence-grid';
    container.innerHTML = `
      <div class="empty-state" style="grid-column: 1 / -1;">
        <div class="empty-icon">◫</div>
        <p class="empty-title">当前筛选条件下暂无证据条目</p>
        <p class="empty-desc">可在上方投喂微信公众号推文链接（<code>mp.weixin.qq.com</code>）或发起按需补证任务。</p>
      </div>`;
    return;
  }

  if (state.evidenceViewMode === 'table') {
    container.className = 'table-wrap';
    container.innerHTML = `
      <table class="cad-table">
        <thead>
          <tr>
            <th>预览</th>
            <th>标题 / 建筑</th>
            <th>来源</th>
            <th>校区核验 &amp; 年代</th>
            <th>标定等级 &amp; 隐私</th>
            <th>摘要 / 链接</th>
          </tr>
        </thead>
        <tbody>
          ${filtered
            .map((ev) => {
              const imgUrl = ev.thumbnail_url ? assetUrl(ev.thumbnail_url) : ev.asset_sha256 ? assetUrl(ev.asset_sha256) : '';
              const src = SOURCE_META[ev.source_type] || { label: ev.source_type || '未知', cls: '' };
              const hist = isHistoricalEra(ev);
              const eraText = formatEraLabel(ev);
              const level2 = Number(ev.level) === 2;
              return `
                <tr>
                  <td>
                    ${
                      imgUrl
                        ? `<img src="${escapeHtml(imgUrl)}" alt="" style="width:68px;height:44px;object-fit:cover;border-radius:4px;cursor:zoom-in;border:1px solid var(--border-subtle);" data-lightbox-src="${escapeHtml(imgUrl)}" data-lightbox-title="${escapeHtml(ev.title)}" data-lightbox-tag="EVIDENCE" data-lightbox-meta="${escapeHtml(`${ev.building_code} · ${src.label} · ${ev.asset_sha256 || ''}`)}" />`
                        : `<div class="mono" style="width:68px;height:44px;display:grid;place-items:center;border-radius:4px;background:var(--bg-recessed);border:1px solid var(--border-subtle);font-size:10px;color:var(--text-muted);">待下载</div>`
                    }
                  </td>
                  <td>
                    <div class="task-title-main">${escapeHtml(ev.title || ev.article_title || ev.id)}</div>
                    <div class="task-title-sub mono">${escapeHtml(ev.building_code)} · ${escapeHtml(ev.published_at || ev.era || '—')}</div>
                  </td>
                  <td><span class="badge ${src.cls}">${escapeHtml(src.label)}</span></td>
                  <td>
                    <div style="display:flex;gap:4px;flex-wrap:wrap;">
                      <span class="badge ${ev.campus_verified ? 'badge-ok' : 'badge-warn'}">${ev.campus_verified ? '✓ 莞城本部已核验' : '待核验'}</span>
                      <span class="badge ${hist ? 'badge-warn' : 'badge-accent'}">${escapeHtml(eraText)}</span>
                    </div>
                  </td>
                  <td>
                    <div style="display:flex;gap:4px;flex-wrap:wrap;">
                      <span class="badge ${level2 ? 'badge-ok' : ''}">${level2 ? 'Level 2 精确机位锚点' : 'Level 1 细节参考'}</span>
                      ${ev.privacy_sanitized ? `<span class="badge badge-privacy">🔒 隐私脱敏</span>` : `<span class="badge badge-danger">未脱敏</span>`}
                    </div>
                  </td>
                  <td class="mono" style="font-size:11px;">
                    ${ev.asset_sha256 ? `<div>${escapeHtml(ev.asset_sha256.slice(0, 12))}</div>` : ''}
                    ${isHttpUrl(ev.source_url) ? `<a class="evidence-link" href="${escapeHtml(ev.source_url)}" target="_blank" rel="noopener noreferrer">查看原始来源 ↗</a>` : `<span>${escapeHtml(ev.source_name || '本地标定帧')}</span>`}
                  </td>
                </tr>`;
            })
            .join('')}
        </tbody>
      </table>`;
    return;
  }

  container.className = 'evidence-grid';
  container.innerHTML = filtered
    .map((ev) => {
      const imgUrl = ev.thumbnail_url ? assetUrl(ev.thumbnail_url) : ev.asset_sha256 ? assetUrl(ev.asset_sha256) : '';
      const src = SOURCE_META[ev.source_type] || { label: ev.source_type || '来源', cls: '' };
      const hist = isHistoricalEra(ev);
      const eraText = formatEraLabel(ev);
      const level2 = Number(ev.level) === 2;
      const privacyTitle = `已模糊人脸 ${ev.faces_blurred ?? 0} 处 / 车牌 ${ev.plates_blurred ?? 0} 处`;
      const metaSummary = `${ev.building_code} · ${src.label} · ${eraText} · ${level2 ? 'Level 2 机位标定' : 'Level 1 细节参考'}${ev.asset_sha256 ? ` · SHA256:${ev.asset_sha256.slice(0, 16)}` : ''}`;

      return `
        <article class="evidence-card">
          <div class="evidence-thumb-wrap" ${imgUrl ? `data-lightbox-src="${escapeHtml(imgUrl)}" data-lightbox-title="${escapeHtml(ev.title || ev.article_title)}" data-lightbox-tag="EVIDENCE" data-lightbox-meta="${escapeHtml(metaSummary)}"` : ''}>
            ${
              imgUrl
                ? `<img class="evidence-thumb" src="${escapeHtml(imgUrl)}" alt="${escapeHtml(ev.title)}" loading="lazy" onerror="this.style.display='none';this.nextElementSibling.classList.remove('is-hidden');" />
                   <div class="evidence-thumb-placeholder is-hidden">
                     <span class="mono">ASSET UNAVAILABLE</span>
                     <span>${escapeHtml((ev.asset_sha256 || '').slice(0, 12))}</span>
                   </div>`
                : `<div class="evidence-thumb-placeholder">
                     <span class="badge ${src.cls}">${escapeHtml(src.label)}</span>
                     <span>种子链接已入池 · 等待抓取或人工保存快照</span>
                   </div>`
            }
            <div class="evidence-thumb-badges">
              <span class="badge badge-mono" style="background:rgba(9,15,22,0.85)">${escapeHtml(ev.building_code)}</span>
              <span class="badge ${src.cls}" style="background:rgba(9,15,22,0.88)">${escapeHtml(src.label)}</span>
            </div>
          </div>

          <div class="evidence-body">
            <h3 class="evidence-title" title="${escapeHtml(ev.title || ev.article_title)}">${escapeHtml(ev.title || ev.article_title || ev.id)}</h3>
            ${ev.caption || ev.campus_notes ? `<div style="font-size:11.5px;color:var(--text-muted);">${escapeHtml((ev.caption || ev.campus_notes).slice(0, 92))}</div>` : ''}
            <div class="evidence-badges">
              <span class="badge ${ev.campus_verified ? 'badge-ok' : 'badge-warn'}">${ev.campus_verified ? '✓ 莞城本部已核验' : '待校区核验'}</span>
              <span class="badge ${hist ? 'badge-warn' : 'badge-accent'}">${escapeHtml(eraText)}</span>
              <span class="badge ${level2 ? 'badge-ok' : ''}">${level2 ? 'Level 2 精确机位锚点' : 'Level 1 细节参考'}</span>
              ${
                ev.privacy_sanitized
                  ? `<span class="badge badge-privacy" title="${escapeHtml(privacyTitle)}">🔒 隐私脱敏</span>`
                  : `<span class="badge badge-danger">⚠ 待隐私处理</span>`
              }
            </div>
            <div class="evidence-foot">
              <span class="mono">${escapeHtml(ev.asset_sha256 ? ev.asset_sha256.slice(0, 12) : ev.published_at || ev.id)}</span>
              ${
                isHttpUrl(ev.source_url)
                  ? `<a class="evidence-link" href="${escapeHtml(ev.source_url)}" target="_blank" rel="noopener noreferrer">${escapeHtml(ev.source_name || '原始出处')} ↗</a>`
                  : `<span>${escapeHtml(ev.source_name || '本地标定档案')}</span>`
              }
            </div>
          </div>
        </article>`;
    })
    .join('');
}

// ============================================================================
// Rendering: Submissions & Blind Critic Review Gate
// ============================================================================

function renderSubmissions() {
  const listEl = $('submissions-list');
  if (!listEl) return;

  const fStatus = $('sub-filter-status')?.value || '';
  const fBuilding = $('sub-filter-building')?.value || '';

  const filtered = state.submissions.filter((s) => {
    if (fStatus && s.status !== fStatus) return false;
    if (fBuilding && s.building_code !== fBuilding) return false;
    return true;
  });

  if (!filtered.length) {
    listEl.innerHTML = `
      <div class="empty-state">
        <div class="empty-icon">◈</div>
        <p class="empty-title">暂无符合条件的候选版本</p>
        <p class="empty-desc">当 6.3 Astra 完成自动建模、2x2 诊断渲染并通过独立盲审后，候选提交包会出现在此闸门等待人工审核批准。</p>
      </div>`;
    return;
  }

  const defaultReviewer = getReviewer();

  listEl.innerHTML = filtered
    .map((sub) => {
      const m = sub.metrics || {};
      const gg = m.geometry_gates && typeof m.geometry_gates === 'object' ? m.geometry_gates : {};
      const holdoutMed =
        m.holdout_median_m ??
        m.holdout_median_after_fit_m ??
        gg.holdout_median_after_fit_m ??
        gg.holdout_median_m ??
        m.after ??
        m.median_residual_m;
      const holdoutP90 = m.holdout_p90_m ?? gg.holdout_p90_m ?? m.p90 ?? gg.p90;
      const datumShift =
        m.datum_shift_m ??
        m.systematic_delta_z_m ??
        gg.systematic_delta_z_m ??
        gg.datum_shift_m ??
        m.delta_z ??
        m.datum_offset_m;
      const datumWarnText = m.datum_warning || m.datum_shift_warning || gg.datum_shift_warning || gg.datum_warning || '';
      const hasMed = holdoutMed !== undefined && holdoutMed !== null && Number.isFinite(Number(holdoutMed));
      const hasP90 = holdoutP90 !== undefined && holdoutP90 !== null && Number.isFinite(Number(holdoutP90));
      const hasShift = datumShift !== undefined && datumShift !== null && Number.isFinite(Number(datumShift));
      const datumFlag =
        Boolean(datumWarnText || m.datum_shift_flag || gg.datum_shift_flag) ||
        (hasShift && Math.abs(Number(datumShift)) >= 0.25);

      const diagUrl = sub.diagnostic_image_url
        ? assetUrl(sub.diagnostic_image_url)
        : sub.diagnostic_asset_sha256
          ? assetUrl(sub.diagnostic_asset_sha256)
          : '';

      const verdict = String(sub.critic_verdict || 'PENDING').toUpperCase();
      const verdictCls = verdict === 'PASS' ? 'verdict-pass' : verdict === 'REJECT' ? 'verdict-reject' : 'verdict-need';
      const defects = Array.isArray(sub.critic_defects) ? sub.critic_defects : [];
      const evidenceIds = Array.isArray(sub.evidence_ids) ? sub.evidence_ids : [];
      const artifacts = Array.isArray(sub.artifact_assets) ? sub.artifact_assets : [];

      const defectsHtml = defects.length
        ? `<ul class="defect-list">
            ${defects
              .map((d) => {
                if (typeof d === 'string') {
                  return `<li class="defect-item">• ${escapeHtml(d)}</li>`;
                }
                const sev = d.severity ? `[${d.severity}] ` : '';
                const loc = d.location ? `${d.location}：` : '';
                const desc = d.description || d.issue || d.message || JSON.stringify(d);
                return `<li class="defect-item"><strong>${escapeHtml(sev + loc)}</strong>${escapeHtml(desc)}</li>`;
              })
              .join('')}
          </ul>`
        : `<div style="font-size:12px;color:var(--text-muted)">${verdict === 'PASS' ? '盲审未检出阻塞级几何或立面缺陷。' : '暂无结构化缺陷清单。'}</div>`;

      const evidenceChips = evidenceIds.length
        ? evidenceIds
            .map(
              (eid) =>
                `<button type="button" class="badge badge-accent badge-mono" style="cursor:pointer;" data-jump-evidence="${escapeHtml(sub.building_code)}">${escapeHtml(eid)}</button>`
            )
            .join('')
        : '<span class="field-hint">未绑定外部证据 ID</span>';

      const artifactChips = artifacts
        .filter((a) => a && (a.sha256 || a.url))
        .map((a) => {
          const u = a.url ? assetUrl(a.url) : assetUrl(a.sha256);
          return `<a class="badge badge-mono evidence-link" href="${escapeHtml(u)}" target="_blank" rel="noopener noreferrer">${escapeHtml(a.filename || a.kind || String(a.sha256).slice(0, 10))} ↗</a>`;
        })
        .join('');

      const reviewedBanner =
        sub.status !== 'pending'
          ? `<div class="callout ${sub.status === 'approved' ? 'callout-info' : ''}" style="border-color:${sub.status === 'approved' ? 'var(--emerald-border)' : 'var(--crimson-border)'};background:${sub.status === 'approved' ? 'var(--emerald-dim)' : 'var(--crimson-dim)'};color:var(--text-primary);">
              <strong>审核结论：${sub.status === 'approved' ? '已批准合入 (APPROVED)' : '已退回重修 (REJECTED)'}</strong>
              · 审核人 <span class="mono">${escapeHtml(sub.reviewer || 'maintainer')}</span>
              ${sub.reviewed_at ? ` · <span class="mono">${escapeHtml(fmtTime(sub.reviewed_at))}</span>` : ''}
              ${sub.review_note ? `<div style="margin-top:4px;color:var(--text-secondary)">批注：${escapeHtml(sub.review_note)}</div>` : ''}
            </div>`
          : '';

      return `
        <article class="submission-card is-${escapeHtml(sub.status)}">
          <div class="submission-head">
            <div style="display:flex;align-items:center;gap:10px;flex-wrap:wrap;">
              <span class="cad-index mono">${escapeHtml(sub.building_code)}</span>
              <div>
                <div style="font-weight:650;font-size:14px;">${escapeHtml(sub.title)}</div>
                <div class="mono" style="font-size:11px;color:var(--text-muted);">
                  ID: ${escapeHtml(sub.id)} · 基线 ${escapeHtml(sub.baseline_id || 'pilot-03')} · 节点 ${escapeHtml(sub.worker_id || 'astra-worker')} · ${escapeHtml(fmtTime(sub.created_at))}
                </div>
              </div>
            </div>
            <div style="display:flex;align-items:center;gap:8px;">
              ${renderStatusBadge(sub.status)}
              <span class="verdict-stamp ${verdictCls}">BLIND CRITIC: ${escapeHtml(verdict)}</span>
            </div>
          </div>

          <div class="submission-body">
            <!-- Left: 2x2 Diagnostic Quad Projection Preview -->
            <div>
              <div class="quad-preview-box" ${diagUrl ? `data-lightbox-src="${escapeHtml(diagUrl)}" data-lightbox-title="2x2 诊断投影叠加图 · ${escapeHtml(sub.title)}" data-lightbox-tag="QUAD-2X2" data-lightbox-meta="${escapeHtml(`${sub.building_code} · Holdout Median ${fmtNum(holdoutMed, 3, 'm')} · P90 ${fmtNum(holdoutP90, 3, 'm')} · ΔZ ${fmtSigned(datumShift, 2, 'm')}`)}"` : ''}>
                ${
                  diagUrl
                    ? `<img class="quad-preview-img" src="${escapeHtml(diagUrl)}" alt="2x2 诊断投影叠加图" loading="lazy" />`
                    : `<div class="empty-state compact" style="min-height:240px;justify-content:center;">
                         <span class="mono" style="color:var(--cyan)">2×2 DIAGNOSTIC QUAD</span>
                         <p class="empty-desc">尚未附带 2x2 诊断叠加图资产（diagnostic_asset_sha256 为空）</p>
                       </div>`
                }
                <div class="quad-preview-bar mono">
                  <span>TL 原片 | TR 线框投影叠加 | BL Blender | BR 残差热图</span>
                  <span>${diagUrl ? '点击放大检视 ⤢' : '无预览'}</span>
                </div>
              </div>
              ${sub.summary ? `<p style="margin:10px 0 0;font-size:12.5px;color:var(--text-secondary);">${escapeHtml(sub.summary)}</p>` : ''}
              ${artifactChips ? `<div class="evidence-chip-row" style="margin-top:8px;">${artifactChips}</div>` : ''}
            </div>

            <!-- Right: Geometric Metrics + Blind Critic 6.3 Astra + Review Controls -->
            <div style="display:flex;flex-direction:column;gap:12px;">
              ${
                datumFlag
                  ? `<div class="datum-alert-banner">
                       <span class="datum-alert-icon">⚠</span>
                       <div>
                         <div class="datum-alert-title">基准偏移预警：${fmtSigned(datumShift, 2, 'm')} ΔZ</div>
                         <div>${escapeHtml(datumWarnText || '请确认该候选版本未通过移动相机掩饰高程偏差。')}</div>
                       </div>
                     </div>`
                  : ''
              }

              <div class="metric-grid-2">
                <div class="metric-tile">
                  <span class="metric-tile-label">Holdout Median 残差</span>
                  <span class="metric-tile-value mono ${hasMed ? (Number(holdoutMed) <= 0.08 ? 'is-ok' : 'is-warn') : ''}">${fmtNum(holdoutMed, 3, ' m')}</span>
                </div>
                <div class="metric-tile">
                  <span class="metric-tile-label">Holdout P90 误差</span>
                  <span class="metric-tile-value mono ${hasP90 ? (Number(holdoutP90) <= 0.35 ? 'is-ok' : 'is-warn') : ''}">${fmtNum(holdoutP90, 3, ' m')}</span>
                </div>
                <div class="metric-tile">
                  <span class="metric-tile-label">ΔZ 基准偏移</span>
                  <span class="metric-tile-value mono ${datumFlag ? 'is-warn' : ''}">${fmtSigned(datumShift, 2, ' m')}</span>
                </div>
                <div class="metric-tile">
                  <span class="metric-tile-label">Blind Critic 评分</span>
                  <span class="metric-tile-value mono">${sub.critic_score !== null && sub.critic_score !== undefined ? `${Number(sub.critic_score).toFixed(1)} / 100` : '—'}</span>
                </div>
              </div>

              <div class="critic-panel">
                <div class="critic-head">
                  <div style="display:flex;align-items:center;gap:6px;">
                    <span class="badge badge-astra">Blind Critic · gpt-6.3-astra</span>
                    <span style="font-size:12px;color:var(--text-secondary)">无先验独立盲审报告</span>
                  </div>
                  <span class="verdict-stamp ${verdictCls}">${escapeHtml(verdict)}</span>
                </div>
                ${defectsHtml}
              </div>

              <div>
                <div class="field-label" style="margin-bottom:5px;">关联实拍证据来源</div>
                <div class="evidence-chip-row">${evidenceChips}</div>
              </div>

              ${reviewedBanner}

              <div class="review-action-bar" data-review-box="${escapeHtml(sub.id)}">
                <div class="review-controls-row">
                  <input type="text" class="input-text" style="max-width:165px;" data-review-reviewer placeholder="审核人署名" value="${escapeHtml(defaultReviewer)}" />
                  <input type="text" class="input-text" data-review-note placeholder="输入人工核验批注（可选，退回时建议写明具体修正部位）" />
                </div>
                <div style="display:flex;gap:8px;justify-content:flex-end;flex-wrap:wrap;">
                  <button type="button" class="btn btn-reject" data-review-decision="reject" data-sub-id="${escapeHtml(sub.id)}">✕ 退回重修 (Reject)</button>
                  <button type="button" class="btn btn-approve" data-review-decision="approve" data-sub-id="${escapeHtml(sub.id)}">✓ 批准合入 (Approve)</button>
                </div>
              </div>
            </div>
          </div>
        </article>`;
    })
    .join('');
}

// ============================================================================
// Building Select Synchronization across Modals & Filters
// ============================================================================

function syncBuildingSelectOptions() {
  const selectors = [
    { id: 'task-filter-building', includeAll: true, allLabel: '全部建筑' },
    { id: 'ev-filter-building', includeAll: true, allLabel: '全部建筑' },
    { id: 'sub-filter-building', includeAll: true, allLabel: '全部建筑' },
    { id: 'seed-building-select', includeAll: true, allLabel: 'CAMPUS · 全校通用', allValue: 'CAMPUS' },
    { id: 'scout-building-select', includeAll: true, allLabel: 'CAMPUS · 全校通用', allValue: 'CAMPUS' },
    { id: 'snap-building-select', includeAll: true, allLabel: 'CAMPUS · 全校通用', allValue: 'CAMPUS' },
    { id: 'evreq-building-select', includeAll: false },
    { id: 'nt-building', includeAll: false },
  ];

  for (const cfg of selectors) {
    const el = $(cfg.id);
    if (!el) continue;
    const prev = el.value;
    const opts = [];
    if (cfg.includeAll) {
      opts.push(`<option value="${cfg.allValue ?? ''}">${cfg.allLabel}</option>`);
    }
    for (const b of state.buildings) {
      opts.push(`<option value="${escapeHtml(b.code)}">${escapeHtml(b.code)} · ${escapeHtml(b.name)}</option>`);
    }
    if (!cfg.includeAll && !state.buildings.length) {
      opts.push('<option value="MAIN-ROOF">MAIN-ROOF · 主楼屋面</option>');
    }
    el.innerHTML = opts.join('');
    if (prev && Array.from(el.options).some((o) => o.value === prev)) {
      el.value = prev;
    }
  }
}

// ============================================================================
// Actions: Quick Dispatches, New Task, Seed URLs, Evidence Request, Reviews
// ============================================================================

async function handleQuickBuildingAction(action, buildingCode) {
  const b = state.buildings.find((item) => item.code === buildingCode);
  const bName = b?.name || buildingCode;

  try {
    if (action === 'astra_model') {
      const res = await apiRequest('/api/tasks', {
        method: 'POST',
        body: JSON.stringify({
          building_code: buildingCode,
          stage: 'astra_model',
          title: `${bName} · 6.3 Astra 自动建模精修`,
          description: `由总览控制台一键派发：基于 2025 现状基线、点云残差与已核验实拍证据执行 Builder ↔ Blind Critic 闭环重建。`,
          priority: 80,
          payload: { trigger: 'dashboard_quick_action', require_blind_critic: true },
          created_by: getReviewer(),
        }),
      });
      showToast(`已派发 6.3 Astra 自动建模任务（${res.id || buildingCode}）`, 'ok');
    } else if (action === 'diagnose_render') {
      const res = await apiRequest('/api/tasks', {
        method: 'POST',
        body: JSON.stringify({
          building_code: buildingCode,
          stage: 'diagnose_render',
          title: `${bName} · 生成 2x2 投影叠加诊断图`,
          description: `生成原片、线框投影叠加、Blender 渲染与点云残差热图 2x2 诊断四联图。`,
          priority: 85,
          payload: { trigger: 'dashboard_quick_action', quad_overlay: true },
          created_by: getReviewer(),
        }),
      });
      showToast(`已入队 2x2 投影叠加诊断渲染任务（${res.id || buildingCode}）`, 'ok');
    } else if (action === 'evidence_request') {
      await apiRequest('/api/evidence/request', {
        method: 'POST',
        body: JSON.stringify({
          building_code: buildingCode,
          query: `东莞中学 莞城本部 ${bName} 2025 实拍 建筑细节`,
          reason: `控制台一键补证：补充 ${bName}（${buildingCode}）清晰外立面与细部实拍证据`,
          gap_type: 'missing_viewpoint',
          target_era: '2025',
          need_level2_pose: true,
          requested_by: getReviewer(),
        }),
      });
      showToast(`已向 evidence_scout 派发「${bName}」全网/公众号补证任务`, 'ok');
    }
    await refreshAll({ silent: true });
  } catch (err) {
    showToast(`派发失败：${err.message}`, 'err');
  }
}

async function handleReviewSubmission(subId, decision, boxEl) {
  const reviewer = (boxEl.querySelector('[data-review-reviewer]')?.value || '').trim() || getReviewer();
  const note = (boxEl.querySelector('[data-review-note]')?.value || '').trim();
  localStorage.setItem(STORAGE_KEYS.reviewer, reviewer);

  const buttons = boxEl.querySelectorAll('button');
  buttons.forEach((btn) => (btn.disabled = true));

  try {
    await apiRequest(`/api/submissions/${encodeURIComponent(subId)}/review`, {
      method: 'POST',
      body: JSON.stringify({ decision, reviewer, note }),
    });
    showToast(decision === 'approve' ? `候选版本 ${subId} 已批准合入` : `候选版本 ${subId} 已退回重修`, decision === 'approve' ? 'ok' : 'warn');
    await refreshAll({ silent: true });
  } catch (err) {
    showToast(`审核提交失败：${err.message}`, 'err');
  } finally {
    buttons.forEach((btn) => (btn.disabled = false));
  }
}

// ============================================================================
// Navigation, Modals, Lightbox & Alumni Onboarding Commands
// ============================================================================

function switchTab(tabName) {
  state.activeTab = tabName;
  document.querySelectorAll('.nav-tab').forEach((btn) => {
    const active = btn.dataset.tab === tabName;
    btn.classList.toggle('is-active', active);
    btn.setAttribute('aria-selected', String(active));
  });
  document.querySelectorAll('.tab-panel').forEach((panel) => {
    panel.classList.toggle('is-active', panel.id === `panel-${tabName}`);
  });
}

function openModal(id) {
  const modal = $(id);
  if (!modal) return;
  if (id === 'modal-join') {
    updateJoinGuideCommands();
  } else if (id === 'modal-auth') {
    $('auth-token-input').value = getToken();
    $('auth-reviewer-input').value = getReviewer();
    $('auth-base-url-input').value = getBaseUrl();
  } else if (id === 'modal-new-task' && state.selectedBuildingCode) {
    const sel = $('nt-building');
    if (sel && Array.from(sel.options).some((o) => o.value === state.selectedBuildingCode)) {
      sel.value = state.selectedBuildingCode;
    }
  }
  modal.hidden = false;
}

function closeModal(id) {
  const modal = $(id);
  if (modal) modal.hidden = true;
}

function closeAllModals() {
  document.querySelectorAll('.modal-backdrop').forEach((m) => (m.hidden = true));
}

function openLightbox({ src, title, tag, meta }) {
  if (!src) return;
  $('lightbox-img').src = src;
  $('lightbox-title').textContent = title || '高清预览';
  $('lightbox-tag').textContent = tag || 'ASSET';
  $('lightbox-meta').textContent = meta || src;
  $('lightbox-raw-link').href = src;
  const stage = $('lightbox-stage');
  stage.classList.remove('is-zoomed');
  $('lightbox-zoom-toggle').textContent = '100% 原始尺寸';
  openModal('modal-lightbox');
}

function updateJoinGuideCommands() {
  const hubInput = $('join-hub-url');
  if (!hubInput.value.trim()) {
    hubInput.value = getBaseUrl() || window.location.origin;
  }
  const hubUrl = hubInput.value.trim().replace(/\/+$/, '');
  const workerName = ($('join-worker-name').value || 'alumni-gpu-01').trim();
  const tokenPlaceholder = getToken() ? '<已配置_DGZX_TOKEN>' : '<YOUR_DGZX_TOKEN>';

  $('code-ps-cmd').textContent =
    `$env:DGZX_TOKEN = "${tokenPlaceholder}"\n` +
    `.\\start_worker.ps1 -HubUrl "${hubUrl}" -WorkerName "${workerName}"`;

  $('code-py-cmd').textContent =
    'python -m dgzx_hub.worker_cli `\n' +
    `  --hub "${hubUrl}" \`\n` +
    `  --token "${tokenPlaceholder}" \`\n` +
    `  --worker-name "${workerName}" \`\n` +
    '  --model "gpt-6.3-astra"';

  $('code-docker-cmd').textContent =
    `docker build -f Dockerfile.worker -t dgzx-astra-worker .\n` +
    `docker run --rm --gpus all -e DGZX_TOKEN="${tokenPlaceholder}" \\\n` +
    `  dgzx-astra-worker --hub "${hubUrl}" --worker-name "${workerName}"`;
}

function updateAuthButtonIndicator() {
  const hasTok = Boolean(getToken());
  const label = $('auth-btn-label');
  if (label) {
    label.textContent = hasTok ? '已设令牌' : '令牌';
  }
}

async function copyElementText(targetId, btn) {
  const text = $(targetId)?.textContent || '';
  if (!text) return;
  try {
    await navigator.clipboard.writeText(text);
    const orig = btn.textContent;
    btn.textContent = '✓ 已复制';
    setTimeout(() => (btn.textContent = orig), 1500);
    showToast('命令已复制到剪贴板', 'ok', 2200);
  } catch {
    showToast('浏览器未授权剪贴板，请手动选中复制', 'warn');
  }
}

// ============================================================================
// Map Pan / Zoom / Pointer Telemetry Setup
// ============================================================================

function bindMapInteractions() {
  const svg = $('campus-svg');
  if (!svg) return;

  const applyZoom = (factor) => {
    const next = Math.max(0.65, Math.min(3.5, state.mapTransform.scale * factor));
    const cx = 450;
    const cy = 290;
    const ratio = next / state.mapTransform.scale;
    state.mapTransform.tx = cx - (cx - state.mapTransform.tx) * ratio;
    state.mapTransform.ty = cy - (cy - state.mapTransform.ty) * ratio;
    state.mapTransform.scale = next;
    renderCampusMap();
  };

  $('map-zoom-in')?.addEventListener('click', () => applyZoom(1.22));
  $('map-zoom-out')?.addEventListener('click', () => applyZoom(0.82));
  $('map-zoom-reset')?.addEventListener('click', () => {
    state.mapTransform = { scale: 1, tx: 0, ty: 0 };
    renderCampusMap();
  });
  $('map-toggle-datum')?.addEventListener('change', renderCampusMap);
  $('map-toggle-labels')?.addEventListener('change', renderCampusMap);

  svg.addEventListener(
    'wheel',
    (e) => {
      e.preventDefault();
      applyZoom(e.deltaY < 0 ? 1.12 : 0.89);
    },
    { passive: false }
  );

  svg.addEventListener('pointerdown', (e) => {
    if (e.target.closest('.svg-building-group')) return;
    state.mapDrag = { startX: e.clientX, startY: e.clientY, origTx: state.mapTransform.tx, origTy: state.mapTransform.ty };
    svg.setPointerCapture(e.pointerId);
  });

  svg.addEventListener('pointermove', (e) => {
    // Update cursor world coordinates HUD
    if (state.mapProjection) {
      const rect = svg.getBoundingClientRect();
      const svgX = ((e.clientX - rect.left) / rect.width) * 900;
      const svgY = ((e.clientY - rect.top) / rect.height) * 580;
      const rawX = (svgX - state.mapTransform.tx) / state.mapTransform.scale;
      const rawY = (svgY - state.mapTransform.ty) / state.mapTransform.scale;
      const [wx, wy] = state.mapProjection.fromSvg(rawX, rawY);
      const worldBox = state.overview?.map_bounds?.world_xy_m;
      if (!state.mapProjection.isWorldMetric && worldBox && Number.isFinite(worldBox.x_min) && Number.isFinite(worldBox.x_max)) {
        const mx = worldBox.x_min + ((wx - state.mapProjection.minX) / Math.max(1, state.mapProjection.maxX - state.mapProjection.minX)) * (worldBox.x_max - worldBox.x_min);
        const my = worldBox.y_max - ((wy - state.mapProjection.minY) / Math.max(1, state.mapProjection.maxY - state.mapProjection.minY)) * (worldBox.y_max - worldBox.y_min);
        $('map-cursor-coords').textContent = `X: ${mx.toFixed(1)}m   Y: ${my.toFixed(1)}m  (SVG ${wx.toFixed(0)}, ${wy.toFixed(0)})`;
      } else {
        const unit = state.mapProjection.isWorldMetric ? 'm' : '';
        $('map-cursor-coords').textContent = `X: ${wx.toFixed(1)}${unit}   Y: ${wy.toFixed(1)}${unit}`;
      }
    }

    if (!state.mapDrag) return;
    const rect = svg.getBoundingClientRect();
    const dx = ((e.clientX - state.mapDrag.startX) / rect.width) * 900;
    const dy = ((e.clientY - state.mapDrag.startY) / rect.height) * 580;
    state.mapTransform.tx = state.mapDrag.origTx + dx;
    state.mapTransform.ty = state.mapDrag.origTy + dy;
    const layer = $('svg-pan-zoom-layer');
    if (layer) {
      layer.setAttribute(
        'transform',
        `translate(${state.mapTransform.tx.toFixed(1)}, ${state.mapTransform.ty.toFixed(1)}) scale(${state.mapTransform.scale.toFixed(3)})`
      );
    }
  });

  const endDrag = () => {
    state.mapDrag = null;
  };
  svg.addEventListener('pointerup', endDrag);
  svg.addEventListener('pointercancel', endDrag);

  svg.addEventListener('click', (e) => {
    const group = e.target.closest('.svg-building-group');
    if (!group) return;
    const code = group.dataset.buildingCode;
    if (code) {
      state.selectedBuildingCode = code;
      renderCampusMap();
      renderBuildingRibbon();
      renderBuildingDrawer();
    }
  });

  svg.addEventListener('keydown', (e) => {
    if (e.key !== 'Enter' && e.key !== ' ') return;
    const group = e.target.closest('.svg-building-group');
    if (!group) return;
    e.preventDefault();
    state.selectedBuildingCode = group.dataset.buildingCode;
    renderCampusMap();
    renderBuildingRibbon();
    renderBuildingDrawer();
  });
}

// ============================================================================
// Event Binding & Bootstrapping
// ============================================================================

function bindEvents() {
  // Tab navigation
  document.querySelectorAll('.nav-tab').forEach((btn) => {
    btn.addEventListener('click', () => switchTab(btn.dataset.tab));
  });

  // Keyboard shortcuts (instant, no animation per emil-design-eng)
  document.addEventListener('keydown', (e) => {
    if (e.key === 'Escape') {
      closeAllModals();
      return;
    }
    const tag = (e.target?.tagName || '').toLowerCase();
    if (tag === 'input' || tag === 'textarea' || tag === 'select' || e.ctrlKey || e.metaKey || e.altKey) {
      return;
    }
    if (e.key === '1') switchTab('overview');
    else if (e.key === '2') switchTab('workers');
    else if (e.key === '3') switchTab('evidence');
    else if (e.key === '4') switchTab('submissions');
  });

  // Topbar actions & shortcuts
  $('btn-refresh-all')?.addEventListener('click', async () => {
    await refreshAll();
    showToast('已同步最新 Hub 数据', 'info', 2000);
  });
  $('btn-open-join')?.addEventListener('click', () => openModal('modal-join'));
  $('btn-fleet-join')?.addEventListener('click', () => openModal('modal-join'));
  $('btn-open-auth')?.addEventListener('click', () => openModal('modal-auth'));
  $('btn-open-new-task')?.addEventListener('click', () => openModal('modal-new-task'));
  $('btn-jump-live-stream')?.addEventListener('click', () => switchTab('workers'));

  const kpiSub = $('kpi-card-submissions');
  kpiSub?.addEventListener('click', () => switchTab('submissions'));
  kpiSub?.addEventListener('keydown', (e) => {
    if (e.key === 'Enter' || e.key === ' ') {
      e.preventDefault();
      switchTab('submissions');
    }
  });

  // Drawer clear & ribbon selection & delegated quick actions
  $('drawer-clear-btn')?.addEventListener('click', () => {
    state.selectedBuildingCode = null;
    renderCampusMap();
    renderBuildingRibbon();
    renderBuildingDrawer();
  });

  document.addEventListener('click', (e) => {
    // Modal close buttons or backdrop click
    const closeTarget = e.target.closest('[data-close-modal]');
    if (closeTarget) {
      closeModal(closeTarget.dataset.closeModal);
      return;
    }
    if (e.target.classList.contains('modal-backdrop')) {
      e.target.hidden = true;
      return;
    }

    // Copy buttons
    const copyBtn = e.target.closest('[data-copy-target]');
    if (copyBtn) {
      copyElementText(copyBtn.dataset.copyTarget, copyBtn);
      return;
    }

    // Building ribbon select
    const ribbonBtn = e.target.closest('[data-select-building]');
    if (ribbonBtn) {
      state.selectedBuildingCode = ribbonBtn.dataset.selectBuilding;
      renderCampusMap();
      renderBuildingRibbon();
      renderBuildingDrawer();
      return;
    }

    // Jump to evidence filtered by building
    const jumpEv = e.target.closest('[data-jump-evidence]');
    if (jumpEv) {
      const code = jumpEv.dataset.jumpEvidence;
      const sel = $('ev-filter-building');
      if (sel) sel.value = code;
      switchTab('evidence');
      renderEvidence();
      return;
    }

    // Drawer quick action buttons
    const quickBtn = e.target.closest('[data-quick-action]');
    if (quickBtn) {
      handleQuickBuildingAction(quickBtn.dataset.quickAction, quickBtn.dataset.building);
      return;
    }

    // Submission review buttons
    const revBtn = e.target.closest('[data-review-decision]');
    if (revBtn) {
      const subId = revBtn.dataset.subId;
      const box = revBtn.closest('[data-review-box]');
      if (subId && box) {
        handleReviewSubmission(subId, revBtn.dataset.reviewDecision, box);
      }
      return;
    }

    // Lightbox trigger
    const lbTrigger = e.target.closest('[data-lightbox-src]');
    if (lbTrigger) {
      openLightbox({
        src: lbTrigger.dataset.lightboxSrc,
        title: lbTrigger.dataset.lightboxTitle,
        tag: lbTrigger.dataset.lightboxTag,
        meta: lbTrigger.dataset.lightboxMeta,
      });
    }
  });

  // Lightbox zoom toggle
  $('lightbox-zoom-toggle')?.addEventListener('click', () => {
    const stage = $('lightbox-stage');
    const zoomed = stage.classList.toggle('is-zoomed');
    $('lightbox-zoom-toggle').textContent = zoomed ? '适配窗口' : '100% 原始尺寸';
  });

  // Live WS console buttons
  $('btn-ws-pause')?.addEventListener('click', (e) => {
    state.wsPaused = !state.wsPaused;
    e.currentTarget.textContent = state.wsPaused ? '继续' : '暂停';
    if (!state.wsPaused) renderLiveLog();
  });
  $('btn-ws-clear')?.addEventListener('click', () => {
    state.liveLogs = [];
    renderLiveLog();
  });

  // Filters
  ['task-filter-building', 'task-filter-stage', 'task-filter-status', 'task-filter-search'].forEach((id) => {
    $(id)?.addEventListener('input', renderTasks);
    $(id)?.addEventListener('change', renderTasks);
  });

  ['ev-filter-building', 'ev-filter-source', 'ev-filter-era', 'ev-filter-level', 'ev-filter-verified', 'ev-filter-search'].forEach((id) => {
    $(id)?.addEventListener('input', renderEvidence);
    $(id)?.addEventListener('change', renderEvidence);
  });

  $('ev-view-grid')?.addEventListener('click', () => {
    state.evidenceViewMode = 'grid';
    $('ev-view-grid').classList.add('is-active');
    $('ev-view-table').classList.remove('is-active');
    renderEvidence();
  });
  $('ev-view-table')?.addEventListener('click', () => {
    state.evidenceViewMode = 'table';
    $('ev-view-table').classList.add('is-active');
    $('ev-view-grid').classList.remove('is-active');
    renderEvidence();
  });

  ['sub-filter-status', 'sub-filter-building'].forEach((id) => {
    $(id)?.addEventListener('change', renderSubmissions);
  });

  // Join Guide dynamic inputs
  $('join-worker-name')?.addEventListener('input', updateJoinGuideCommands);
  $('join-hub-url')?.addEventListener('input', updateJoinGuideCommands);

  // Form: New Task (POST /api/tasks)
  $('form-new-task')?.addEventListener('submit', async (e) => {
    e.preventDefault();
    const btn = $('btn-create-task-submit');
    let payloadObj = {};
    const rawPayload = ($('nt-payload').value || '').trim();
    if (rawPayload) {
      try {
        payloadObj = JSON.parse(rawPayload);
      } catch {
        showToast('附加参数不是合法 JSON，请检查括号与引号', 'err');
        return;
      }
    }

    btn.disabled = true;
    try {
      const created = await apiRequest('/api/tasks', {
        method: 'POST',
        body: JSON.stringify({
          building_code: $('nt-building').value,
          stage: $('nt-stage').value,
          title: $('nt-title').value.trim(),
          description: $('nt-description').value.trim(),
          priority: Number($('nt-priority').value || 50),
          payload: payloadObj,
          created_by: getReviewer(),
        }),
      });
      closeModal('modal-new-task');
      $('form-new-task').reset();
      showToast(`任务已入队：${created.title || created.id}`, 'ok');
      await refreshAll({ silent: true });
    } catch (err) {
      showToast(`创建任务失败：${err.message}`, 'err');
    } finally {
      btn.disabled = false;
    }
  });

  // Form: Seed WeChat URLs (POST /api/evidence/seed-urls)
  $('form-seed-urls')?.addEventListener('submit', async (e) => {
    e.preventDefault();
    const raw = $('seed-urls-textarea').value || '';
    const urls = raw
      .split(/\r?\n/)
      .map((line) => line.trim())
      .filter((line) => line && /^https?:\/\//i.test(line));

    if (!urls.length) {
      showToast('请输入至少一条以 http:// 或 https:// 开头的推文链接', 'warn');
      return;
    }

    const btn = $('btn-submit-seed');
    btn.disabled = true;
    try {
      const res = await apiRequest('/api/evidence/seed-urls', {
        method: 'POST',
        body: JSON.stringify({
          urls,
          building_code: $('seed-building-select').value || 'CAMPUS',
          note: $('seed-note-input').value.trim(),
          submitted_by: getReviewer(),
        }),
      });
      $('seed-urls-textarea').value = '';
      $('seed-note-input').value = '';
      showToast(`已投喂 ${res.added_count ?? urls.length} 条链接并派发采集任务`, 'ok');
      await refreshAll({ silent: true });
    } catch (err) {
      showToast(`推文投喂失败：${err.message}`, 'err');
    } finally {
      btn.disabled = false;
    }
  });

  // Form: Evidence Request (POST /api/evidence/request)
  $('form-evidence-request')?.addEventListener('submit', async (e) => {
    e.preventDefault();
    const btn = $('btn-submit-evreq');
    const buildingCode = $('evreq-building-select').value;
    const part = $('evreq-target-part').value.trim();
    const query = $('evreq-query').value.trim();

    btn.disabled = true;
    try {
      await apiRequest('/api/evidence/request', {
        method: 'POST',
        body: JSON.stringify({
          building_code: buildingCode,
          query,
          reason: part,
          target_views: part ? [part] : [],
          target_era: '2025',
          need_level2_pose: $('evreq-require-level2').checked,
          requested_by: getReviewer(),
        }),
      });
      $('evreq-target-part').value = '';
      $('evreq-query').value = '';
      showToast(`已发起 ${buildingCode} 按需补证任务`, 'ok');
      await refreshAll({ silent: true });
    } catch (err) {
      showToast(`发起补证失败：${err.message}`, 'err');
    } finally {
      btn.disabled = false;
    }
  });

  // Form: Immediate Run-Scout (POST /api/evidence/run-scout)
  $('form-run-scout')?.addEventListener('submit', async (e) => {
    e.preventDefault();
    const btn = $('btn-run-scout');
    const mode = $('scout-mode-select').value;
    const query = ($('scout-query-input').value || '').trim();
    const payload = {
      building_code: $('scout-building-select').value || 'CAMPUS',
      use_seed_file: mode === 'seed',
      query: mode === 'query' ? query || null : null,
      era: '2025',
      limit_per_source: Math.max(1, Math.min(30, Number($('scout-limit-input').value || 5))),
      use_vlm: $('scout-use-vlm').checked,
      attempt_level2: $('scout-level2').checked,
    };

    btn.disabled = true;
    btn.textContent = '采集中…';
    try {
      const res = await apiRequest('/api/evidence/run-scout', {
        method: 'POST',
        body: JSON.stringify(payload),
      });
      showToast(
        `Scout 执行完成：入池 ${res.ingested ?? 0} 条，待人工微信快照 ${res.pending_human_captures ?? 0} 条`,
        'ok',
        4800
      );
      await refreshAll({ silent: true });
    } catch (err) {
      showToast(`运行 Scout 失败：${err.message}`, 'err');
    } finally {
      btn.disabled = false;
      btn.textContent = '立即运行采集';
    }
  });

  // Form: Import Human Snapshot (POST /api/evidence/import-snapshot multipart)
  $('form-import-snapshot')?.addEventListener('submit', async (e) => {
    e.preventDefault();
    const fileInput = $('snap-file-input');
    const file = fileInput?.files?.[0];
    if (!file) {
      showToast('请先选择 .mhtml / .html / 图片文件', 'warn');
      return;
    }

    const btn = $('btn-import-snapshot');
    const fd = new FormData();
    fd.append('file', file, file.name);
    fd.append('building_code', $('snap-building-select').value || 'CAMPUS');
    fd.append('hint_era', $('snap-era-select').value || '2025');
    fd.append('use_vlm', String($('snap-use-vlm').checked));
    fd.append('attempt_level2', String($('snap-level2').checked));

    btn.disabled = true;
    btn.textContent = '脱敏入池中…';
    try {
      const res = await apiRequest('/api/evidence/import-snapshot', {
        method: 'POST',
        body: fd,
      });
      fileInput.value = '';
      showToast(`快照导入完成：已脱敏入池 ${res.ingested ?? 0} 条实拍证据`, 'ok', 4500);
      await refreshAll({ silent: true });
    } catch (err) {
      showToast(`快照导入失败：${err.message}`, 'err');
    } finally {
      btn.disabled = false;
      btn.textContent = '上传并脱敏入池';
    }
  });

  // Refresh Pending Captures button
  $('btn-refresh-pending')?.addEventListener('click', async () => {
    try {
      const data = await apiRequest('/api/evidence/pending-captures');
      state.pendingCapturesAvailable = true;
      state.pendingCaptures = extractList(data, ['items']);
      renderPendingCaptures();
      showToast(`已刷新待人工保存队列（${state.pendingCaptures.length} 条）`, 'info', 2200);
    } catch (err) {
      showToast(`刷新拦截队列失败：${err.message}`, 'err');
    }
  });

  // Form: Auth Token & Hub Config
  $('form-auth')?.addEventListener('submit', async (e) => {
    e.preventDefault();
    const tok = $('auth-token-input').value.trim();
    const reviewer = $('auth-reviewer-input').value.trim() || 'maintainer';
    const baseUrl = $('auth-base-url-input').value.trim().replace(/\/+$/, '');

    if (tok) localStorage.setItem(STORAGE_KEYS.token, tok);
    else localStorage.removeItem(STORAGE_KEYS.token);

    localStorage.setItem(STORAGE_KEYS.reviewer, reviewer);

    if (baseUrl) localStorage.setItem(STORAGE_KEYS.baseUrl, baseUrl);
    else localStorage.removeItem(STORAGE_KEYS.baseUrl);

    updateAuthButtonIndicator();
    closeModal('modal-auth');
    showToast('连接与认证配置已保存', 'ok');
    connectWebSocket();
    await refreshAll();
  });

  $('btn-auth-clear')?.addEventListener('click', () => {
    localStorage.removeItem(STORAGE_KEYS.token);
    $('auth-token-input').value = '';
    updateAuthButtonIndicator();
    showToast('已清除本地保存的 Bearer 令牌', 'info');
  });

  $('btn-auth-test')?.addEventListener('click', async () => {
    const prevBase = getBaseUrl();
    const prevTok = getToken();
    const testBase = $('auth-base-url-input').value.trim().replace(/\/+$/, '');
    const testTok = $('auth-token-input').value.trim();
    if (testBase) localStorage.setItem(STORAGE_KEYS.baseUrl, testBase);
    else localStorage.removeItem(STORAGE_KEYS.baseUrl);
    if (testTok) localStorage.setItem(STORAGE_KEYS.token, testTok);
    else localStorage.removeItem(STORAGE_KEYS.token);

    try {
      const h = await apiRequest('/api/health');
      showToast(`连接成功：Hub v${h.version || '?'} (${h.status || 'ok'})`, 'ok');
    } catch (err) {
      showToast(`连接测试失败：${err.message}`, 'err');
    } finally {
      if (prevBase) localStorage.setItem(STORAGE_KEYS.baseUrl, prevBase);
      else localStorage.removeItem(STORAGE_KEYS.baseUrl);
      if (prevTok) localStorage.setItem(STORAGE_KEYS.token, prevTok);
      else localStorage.removeItem(STORAGE_KEYS.token);
    }
  });

  bindMapInteractions();
}

// Tick all lease countdown elements smoothly every 1s without DOM re-render
function startLeaseTicker() {
  setInterval(() => {
    document.querySelectorAll('[data-lease-exp]').forEach((el) => {
      const iso = el.getAttribute('data-lease-exp');
      if (iso) {
        el.textContent = fmtLeaseCountdown(iso);
      }
    });
  }, 1000);
}

// ============================================================================
// Init
// ============================================================================

async function init() {
  updateAuthButtonIndicator();
  bindEvents();
  startLeaseTicker();
  connectWebSocket();
  await refreshAll();
}

init();
