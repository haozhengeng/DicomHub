/**
 * 页面逻辑：DICOMweb（QIDO）检索 → 选择检查/序列 → 交给查看器显示。
 *
 * 检索结果使用 DICOM JSON（键为 8 位十六进制 tag），因此这里用
 * `valueOf()` 统一把 tag 转成可展示的文本。
 */
import {
  initViewer,
  resetView,
  resizeViewer,
  setActiveTool,
  setImages,
  stepImage,
} from './viewer.js';
import { initTools, showToolsPage } from './tools.js';

const el = (id) => document.getElementById(id);

const state = {
  studyUid: null,
  seriesUid: null,
  imageIds: [],
};

/* ---------- DICOM JSON 辅助 ---------- */

/** 取某个 tag 的第一个值；没有值时返回 null。 */
function valueOf(entry, tag) {
  const item = entry && entry[tag];
  if (!item || !Array.isArray(item.Value) || !item.Value.length) {
    return null;
  }
  return item.Value[0];
}

/** 把 DICOM JSON 的值转成文本；PN（人名）是对象，取其字母形式。 */
function asText(value) {
  if (value === null || value === undefined) {
    return '';
  }
  if (typeof value === 'object') {
    return value.Alphabetic || value.Ideographic || value.Phonetic || '';
  }
  return String(value);
}

/** 数字展示：整数直接显示，小数保留一位。 */
function formatNumber(value) {
  if (!Number.isFinite(value)) {
    return '--';
  }
  return String(Math.abs(value) >= 100 ? Math.round(value) : Math.round(value * 10) / 10);
}

/* ---------- 通用请求与状态提示 ---------- */

async function qido(path, params) {
  const url = new URL(path, location.origin);
  Object.entries(params || {}).forEach(([key, value]) => {
    if (value) {
      url.searchParams.set(key, value);
    }
  });
  const response = await fetch(url);
  // QIDO 约定无结果时返回 204，而不是空数组。
  if (response.status === 204) {
    return [];
  }
  if (!response.ok) {
    throw new Error(`检索失败：HTTP ${response.status}`);
  }
  return response.json();
}

function setStatusLine(message, isError = false) {
  const line = el('status-line');
  line.textContent = message || '';
  line.classList.toggle('error', Boolean(isError));
}

function setLoading(visible) {
  el('loading').classList.toggle('hidden', !visible);
}

function markActive(container, node) {
  container.querySelectorAll('.list-item').forEach((item) => {
    item.classList.toggle('active', item === node);
  });
}

/* ---------- 检查 / 序列列表 ---------- */

function renderStudies(studies) {
  const box = el('study-list');
  box.replaceChildren();

  if (!studies.length) {
    const empty = document.createElement('p');
    empty.className = 'empty';
    empty.textContent = '没有匹配的检查';
    box.append(empty);
    return;
  }

  studies.forEach((study) => {
    const uid = asText(valueOf(study, '0020000D'));
    const item = document.createElement('button');
    item.type = 'button';
    item.className = 'list-item';

    const title = document.createElement('span');
    title.className = 'item-title';
    title.textContent =
      asText(valueOf(study, '00100010')) || asText(valueOf(study, '00100020')) || uid;

    const meta = document.createElement('span');
    meta.className = 'item-meta';
    const seriesCount = asText(valueOf(study, '00201206')) || '0';
    const instanceCount = asText(valueOf(study, '00201208')) || '0';
    meta.textContent = [
      asText(valueOf(study, '00080020')),
      asText(valueOf(study, '00081030')),
      `${seriesCount} 序列 / ${instanceCount} 实例`,
    ]
      .filter(Boolean)
      .join(' · ');

    item.append(title, meta);
    item.addEventListener('click', () => selectStudy(uid, item));
    box.append(item);
  });
}

/** 重新拉取检查列表；给出 message 时用它作为状态栏提示。 */
async function refreshStudies(message) {
  try {
    const studies = await qido('/dicomweb/studies');
    renderStudies(studies);
    setStatusLine(message || `共 ${studies.length} 个检查`);
  } catch (error) {
    setStatusLine(error.message, true);
  }
}

function renderSeries(seriesList) {
  const box = el('series-list');
  box.replaceChildren();
  el('series-hint').textContent = seriesList.length ? `（${seriesList.length}）` : '';

  if (!seriesList.length) {
    const empty = document.createElement('p');
    empty.className = 'empty';
    empty.textContent = '该检查下没有序列';
    box.append(empty);
    return;
  }

  seriesList.forEach((series) => {
    const uid = asText(valueOf(series, '0020000E'));
    const modality = asText(valueOf(series, '00080060'));
    const item = document.createElement('button');
    item.type = 'button';
    item.className = 'list-item';

    const title = document.createElement('span');
    title.className = 'item-title';
    const number = asText(valueOf(series, '00200011'));
    title.textContent = [modality, number ? `#${number}` : '', asText(valueOf(series, '0008103E'))]
      .filter(Boolean)
      .join(' ') || uid;

    const meta = document.createElement('span');
    meta.className = 'item-meta';
    const count = asText(valueOf(series, '00201209')) || '0';
    meta.textContent = `${count} 个实例`;

    item.append(title, meta);
    item.addEventListener('click', () => selectSeries(uid, item));
    box.append(item);
  });
}

/* ---------- 选择检查 / 序列 ---------- */

async function selectStudy(studyUid, node) {
  state.studyUid = studyUid;
  state.seriesUid = null;
  state.imageIds = [];
  markActive(el('study-list'), node);
  el('series-list').replaceChildren();
  el('series-hint').textContent = '';
  updateSendButtons();
  setStatusLine('正在加载序列…');

  try {
    const studyPath = `/dicomweb/studies/${encodeURIComponent(studyUid)}/series`;
    const seriesList = await qido(studyPath);
    renderSeries(seriesList);
    setStatusLine(`共 ${seriesList.length} 个序列`);
  } catch (error) {
    setStatusLine(error.message, true);
  }
}

/** 实例排序：优先按 InstanceNumber，缺失时退回 SOPInstanceUID。 */
function compareInstances(left, right) {
  const a = Number.parseInt(left.instance_number, 10);
  const b = Number.parseInt(right.instance_number, 10);
  if (Number.isFinite(a) && Number.isFinite(b) && a !== b) {
    return a - b;
  }
  return String(left.sop_instance_uid).localeCompare(String(right.sop_instance_uid));
}

/** 一个实例可能有多帧，每帧都是一个独立的 imageId。 */
function buildImageIds(instances) {
  const ids = [];
  instances.forEach((instance) => {
    const sop = encodeURIComponent(instance.sop_instance_uid);
    const frames = Math.max(1, Number.parseInt(instance.number_of_frames, 10) || 1);
    for (let frame = 0; frame < frames; frame += 1) {
      ids.push(`dicomhub:/api/instances/${sop}/pixels?frame=${frame}`);
    }
  });
  return ids;
}

async function selectSeries(seriesUid, node) {
  if (!state.studyUid) {
    return;
  }
  state.seriesUid = seriesUid;
  markActive(el('series-list'), node);
  updateSendButtons();
  setLoading(true);
  setStatusLine('正在加载实例…');

  try {
    const params = new URLSearchParams({ series_uid: seriesUid });
    const studyPath = encodeURIComponent(state.studyUid);
    const response = await fetch(`/api/studies/${studyPath}/instances?${params}`);
    if (!response.ok) {
      throw new Error(`实例列表加载失败：HTTP ${response.status}`);
    }
    const instances = (await response.json()).slice().sort(compareInstances);
    if (!instances.length) {
      throw new Error('该序列没有可显示的实例');
    }

    state.imageIds = buildImageIds(instances);
    await setImages(state.imageIds, 0);

    const name = node.querySelector('.item-title');
    el('viewport-info').textContent = name ? name.textContent : '';
    setStatusLine(`已加载 ${state.imageIds.length} 张图像`);
  } catch (error) {
    setStatusLine(error.message, true);
  } finally {
    setLoading(false);
  }
}

/* ---------- 检索任务（/api/retrieves） ---------- */

const JOB_POLL_MS = 3000;

// 层级 -> 该层级需要填写的过滤字段；STUDY 两个字段任填其一。
const LEVEL_FIELDS = {
  PATIENT: ['PatientID'],
  STUDY: ['PatientID', 'StudyInstanceUID'],
  SERIES: ['SeriesInstanceUID'],
  IMAGE: ['SOPInstanceUID'],
};

// 过滤字段 -> 输入框 id。
const FIELD_INPUTS = {
  PatientID: 'retrieve-patient-id',
  StudyInstanceUID: 'retrieve-study-uid',
  SeriesInstanceUID: 'retrieve-series-uid',
  SOPInstanceUID: 'retrieve-sop-uid',
};

// 任务状态 -> 中文标签；样式类名复用 status-<状态>。
const JOB_STATUS_TEXT = {
  queued: '排队中',
  running: '执行中',
  completed: '已完成',
  failed: '失败',
  canceled: '已取消',
  interrupted: '已中断',
};

// 操作类型 -> 中文标签。
const OPERATION_TEXT = {
  get: 'C-GET 拉取',
  move: 'C-MOVE 推送',
};

// 远端查询结果 -> 推送过滤条件的 tag 映射；关键字与 LEVEL_FIELDS 对应。
const LEVEL_TAGS = {
  PATIENT: { PatientID: '00100020' },
  STUDY: { PatientID: '00100020', StudyInstanceUID: '0020000D' },
  SERIES: { SeriesInstanceUID: '0020000E' },
  IMAGE: { SOPInstanceUID: '00080018' },
};

let sourcesLoaded = false;
let moveAe = '';
let jobTimer = null;
let jobsLoading = false;
let lastJobsError = '';

function setRetrieveHint(message, isError = false) {
  const hint = el('retrieve-hint');
  hint.textContent = message || '';
  hint.classList.toggle('error', Boolean(isError));
}

/** 读取当前操作类型（get / move）。 */
function currentOperation() {
  return (el('retrieve-operation').value || 'get').toLowerCase();
}

/** 收集当前层级可见的过滤条件，空值不提交。 */
function collectFilters(level) {
  const filters = {};
  (LEVEL_FIELDS[level] || []).forEach((keyword) => {
    const value = el(FIELD_INPUTS[keyword]).value.trim();
    if (value) {
      filters[keyword] = value;
    }
  });
  return filters;
}

/** 按层级显示/隐藏过滤字段，并提示必填项。 */
function updateRetrieveFields() {
  const level = (el('retrieve-level').value || 'STUDY').toUpperCase();
  const active = LEVEL_FIELDS[level] || [];
  document.querySelectorAll('#retrieve-form [data-keyword]').forEach((label) => {
    const keyword = label.dataset.keyword;
    const visible = active.includes(keyword);
    label.classList.toggle('hidden', !visible);
    const input = el(FIELD_INPUTS[keyword]);
    if (input) {
      input.disabled = !visible;
    }
  });
  if (!el('retrieve-source').value) {
    return;
  }
  const hint = [
    level === 'STUDY'
      ? '检查 UID 与患者 ID 至少填写一项。'
      : `必填：${active.join(' / ')}`,
  ];
  if (currentOperation() === 'move') {
    hint.push(
      `C-MOVE 将推送到 AE ${moveAe || '（未配置）'}；远端 PACS 需先登记该 AE 的地址与端口。`
    );
  }
  setRetrieveHint(hint.join(' '));
}

/** 从 /api/health 读取已配置的目标 PACS，填充来源下拉框。 */
async function loadRetrieveSources() {
  if (sourcesLoaded) {
    return;
  }
  try {
    const response = await fetch('/api/health');
    if (!response.ok) {
      throw new Error(`服务配置加载失败：HTTP ${response.status}`);
    }
    const health = await response.json();
    moveAe = health.move_destination || health.ae_title || '';
    const sources = Array.isArray(health.destinations) ? health.destinations : [];
    const select = el('retrieve-source');
    select.replaceChildren();
    sources.forEach((name) => {
      const option = document.createElement('option');
      option.value = name;
      option.textContent = name;
      select.append(option);
    });
    if (!sources.length) {
      const option = document.createElement('option');
      option.value = '';
      option.textContent = '未配置远程 PACS';
      select.append(option);
      setRetrieveHint('尚未配置目标 PACS：请在“系统设置”中添加远程 PACS。', true);
      return;
    }
    sourcesLoaded = true;
    updateRetrieveFields();
  } catch (error) {
    setRetrieveHint(error.message, true);
  }
}

/** 对当前来源发送 C-ECHO，检测远端 PACS 是否可达。 */
async function echoSource() {
  const source = el('retrieve-source').value;
  if (!source) {
    setStatusLine('未配置远程 PACS，无法检测', true);
    return;
  }

  const button = el('retrieve-echo');
  button.disabled = true;
  setStatusLine(`正在检测 ${source} 连通性…`);
  try {
    const response = await fetch('/api/remote/echo', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ source }),
    });
    const body = await response.json().catch(() => ({}));
    if (!response.ok) {
      throw new Error(body.detail || `检测失败：HTTP ${response.status}`);
    }
    const status = body.status || '未知状态';
    setStatusLine(
      body.ok
        ? `${source} 连通正常（${status}）`
        : `${source} 返回非成功状态（${status}）`,
      !body.ok
    );
  } catch (error) {
    setStatusLine(error.message, true);
  } finally {
    button.disabled = false;
  }
}

function formatTime(value) {
  if (!value) {
    return '';
  }
  const date = new Date(value);
  if (Number.isNaN(date.getTime())) {
    return String(value);
  }
  return date.toLocaleString('zh-CN', { hour12: false });
}

function renderJobs(jobs) {
  const box = el('retrieve-list');
  box.replaceChildren();
  el('retrieve-count').textContent = jobs.length ? `（${jobs.length}）` : '';

  if (!jobs.length) {
    const empty = document.createElement('p');
    empty.className = 'empty';
    empty.textContent = '暂无检索任务';
    box.append(empty);
    return;
  }

  jobs.forEach((job) => box.append(jobNode(job)));
}

function jobNode(job) {
  const status = job.status || 'unknown';
  const item = document.createElement('div');
  item.className = 'job-item';

  const head = document.createElement('div');
  head.className = 'job-head';

  const badge = document.createElement('span');
  badge.className = `job-badge status-${status}`;
  badge.textContent = JOB_STATUS_TEXT[status] || status;

  const title = document.createElement('span');
  title.className = 'job-title';
  title.textContent = [
    job.source,
    job.level,
    OPERATION_TEXT[job.operation] || OPERATION_TEXT.get,
  ].join(' · ');

  const time = document.createElement('span');
  time.className = 'job-time';
  time.textContent = formatTime(job.created_at);

  head.append(badge, title, time);

  const filters = document.createElement('div');
  filters.className = 'job-filters';
  const entries = Object.entries(job.filters || {});
  filters.textContent = entries.length
    ? entries.map(([keyword, value]) => `${keyword}=${value}`).join('  ')
    : '无过滤条件';

  const meta = document.createElement('div');
  meta.className = 'job-meta';
  // C-MOVE 的实例由远端直接推送到目标 AE，因此计数含义是“本地新增”。
  const receivedLabel = job.operation === 'move' ? '本地新增' : '接收';
  const parts = [
    `${receivedLabel} ${job.received ?? 0}`,
    `成功 ${job.completed ?? 0}`,
  ];
  if (job.failed) {
    parts.push(`失败 ${job.failed}`);
  }
  if (job.warning) {
    parts.push(`警告 ${job.warning}`);
  }
  if (job.status_code) {
    parts.push(job.status_code);
  }
  meta.textContent = parts.join(' · ');

  item.append(head, filters, meta);

  // 成功任务的 message 只是状态码；C-MOVE 额外记录推送目标，值得始终展示。
  const showMessage =
    job.message &&
    (['failed', 'interrupted', 'canceled'].includes(status) ||
      job.operation === 'move');
  if (showMessage) {
    const message = document.createElement('div');
    message.className = 'job-message';
    message.textContent = job.message;
    item.append(message);
  }

  if (status === 'queued') {
    const cancel = document.createElement('button');
    cancel.type = 'button';
    cancel.className = 'job-cancel';
    cancel.textContent = '取消';
    cancel.addEventListener('click', () => cancelJob(job.id));
    item.append(cancel);
  }

  return item;
}

async function refreshJobs(manual = false) {
  // 轮询与手动刷新可能重叠，跳过重叠请求即可。
  if (jobsLoading) {
    return;
  }
  jobsLoading = true;
  try {
    const response = await fetch('/api/retrieves?limit=50');
    if (!response.ok) {
      throw new Error(`任务列表加载失败：HTTP ${response.status}`);
    }
    renderJobs(await response.json());
    lastJobsError = '';
    if (manual) {
      setStatusLine('任务列表已刷新');
    }
  } catch (error) {
    // 轮询失败只在错误变化时提示一次，避免每 3 秒刷屏。
    if (manual || error.message !== lastJobsError) {
      setStatusLine(error.message, true);
      lastJobsError = error.message;
    }
  } finally {
    jobsLoading = false;
  }
}

function startJobPolling() {
  stopJobPolling();
  jobTimer = window.setInterval(refreshJobs, JOB_POLL_MS);
}

function stopJobPolling() {
  if (jobTimer !== null) {
    window.clearInterval(jobTimer);
    jobTimer = null;
  }
}

async function submitJob(event) {
  event.preventDefault();
  const source = el('retrieve-source').value;
  if (!source) {
    setStatusLine('未配置远程 PACS，无法提交任务', true);
    return;
  }

  const level = (el('retrieve-level').value || 'STUDY').toUpperCase();
  const operation = currentOperation();
  const filters = collectFilters(level);
  if (!Object.keys(filters).length) {
    setStatusLine(`请填写检索条件：${LEVEL_FIELDS[level].join(' 或 ')}`, true);
    return;
  }

  setStatusLine('正在提交检索任务…');
  try {
    const response = await fetch('/api/retrieves', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ source, level, filters, operation }),
    });
    const body = await response.json().catch(() => ({}));
    if (!response.ok) {
      throw new Error(body.detail || `提交失败：HTTP ${response.status}`);
    }
    setStatusLine(
      `任务 ${body.id} 已提交（${OPERATION_TEXT[operation] || operation}）`
    );
    await refreshJobs();
  } catch (error) {
    setStatusLine(error.message, true);
  }
}

async function cancelJob(jobId) {
  if (!window.confirm(`确认取消任务 ${jobId}？`)) {
    return;
  }
  try {
    const response = await fetch(`/api/retrieves/${encodeURIComponent(jobId)}`, {
      method: 'DELETE',
    });
    const body = await response.json().catch(() => ({}));
    if (!response.ok) {
      throw new Error(body.detail || `取消失败：HTTP ${response.status}`);
    }
    setStatusLine(`任务 ${jobId} 已取消`);
    await refreshJobs();
  } catch (error) {
    setStatusLine(error.message, true);
  }
}

/* ---------- 远端查询（/api/remote/find）与推送 ---------- */

function clearRemoteResults() {
  el('remote-count').textContent = '';
  const box = el('remote-results');
  box.replaceChildren();
  const empty = document.createElement('p');
  empty.className = 'empty';
  empty.textContent = '填写条件后点击“查询远端”';
  box.append(empty);
}

/** 一条远端结果的标题：优先患者姓名，其次检查/序列描述。 */
function remoteTitle(match, level) {
  const name = asText(valueOf(match, '00100010'));
  const description = asText(valueOf(match, '00081030'));
  const modality = asText(valueOf(match, '00080060'));
  if (level === 'PATIENT') {
    return name || asText(valueOf(match, '00100020')) || '（未知患者）';
  }
  if (level === 'SERIES') {
    return (
      [modality, asText(valueOf(match, '0008103E'))].filter(Boolean).join(' ') ||
      asText(valueOf(match, '0020000E'))
    );
  }
  if (level === 'IMAGE') {
    return `实例 ${asText(valueOf(match, '00080018'))}`;
  }
  return (
    [name, description].filter(Boolean).join(' · ') ||
    asText(valueOf(match, '0020000D'))
  );
}

/** 一条远端结果的摘要信息，按层级挑最有用的字段。 */
function remoteMeta(match, level) {
  const parts = [];
  const add = (label, tag) => {
    const value = asText(valueOf(match, tag));
    if (value) {
      parts.push(`${label} ${value}`);
    }
  };
  if (level === 'PATIENT') {
    add('患者 ID', '00100020');
    add('出生日期', '00100030');
    add('性别', '00100040');
  } else if (level === 'STUDY') {
    add('患者 ID', '00100020');
    add('检查日期', '00080020');
    add('模态', '00080060');
    add('检查 UID', '0020000D');
  } else if (level === 'SERIES') {
    add('模态', '00080060');
    add('序列号', '00200011');
    add('序列 UID', '0020000E');
  } else {
    add('实例号', '00200013');
    add('实例 UID', '00080018');
  }
  return parts.join(' · ') || '无可用摘要';
}

function renderRemoteMatches(matches, level) {
  const box = el('remote-results');
  box.replaceChildren();
  el('remote-count').textContent = matches.length ? `（${matches.length}）` : '';

  if (!matches.length) {
    const empty = document.createElement('p');
    empty.className = 'empty';
    empty.textContent = '远端没有匹配结果';
    box.append(empty);
    return;
  }

  matches.forEach((match) => {
    const item = document.createElement('div');
    item.className = 'job-item';

    const head = document.createElement('div');
    head.className = 'job-head';
    const title = document.createElement('span');
    title.className = 'job-title';
    title.textContent = remoteTitle(match, level);
    head.append(title);

    const meta = document.createElement('div');
    meta.className = 'job-meta';
    meta.textContent = remoteMeta(match, level);

    const push = document.createElement('button');
    push.type = 'button';
    push.className = 'job-push';
    push.textContent = '推送';
    push.addEventListener('click', () => pushMatch(match, level, push));

    item.append(head, meta, push);
    box.append(item);
  });
}

/** 从结果里取出当前层级推送所需的过滤条件。 */
function remoteFilters(match, level) {
  const filters = {};
  Object.entries(LEVEL_TAGS[level] || {}).forEach(([keyword, tag]) => {
    const value = asText(valueOf(match, tag));
    if (value) {
      filters[keyword] = value;
    }
  });
  return filters;
}

async function pushMatch(match, level, button) {
  const source = el('retrieve-source').value;
  if (!source) {
    setStatusLine('未配置远程 PACS，无法推送', true);
    return;
  }
  const filters = remoteFilters(match, level);
  if (!Object.keys(filters).length) {
    setStatusLine('该结果缺少可用于推送的标识', true);
    return;
  }

  button.disabled = true;
  setStatusLine('正在提交 C-MOVE 推送任务…');
  try {
    const response = await fetch('/api/retrieves', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ source, level, filters, operation: 'move' }),
    });
    const body = await response.json().catch(() => ({}));
    if (!response.ok) {
      throw new Error(body.detail || `推送失败：HTTP ${response.status}`);
    }
    setStatusLine(`任务 ${body.id} 已提交（C-MOVE 推送）`);
    await refreshJobs();
  } catch (error) {
    setStatusLine(error.message, true);
  } finally {
    button.disabled = false;
  }
}

async function queryRemote() {
  const source = el('retrieve-source').value;
  if (!source) {
    setStatusLine('未配置远程 PACS，无法查询', true);
    return;
  }
  const level = (el('retrieve-level').value || 'STUDY').toUpperCase();
  const filters = collectFilters(level);
  if (!Object.keys(filters).length) {
    setStatusLine(`请填写检索条件：${LEVEL_FIELDS[level].join(' 或 ')}`, true);
    return;
  }

  el('remote-count').textContent = '';
  const box = el('remote-results');
  box.replaceChildren();
  const pending = document.createElement('p');
  pending.className = 'empty';
  pending.textContent = '正在查询远端 PACS…';
  box.append(pending);

  try {
    const response = await fetch('/api/remote/find', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ source, level, filters }),
    });
    const body = await response.json().catch(() => ({}));
    if (!response.ok) {
      throw new Error(body.detail || `查询失败：HTTP ${response.status}`);
    }
    const matches = Array.isArray(body.matches) ? body.matches : [];
    renderRemoteMatches(matches, level);
    setStatusLine(`远端返回 ${matches.length} 条结果`);
  } catch (error) {
    box.replaceChildren();
    const failed = document.createElement('p');
    failed.className = 'empty';
    failed.textContent = error.message;
    box.append(failed);
    setStatusLine(error.message, true);
  }
}

/* ---------- 工作列表（/api/worklist） ---------- */

const WORKLIST_STATUS_TEXT = {
  SCHEDULED: '已预约',
  ARRIVED: '已到达',
  STARTED: '检查中',
  COMPLETED: '已完成',
  DISCONTINUED: '已取消',
};

let worklistEditingId = null;
let worklistItems = new Map();
let mwlSourcesLoaded = false;

function setWorklistHint(message, isError = false) {
  const hint = el('worklist-hint');
  hint.textContent = message || '';
  hint.classList.toggle('error', Boolean(isError));
}

function setMwlHint(message, isError = false) {
  const hint = el('mwl-hint');
  hint.textContent = message || '';
  hint.classList.toggle('error', Boolean(isError));
}

/** DICOM 的 YYYYMMDD 转成日期输入框需要的 YYYY-MM-DD。 */
function formatDicomDate(value) {
  const digits = String(value || '').replace(/\D/g, '');
  if (digits.length !== 8) {
    return value || '';
  }
  return `${digits.slice(0, 4)}-${digits.slice(4, 6)}-${digits.slice(6, 8)}`;
}

/** DICOM 的 HHMMSS 转成时间输入框需要的 HH:MM。 */
function formatDicomTime(value) {
  const digits = String(value || '').replace(/\D/g, '');
  if (digits.length < 4) {
    return value || '';
  }
  return `${digits.slice(0, 2)}:${digits.slice(2, 4)}`;
}

function todayInputValue() {
  const now = new Date();
  const pad = (value) => String(value).padStart(2, '0');
  return `${now.getFullYear()}-${pad(now.getMonth() + 1)}-${pad(now.getDate())}`;
}

function resetWorklistForm() {
  worklistEditingId = null;
  el('worklist-form').reset();
  el('worklist-id').value = '';
  el('worklist-modality').value = 'CT';
  el('worklist-date').value = todayInputValue();
  el('worklist-form-title').textContent = '检查登记';
  el('worklist-save').textContent = '登记检查';
  setWorklistHint('');
}

function fillWorklistForm(item) {
  worklistEditingId = item.id;
  el('worklist-id').value = item.id;
  el('worklist-patient-id').value = item.patient_id || '';
  el('worklist-patient-name').value = item.patient_name || '';
  el('worklist-sex').value = item.patient_sex || '';
  el('worklist-birth').value = formatDicomDate(item.patient_birth_date);
  el('worklist-accession').value = item.accession_number || '';
  el('worklist-modality').value = item.modality || '';
  el('worklist-date').value = formatDicomDate(item.sps_start_date);
  el('worklist-time').value = formatDicomTime(item.sps_start_time);
  el('worklist-station').value = item.station_ae || '';
  el('worklist-study-desc').value = item.study_description || '';
  el('worklist-procedure').value = item.requested_procedure_description || '';
  el('worklist-sps-desc').value = item.sps_description || '';
  el('worklist-form-title').textContent = `编辑检查 #${item.id}`;
  el('worklist-save').textContent = '保存修改';
  setWorklistHint('');
}

function renderWorklistItem(item) {
  const node = document.createElement('article');
  node.className = 'job-item';
  node.dataset.id = item.id;

  const head = document.createElement('div');
  head.className = 'job-head';
  const title = document.createElement('span');
  title.className = 'job-title';
  title.textContent = `${item.patient_name} · ${item.patient_id}`;
  const badge = document.createElement('span');
  badge.className = 'job-badge';
  badge.dataset.status = item.sps_status;
  badge.textContent = WORKLIST_STATUS_TEXT[item.sps_status] || item.sps_status;
  const time = document.createElement('span');
  time.className = 'job-time';
  time.textContent = [
    formatDicomDate(item.sps_start_date),
    formatDicomTime(item.sps_start_time),
  ]
    .filter(Boolean)
    .join(' ');
  head.append(title, badge, time);

  const meta = document.createElement('div');
  meta.className = 'job-meta';
  meta.textContent = [
    item.modality,
    item.station_ae ? `AE ${item.station_ae}` : '',
    item.accession_number ? `检查号 ${item.accession_number}` : '',
    item.requested_procedure_description,
  ]
    .filter(Boolean)
    .join(' · ');

  const description = document.createElement('div');
  description.className = 'job-filters';
  description.textContent = [
    item.study_description,
    item.sps_description,
    item.study_instance_uid,
  ]
    .filter(Boolean)
    .join(' · ');

  const actions = document.createElement('div');
  actions.className = 'job-actions';
  const statusSelect = document.createElement('select');
  statusSelect.dataset.action = 'status';
  Object.entries(WORKLIST_STATUS_TEXT).forEach(([value, text]) => {
    const option = document.createElement('option');
    option.value = value;
    option.textContent = text;
    if (value === item.sps_status) {
      option.selected = true;
    }
    statusSelect.append(option);
  });
  const edit = document.createElement('button');
  edit.type = 'button';
  edit.dataset.action = 'edit';
  edit.textContent = '编辑';
  const remove = document.createElement('button');
  remove.type = 'button';
  remove.dataset.action = 'delete';
  remove.textContent = '删除';
  actions.append(statusSelect, edit, remove);

  node.append(head, meta, description, actions);
  return node;
}

function renderWorklist(items) {
  worklistItems = new Map(items.map((item) => [item.id, item]));
  const list = el('worklist-list');
  list.replaceChildren();
  if (!items.length) {
    const empty = document.createElement('p');
    empty.className = 'empty';
    empty.textContent = '暂无工作项';
    list.append(empty);
    return;
  }
  items.forEach((item) => list.append(renderWorklistItem(item)));
}

async function loadWorklist() {
  const status = el('worklist-status').value;
  const suffix = status ? `?status=${encodeURIComponent(status)}` : '';
  try {
    const response = await fetch(`/api/worklist${suffix}`);
    if (!response.ok) {
      throw new Error(`工作列表加载失败：HTTP ${response.status}`);
    }
    const body = await response.json();
    const items = Array.isArray(body.items) ? body.items : [];
    renderWorklist(items);
    el('worklist-count').textContent = `共 ${body.count ?? items.length} 条`;
  } catch (error) {
    setWorklistHint(error.message, true);
  }
}

async function submitWorklist(event) {
  event.preventDefault();
  const payload = {
    patient_id: el('worklist-patient-id').value.trim(),
    patient_name: el('worklist-patient-name').value.trim(),
    patient_sex: el('worklist-sex').value,
    patient_birth_date: el('worklist-birth').value,
    accession_number: el('worklist-accession').value.trim(),
    modality: el('worklist-modality').value.trim(),
    sps_start_date: el('worklist-date').value,
    sps_start_time: el('worklist-time').value,
    station_ae: el('worklist-station').value.trim(),
    study_description: el('worklist-study-desc').value.trim(),
    requested_procedure_description: el('worklist-procedure').value.trim(),
    sps_description: el('worklist-sps-desc').value.trim(),
  };
  const id = el('worklist-id').value;
  try {
    const response = await fetch(id ? `/api/worklist/${id}` : '/api/worklist', {
      method: id ? 'PUT' : 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(payload),
    });
    const body = await response.json().catch(() => ({}));
    if (!response.ok) {
      throw new Error(body.detail || `保存失败：HTTP ${response.status}`);
    }
    const message = id ? '已保存修改' : '登记成功';
    resetWorklistForm();
    setWorklistHint(message);
    await loadWorklist();
  } catch (error) {
    setWorklistHint(error.message, true);
  }
}

async function changeWorklistStatus(id, status) {
  try {
    const response = await fetch(`/api/worklist/${id}`, {
      method: 'PUT',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ sps_status: status }),
    });
    const body = await response.json().catch(() => ({}));
    if (!response.ok) {
      throw new Error(body.detail || `状态更新失败：HTTP ${response.status}`);
    }
    setWorklistHint('状态已更新');
    await loadWorklist();
  } catch (error) {
    setWorklistHint(error.message, true);
  }
}

async function deleteWorklistItem(id) {
  if (!window.confirm(`删除工作项 #${id}？`)) {
    return;
  }
  try {
    const response = await fetch(`/api/worklist/${id}`, { method: 'DELETE' });
    if (!response.ok) {
      throw new Error(`删除失败：HTTP ${response.status}`);
    }
    setWorklistHint('已删除');
    await loadWorklist();
  } catch (error) {
    setWorklistHint(error.message, true);
  }
}

async function loadMwlSources(force = false) {
  if (mwlSourcesLoaded && !force) {
    return;
  }
  const select = el('mwl-source');
  try {
    const response = await fetch('/api/health');
    if (!response.ok) {
      throw new Error(`目标列表加载失败：HTTP ${response.status}`);
    }
    const health = await response.json();
    el('worklist-ae').textContent = `${health.ae_title}（端口 ${health.dicom_port}）`;
    const destinations = Array.isArray(health.destinations) ? health.destinations : [];
    select.replaceChildren();
    if (!destinations.length) {
      const option = document.createElement('option');
      option.value = '';
      option.textContent = '未配置目标 PACS';
      select.append(option);
    } else {
      destinations.forEach((name) => {
        const option = document.createElement('option');
        option.value = name;
        option.textContent = name;
        select.append(option);
      });
    }
    mwlSourcesLoaded = true;
  } catch (error) {
    setMwlHint(error.message, true);
  }
}

function renderMwlResults(matches) {
  const box = el('mwl-results');
  box.replaceChildren();
  if (!matches.length) {
    const empty = document.createElement('p');
    empty.className = 'empty';
    empty.textContent = '没有匹配的工作项';
    box.append(empty);
    return;
  }
  matches.forEach((match) => {
    const sequence = match['00400100'];
    const sps =
      sequence && Array.isArray(sequence.Value) && sequence.Value.length
        ? sequence.Value[0]
        : {};
    const name = asText(valueOf(match, '00100010'));
    const patientId = asText(valueOf(match, '00100020'));
    const status = asText(valueOf(sps, '00400010'));

    const node = document.createElement('article');
    node.className = 'job-item';
    const head = document.createElement('div');
    head.className = 'job-head';
    const title = document.createElement('span');
    title.className = 'job-title';
    title.textContent = `${name || '未知患者'} · ${patientId}`;
    head.append(title);
    if (status) {
      const badge = document.createElement('span');
      badge.className = 'job-badge';
      badge.dataset.status = status;
      badge.textContent = WORKLIST_STATUS_TEXT[status] || status;
      head.append(badge);
    }
    const time = document.createElement('span');
    time.className = 'job-time';
    time.textContent = [
      formatDicomDate(asText(valueOf(sps, '00400002'))),
      formatDicomTime(asText(valueOf(sps, '00400003'))),
    ]
      .filter(Boolean)
      .join(' ');
    head.append(time);

    const meta = document.createElement('div');
    meta.className = 'job-meta';
    meta.textContent = [
      asText(valueOf(sps, '00080060')),
      asText(valueOf(sps, '00400001'))
        ? `AE ${asText(valueOf(sps, '00400001'))}`
        : '',
      asText(valueOf(match, '00080050'))
        ? `检查号 ${asText(valueOf(match, '00080050'))}`
        : '',
      asText(valueOf(match, '00321060')),
    ]
      .filter(Boolean)
      .join(' · ');

    const description = document.createElement('div');
    description.className = 'job-filters';
    description.textContent = asText(valueOf(match, '00081030'));

    node.append(head, meta, description);
    box.append(node);
  });
}

async function submitMwlQuery(event) {
  event.preventDefault();
  const source = el('mwl-source').value;
  if (!source) {
    setMwlHint('请先在系统设置中添加远程 PACS。', true);
    return;
  }
  setMwlHint('查询中…');
  try {
    const response = await fetch('/api/worklist/query', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({
        source,
        date: el('mwl-date').value.trim(),
        station_ae: el('mwl-station').value.trim(),
        modality: el('mwl-modality').value.trim(),
        patient_id: el('mwl-patient-id').value.trim(),
      }),
    });
    const body = await response.json().catch(() => ({}));
    if (!response.ok) {
      throw new Error(body.detail || `查询失败：HTTP ${response.status}`);
    }
    const matches = Array.isArray(body.matches) ? body.matches : [];
    renderMwlResults(matches);
    setMwlHint(`共 ${matches.length} 条`);
  } catch (error) {
    setMwlHint(error.message, true);
  }
}

function bindWorklist() {
  el('worklist-form').addEventListener('submit', submitWorklist);
  el('worklist-reset').addEventListener('click', resetWorklistForm);
  el('worklist-refresh').addEventListener('click', loadWorklist);
  el('worklist-status').addEventListener('change', loadWorklist);
  el('mwl-query-form').addEventListener('submit', submitMwlQuery);

  el('worklist-list').addEventListener('click', (event) => {
    const button = event.target.closest('button[data-action]');
    if (!button) {
      return;
    }
    const node = button.closest('.job-item');
    const id = Number(node.dataset.id);
    if (button.dataset.action === 'edit') {
      const item = worklistItems.get(id);
      if (item) {
        fillWorklistForm(item);
      }
    } else if (button.dataset.action === 'delete') {
      deleteWorklistItem(id);
    }
  });

  el('worklist-list').addEventListener('change', (event) => {
    const select = event.target.closest('select[data-action="status"]');
    if (!select) {
      return;
    }
    const node = select.closest('.job-item');
    changeWorklistStatus(Number(node.dataset.id), select.value);
  });

  resetWorklistForm();
}

/* ---------- 日志集中查看（/api/system/logs） ---------- */

let logTimer = null;

function setLogHint(message, isError = false) {
  const hint = el('log-hint');
  hint.textContent = message || '';
  hint.classList.toggle('error', Boolean(isError));
}

async function loadLogDates() {
  const select = el('log-date');
  const previous = select.value;
  try {
    const response = await fetch('/api/system/logs/dates');
    if (!response.ok) {
      throw new Error(`日志日期加载失败：HTTP ${response.status}`);
    }
    const body = await response.json();
    const dates = Array.isArray(body.dates) ? body.dates : [];
    el('log-hint').dataset.retention = body.retention_days ?? '';
    select.replaceChildren();
    dates.forEach((day) => {
      const option = document.createElement('option');
      option.value = day;
      option.textContent = day;
      select.append(option);
    });
    if (!dates.length) {
      setLogHint('暂无日志文件', true);
      return;
    }
    if (dates.includes(previous)) {
      select.value = previous;
    }
  } catch (error) {
    setLogHint(error.message, true);
  }
}

async function loadLogs() {
  const day = el('log-date').value;
  if (!day) {
    el('log-view').textContent = '';
    return;
  }
  const params = new URLSearchParams({
    date: day,
    level: el('log-level').value,
    keyword: el('log-keyword').value.trim(),
    limit: '1000',
  });
  try {
    const response = await fetch(`/api/system/logs?${params.toString()}`);
    const body = await response.json().catch(() => ({}));
    if (!response.ok) {
      throw new Error(body.detail || `日志读取失败：HTTP ${response.status}`);
    }
    const view = el('log-view');
    // 只在原本停在底部时自动滚到最新，避免打断向上翻看历史。
    const atBottom =
      view.scrollTop + view.clientHeight >= view.scrollHeight - 20;
    view.textContent = (body.lines || []).join('\n');
    if (atBottom) {
      view.scrollTop = view.scrollHeight;
    }
    const retention = el('log-hint').dataset.retention;
    const suffix = retention ? `，保留 ${retention} 天` : '';
    setLogHint(
      body.lines && body.lines.length
        ? `共 ${body.total} 条，显示最近 ${body.returned} 条${suffix}`
        : `没有匹配的日志${suffix}`
    );
  } catch (error) {
    setLogHint(error.message, true);
  }
}

async function refreshLogs() {
  await loadLogDates();
  await loadLogs();
}

function stopLogTimer() {
  if (logTimer !== null) {
    window.clearInterval(logTimer);
    logTimer = null;
  }
}

function startLogTimer() {
  stopLogTimer();
  logTimer = window.setInterval(() => {
    if (el('logs-page').classList.contains('hidden')) {
      return;
    }
    if (el('log-auto').checked) {
      loadLogs();
    }
  }, 5000);
}

function bindLogs() {
  el('log-date').addEventListener('change', loadLogs);
  el('log-level').addEventListener('change', loadLogs);
  el('log-keyword').addEventListener('keydown', (event) => {
    if (event.key === 'Enter') {
      loadLogs();
    }
  });
  el('log-refresh').addEventListener('click', refreshLogs);
}

function setPage(page) {
  document.querySelectorAll('.tab').forEach((tab) => {
    tab.classList.toggle('active', tab.dataset.tab === page);
  });
  el('browse-page').classList.toggle('hidden', page !== 'browse');
  el('worklist-page').classList.toggle('hidden', page !== 'worklist');
  el('retrieve-page').classList.toggle('hidden', page !== 'retrieve');
  el('tag-page').classList.toggle('hidden', page !== 'tag');
  el('batch-page').classList.toggle('hidden', page !== 'batch');
  el('settings-page').classList.toggle('hidden', page !== 'settings');
  el('logs-page').classList.toggle('hidden', page !== 'logs');

  if (page === 'retrieve') {
    loadRetrieveSources();
    refreshJobs();
    startJobPolling();
  } else {
    stopJobPolling();
    // 查看器隐藏期间容器尺寸为 0，恢复显示时强制重算画布。
    if (page === 'browse') {
      resizeViewer();
    }
  }

  if (page === 'tag' || page === 'batch') {
    showToolsPage(page);
  }
  if (page === 'worklist') {
    loadWorklist();
    loadMwlSources();
  }
  if (page === 'settings') {
    loadSettings();
  }
  if (page === 'logs') {
    refreshLogs();
    startLogTimer();
  } else {
    stopLogTimer();
  }
}

/* ---------- 上传（STOW-RS） ---------- */

let uploadBusy = false;

/** 在列表里为一个文件建一行状态，返回可更新的状态节点。 */
function uploadEntry(file) {
  const item = document.createElement('li');
  item.className = 'upload-item';

  const name = document.createElement('span');
  name.className = 'upload-name';
  name.textContent = file.name;

  const state = document.createElement('span');
  state.className = 'upload-state';
  state.textContent = '等待';

  item.append(name, state);
  el('upload-list').append(item);
  return state;
}

/** 从 STOW-RS 响应中提取失败原因；无失败列表时退回 HTTP 状态码。 */
function uploadFailure(response, payload) {
  if (payload && typeof payload.detail === 'string') {
    return `失败：${payload.detail}`;
  }
  const failed = payload && payload['00081198'] && payload['00081198'].Value;
  const reason = failed && failed[0] && failed[0]['00081197'];
  const code = reason && Array.isArray(reason.Value) ? reason.Value[0] : null;
  if (typeof code === 'number') {
    return `失败（0x${code.toString(16).toUpperCase().padStart(4, '0')}）`;
  }
  return `失败（HTTP ${response.status}）`;
}

/** 逐个上传文件；单个文件失败不影响后续文件。 */
async function uploadFiles(files) {
  if (!files.length) {
    return;
  }
  if (uploadBusy) {
    setStatusLine('正在上传上一批文件，请稍候…');
    return;
  }
  uploadBusy = true;
  el('upload-list').replaceChildren();
  el('upload-progress').classList.remove('hidden');
  el('upload-bar-fill').style.width = '0%';
  el('upload-summary').textContent = `共 ${files.length} 个文件`;
  setStatusLine(`开始上传 ${files.length} 个文件…`);

  const states = files.map((file) => uploadEntry(file));
  let succeeded = 0;
  let failed = 0;

  for (let index = 0; index < files.length; index += 1) {
    const state = states[index];
    state.className = 'upload-state running';
    state.textContent = '上传中';
    try {
      // 单文件按 application/dicom 直接提交，STOW-RS 也接受 multipart/related。
      const response = await fetch('/dicomweb/studies', {
        method: 'POST',
        headers: { 'Content-Type': 'application/dicom' },
        body: files[index],
      });
      if (response.status === 200) {
        succeeded += 1;
        state.className = 'upload-state ok';
        state.textContent = '成功';
      } else {
        failed += 1;
        const payload = await response.json().catch(() => null);
        state.className = 'upload-state error';
        state.textContent = uploadFailure(response, payload);
      }
    } catch (error) {
      failed += 1;
      state.className = 'upload-state error';
      state.textContent = '网络错误';
    }

    const done = index + 1;
    el('upload-bar-fill').style.width = `${Math.round((done / files.length) * 100)}%`;
    el('upload-summary').textContent =
      `已处理 ${done}/${files.length}，成功 ${succeeded}，失败 ${failed}`;
  }

  uploadBusy = false;
  await refreshStudies(`上传完成：成功 ${succeeded}，失败 ${failed}`);
  if (failed > 0) {
    setStatusLine(`上传完成：成功 ${succeeded}，失败 ${failed}`, true);
  }
}

function bindUpload() {
  const input = el('upload-input');
  const zone = el('upload-drop');

  input.addEventListener('change', () => {
    uploadFiles(Array.from(input.files || []));
    // 清空选择，保证再次选中同一文件也能触发 change。
    input.value = '';
  });

  ['dragenter', 'dragover'].forEach((name) => {
    zone.addEventListener(name, (event) => {
      event.preventDefault();
      zone.classList.add('dragging');
    });
  });
  ['dragleave', 'drop'].forEach((name) => {
    zone.addEventListener(name, (event) => {
      event.preventDefault();
      zone.classList.remove('dragging');
    });
  });
  zone.addEventListener('drop', (event) => {
    uploadFiles(Array.from((event.dataTransfer && event.dataTransfer.files) || []));
  });

  // 拖到页面其他位置时不让浏览器直接打开文件。
  ['dragover', 'drop'].forEach((name) => {
    window.addEventListener(name, (event) => event.preventDefault());
  });
}

/* ---------- 发送影像与原始下载 ---------- */

let sendSourcesLoaded = false;

function setSendHint(message, isError = false) {
  const hint = el('send-hint');
  hint.textContent = message || '';
  hint.classList.toggle('error', Boolean(isError));
}

/** 根据当前选中的检查/序列与目标来源，刷新发送按钮可用状态。 */
function updateSendButtons() {
  const hasSource = Boolean(el('send-source').value);
  el('send-study').disabled = !(hasSource && state.studyUid);
  el('send-series').disabled = !(hasSource && state.studyUid && state.seriesUid);
}

async function loadSendSources(force = false) {
  if (sendSourcesLoaded && !force) {
    return;
  }
  const select = el('send-source');
  try {
    const response = await fetch('/api/health');
    if (!response.ok) {
      throw new Error(`目标列表加载失败：HTTP ${response.status}`);
    }
    const health = await response.json();
    const destinations = Array.isArray(health.destinations) ? health.destinations : [];
    select.replaceChildren();
    if (!destinations.length) {
      const option = document.createElement('option');
      option.value = '';
      option.textContent = '未配置目标 PACS';
      select.append(option);
      setSendHint('请先在“系统设置”中添加远程 PACS。', true);
    } else {
      destinations.forEach((name) => {
        const option = document.createElement('option');
        option.value = name;
        option.textContent = name;
        select.append(option);
      });
      setSendHint('');
    }
    sendSourcesLoaded = true;
  } catch (error) {
    setSendHint(error.message, true);
  }
  updateSendButtons();
}

/** 把当前检查或序列以 C-STORE 推送到选中的目标 PACS。 */
async function sendImages(level) {
  const source = el('send-source').value;
  if (!source) {
    setSendHint('请先在“系统设置”中添加远程 PACS。', true);
    return;
  }
  const payload = { source, level, study_uid: state.studyUid };
  if (level === 'SERIES') {
    payload.series_uid = state.seriesUid;
  }

  el('send-study').disabled = true;
  el('send-series').disabled = true;
  setSendHint(`正在发送${level === 'SERIES' ? '序列' : '检查'}…`);
  try {
    const response = await fetch('/api/remote/send', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(payload),
    });
    const body = await response.json().catch(() => ({}));
    if (!response.ok) {
      throw new Error(body.detail || `发送失败：HTTP ${response.status}`);
    }
    const summary = `发送完成：成功 ${body.sent}，警告 ${body.warning}，失败 ${body.failed}`;
    setSendHint(summary, body.failed > 0);
    setStatusLine(summary);
  } catch (error) {
    setSendHint(error.message, true);
  } finally {
    updateSendButtons();
  }
}

/** 下载当前序列的原始 DICOM（服务端打包为 ZIP）。 */
function downloadSeries() {
  if (!state.studyUid || !state.seriesUid) {
    setStatusLine('请先选择序列', true);
    return;
  }
  const study = encodeURIComponent(state.studyUid);
  const series = encodeURIComponent(state.seriesUid);
  setStatusLine('正在打包原始影像…');
  window.location.assign(`/api/studies/${study}/series/${series}/download`);
}

function bindSend() {
  el('send-study').addEventListener('click', () => sendImages('STUDY'));
  el('send-series').addEventListener('click', () => sendImages('SERIES'));
}

/* ---------- 系统设置（/api/system/config） ---------- */

let settingsLoaded = false;

function setSettingsHint(message, isError = false) {
  const hint = el('settings-hint');
  hint.textContent = message || '';
  hint.classList.toggle('error', Boolean(isError));
}

/** 一行远程目标：AE Title、地址、端口与删除按钮。 */
function destinationRow(item = {}) {
  const row = document.createElement('div');
  row.className = 'destination-row';

  const name = document.createElement('input');
  name.type = 'text';
  name.maxLength = 16;
  name.placeholder = '对方 AE Title';
  name.value = item.name || '';

  const host = document.createElement('input');
  host.type = 'text';
  host.placeholder = 'IP / 主机名';
  host.value = item.host || '';

  const port = document.createElement('input');
  port.type = 'number';
  port.min = '1';
  port.max = '65535';
  port.placeholder = '端口';
  port.value = item.port === undefined || item.port === null ? '' : String(item.port);

  const remove = document.createElement('button');
  remove.type = 'button';
  remove.className = 'destination-remove';
  remove.textContent = '删除';
  remove.addEventListener('click', () => {
    row.remove();
    if (!el('settings-destinations').querySelector('.destination-row')) {
      renderDestinations([]);
    }
  });

  row.append(name, host, port, remove);
  return row;
}

/** 追加一行；空列表提示会被自动移除。 */
function addDestination(item = {}) {
  const box = el('settings-destinations');
  const empty = box.querySelector('.empty');
  if (empty) {
    empty.remove();
  }
  box.append(destinationRow(item));
}

function renderDestinations(items) {
  const box = el('settings-destinations');
  box.replaceChildren();
  if (!items.length) {
    const empty = document.createElement('p');
    empty.className = 'empty';
    empty.textContent = '尚未配置远程 PACS';
    box.append(empty);
    return;
  }
  items.forEach((item) => addDestination(item));
}

/** 收集目标列表；整行留空的条目直接忽略。 */
function collectDestinations() {
  return Array.from(
    el('settings-destinations').querySelectorAll('.destination-row')
  )
    .map((row) => {
      const [name, host, port] = row.querySelectorAll('input');
      return {
        name: name.value.trim(),
        host: host.value.trim(),
        port: port.value.trim(),
      };
    })
    .filter((item) => item.name || item.host || item.port);
}

async function loadSettings(force = false) {
  if (settingsLoaded && !force) {
    return;
  }
  try {
    const response = await fetch('/api/system/config');
    if (!response.ok) {
      throw new Error(`配置加载失败：HTTP ${response.status}`);
    }
    const config = await response.json();
    el('settings-ae-title').value = config.ae_title || '';
    el('settings-dicom-port').value = config.dicom_port ?? '';
    el('settings-web-port').value = config.web_port ?? '';
    el('settings-move-ae').value = config.move_destination || '';
    renderDestinations(Array.isArray(config.destinations) ? config.destinations : []);
    settingsLoaded = true;
    setSettingsHint(
      config.scp_running
        ? 'DICOM 监听运行中，修改本机配置会立即重启。'
        : '当前进程未运行 DICOM 监听（web 模式），本机配置需重启服务后生效。'
    );
  } catch (error) {
    setSettingsHint(error.message, true);
  }
}

async function saveSettings() {
  const aeTitle = el('settings-ae-title').value.trim();
  const dicomPort = el('settings-dicom-port').value.trim();
  if (!aeTitle) {
    setSettingsHint('AE Title 不能为空', true);
    return;
  }
  if (!dicomPort) {
    setSettingsHint('DICOM 端口不能为空', true);
    return;
  }

  const destinations = collectDestinations().map((item) => ({
    name: item.name,
    host: item.host,
    port: item.port === '' ? 0 : Number(item.port),
  }));

  const button = el('settings-save');
  button.disabled = true;
  setSettingsHint('正在保存…');
  try {
    const response = await fetch('/api/system/config', {
      method: 'PUT',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({
        ae_title: aeTitle,
        dicom_port: Number(dicomPort),
        destinations,
      }),
    });
    const body = await response.json().catch(() => ({}));
    if (!response.ok) {
      throw new Error(body.detail || `保存失败：HTTP ${response.status}`);
    }

    settingsLoaded = false;
    await loadSettings(true);
    // 目标列表可能变化，检索页与发送面板的来源下拉需要重新加载。
    sourcesLoaded = false;
    if (!el('retrieve-page').classList.contains('hidden')) {
      loadRetrieveSources();
    }
    sendSourcesLoaded = false;
    loadSendSources(true);
    mwlSourcesLoaded = false;
    setSettingsHint(
      body.restart_required
        ? '已保存；当前进程未运行 DICOM 监听，重启服务后生效。'
        : '配置已保存并生效。'
    );
    setStatusLine('系统配置已保存');
  } catch (error) {
    setSettingsHint(error.message, true);
  } finally {
    button.disabled = false;
  }
}

function bindSettings() {
  el('settings-add-destination').addEventListener('click', () => addDestination());
  el('settings-save').addEventListener('click', saveSettings);
}

/* ---------- 页面初始化 ---------- */

function bindToolbar() {
  const buttons = document.querySelectorAll('[data-tool]');
  buttons.forEach((button) => {
    button.addEventListener('click', () => {
      buttons.forEach((item) => item.classList.toggle('active', item === button));
      setActiveTool(button.dataset.tool);
    });
  });

  el('prev-btn').addEventListener('click', () => stepImage(-1));
  el('next-btn').addEventListener('click', () => stepImage(1));
  el('reset-btn').addEventListener('click', resetView);
  el('download-btn').addEventListener('click', downloadSeries);
}

function bindSearch() {
  const form = el('search-form');
  form.addEventListener('submit', async (event) => {
    event.preventDefault();
    const params = {
      PatientName: el('filter-name').value.trim(),
      PatientID: el('filter-id').value.trim(),
      StudyDate: el('filter-date').value.trim(),
      Modality: el('filter-modality').value.trim().toUpperCase(),
    };
    setStatusLine('检索中…');
    try {
      const studies = await qido('/dicomweb/studies', params);
      renderStudies(studies);
      setStatusLine(`找到 ${studies.length} 个检查`);
    } catch (error) {
      setStatusLine(error.message, true);
    }
  });
}

function bindTabs() {
  document.querySelectorAll('.tab').forEach((tab) => {
    tab.addEventListener('click', () => setPage(tab.dataset.tab));
  });
  el('retrieve-level').addEventListener('change', () => {
    updateRetrieveFields();
    // 结果字段随层级变化，切换层级后清空旧结果避免误推送。
    clearRemoteResults();
  });
  el('retrieve-operation').addEventListener('change', updateRetrieveFields);
  el('retrieve-echo').addEventListener('click', echoSource);
  el('retrieve-form').addEventListener('submit', submitJob);
  el('retrieve-query').addEventListener('click', queryRemote);
  el('retrieve-refresh').addEventListener('click', () => refreshJobs(true));
}

function start() {
  bindSearch();
  bindUpload();
  bindToolbar();
  bindTabs();
  bindSettings();
  bindSend();
  bindLogs();
  bindWorklist();
  initTools();

  initViewer(el('viewport'), {
    onStatus: (status) => {
      el('ww-value').textContent = formatNumber(status.windowWidth);
      el('wc-value').textContent = formatNumber(status.windowCenter);
      el('zoom-value').textContent = `${formatNumber(status.zoom * 100)}%`;
      el('slice-value').textContent = `${status.index + 1} / ${status.total}`;
    },
    onError: (message) => setStatusLine(message, true),
  });

  // 首屏直接列出全部检查，避免页面空着。
  refreshStudies();
  loadSendSources();
}

start();
