'use strict';

const $ = (sel) => document.querySelector(sel);

const state = {
  status: null,
  catalog: { modes: [], reserved: [], default: '' },
  lastSeq: 0,
  cardNodes: new Map(),
  monumentBase: null,
  running: false,
  pollTimer: null,
  heartbeatTimer: null,
  logTimer: null,
  tickTimer: null,
  connected: false,
  page: 'home',
};

const STATUS_LABEL = { ready: '就绪', cooldown: '冷却中', running: '进行中', completed: '已通关', failed: '本轮跳过' };
const PHASE_LABEL = { opening: '开启阶段', exploring: '探索中', fighting: '战斗中', waiting: '冷却等待', idle: '空闲' };
const KIND_LABEL = { bot: '挂机中', open_once: '单碑测试中', test_all: '自检中' };

/* ---------------- 显式关闭收尾 ---------------- */

let shutdownBeaconSent = false;

function notifyShutdownBeacon() {
  if (shutdownBeaconSent) return;
  shutdownBeaconSent = true;
  try {
    if (navigator.sendBeacon) {
      /* ?src=unload：后端只记提示，等心跳真空再收尾，避免 F5 刷新把服务端关掉 */
      navigator.sendBeacon('/api/shutdown?src=unload', '');
    } else {
      fetch('/api/shutdown?src=unload', { method: 'POST', keepalive: true }).catch(() => {});
    }
  } catch (err) {
    /* 收尾通知失败不阻塞页面关闭 */
  }
}

window.addEventListener('pagehide', notifyShutdownBeacon);
window.addEventListener('beforeunload', notifyShutdownBeacon);

/* ---------------- 基础工具 ---------------- */

async function api(path, options = {}) {
  const init = { method: options.method || 'GET', headers: {} };
  if (options.body !== undefined) {
    init.headers['Content-Type'] = 'application/json';
    init.body = JSON.stringify(options.body);
  }
  const res = await fetch(path, init);
  let data = {};
  try {
    data = await res.json();
  } catch (err) {
    throw new Error(`接口返回非 JSON（HTTP ${res.status}）`);
  }
  if (!res.ok || data.ok === false) {
    throw new Error(data.error || `HTTP ${res.status}`);
  }
  return data;
}

function fmtSeconds(sec) {
  const total = Math.max(0, Math.round(sec));
  const h = Math.floor(total / 3600);
  const m = Math.floor((total % 3600) / 60);
  const s = total % 60;
  const two = (n) => String(n).padStart(2, '0');
  return h > 0 ? `${h}:${two(m)}:${two(s)}` : `${two(m)}:${two(s)}`;
}

function toast(message, kind = '') {
  const box = $('#toasts');
  const el = document.createElement('div');
  el.className = `toast ${kind === 'ok' ? 'is-ok' : kind === 'err' ? 'is-err' : ''}`;
  el.textContent = message;
  box.appendChild(el);
  setTimeout(() => {
    el.style.transition = 'opacity .2s ease';
    el.style.opacity = '0';
    setTimeout(() => el.remove(), 220);
  }, 2600);
}

/* ---------------- 页面切换 ---------------- */

const PAGE_META = {
  home: ['主控台', '四座纪念碑实时状态与挂机控制'],
  settings: ['参数设置', '仅写入 config/user.json，不动只读配置'],
  about: ['关于 / 架构', '版本信息与运行链路速查'],
};

function switchPage(page, updateHash = true) {
  if (!PAGE_META[page]) page = 'home';
  state.page = page;
  document.querySelectorAll('.nav-item').forEach((btn) => {
    btn.classList.toggle('is-active', btn.dataset.page === page);
  });
  ['home', 'settings', 'about'].forEach((key) => {
    const el = document.getElementById(`page-${key}`);
    if (el) el.classList.toggle('is-active', key === page);
  });
  const [title, sub] = PAGE_META[page] || PAGE_META.home;
  $('#page-title').textContent = title;
  $('#page-sub').textContent = sub;
  updateTitle();
  if (updateHash) history.replaceState(null, '', `#${page}`);
  if (page === 'settings') loadConfig().catch((err) => toast(err.message, 'err'));
  if (page === 'about') renderAbout();
}

function updateTitle() {
  const version = state.status?.version || '1.1';
  const name = state.page === 'home' ? '' : ` · ${PAGE_META[state.page][0]}`;
  document.title = `MaaAethric v${version}${name}`;
}

/* ---------------- 模式 ---------------- */

function modeById(id) {
  return state.catalog.modes.find((m) => m.id === id);
}

function fillModeSelects() {
  const options = state.catalog.modes.map((m) => ({ value: m.id, label: m.display_name }));
  const current = state.status?.mode?.id || state.catalog.default;
  ['#mode-select', '#f-mode'].forEach((sel) => {
    const el = $(sel);
    if (!el) return;
    el.innerHTML = '';
    options.forEach((opt) => {
      const o = document.createElement('option');
      o.value = opt.value;
      o.textContent = opt.label;
      el.appendChild(o);
    });
    state.catalog.reserved.forEach((r) => {
      const o = document.createElement('option');
      o.value = `__reserved_${r.id}`;
      o.textContent = r.display_name;
      o.disabled = true;
      el.appendChild(o);
    });
    el.value = current;
  });
  const mode = modeById(current);
  $('#side-mode').textContent = mode ? mode.display_name : '未加载模式';
}

/* ---------------- 纪念碑卡片 ---------------- */

function ensureCards(items) {
  const grid = $('#monument-grid');
  const sameSet =
    grid.children.length === items.length && items.every((it) => state.cardNodes.has(it.name));
  if (sameSet) return;
  grid.innerHTML = '';
  state.cardNodes.clear();
  items.forEach((it) => {
    const card = document.createElement('div');
    card.className = 'mon-card';
    card.innerHTML = `
      <div class="mon-head"><span class="mon-name"></span><span class="pill"></span></div>
      <div class="mon-time"></div>
      <div class="bar"><i></i></div>
      <div class="mon-foot"><span class="mon-opened"></span><span class="mon-path"></span></div>
      <div class="mon-clears"></div>`;
    card.querySelector('.mon-name').textContent = it.short;
    grid.appendChild(card);
    state.cardNodes.set(it.name, card);
  });
}

function paintCards() {
  const base = state.monumentBase;
  if (!base) return;
  const drift = (Date.now() - base.at) / 1000;
  base.items.forEach((it) => {
    const card = state.cardNodes.get(it.name);
    if (!card) return;
    let status = it.status;
    let remaining = Math.max(0, it.remaining - drift);
    if (status === 'cooldown' && remaining <= 0) {
      status = 'ready';
      remaining = 0;
    }
    card.dataset.status = status;
    const pill = card.querySelector('.pill');
    pill.className = `pill pill-${status}`;
    pill.textContent = STATUS_LABEL[status] || status;

    const timeEl = card.querySelector('.mon-time');
    timeEl.className = 'mon-time';
    if (status === 'cooldown') {
      timeEl.textContent = fmtSeconds(remaining);
    } else if (status === 'ready') {
      timeEl.textContent = '可开启';
      timeEl.classList.add('is-ready');
    } else if (status === 'completed') {
      timeEl.textContent = '已通关';
      timeEl.classList.add('is-done');
    } else if (status === 'failed') {
      timeEl.textContent = '本轮跳过';
      timeEl.classList.add('is-failed');
    } else {
      timeEl.textContent = '进行中';
    }

    const ratio =
      status === 'cooldown' && it.cooldown_seconds
        ? Math.min(1, Math.max(0, 1 - remaining / it.cooldown_seconds))
        : status === 'ready' || status === 'completed'
          ? 1
          : status === 'failed'
            ? 0.35
            : 0.5;
    card.querySelector('.bar i').style.width = `${(ratio * 100).toFixed(1)}%`;

    card.querySelector('.mon-opened').textContent = it.opened_iso
      ? `${it.opened_iso.slice(11, 16)} 开启`
      : '本轮未开启';
    card.querySelector('.mon-path').textContent = it.path || '';
    card.querySelector('.mon-clears').textContent =
      `本次 ${it.session_clears ?? 0} 次 · 累计 ${it.total_clears ?? 0} 次`;
  });
}

/* ---------------- 本轮进度 ---------------- */

function renderRound(round) {
  if (!round) return;
  $('#round-id').textContent = `第 ${round.session_round || round.round_id || 0} 轮`;
  $('#round-phase').textContent = PHASE_LABEL[round.phase] || round.phase || '—';
  const total = round.total || 4;
  const done = (round.completed || 0) + (round.failed || 0);
  $('#round-fill').style.width = `${Math.min(100, (done / total) * 100)}%`;
  const parts = [
    `已通关 ${round.completed || 0}`,
    `已开启 ${round.opened || 0}`,
    `跳过 ${round.failed || 0}`,
    `进度 ${done}/${total}`,
  ];
  if (round.current_monument) parts.push(`当前：${round.current_monument}`);
  if (round.used_paths && round.used_paths.length) parts.push(`路线：${round.used_paths.join('、')}`);
  if (round.updated_at) parts.push(`更新 ${round.updated_at.replace('T', ' ').slice(11, 19)}`);
  $('#round-meta').textContent = parts.join(' · ');
}

/* ---------------- 状态轮询 ---------------- */

function setConnected(ok) {
  state.connected = ok;
  const badge = $('#badge-conn');
  badge.className = `badge ${ok ? 'is-ok' : 'is-err'}`;
  badge.querySelector('span').textContent = ok ? '本地服务已连接' : '本地服务已断开';
  const dot = $('#side-dot');
  if (!ok) {
    dot.className = 'dot is-off';
    $('#side-text').textContent = '服务已断开';
  }
}

function renderStatus(st) {
  state.status = st;
  setConnected(true);
  if (st.version) {
    $('#brand-version').textContent = `v${st.version}`;
    $('#about-version').textContent = `v${st.version}`;
    updateTitle();
  }
  const runner = st.runner || {};
  state.running = !!runner.running;

  const badge = $('#badge-run');
  if (runner.running) {
    badge.className = 'badge is-run';
    badge.textContent = `${KIND_LABEL[runner.kind] || '运行中'} ${Math.round(runner.elapsed || 0)}s`;
    $('#side-dot').className = 'dot is-run';
    $('#side-text').textContent = KIND_LABEL[runner.kind] || '运行中';
  } else {
    $('#side-dot').className = 'dot is-on';
    $('#side-text').textContent = '本地服务已连接';
    if (runner.exit_code !== null && runner.exit_code !== undefined) {
      const okExit = runner.exit_code === 0;
      badge.className = `badge ${okExit ? 'is-ok' : 'is-err'}`;
      badge.textContent = okExit ? '上次任务正常退出' : `上次退出码 ${runner.exit_code}`;
    } else {
      badge.className = 'badge';
      badge.textContent = '空闲';
    }
  }

  $('#btn-start').disabled = state.running;
  $('#btn-stop').disabled = !state.running;
  $('#btn-kill').disabled = !state.running;
  $('#mode-select').disabled = state.running;

  const items = st.monument?.items || [];
  ensureCards(items);
  state.monumentBase = { at: Date.now(), items };
  paintCards();
  renderRound(st.monument?.round);

  if (st.mode?.id) {
    state.catalog.default = st.mode.id;
    if (!state.running && $('#mode-select').value !== st.mode.id) {
      $('#mode-select').value = st.mode.id;
    }
  }
  renderAbout();
}

async function pollStatus() {
  try {
    const st = await api('/api/status');
    renderStatus(st);
  } catch (err) {
    setConnected(false);
  }
}

async function loadCatalog() {
  const data = await api('/api/modes');
  state.catalog = { modes: data.modes || [], reserved: data.reserved || [], default: data.default || '' };
  fillModeSelects();
  const reservedBox = $('#about-reserved');
  if (reservedBox) {
    reservedBox.innerHTML = '';
    state.catalog.reserved.forEach((r) => {
      const chip = document.createElement('span');
      chip.className = 'chip';
      chip.textContent = `${r.display_name} · 置灰预留`;
      reservedBox.appendChild(chip);
    });
  }
}

/* ---------------- 日志 ---------------- */

function classify(text) {
  if (/Traceback|Error|错误|失败|停机|退出码非 0|异常/.test(text)) return 'is-err';
  if (/警告|Warn|退避|熔断|跳过|SKIP/i.test(text)) return 'is-warn';
  if (/Phase\s*\d|\[Phase|\[Mode\]|\[Stop\]|\[Exit\]/.test(text)) return 'is-info';
  if (/成功|完成|通过|PASS|就绪/.test(text)) return 'is-ok';
  if (text.startsWith('[GUI]')) return 'is-gui';
  return '';
}

function appendLogLines(lines) {
  const body = $('#log-body');
  const empty = $('#log-empty');
  if (empty) empty.remove();
  const nearBottom = body.scrollHeight - body.scrollTop - body.clientHeight < 60;
  lines.forEach((line) => {
    const row = document.createElement('div');
    row.className = `log-line ${classify(line.text)}`;
    const t = document.createElement('span');
    t.className = 'log-time';
    t.textContent = line.t;
    const s = document.createElement('span');
    s.className = 'log-text';
    s.textContent = line.text;
    row.appendChild(t);
    row.appendChild(s);
    body.appendChild(row);
  });
  while (body.children.length > 900) body.removeChild(body.firstChild);
  const count = body.querySelectorAll('.log-line').length;
  $('#log-count').textContent = `${count} 行`;
  if ($('#autoscroll').checked && nearBottom) body.scrollTop = body.scrollHeight;
}

async function pollLogs() {
  try {
    const data = await api(`/api/logs?since=${state.lastSeq}`);
    if (data.lines && data.lines.length) appendLogLines(data.lines);
    state.lastSeq = data.next ?? state.lastSeq;
  } catch (err) {
    /* 断线时静默，由状态轮询提示 */
  }
}

/* ---------------- 动作 ---------------- */

async function startBot() {
  const mode = $('#mode-select').value;
  if (!mode || mode.startsWith('__reserved_')) {
    toast('请选择一个可用模式', 'err');
    return;
  }
  try {
    await api('/api/start', { method: 'POST', body: { mode } });
    toast('挂机已启动', 'ok');
    pollStatus();
  } catch (err) {
    toast(err.message, 'err');
  }
}

async function stopBot() {
  try {
    toast('已发送优雅停止，等待子进程安全退出…');
    const data = await api('/api/stop', { method: 'POST' });
    toast(data.already ? '当前没有运行中的任务' : `已停止（退出码 ${data.exit_code ?? 0}）`, 'ok');
    pollStatus();
  } catch (err) {
    toast(err.message, 'err');
  }
}

async function killBot() {
  if (!window.confirm('强制终止会立即杀掉子进程（可能丢失当前楼层进度），确定继续？')) return;
  try {
    await api('/api/kill', { method: 'POST' });
    toast('已强制终止', 'ok');
    pollStatus();
  } catch (err) {
    toast(err.message, 'err');
  }
}

function openMonumentDialog() {
  const list = $('#modal-list');
  list.innerHTML = '';
  (state.monumentBase?.items || []).forEach((it) => {
    const btn = document.createElement('button');
    btn.className = 'btn btn-ghost';
    btn.textContent = it.short;
    btn.addEventListener('click', () => {
      runOpenOnce(it.name);
    });
    list.appendChild(btn);
  });
  $('#modal-monument').hidden = false;
}

async function runOpenOnce(monument) {
  $('#modal-monument').hidden = true;
  try {
    await api('/api/action/open-once', { method: 'POST', body: { monument } });
    toast(`单碑测试已启动：${monument}`, 'ok');
    pollStatus();
  } catch (err) {
    toast(err.message, 'err');
  }
}

async function runSelfTest() {
  try {
    await api('/api/action/test-all', { method: 'POST' });
    toast('自检已启动，日志会实时滚动', 'ok');
    pollStatus();
  } catch (err) {
    toast(err.message, 'err');
  }
}

async function openTarget(target) {
  try {
    await api('/api/open', { method: 'POST', body: { target } });
  } catch (err) {
    toast(err.message, 'err');
  }
}

/* ---------------- 设置 ---------------- */

async function loadConfig() {
  const data = await api('/api/config');
  const eff = data.effective || {};
  const user = data.user || {};
  const adb = eff.adb || {};
  $('#f-address').value = adb.address ?? '';
  $('#f-mumu-index').value = adb.mumu_index ?? 0;
  $('#f-adb-path').value = user.adb?.adb_path ?? '';
  $('#f-mumu-manager').value = user.adb?.mumu_manager_path ?? '';
  $('#f-auto-detect').checked = adb.auto_detect !== false;
  $('#f-mumu-extras').checked = adb.use_mumu_extras !== false;
  $('#f-skill-keyword').value = eff.combat?.skill_keyword ?? '';
  $('#f-chest-priority').value = (eff.exploration?.chest_priority || []).join(', ');
  $('#f-mode').value = eff.mode_id || state.catalog.default;
}

async function saveConfig(event) {
  event.preventDefault();
  const payload = {
    adb: {
      address: $('#f-address').value.trim(),
      auto_detect: $('#f-auto-detect').checked,
      use_mumu_extras: $('#f-mumu-extras').checked,
      mumu_index: Number($('#f-mumu-index').value || 0),
      adb_path: $('#f-adb-path').value.trim(),
      mumu_manager_path: $('#f-mumu-manager').value.trim(),
    },
    combat: { skill_keyword: $('#f-skill-keyword').value.trim() },
    exploration: {
      chest_priority: $('#f-chest-priority')
        .value.split(',')
        .map((s) => s.trim())
        .filter(Boolean),
    },
    mode_id: $('#f-mode').value,
  };
  try {
    const data = await api('/api/config', { method: 'POST', body: payload });
    toast(`已保存到 ${data.path}`, 'ok');
    await loadCatalog();
    await pollStatus();
  } catch (err) {
    toast(err.message, 'err');
  }
}

/* ---------------- 关于 ---------------- */

function renderAbout() {
  const st = state.status;
  if (!st) return;
  const mode = modeById(st.mode?.id || state.catalog.default);
  $('#about-mode').textContent = mode
    ? `${mode.display_name}（${mode.expected_floors} 层 · ${mode.id}）`
    : '—';
  $('#about-python').textContent = st.server?.python || '—';
  $('#about-url').textContent = `http://127.0.0.1:${st.server?.port || location.port}/`;
}

/* ---------------- 启动 ---------------- */

async function boot() {
  document.querySelectorAll('.nav-item').forEach((btn) => {
    btn.addEventListener('click', () => switchPage(btn.dataset.page));
  });
  document.querySelectorAll('[data-open]').forEach((btn) => {
    btn.addEventListener('click', () => openTarget(btn.dataset.open));
  });
  $('#btn-start').addEventListener('click', startBot);
  $('#btn-stop').addEventListener('click', stopBot);
  $('#btn-kill').addEventListener('click', killBot);
  $('#btn-open-once').addEventListener('click', openMonumentDialog);
  $('#btn-test').addEventListener('click', runSelfTest);
  $('#btn-logs').addEventListener('click', () => openTarget('logs'));
  $('#btn-clear').addEventListener('click', () => {
    const body = $('#log-body');
    body.innerHTML = '<div class="log-empty" id="log-empty">日志已清空（服务端仍在继续记录）。</div>';
    $('#log-count').textContent = '0 行';
  });
  $('#settings-form').addEventListener('submit', saveConfig);
  $('#btn-reload-config').addEventListener('click', () => loadConfig().then(() => toast('已重新读取配置', 'ok')));
  document.querySelectorAll('[data-close]').forEach((btn) => {
    btn.addEventListener('click', () => { $('#modal-monument').hidden = true; });
  });
  $('#modal-monument').addEventListener('click', (e) => {
    if (e.target.id === 'modal-monument') $('#modal-monument').hidden = true;
  });
  document.addEventListener('keydown', (e) => {
    if (e.key === 'Escape') $('#modal-monument').hidden = true;
  });

  try {
    await loadCatalog();
    await pollStatus();
  } catch (err) {
    toast(`初始化失败：${err.message}`, 'err');
  }

  const initial = (location.hash || '#home').slice(1);
  if (initial !== 'home' && PAGE_META[initial]) switchPage(initial, false);

  const beat = async () => {
    try {
      await api('/api/heartbeat', { method: 'POST' });
    } catch (err) {
      setConnected(false);
    }
  };
  beat();
  state.heartbeatTimer = setInterval(beat, 2000);
  state.pollTimer = setInterval(pollStatus, 2000);
  state.logTimer = setInterval(pollLogs, 1000);
  state.tickTimer = setInterval(paintCards, 1000);
  pollLogs();
}

document.addEventListener('DOMContentLoaded', boot);
