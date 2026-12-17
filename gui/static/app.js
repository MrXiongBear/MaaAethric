'use strict';

const $ = (sel) => document.querySelector(sel);

const state = {
  status: null,
  catalog: { modes: [], reserved: [], default: '' },
  lastSeq: 0,
  lines: [],
  brief: true,
  floor: null,
  floorMonument: null,
  monumentBase: null,
  running: false,
  pollTimer: null,
  heartbeatTimer: null,
  logTimer: null,
  tickTimer: null,
  connected: false,
  page: 'home',
};

const STATUS_LABEL = { ready: '可开启', cooldown: '冷却中', running: '攻略中', completed: '已通关', failed: '本轮跳过', pending: '待攻略' };
const PHASE_LABEL = { opening: '开启纪念碑', clearing: '清怪中', cooldown: '等待冷却' };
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

const PAGE_META = {home: '主控台', settings: '参数设置', about: '关于'};

function switchPage(page, updateHash = true) {
  if (!Object.hasOwn(PAGE_META, page) || state.page === page) return;
  state.page = page;
  document.querySelectorAll('.nav-item').forEach((btn) => {
    btn.setAttribute('aria-current', btn.dataset.page === page ? 'page' : 'false');
    btn.classList.toggle('is-active', btn.dataset.page === page);
  });
  ['home', 'settings', 'about'].forEach((key) => {
    const el = document.getElementById(`page-${key}`);
    if (el) el.classList.toggle('is-active', key === page);
  });
  if (page === 'home') scrollLogs();
  $('#menu').hidden = true;
  $('#btn-more').setAttribute('aria-expanded', 'false');
  updateTitle();
  if (updateHash) history.replaceState(null, '', `#${page}`);
  if (page === 'settings') loadConfig().catch((err) => toast(err.message, 'err'));
  if (page === 'about') renderAbout();
}

function updateTitle() {
  const version = state.status?.version || '1.1';
  const name = state.page === 'home' ? '' : ` · ${PAGE_META[state.page]}`;
  document.title = `MaaAethric v${version}${name}`;
}

/* ---------------- 模式 ---------------- */

function modeById(id) {
  return state.catalog.modes.find((m) => m.id === id);
}

function fillModeSelects() {
  const options = state.catalog.modes.map((m) => ({ value: m.id, label: m.display_name }));
  const current = state.catalog.default;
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
}

/* ---------------- 四碑状态 ---------------- */

const STONES = { 瓦肯: 'fire', 以斯拉: 'ice', 索尔: 'storm', 狄蜜特: 'leaf' };
const ICONS = { ready: 'play', cooldown: 'clock', running: 'running', completed: 'check', failed: 'close', pending: 'pending' };

function stone(short) {
  const svg = document.createElementNS('http://www.w3.org/2000/svg', 'svg');
  const use = document.createElementNS(svg.namespaceURI, 'use');
  svg.setAttribute('class', 'stone');
  svg.setAttribute('aria-hidden', 'true');
  use.setAttribute('href', '/static/stones.svg#' + (STONES[short] || 'ice'));
  svg.append(use);
  return svg;
}

function ensureRows(items) {
  const grid = $('#monument-grid');
  if (grid.rows.length === items.length && items.every((it, i) => grid.rows[i].dataset.name === it.name)) return;
  grid.replaceChildren();
  items.forEach((it) => {
    const row = grid.insertRow();
    row.dataset.name = it.name;
    row.innerHTML = '<th scope="row"></th><td><span class="status"><svg class="icon" aria-hidden="true"><use/></svg><span></span></span></td>'
      + '<td></td><td></td><td></td><td></td><td></td>';
    const routes = state.plans?.[state.monMode]?.routes;
    const label = document.createElement('label');
    label.className = 'stone-pick';
    const pick = document.createElement('input');
    pick.type = 'checkbox';
    pick.checked = !routes || Object.hasOwn(routes, it.name);
    pick.setAttribute('aria-label', it.name);
    label.append(pick, stone(it.short), it.short);
    row.cells[0].append(label);
    const route = document.createElement('select');
    route.className = 'route-choice';
    route.setAttribute('aria-label', it.short + '路线');
    route.add(new Option('自动分配', ''));
    for (const path of modeById(state.monMode)?.paths || []) route.add(new Option(path, path));
    route.value = routes?.[it.name] || '';
    row.cells[2].append(route, document.createElement('span'));
    pick.addEventListener('change', syncPlan);
  });
}

function syncPlan() {
  const rows = Array.from($('#monument-grid').rows);
  let selected = 0;
  rows.forEach(row => {
    const pick = row.querySelector('input');
    if (pick.checked) selected++;
    pick.disabled = state.running;
    row.querySelector('select').disabled = state.running || !pick.checked;
    row.classList.toggle('excluded', !pick.checked);
  });
  const all = $('#pick-all');
  all.checked = selected === rows.length;
  all.indeterminate = selected > 0 && selected < rows.length;
  all.disabled = $('#mon-limit').disabled = $('#raid-limit').disabled = $('#mon-unit').disabled = state.running;
  const live = state.running && state.status.runner.kind === 'bot';
  $('#mon-hint').textContent = live ? '已进场 ' + state.status.monument.round.entries :
    ($('#mon-unit').value === 'rounds' ? '每轮 ' + selected + ' 座' :
      ($('#mon-limit').valueAsNumber ? '合计 · 已选 ' + selected + ' 座' : '0 不限'));
  syncAutomation();
  if (state.status) {
    const {items, round} = state.status.monument;
    const picked = items.filter((it, i) => rows[i].querySelector('input').checked);
    renderRound({
      ...round,
      total: picked.length,
      opened: picked.filter(it => it.opened_this_round).length,
      completed: picked.filter(it => it.status === 'completed').length,
      failed: picked.filter(it => it.status === 'failed').length,
    });
  }
}

function syncAutomation() {
  const mode = $('#mode-select').value;
  if (!mode || !state.plans) return;
  const local = mode === 'local_raid';
  const finite = $(local ? '#raid-limit' : '#mon-limit').valueAsNumber > 0;
  const watch = $('#watch-minutes');
  const shutdown = $('#shutdown');
  if (state.powerMode !== mode) {
    state.powerMode = mode;
    watch.value = state.plans[mode]?.watch_minutes ?? 5;
    shutdown.dataset.wanted = String(!state.plans[mode]?.limit || (state.plans[mode]?.shutdown ?? true));
  }
  watch.disabled = state.running;
  shutdown.disabled = state.running || !finite;
  shutdown.checked = finite && shutdown.dataset.wanted === 'true';
  shutdown.parentElement.title = finite ? '手动停止不关闭模拟器' : '填写大于 0 的次数后启用';
  $('#watch-hint').textContent = !watch.valueAsNumber ? '自动重启已关闭' : '最多两次 · 0 关闭';
}

function readPlan(local) {
  const input = $(local ? '#raid-limit' : '#mon-limit');
  if (!input.reportValidity()) return null;
  const limit = input.valueAsNumber;
  if (!$('#watch-minutes').reportValidity()) return null;
  const options = {watch_minutes:$('#watch-minutes').valueAsNumber, shutdown:$('#shutdown').checked};
  if (local) return {limit, ...options};
  const routes = {};
  for (const row of $('#monument-grid').rows) {
    if (row.querySelector('input').checked) routes[row.dataset.name] = row.querySelector('select').value;
  }
  if (!Object.keys(routes).length) {
    toast('请至少勾选一座纪念碑', 'err');
    return null;
  }
  if ($('#mode-select').value === 'regular_monument_mixed') options.monsters = $('#monster-filter').value;
  return {limit, routes, unit:$('#mon-unit').value, ...options};
}

function displayStatus(it, remaining, round, active) {
  if (it.status === 'running') return active ? 'running' : 'pending';
  if (['completed', 'failed'].includes(it.status)) return it.status;
  if (round.phase !== 'cooldown' && (it.opened_this_round ?? (round.total && round.opened === round.total))) return 'pending';
  return remaining ? 'cooldown' : 'ready';
}

function paintRows() {
  const base = state.monumentBase;
  if (!base || !state.connected) return;
  const drift = (Date.now() - base.at) / 1000;
  const runner = state.status.runner;
  const active = runner.running && runner.kind === 'bot';
  const round = state.status.monument.round;
  const elapsed = Math.floor((runner.elapsed || 0) + drift);
  $('#elapsed').textContent = runner.running ? fmtSeconds(elapsed).padStart(8, '00:00:00') : '';
  const rows = $('#monument-grid').rows;
  base.items.forEach((it, i) => {
    const row = rows[i];
    const remaining = Math.max(0, Math.ceil(it.remaining - drift));
    const status = displayStatus(it, remaining, round, active);
    if (row.dataset.status !== status) {
      row.dataset.status = status;
      row.querySelector('.status use').setAttribute('href', '/static/icons.svg#' + ICONS[status]);
      row.querySelector('.status span').textContent = STATUS_LABEL[status];
    }
    const cells = row.cells;
    const route = cells[2].querySelector('select');
    route.hidden = !!(active && it.path);
    cells[2].querySelector('span').textContent = route.hidden ? it.path : '';
    cells[3].textContent = it.opened_iso?.slice(11, 19) || '—';
    cells[3].title = (it.opened_iso || '').replace('T', ' ');
    const exact = it.cooldown_source === 'detail';
    cells[4].textContent = remaining ? (exact ? '' : '约 ') + fmtSeconds(remaining) : '—';
    cells[4].title = !remaining ? '' : exact ? '按纪念碑详情刷新时间倒计时（精度为分钟）' :
      it.cooldown_source === 'drawer' ? '地点列表只显示粗略时间' : '估算时间，进碑前再核对';
    cells[5].textContent = it.session_clears ?? 0;
    cells[6].textContent = it.total_clears ?? 0;
  });
}

function showMode() {
  const {runner, raid} = state.status || {};
  const select = $('#mode-select');
  const idx = runner?.argv?.indexOf('--mode') ?? -1;
  if (runner?.running && runner.kind === 'bot' && idx >= 0) {
    select.value = runner.argv[idx + 1];
  }
  const local = select.value === 'local_raid';
  const filter = $('#monster-filter');
  filter.hidden = select.value !== 'regular_monument_mixed';
  filter.disabled = state.running;
  if (!local && select.value && state.monMode !== select.value) {
    state.monMode = select.value;
    const plan = state.plans?.[state.monMode];
    $('#mon-limit').value = plan?.limit ?? 0;
    $('#mon-unit').value = plan?.unit ?? 'entries';
    filter.value = plan?.monsters ?? 'all';
    $('#monument-grid').replaceChildren();
    if (state.monumentBase) {
      ensureRows(state.monumentBase.items);
      syncPlan();
      paintRows();
    }
  }
  $('.progress').hidden = local;
  $('#btn-open-once').hidden = local;
  $('#raid-panel').hidden = !local;
  if (local) {
    const live = runner?.running && runner.kind === 'bot';
    const data = live && !(raid?.started >= runner.started_at - 1) ? {} : raid || {};
    $('#raid-phase').textContent = live ? data.phase || '准备' : data.updated ? '上次记录' : '';
    for (const key of ['wins', 'losses', 'potions']) {
      $('#raid-' + key).textContent = data[key] || 0;
    }
    const where = data.area && data.target ? data.area + ' · ' : '';
    $('#raid-target').textContent = where + (data.target || '麦若普斯');
    $('#raid-count').textContent = (live ? '已进场 ' + (data.fights || 0) + ' · ' : '') +
      (data.interrupted ? '中断 ' + data.interrupted + ' · ' : '') +
      ($('#raid-limit').valueAsNumber === 0 ? '持续巡查' : '0 不限');
    const record = data.records?.[data.target];
    const targetStats = record ? ' · 同名 ' + record.wins + ' 胜 ' + record.losses + ' 败' : '';
    $('#raid-hero').textContent = (data.turn ? '第 ' + data.turn + ' 回合 · 血量 ' + (data.hp ?? '未知') +
      (data.ward ? ' · 护盾 ' + data.ward : '') : '') + targetStats;
    const remaining = live && data.retry_at ? Math.ceil(data.retry_at - Date.now()/1000) : 0;
    const countdown = remaining > 0 ? ' · 剩余 ' + fmtSeconds(remaining) : '';
    $('#raid-note').textContent = (data.message || '自动显示副本、检查职业并绑定公会复活点。') + countdown;
  }
  syncAutomation();
  renderHeading();
}

function renderHeading() {
  if (!state.status || !state.connected) return;
  const {runner, monument: {round}} = state.status;
  let title = '等待启动';
  if (runner.running && runner.kind === 'bot') {
    const local = $('#mode-select').value === 'local_raid';
    title = local ? $('#raid-phase').textContent : round.current_monument || PHASE_LABEL[round.phase] || '正在启动';
    if (!local && round.current_monument && round.phase === 'clearing' && state.floor &&
        state.floorMonument === round.current_monument) {
      title += ' · 第 ' + state.floor + ' 层';
    }
  } else if (runner.running) {
    title = runner.kind === 'test_all' ? '运行自检' : '单碑测试';
  } else if (runner.exit_code != null) {
    title = runner.exit_code ? '任务异常结束' : '任务已结束';
  }
  $('#mode-title').textContent = title;
}

function renderRound(round) {
  $('#round-id').textContent = '第 ' + (round.session_round || 1) + ' 轮';
  const active = state.running && state.status.runner.kind === 'bot';
  $('#round-phase').textContent = active
    ? (round.current_monument ? PHASE_LABEL[round.phase] || '' : '')
    : (round.updated_at ? '上次记录' : '');
  $('#opened').textContent = round.opened;
  $('#skipped').textContent = round.failed;
  $('#cleared').textContent = round.completed + ' / ' + round.total;
  const segments = $('#segments');
  if (segments.children.length !== round.total) {
    segments.replaceChildren(...Array.from({length: round.total}, () => document.createElement('i')));
  }
  Array.from(segments.children).forEach((seg, i) => seg.classList.toggle('done', i < round.completed));
}

/* ---------------- 状态轮询 ---------------- */

function setConnected(ok) {
  state.connected = ok;
  const badge = $('#badge-conn');
  badge.className = ok ? 'ok' : 'off';
  badge.textContent = ok ? '本地服务已连接' : '连接中断，正在重试';
  if (!ok) {
    $('#badge-run').textContent = '状态未更新';
    $('#mode-title').textContent = '等待重新连接';
    $('#elapsed').textContent = '';
  }
  $('#btn-stop').hidden = !state.running;
  $('#btn-start').hidden = state.running;
  $('#btn-stop').disabled = $('#btn-kill').disabled = !ok || !state.running;
  $('#btn-start').disabled = $('#btn-test').disabled = $('#btn-open-once').disabled = !ok || state.running;
  $('#mode-select').disabled = !ok || state.running;
}

function renderStatus(st) {
  const {runner, monument: {items, round}} = st;
  if (runner.started_at !== state.status?.runner.started_at ||
      (round.current_monument !== state.status?.monument.round.current_monument &&
       round.current_monument !== state.floorMonument)) {
    state.floor = null;
    state.floorMonument = null;
  }
  state.status = st;
  state.running = runner.running;
  setConnected(true);
  if (st.version) {
    $('#brand-version').textContent = $('#about-version').textContent = 'v' + st.version;
    updateTitle();
  }
  $('#badge-run').textContent = runner.running
    ? KIND_LABEL[runner.kind] || '运行中'
    : runner.exit_code ? '退出码 ' + runner.exit_code : '空闲';
  $('#badge-run').classList.toggle('is-err', !runner.running && !!runner.exit_code);
  ensureRows(items);
  syncPlan();
  state.monumentBase = { at: Date.now(), items };
  paintRows();
  if (st.mode?.id && state.catalog.default !== st.mode.id) {
    state.catalog.default = st.mode.id;
    $('#mode-select').value = st.mode.id;
  }
  showMode();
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
  if (!state.plans) {
    state.plans = data.plans || {};
    $('#raid-limit').value = state.plans.local_raid?.limit ?? modeById('local_raid')?.max_fights ?? 8;
  }
  fillModeSelects();
  showMode();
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

const FLOOR_ENTRY = /^\[Floor\] 检测到进入新楼层[:：]\s*房间 (\d+) OF (\d+)/;
const COMPLETED = /^\[State\] (\S+纪念碑 已通关：本次 .*)/;
const FLOOR_CORRECTION = /^\[Floor\].*(?:纠正为「房间 |兜底判定为第 )(\d+) OF (\d+)/;

// 始终保留原行供“全部”查看，摘要不参与游戏判断。
function briefEvent(line) {
  const text = line.text;
  const kind = classify(text);
  if (kind === 'is-err') return ['异常', text, kind];
  if (line.kind === 'test_all') return ['自检', text, kind];
  if (text.startsWith('[本地副本] ')) return ['副本', text.slice(7), kind];
  if (text.startsWith('[Guard] ')) return ['检查', text.slice(8), kind];
  if (text.startsWith('[托管] ')) return ['托管', text.slice(5), kind];
  if (text.startsWith('[Timer] ')) return ['冷却', text.slice(8), kind];
  if (text.startsWith('[Defeat] ')) return ['战败', text.slice(9), 'is-warn'];
  let m;
  if ((m = text.match(FLOOR_ENTRY))) return ['探索', '进入第 ' + m[1] + ' 层', 'is-info'];
  if ((m = text.match(/^\[FloorSummary\] 房间 (\d+) OF \d+ 结束.*用时=([\d.]+)s/))) {
    return ['过层', '第 ' + m[1] + ' 层结束，用时 ' + m[2] + ' 秒', 'is-ok'];
  }
  if ((m = text.match(/点击(?:活动|目标)怪标签「(.+?)」/))) return ['探索', '发现' + m[1], 'is-info'];
  if (text.includes('[Combat] 战斗胜利')) return ['战斗', '战斗胜利', 'is-ok'];
  if ((m = text.match(/命中优先级\[(.*?)\]，点选 (left|middle|right)/))) {
    const pos = {left:'左侧', middle:'中间', right:'右侧'}[m[2]];
    return ['宝箱', '选择' + pos + '宝箱' + (m[1].startsWith('兜底') ? '' : '（' + m[1] + '）'), 'is-warn'];
  }
  if ((m = text.match(COMPLETED))) return ['通关', m[1], 'is-ok'];
  if (text.includes('拒绝')) return ['提示', text, 'is-warn'];
  if ((m = text.match(/目标纪念碑=(.+?纪念碑)/))) return ['探索', '前往' + m[1], 'is-info'];
  if ((m = text.match(/前往开启纪念碑: (.+?纪念碑)/))) return ['开碑', '前往' + m[1], 'is-info'];
  if ((m = text.match(/^\[GUI\] 启动 (\w+)/))) return ['任务', KIND_LABEL[m[1]] || '已启动'];
  if (/^\[GUI\].*子进程已退出/.test(text)) return ['任务', '任务已结束'];
  if (text.includes('点击「开启之门」')) return ['探索', '开启下一道门', 'is-info'];
  if (/警告|退避|熔断|落败|阵亡|强制终止|停机|退出|连接断开|(?<!防)跳过/.test(text)) return ['提示', text, 'is-warn'];
  if (/冷却已到期/.test(text)) return ['轮次', '冷却结束，开始新一轮', 'is-info'];
  return null;
}

function scrollLogs() {
  const body = $('#log-body');
  if ($('#autoscroll').checked) body.scrollTop = body.scrollHeight;
}

function showLogs(lines, reset = false) {
  const body = $('#log-body');
  if (reset) body.replaceChildren();
  const fragment = document.createDocumentFragment();
  for (const line of lines) {
    const event = state.brief ? briefEvent(line) : ['', line.text, classify(line.text)];
    if (!event) continue;
    const [label, message, color] = event;
    const row = document.createElement('div');
    row.className = 'log-line ' + (label ? 'summary ' : '') + (color || '');
    const time = document.createElement('time');
    time.textContent = line.t;
    row.append(time);
    if (label) {
      const tag = document.createElement('strong');
      tag.textContent = label;
      row.append(tag);
      row.title = line.text;
    }
    const content = document.createElement('span');
    content.textContent = message;
    row.append(content);
    row.dataset.seq = line.seq;
    fragment.append(row);
  }
  if (fragment.childElementCount) {
    body.querySelector('.empty')?.remove();
    body.append(fragment);
    scrollLogs();
  } else if (!body.childElementCount) {
    const empty = document.createElement('div');
    empty.className = 'empty';
    empty.textContent = state.lines.length ? '暂无关键事件，可切换到全部日志' : '等待新的日志';
    body.append(empty);
  }
}

function appendLogLines(lines) {
  for (const line of lines) {
    const target = line.text.match(/目标纪念碑=(.+?纪念碑)/);
    if (target || /^\[GUI\] 启动/.test(line.text) || COMPLETED.test(line.text)) {
      state.floorMonument = target?.[1] || null;
      state.floor = null;
    }
    const floor = line.text.match(FLOOR_ENTRY) || line.text.match(FLOOR_CORRECTION);
    if (line.kind === 'bot' && floor && Number(floor[2]) === state.status?.mode.expected_floors) {
      state.floorMonument ||= state.status.monument.round.current_monument;
      state.floor = Number(floor[1]);
    }
  }
  renderHeading();
  state.lines = state.lines.concat(lines).slice(-900);
  showLogs(lines.slice(-900));
  const body = $('#log-body');
  while (Number(body.firstElementChild?.dataset.seq) < state.lines[0].seq) body.firstElementChild.remove();
  if (!body.childElementCount) showLogs([]);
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
    const plan = readPlan(mode === 'local_raid');
    if (!plan) return;
    await api('/api/start', { method: 'POST', body: { mode, plan } });
    state.plans[mode] = plan;
    toast('挂机已启动', 'ok');
    pollStatus();
  } catch (err) {
    toast(err.message, 'err');
  }
}

async function stopBot() {
  try {
    toast('正在安全停止，请稍候…');
    const data = await api('/api/stop', { method: 'POST' });
    toast(data.already ? '当前没有运行中的任务' : `已停止（退出码 ${data.exit_code ?? 0}）`, 'ok');
    pollStatus();
  } catch (err) {
    toast(err.message, 'err');
  }
}

async function killBot() {
  if (!window.confirm('强制终止可能丢失当前楼层进度，确定继续？')) return;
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
    btn.append(stone(it.short), it.short);
    btn.addEventListener('click', () => {
      runOpenOnce(it.name);
    });
    list.appendChild(btn);
  });
  $('#modal-monument').showModal();
}

async function runOpenOnce(monument) {
  $('#modal-monument').close();
  try {
    await api('/api/action/open-once', { method: 'POST', body: { monument, mode: $('#mode-select').value } });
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
  $('#btn-save-config').disabled = true;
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
  $('#btn-save-config').disabled = false;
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
        .value.split(/[,，、]/)
        .map((s) => s.trim())
        .filter(Boolean),
    },
    mode_id: $('#f-mode').value,
  };
  try {
    await api('/api/config', { method: 'POST', body: payload });
    toast('设置已保存，下次启动任务时生效', 'ok');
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
  const mode = modeById($('#mode-select').value || st.mode?.id || state.catalog.default);
  $('#about-mode').textContent = mode?.display_name || '—';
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
  $('#mode-select').addEventListener('change', showMode);
  $('#mon-limit').addEventListener('input', syncPlan);
  $('#mon-unit').addEventListener('change', syncPlan);
  $('#raid-limit').addEventListener('input', showMode);
  $('#watch-minutes').addEventListener('input', () => {
    syncAutomation();
    if (state.plans && $('#watch-minutes').checkValidity())
      (state.plans[state.powerMode] ??= {}).watch_minutes = $('#watch-minutes').valueAsNumber;
  });
  $('#shutdown').addEventListener('change', e => {
    e.target.dataset.wanted = String(e.target.checked);
    (state.plans[state.powerMode] ??= {}).shutdown = e.target.checked;
  });
  $('#pick-all').addEventListener('change', e => {
    $('#monument-grid').querySelectorAll('input').forEach(el => { el.checked = e.target.checked; });
    syncPlan();
  });
  $('#btn-test').addEventListener('click', runSelfTest);
  $('#btn-logs').addEventListener('click', () => openTarget('logs'));
  $('#btn-clear').addEventListener('click', () => {
    state.lines = [];
    showLogs([], true);
  });
  for (const id of ['brief', 'full']) {
    $('#' + id).addEventListener('click', () => {
      state.brief = id === 'brief';
      $('#brief').setAttribute('aria-pressed', String(state.brief));
      $('#full').setAttribute('aria-pressed', String(!state.brief));
      showLogs(state.lines, true);
    });
  }
  $('#autoscroll').addEventListener('change', scrollLogs);
  $('#settings-form').addEventListener('submit', saveConfig);
  $('#btn-reload-config').addEventListener('click', () => loadConfig()
    .then(() => toast('已重新读取配置', 'ok')).catch(err => toast(err.message, 'err')));
  const modal = $('#modal-monument');
  $('[data-close]').addEventListener('click', () => modal.close());
  const more = $('#btn-more');
  const menu = $('#menu');
  function toggleMenu(open) {
    menu.hidden = !open;
    more.setAttribute('aria-expanded', String(open));
  }
  document.addEventListener('click', e => toggleMenu(!!e.target.closest('#btn-more') && menu.hidden));
  document.addEventListener('keydown', e => {
    if (e.key === 'Escape' && !menu.hidden) {
      toggleMenu(false);
      more.focus();
    }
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
  state.tickTimer = setInterval(paintRows, 1000);
  pollLogs();
}

document.addEventListener('DOMContentLoaded', boot);
