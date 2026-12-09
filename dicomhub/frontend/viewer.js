/**
 * Cornerstone3D 查看器封装。
 *
 * 像素来源是后端新增的两个接口（见 dicomhub/pixels.py）：
 *   GET /api/instances/{SOP}/pixels       -> 像素描述（行列、位深、窗值、间距等）
 *   GET /api/instances/{SOP}/pixels/raw   -> 小端字节序的原始像素
 *
 * 这里注册 `dicomhub:` 协议的 imageLoader 和对应的元数据 provider，
 * 再用 StackViewport + 工具组实现窗宽窗位、缩放、平移和滚轮翻页。
 */
import * as cornerstone from '@cornerstonejs/core';
import * as cornerstoneTools from '@cornerstonejs/tools';

const { RenderingEngine, Enums, imageLoader, metaData } = cornerstone;
const { MouseBindings } = cornerstoneTools.Enums;

const VIEWPORT_ID = 'dicomhub-viewport';
const ENGINE_ID = 'dicomhub-engine';
const TOOL_GROUP_ID = 'dicomhub-toolgroup';
const SCHEME = 'dicomhub';
const PRIMARY_TOOLS = ['WindowLevel', 'Pan', 'Zoom'];

// 后端 dataType 名称 -> 浏览器 TypedArray 构造器。
const TYPED_ARRAYS = {
  Uint8Array,
  Uint16Array,
  Int16Array,
  Float32Array,
};

// imageId -> 像素描述。Cornerstone 的元数据查询是同步的，必须在图片返回前写入。
const imageMeta = new Map();

let engine = null;
let viewport = null;
let toolGroup = null;
let onStatus = null;
let onError = null;
let totalImages = 0;
let started = false;

/**
 * 请求像素描述与原始像素，组装成 Cornerstone 期望的 IImage。
 * 后端已经应用了 RescaleSlope/Intercept，所以 slope=1、intercept=0。
 */
async function buildImage(imageId) {
  // imageId 形如 "dicomhub:/api/instances/<uid>/pixels?frame=0"
  const metaUrl = imageId.slice(SCHEME.length + 1);
  const metaResponse = await fetch(metaUrl);
  if (!metaResponse.ok) {
    throw new Error(`像素描述请求失败：HTTP ${metaResponse.status}`);
  }
  const meta = await metaResponse.json();
  imageMeta.set(imageId, meta);

  const rawResponse = await fetch(meta.rawUrl);
  if (!rawResponse.ok) {
    throw new Error(`像素数据请求失败：HTTP ${rawResponse.status}`);
  }
  const pixels = new (TYPED_ARRAYS[meta.dataType] || Uint8Array)(await rawResponse.arrayBuffer());

  return {
    imageId,
    rows: meta.rows,
    columns: meta.columns,
    width: meta.columns,
    height: meta.rows,
    color: meta.samplesPerPixel >= 3,
    rgba: false,
    numberOfComponents: meta.samplesPerPixel,
    dataType: meta.dataType,
    photometricInterpretation: meta.photometricInterpretation,
    // 数值已在服务端换算成真实单位，无需再做模态 LUT。
    slope: 1,
    intercept: 0,
    windowCenter: meta.windowCenter,
    windowWidth: meta.windowWidth,
    voiLUTFunction: 'LINEAR',
    invert: false,
    minPixelValue: meta.minPixelValue,
    maxPixelValue: meta.maxPixelValue,
    sizeInBytes: pixels.byteLength,
    columnPixelSpacing: meta.columnPixelSpacing,
    rowPixelSpacing: meta.rowPixelSpacing,
    sliceThickness: meta.sliceThickness,
    getPixelData: () => pixels,
    // CPU 回退路径会用到；正常情况下 WebGL 渲染不会调用。
    getCanvas: () => document.createElement('canvas'),
    imageFrame: {},
  };
}

/** 注册 imageLoader 与元数据 provider（只需执行一次）。 */
function registerLoader() {
  imageLoader.registerImageLoader(SCHEME, (imageId) => ({
    promise: buildImage(imageId),
  }));

  // 优先级高于默认 provider，保证 Cornerstone 能拿到我们返回的像素/几何信息。
  metaData.addProvider((type, imageId) => {
    const meta = imageMeta.get(imageId);
    if (!meta) {
      return undefined;
    }
    if (type === 'imagePixelModule') {
      return {
        bitsAllocated: meta.bitsAllocated,
        bitsStored: meta.bitsStored,
        highBit: meta.highBit,
        pixelRepresentation: meta.pixelRepresentation,
        samplesPerPixel: meta.samplesPerPixel,
        photometricInterpretation: meta.photometricInterpretation,
      };
    }
    if (type === 'imagePlaneModule') {
      // 缺失的方向/位置交给 Cornerstone 用自己的默认值补齐。
      return {
        rows: meta.rows,
        columns: meta.columns,
        rowPixelSpacing: meta.rowPixelSpacing,
        columnPixelSpacing: meta.columnPixelSpacing,
        imagePositionPatient: meta.imagePositionPatient,
        imageOrientationPatient: meta.imageOrientationPatient,
        frameOfReferenceUID: meta.frameOfReferenceUID,
        sliceThickness: meta.sliceThickness,
      };
    }
    if (type === 'generalSeriesModule') {
      return { modality: meta.modality };
    }
    return undefined;
  }, 1000);
}

/** 把当前窗宽窗位、缩放和层号推给页面（每次渲染/换图都会触发）。 */
function pushStatus() {
  if (!viewport || !onStatus) {
    return;
  }
  const properties = viewport.getProperties() || {};
  const { lower, upper } = properties.voiRange || {};
  const windowWidth = Number.isFinite(lower) && Number.isFinite(upper) ? upper - lower + 1 : NaN;
  const windowCenter = Number.isFinite(lower) && Number.isFinite(upper) ? (upper + lower) / 2 : NaN;

  let zoom = 1;
  try {
    zoom = viewport.getZoom();
  } catch (error) {
    zoom = 1;
  }

  onStatus({
    windowWidth,
    windowCenter,
    zoom,
    index: viewport.getCurrentImageIdIndex(),
    total: totalImages,
  });
}

/**
 * 设置左键工具。
 *
 * 三个工具共享左键的“主工具”位置；平移/缩放另外始终绑定中键/右键，
 * 这样切换主工具时不会丢掉常用的鼠标习惯。
 */
function applyPrimaryTool(primary) {
  if (!toolGroup) {
    return;
  }
  for (const name of PRIMARY_TOOLS) {
    const bindings = [];
    if (name === primary) {
      bindings.push({ mouseButton: MouseBindings.Primary });
    }
    if (name === 'Pan') {
      bindings.push({ mouseButton: MouseBindings.Auxiliary });
    }
    if (name === 'Zoom') {
      bindings.push({ mouseButton: MouseBindings.Secondary });
    }
    if (bindings.length) {
      toolGroup.setToolActive(name, { bindings });
    } else {
      toolGroup.setToolPassive(name);
    }
  }
}

/** 初始化查看器；element 必须已在页面中且有非零尺寸。 */
export function initViewer(element, callbacks = {}) {
  if (started) {
    return;
  }
  started = true;
  onStatus = callbacks.onStatus || (() => {});
  onError = callbacks.onError || (() => {});

  cornerstone.init();
  cornerstoneTools.init();
  registerLoader();

  const tools = [
    cornerstoneTools.WindowLevelTool,
    cornerstoneTools.PanTool,
    cornerstoneTools.ZoomTool,
    cornerstoneTools.StackScrollTool,
  ];
  tools.forEach((Tool) => cornerstoneTools.addTool(Tool));

  engine = new RenderingEngine(ENGINE_ID);
  engine.enableElement({
    viewportId: VIEWPORT_ID,
    element,
    type: Enums.ViewportType.STACK,
  });
  viewport = engine.getViewport(VIEWPORT_ID);

  toolGroup = cornerstoneTools.ToolGroupManager.createToolGroup(TOOL_GROUP_ID);
  ['WindowLevel', 'Pan', 'Zoom', 'StackScroll'].forEach((name) => toolGroup.addTool(name));
  toolGroup.addViewport(VIEWPORT_ID, ENGINE_ID);
  // 滚轮始终翻页，不随主工具切换而改变。
  toolGroup.setToolActive('StackScroll', { bindings: [{ mouseButton: MouseBindings.Wheel }] });
  applyPrimaryTool('WindowLevel');

  element.addEventListener(Enums.Events.IMAGE_RENDERED, pushStatus);
  element.addEventListener(Enums.Events.STACK_NEW_IMAGE, pushStatus);
  cornerstone.eventTarget.addEventListener(Enums.Events.IMAGE_LOAD_FAILED, (event) => {
    onError(event.detail && event.detail.error ? event.detail.error.message : '图像加载失败');
  });

  // 容器尺寸变化时通知 Cornerstone 重算画布大小。
  const resize = () => engine.resize(true, false);
  new ResizeObserver(resize).observe(element);
  window.addEventListener('resize', resize);
}

/** 载入一组 imageId（当前序列），并显示第 startIndex 张。 */
export async function setImages(imageIds, startIndex = 0) {
  if (!viewport) {
    return;
  }
  totalImages = imageIds.length;
  if (!imageIds.length) {
    return;
  }
  await viewport.setStack(imageIds, Math.min(startIndex, imageIds.length - 1));
  viewport.render();
  pushStatus();
}

/** 切换左键主工具：WindowLevel / Pan / Zoom。 */
export function setActiveTool(name) {
  if (PRIMARY_TOOLS.includes(name)) {
    applyPrimaryTool(name);
  }
}

/** 恢复默认视野与默认窗宽窗位。 */
export function resetView() {
  if (!viewport) {
    return;
  }
  viewport.resetCamera();
  viewport.resetProperties();
  viewport.render();
  pushStatus();
}

/** 容器从隐藏状态恢复显示时调用，重算画布尺寸并保留当前视野。 */
export function resizeViewer() {
  if (engine) {
    engine.resize(true, true);
  }
}

/** 翻到相邻图层（相对当前层）。 */
export async function stepImage(delta) {
  if (!viewport) {
    return;
  }
  const index = viewport.getCurrentImageIdIndex() + delta;
  if (index < 0 || index >= totalImages) {
    return;
  }
  await viewport.setImageIdIndex(index);
}
