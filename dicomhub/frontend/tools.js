/**
 * 标签编辑与批处理页面逻辑。
 *
 * 与 app.js 的分工：app.js 负责页签切换、影像浏览和检索任务；
 * 这里只处理“标签编辑”“批处理”两个页面，避免主文件继续膨胀。
 */

const el = (id) => document.getElementById(id);

const state = {
  tagInstance: '',
  studiesLoaded: false,
};

/* ---------- 通用辅助 ---------- */

function setHint(id, message, isError = false) {
  const node = el(id);
  node.textContent = message || '';
  node.classList.toggle('error', Boolean(isError));
}

async function errorText(response) {
  const body = await response.json().catch(() => ({}));
  return body.detail || `HTTP ${response.status}`;
}

function fillSelect(select, items, placeholder) {
  select.replaceChildren();
  if (placeholder) {
    const option = document.createElement('option');
    option.value = '';
    option.textContent = placeholder;
    select.append(option);
  }
  items.forEach(({ value, label }) => {
    const option = document.createElement('option');
    option.value = value;
    option.textContent = label;
    select.append(option);
  });
}

async function getJson(url) {
  const response = await fetch(url);
  if (!response.ok) {
    throw new Error(await errorText(response));
  }
  return response.json();
}

function downloadBlob(blob, filename) {
  const url = URL.createObjectURL(blob);
  const link = document.createElement('a');
  link.href = url;
  link.download = filename;
  link.click();
  // 下载触发后延迟释放，避免部分浏览器还没开始读取就失效。
  window.setTimeout(() => URL.revokeObjectURL(url), 1000);
}

/* ---------- 检查 / 序列 / 实例选择 ---------- */

function studyLabel(study) {
  const who = study.patient_name || study.patient_id || study.study_uid;
  return [who, study.study_date, `${study.instance_count} 实例`]
    .filter(Boolean)
    .join(' · ');
}

async function loadStudiesFor(prefix, force = false) {
  const select = el(`${prefix}-study`);
  if (!force && select.options.length) {
    return;
  }
  try {
    const studies = await getJson('/api/studies');
    if (!studies.length) {
      setHint(`${prefix}-hint`, '影像库为空，请先接收或转换实例。', true);
      return;
    }
    fillSelect(
      select,
      studies.map((study) => ({ value: study.study_uid, label: studyLabel(study) }))
    );
    await (prefix === 'tag' ? loadTagSeries() : loadBatchSeries());
  } catch (error) {
    setHint(`${prefix}-hint`, error.message, true);
  }
}

async function loadSeriesFor(selectId, studyUid, withAll) {
  const items = await getJson(
    `/api/studies/${encodeURIComponent(studyUid)}/series`
  );
  fillSelect(
    el(selectId),
    items.map((series) => ({
      value: series.series_uid,
      label: `${series.modality || '??'} · ${series.instance_count} 实例 · ${series.series_uid}`,
    })),
    withAll ? '全部序列' : ''
  );
}

async function loadTagSeries() {
  const study = el('tag-study').value;
  if (!study) {
    return;
  }
  try {
    await loadSeriesFor('tag-series', study, false);
    await loadTagInstances();
  } catch (error) {
    setHint('tag-hint', error.message, true);
  }
}

async function loadTagInstances() {
  const study = el('tag-study').value;
  const series = el('tag-series').value;
  if (!study || !series) {
    return;
  }
  try {
    const params = new URLSearchParams({ series_uid: series });
    const instances = await getJson(
      `/api/studies/${encodeURIComponent(study)}/instances?${params}`
    );
    fillSelect(
      el('tag-instance'),
      instances.map((item) => ({
        value: item.sop_instance_uid,
        label: `实例 ${item.instance_number || '?'} · ${item.sop_instance_uid}`,
      }))
    );
    setHint('tag-hint', instances.length ? '选择实例后点击“加载标签”。' : '该序列没有实例。');
  } catch (error) {
    setHint('tag-hint', error.message, true);
  }
}

async function loadBatchSeries() {
  const study = el('batch-study').value;
  if (!study) {
    return;
  }
  try {
    await loadSeriesFor('batch-series', study, true);
    setHint('batch-hint', '范围默认为整个检查；可选择单个序列缩小范围。');
  } catch (error) {
    setHint('batch-hint', error.message, true);
  }
}

/* ---------- 标签编辑 ---------- */

function normalizeTag(raw) {
  const hex = String(raw || '').replace(/[^0-9a-fA-F]/g, '').toUpperCase();
  return hex.length === 8 ? hex : null;
}

function renderTags(data) {
  state.tagInstance = data.sop_instance_uid;
  const body = el('tag-table-body');
  body.replaceChildren();

  data.tags.forEach((tag) => {
    const row = document.createElement('tr');

    const tagCell = document.createElement('td');
    tagCell.className = 'tag-code';
    tagCell.textContent = tag.tag;

    const nameCell = document.createElement('td');
    nameCell.textContent = tag.name;

    const vrCell = document.createElement('td');
    vrCell.textContent = tag.vr;

    const valueCell = document.createElement('td');
    if (tag.editable) {
      const input = document.createElement('input');
      input.className = 'tag-value';
      input.value = tag.value;
      input.dataset.tag = tag.tag;
      input.dataset.original = tag.value;
      valueCell.append(input);
    } else {
      valueCell.className = 'tag-readonly';
      valueCell.textContent = tag.value;
    }

    const actionCell = document.createElement('td');
    if (tag.deletable) {
      const remove = document.createElement('button');
      remove.type = 'button';
      remove.className = 'tag-delete';
      remove.textContent = '删除';
      remove.addEventListener('click', () => deleteTag(tag.tag));
      actionCell.append(remove);
    }

    row.append(tagCell, nameCell, vrCell, valueCell, actionCell);
    body.append(row);
  });

  el('tag-count').textContent = `（${data.tags.length}）`;
  setHint(
    'tag-hint',
    `已加载 ${data.sop_instance_uid}，传输语法 ${data.transfer_syntax || '未知'}。`
  );
}

async function loadTags() {
  const sop = el('tag-instance').value;
  if (!sop) {
    setHint('tag-hint', '请先选择实例。', true);
    return;
  }
  setHint('tag-hint', '正在加载标签…');
  try {
    renderTags(await getJson(`/api/instances/${encodeURIComponent(sop)}/tags`));
  } catch (error) {
    setHint('tag-hint', error.message, true);
  }
}

async function putTags(changes) {
  const response = await fetch(
    `/api/instances/${encodeURIComponent(state.tagInstance)}/tags`,
    {
      method: 'PUT',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ changes }),
    }
  );
  if (!response.ok) {
    throw new Error(await errorText(response));
  }
  return response.json();
}

async function saveTagChanges() {
  if (!state.tagInstance) {
    setHint('tag-hint', '请先加载标签。', true);
    return;
  }
  const changes = [];
  document.querySelectorAll('#tag-table-body .tag-value').forEach((input) => {
    if (input.value !== input.dataset.original) {
      changes.push({ action: 'set', tag: input.dataset.tag, value: input.value });
    }
  });
  if (!changes.length) {
    setHint('tag-hint', '没有检测到修改。');
    return;
  }

  setHint('tag-hint', '正在保存…');
  try {
    renderTags(await putTags(changes));
    setHint('tag-hint', `已保存 ${changes.length} 处修改。`);
  } catch (error) {
    setHint('tag-hint', error.message, true);
  }
}

async function deleteTag(tag) {
  if (!state.tagInstance) {
    return;
  }
  if (!window.confirm(`确认删除标签 ${tag}？该操作会直接写入原文件。`)) {
    return;
  }
  try {
    renderTags(await putTags([{ action: 'delete', tag }]));
    setHint('tag-hint', `已删除标签 ${tag}。`);
  } catch (error) {
    setHint('tag-hint', error.message, true);
  }
}

async function addTag(event) {
  event.preventDefault();
  if (!state.tagInstance) {
    setHint('tag-hint', '请先加载标签。', true);
    return;
  }
  const tag = normalizeTag(el('tag-add-tag').value);
  if (!tag) {
    setHint('tag-hint', '标签必须是 8 位十六进制，如 00100010。', true);
    return;
  }

  const change = {
    action: 'set',
    tag,
    vr: el('tag-add-vr').value,
    value: el('tag-add-value').value,
  };
  try {
    renderTags(await putTags([change]));
    el('tag-add-tag').value = '';
    el('tag-add-value').value = '';
    setHint('tag-hint', `已写入标签 ${tag}。`);
  } catch (error) {
    setHint('tag-hint', error.message, true);
  }
}

/* ---------- 批处理 ---------- */

function batchSelection() {
  const study = el('batch-study').value;
  const series = el('batch-series').value;
  if (!study) {
    throw new Error('请先选择检查。');
  }
  return { study_uid: study, series_uid: series || null };
}

function setBatchResult(message, isError = false) {
  const node = el('batch-result');
  node.textContent = message;
  node.classList.toggle('error', Boolean(isError));
}

async function batchRequest(url, payload) {
  const response = await fetch(url, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(payload),
  });
  if (!response.ok) {
    throw new Error(await errorText(response));
  }
  return response;
}

async function runConvert() {
  setBatchResult('正在渲染图像…');
  try {
    const selection = batchSelection();
    const response = await batchRequest('/api/batch/convert', {
      ...selection,
      format: el('batch-format').value,
    });
    const blob = await response.blob();
    const count = response.headers.get('X-Image-Count') || '?';
    const failed = response.headers.get('X-Failed-Count') || '0';
    downloadBlob(blob, `dicom-images-${Date.now()}.zip`);
    setBatchResult(`已导出 ${count} 张图像，失败 ${failed} 个实例。`);
  } catch (error) {
    setBatchResult(error.message, true);
  }
}

async function runTranscode() {
  const target = el('batch-target').value;
  if (!window.confirm(`确认把所选实例转码为 ${target}？将直接改写原文件。`)) {
    return;
  }
  setBatchResult('正在转码…');
  try {
    const response = await batchRequest('/api/batch/transcode', {
      ...batchSelection(),
      target,
    });
    const body = await response.json();
    setBatchResult(
      `转码完成：成功 ${body.processed} 个，失败 ${body.failed.length} 个。`
    );
  } catch (error) {
    setBatchResult(error.message, true);
  }
}

async function runAnonymize() {
  if (!window.confirm('确认对所选实例执行匿名化？将直接改写原文件。')) {
    return;
  }
  setBatchResult('正在匿名化…');
  try {
    const response = await batchRequest('/api/batch/anonymize', {
      ...batchSelection(),
      name: el('batch-anon-name').value.trim() || 'ANONYMOUS',
    });
    const body = await response.json();
    setBatchResult(
      `匿名化完成：成功 ${body.processed} 个，失败 ${body.failed.length} 个。`
    );
  } catch (error) {
    setBatchResult(error.message, true);
  }
}

async function runRawConversion() {
  const file = el('batch-raw-file').files[0];
  if (!file) {
    setBatchResult('请先选择像素文件。', true);
    return;
  }
  const rows = Number.parseInt(el('batch-raw-rows').value, 10);
  const columns = Number.parseInt(el('batch-raw-cols').value, 10);
  if (!rows || !columns) {
    setBatchResult('请填写有效的行数和列数。', true);
    return;
  }

  const photo = el('batch-raw-photo').value;
  const params = new URLSearchParams({
    rows: String(rows),
    columns: String(columns),
    bits_allocated: el('batch-raw-bits').value,
    pixel_representation: el('batch-raw-rep').value,
    samples_per_pixel: photo === 'RGB' ? '3' : '1',
    photometric: photo,
    byte_order: el('batch-raw-endian').value,
    patient_id: el('batch-raw-patient-id').value.trim(),
    patient_name: el('batch-raw-patient-name').value.trim(),
    modality: el('batch-raw-modality').value.trim() || 'OT',
    study_description: el('batch-raw-study-desc').value.trim(),
    series_description: el('batch-raw-series-desc').value.trim(),
  });

  setBatchResult('正在转换并入库…');
  try {
    const response = await fetch(`/api/images/to-dicom?${params}`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/octet-stream' },
      body: await file.arrayBuffer(),
    });
    if (!response.ok) {
      throw new Error(await errorText(response));
    }
    const body = await response.json();
    setBatchResult(
      `已入库：${body.frames} 帧，SOP ${body.sop_instance_uid}，检查 ${body.study_uid}。`
    );
    el('batch-raw-file').value = '';
    await loadStudiesFor('batch', true);
  } catch (error) {
    setBatchResult(error.message, true);
  }
}

/* ---------- 初始化与页面切换 ---------- */

export function initTools() {
  el('tag-study').addEventListener('change', loadTagSeries);
  el('tag-series').addEventListener('change', loadTagInstances);
  el('tag-load').addEventListener('click', loadTags);
  el('tag-save').addEventListener('click', saveTagChanges);
  el('tag-add-form').addEventListener('submit', addTag);

  el('batch-study').addEventListener('change', loadBatchSeries);
  el('batch-convert').addEventListener('click', runConvert);
  el('batch-transcode').addEventListener('click', runTranscode);
  el('batch-anonymize').addEventListener('click', runAnonymize);
  el('batch-raw-run').addEventListener('click', runRawConversion);
}

export function showToolsPage(page) {
  if (page === 'tag') {
    loadStudiesFor('tag');
  } else if (page === 'batch') {
    loadStudiesFor('batch');
  }
}
