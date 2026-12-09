"""DICOMweb 路由：QIDO-RS 查询、WADO-RS 下载与 STOW-RS 入库。

所有响应均由 pydicom 的 ``Dataset.to_json_dict()`` 生成 DICOM JSON 模型：
顶层是实例/序列/研究对象，键为 8 位十六进制 tag（如 ``00100020``），
值为 ``{"vr": ..., "Value": [...]}``；部分接口另外遵循 DICOMweb
标准补充 ``NumberOfStudyRelatedSeries`` 等统计与检索结果 tag。
"""

from __future__ import annotations

import json
import logging
import secrets
from email import policy
from email.parser import BytesParser
from io import BytesIO
from pathlib import Path
from typing import Any

from fastapi import APIRouter, HTTPException, Request, Response
from pydicom import dcmread
from pydicom.dataset import Dataset, FileMetaDataset
from pydicom.uid import ExplicitVRLittleEndian

from . import query
from .dicomio import frame_count, os_path, read_dataset, to_pil_image
from .storage import InstanceStore

logger = logging.getLogger(__name__)

# 各查询层级返回的属性集合：低层级会带上上层标识，便于客户端关联。
_PATIENT_ATTRS = ("PatientID", "PatientName", "PatientBirthDate", "PatientSex")
_STUDY_ATTRS = _PATIENT_ATTRS + (
    "StudyInstanceUID",
    "StudyDate",
    "StudyTime",
    "StudyID",
    "AccessionNumber",
    "StudyDescription",
)
_SERIES_ATTRS = (
    "StudyInstanceUID",
    "SeriesInstanceUID",
    "Modality",
    "SeriesNumber",
    "SeriesDescription",
)
_INSTANCE_ATTRS = (
    "StudyInstanceUID",
    "SeriesInstanceUID",
    "SOPInstanceUID",
    "SOPClassUID",
    "Modality",
    "InstanceNumber",
)

# metadata 响应中剔除的大体积二进制字段，避免把整幅像素/波形塞进 JSON。
_BULK_KEYWORDS = (
    "PixelData",
    "FloatPixelData",
    "DoubleFloatPixelData",
    "WaveformData",
)


def _dataset_from_row(row: dict[str, Any], keywords: tuple[str, ...]) -> Dataset:
    """把索引行转换为 Dataset，仅填有值的属性（空值不生成 tag）。"""
    ds = Dataset()
    for keyword in keywords:
        value = row.get(query.COLUMNS[keyword])
        if value:
            setattr(ds, keyword, str(value))
    return ds


def _groups(rows: list[dict[str, Any]], columns: tuple[str, ...]) -> list[list[dict[str, Any]]]:
    """按指定列分组，QIDO 用分组把实例行折叠成 study/series 层级结果。"""
    buckets: dict[tuple[str, ...], list[dict[str, Any]]] = {}
    for row in rows:
        key = tuple(str(row.get(name) or "") for name in columns)
        buckets.setdefault(key, []).append(row)
    return list(buckets.values())


def _qido_results(rows: list[dict[str, Any]], level: str) -> list[dict[str, Any]]:
    """按层级生成 QIDO-RS 结果。

    STUDY/SERIES 需去重并统计关联数量（DICOMweb 要求返回 related 计数）；
    IMAGE 层级逐个实例返回，无需分组。
    """
    if level == "STUDY":
        results = []
        for group in _groups(rows, ("study_uid",)):
            ds = _dataset_from_row(group[0], _STUDY_ATTRS)
            # 同一 study 下的 series 可能重复出现，用集合去重后计数。
            ds.NumberOfStudyRelatedSeries = len({row["series_uid"] for row in group})
            ds.NumberOfStudyRelatedInstances = len(group)
            results.append(ds.to_json_dict())
        return results

    if level == "SERIES":
        results = []
        for group in _groups(rows, ("study_uid", "series_uid")):
            ds = _dataset_from_row(group[0], _SERIES_ATTRS)
            # series 层级的关联实例数。
            ds.NumberOfSeriesRelatedInstances = len(group)
            results.append(ds.to_json_dict())
        return results

    return [_dataset_from_row(row, _INSTANCE_ATTRS).to_json_dict() for row in rows]


def _apply_filters(rows: list[dict[str, Any]], request: Request) -> list[dict[str, Any]]:
    """逐关键字过滤查询参数；同一参数内逗号分隔的多个值之间是 OR 关系。

    匹配规则（含 ``*``/``?`` 通配与日期范围）复用了 C-FIND 的 ``match_rows``。
    """
    for keyword in query.COLUMNS:
        raw = request.query_params.get(keyword)
        if not raw:
            continue
        # 空片段（如 "a,,b"）忽略，避免空模式被当成“精确匹配空串”。
        patterns = [part for part in raw.split(",") if part]
        if not patterns:
            continue
        keep: set[int] = set()
        for pattern in patterns:
            # 用 id() 记录命中的行对象，实现“任一模式命中即保留”（OR）。
            for row in query.match_rows(rows, {keyword: pattern}):
                keep.add(id(row))
        rows = [row for row in rows if id(row) in keep]
    return rows


def _paginate(results: list[dict[str, Any]], request: Request) -> list[dict[str, Any]]:
    """按 ``offset``/``limit`` 切片；解析失败时回退默认值（offset=0, limit=100）。"""
    try:
        offset = max(0, int(request.query_params.get("offset", "0")))
    except ValueError:
        offset = 0
    try:
        limit = int(request.query_params.get("limit", "100"))
    except ValueError:
        limit = 100
    if limit <= 0:
        # DICOMweb 约定 limit=0 表示不限制，返回 offset 之后的全部结果。
        return results[offset:]
    return results[offset : offset + limit]


def _qido(store: InstanceStore, request: Request, level: str, fixed: dict[str, str]) -> Response:
    """QIDO-RS 通用处理：路径固定的层级过滤 + 查询参数过滤 + 分页。"""
    rows = store.all_instances()
    # fixed 来自 URL 路径（如某 study 下的 series），优先级高于查询参数。
    for column, value in fixed.items():
        rows = [row for row in rows if row.get(column) == value]
    rows = _apply_filters(rows, request)
    results = _paginate(_qido_results(rows, level), request)
    if not results:
        # 无匹配结果按 DICOMweb 规范返回 204 No Content，而不是空数组。
        return Response(status_code=204)
    return Response(content=_json_bytes(results), media_type="application/dicom+json")


def _json_bytes(value: Any) -> bytes:
    """序列化为 UTF-8 JSON 字节串；ensure_ascii=False 保留中文等非 ASCII 字符。"""
    return json.dumps(value, ensure_ascii=False).encode("utf-8")


def _multipart(paths: list[Path]) -> Response:
    """按 multipart/related 组装多个 DICOM 实例（WADO-RS 标准返回格式）。

    每段带 ``Content-Type: application/dicom`` 与 ``Content-Length``，
    段间用 CRLF 分隔，最终以 ``--boundary--`` 结束。
    """
    # 随机 boundary 避免与文件内容冲突。
    boundary = secrets.token_hex(16)
    chunks: list[bytes] = []
    for path in paths:
        data = Path(os_path(path)).read_bytes()
        header = (
            f"--{boundary}\r\n"
            "Content-Type: application/dicom\r\n"
            f"Content-Length: {len(data)}\r\n\r\n"
        ).encode("ascii")
        chunks.extend((header, data, b"\r\n"))
    chunks.append(f"--{boundary}--\r\n".encode("ascii"))
    return Response(
        content=b"".join(chunks),
        media_type=f'multipart/related; type="application/dicom"; boundary={boundary}',
    )


def _instance_path(store: InstanceStore, sop_uid: str) -> dict[str, Any]:
    """取实例索引记录并校验磁盘文件存在，否则 404。"""
    record = store.get_instance(sop_uid)
    if record is None:
        raise HTTPException(status_code=404, detail="instance not found")
    path = Path(record["file_path"])
    if not Path(os_path(path)).is_file():
        raise HTTPException(status_code=404, detail="file missing on disk")
    return record


def _existing_paths(records: list[dict[str, Any]]) -> list[Path]:
    """过滤掉索引存在但磁盘文件已丢失的记录，避免读取时报错。"""
    paths = [Path(record["file_path"]) for record in records]
    return [path for path in paths if Path(os_path(path)).is_file()]


def _metadata(path: Path) -> dict[str, Any]:
    """读取实例元数据并生成 DICOM JSON；剔除像素/波形等大字段。"""
    ds = read_dataset(path)
    for keyword in _BULK_KEYWORDS:
        if keyword in ds:
            del ds[keyword]
    return ds.to_json_dict()


def _multipart_payloads(content_type: str, body: bytes) -> list[bytes]:
    """从 multipart/related 请求体中拆出各实例原始字节。

    标准库 email 解析器要求完整 MIME 头部，所以用请求的 Content-Type
    拼一个最小的信封再解析，避免手写 boundary 解析。
    """
    message = BytesParser(policy=policy.default).parsebytes(
        b"Content-Type: "
        + content_type.encode("latin-1")
        + b"\r\nMIME-Version: 1.0\r\n\r\n"
        + body
    )
    payloads: list[bytes] = []
    for part in message.iter_parts():
        payload = part.get_payload(decode=True)
        if payload:
            payloads.append(payload)
    return payloads


def _stow_payloads(request: Request, body: bytes) -> list[bytes]:
    """按 Content-Type 提取 STOW-RS 待入库数据。

    支持 multipart/related（一个请求多个实例）和单个 application/dicom；
    其余类型返回 415。
    """
    content_type = request.headers.get("content-type", "")
    if "multipart/related" in content_type:
        payloads = _multipart_payloads(content_type, body)
    elif "application/dicom" in content_type:
        payloads = [body]
    else:
        raise HTTPException(
            status_code=415,
            detail="expected multipart/related or application/dicom",
        )
    if not payloads:
        raise HTTPException(status_code=400, detail="no instances in request body")
    return payloads


def _dataset_from_payload(payload: bytes) -> Dataset:
    """从原始字节解析 Dataset；缺失文件元信息时按显式 VR 小端补全。

    有些客户端只传数据集合而不带 128 字节 preamble/file_meta，
    这里补上 SOP Class/Instance 与传输语法，保证能落盘复用。
    """
    ds = dcmread(BytesIO(payload), force=True)
    if not ds.file_meta:
        ds.file_meta = FileMetaDataset()
        ds.file_meta.MediaStorageSOPClassUID = ds.get("SOPClassUID", "")
        ds.file_meta.MediaStorageSOPInstanceUID = ds.get("SOPInstanceUID", "")
        ds.file_meta.TransferSyntaxUID = ExplicitVRLittleEndian
    return ds


def _store_payloads(
    request: Request,
    store: InstanceStore,
    payloads: list[bytes],
    study_uid: str | None,
) -> Response:
    """STOW-RS 入库：逐个实例保存并汇总成功/失败结果。

    响应遵循 DICOMweb：
    - 全部成功返回 200，部分成功返回 202，全部失败返回 409；
    - ``00081199`` ReferencedSOPSequence 列出成功实例；
    - ``00081198`` FailedSOPSequence 列出失败实例及 ``00081197`` 失败原因；
    - ``00081190`` RetrieveURL 给出可回读该 study 的地址。
    """
    succeeded: list[tuple[str, str]] = []
    failed: list[dict[str, Any]] = []
    retrieve_study: str | None = None

    for payload in payloads:
        dataset: Dataset | None = None
        try:
            dataset = _dataset_from_payload(payload)
            instance_study = str(dataset.StudyInstanceUID)
            # URL 指定了 study 时，不允许混入其他 study 的实例。
            if study_uid and instance_study != study_uid:
                raise ValueError("StudyInstanceUID does not match the request path")
            store.save(dataset)
            succeeded.append((str(dataset.SOPClassUID), str(dataset.SOPInstanceUID)))
            # 只记录第一个成功实例的 study，用于构造 RetrieveURL。
            retrieve_study = retrieve_study or instance_study
        except Exception:
            logger.exception("STOW-RS failed to store an instance")
            # 失败项：00081197 FailureReason（0x0110 表示处理失败）；
            # 若已解析出标识，再补 00081150/00081155 帮助客户端定位。
            item: dict[str, Any] = {"00081197": {"vr": "US", "Value": [0x0110]}}
            if dataset is not None:
                sop_class = str(dataset.get("SOPClassUID") or "")
                sop_uid = str(dataset.get("SOPInstanceUID") or "")
                if sop_class:
                    item["00081150"] = {"vr": "UI", "Value": [sop_class]}
                if sop_uid:
                    item["00081155"] = {"vr": "UI", "Value": [sop_uid]}
            failed.append(item)

    result: dict[str, Any] = {}
    if succeeded:
        # 00081199 ReferencedSOPSequence：成功写入的实例列表。
        result["00081199"] = {
            "vr": "SQ",
            "Value": [
                {
                    "00081150": {"vr": "UI", "Value": [sop_class]},
                    "00081155": {"vr": "UI", "Value": [sop_uid]},
                }
                for sop_class, sop_uid in succeeded
            ],
        }
    if failed:
        # 00081198 FailedSOPSequence：失败实例列表。
        result["00081198"] = {"vr": "SQ", "Value": failed}
    if retrieve_study:
        # 00081190 RetrieveURL：本服务的 study 回读地址。
        base = str(request.base_url).rstrip("/")
        result["00081190"] = {
            "vr": "UR",
            "Value": [f"{base}/dicomweb/studies/{retrieve_study}"],
        }

    # 200=全部成功；202=部分成功（需客户端检查 FailedSOPSequence）；
    # 409=全部失败（冲突/无法处理）。
    if succeeded and not failed:
        status = 200
    elif succeeded:
        status = 202
    else:
        status = 409
    return Response(
        content=_json_bytes(result),
        status_code=status,
        media_type="application/dicom+json",
    )


def build_router(store: InstanceStore) -> APIRouter:
    """构造 /dicomweb 路由：QIDO-RS、WADO-RS、STOW-RS 三类服务。"""
    router = APIRouter(prefix="/dicomweb")

    # ---- QIDO-RS：按研究/序列/实例层级检索 ----
    @router.get("/studies")
    def qido_studies(request: Request) -> Response:
        return _qido(store, request, "STUDY", {})

    @router.get("/series")
    def qido_series(request: Request) -> Response:
        return _qido(store, request, "SERIES", {})

    @router.get("/instances")
    def qido_instances(request: Request) -> Response:
        return _qido(store, request, "IMAGE", {})

    @router.get("/studies/{study_uid}/series")
    def qido_study_series(study_uid: str, request: Request) -> Response:
        return _qido(store, request, "SERIES", {"study_uid": study_uid})

    @router.get("/studies/{study_uid}/instances")
    def qido_study_instances(study_uid: str, request: Request) -> Response:
        return _qido(store, request, "IMAGE", {"study_uid": study_uid})

    @router.get("/studies/{study_uid}/series/{series_uid}/instances")
    def qido_series_instances(study_uid: str, series_uid: str, request: Request) -> Response:
        return _qido(
            store,
            request,
            "IMAGE",
            {"study_uid": study_uid, "series_uid": series_uid},
        )

    # ---- WADO-RS metadata：返回 DICOM JSON（不含像素数据）----
    @router.get("/studies/{study_uid}/metadata")
    def study_metadata(study_uid: str) -> Response:
        records = [row for row in store.all_instances() if row["study_uid"] == study_uid]
        if not records:
            raise HTTPException(status_code=404, detail="study not found")
        results = [_metadata(path) for path in _existing_paths(records)]
        return Response(content=_json_bytes(results), media_type="application/dicom+json")

    @router.get("/studies/{study_uid}/series/{series_uid}/metadata")
    def series_metadata(study_uid: str, series_uid: str) -> Response:
        records = [
            row
            for row in store.all_instances()
            if row["study_uid"] == study_uid and row["series_uid"] == series_uid
        ]
        if not records:
            raise HTTPException(status_code=404, detail="series not found")
        results = [_metadata(path) for path in _existing_paths(records)]
        return Response(content=_json_bytes(results), media_type="application/dicom+json")

    @router.get("/studies/{study_uid}/series/{series_uid}/instances/{sop_uid}/metadata")
    def instance_metadata(study_uid: str, series_uid: str, sop_uid: str) -> Response:
        record = _instance_path(store, sop_uid)
        if record["study_uid"] != study_uid or record["series_uid"] != series_uid:
            raise HTTPException(status_code=404, detail="instance not found")
        return Response(
            content=_json_bytes([_metadata(Path(record["file_path"]))]),
            media_type="application/dicom+json",
        )

    # ---- WADO-RS 实例下载：默认 multipart/related ----
    @router.get("/studies/{study_uid}/series/{series_uid}/instances/{sop_uid}")
    def retrieve_instance(
        study_uid: str, series_uid: str, sop_uid: str, request: Request
    ) -> Response:
        record = _instance_path(store, sop_uid)
        if record["study_uid"] != study_uid or record["series_uid"] != series_uid:
            raise HTTPException(status_code=404, detail="instance not found")

        # Accept 显式只要 application/dicom（且未要求 multipart）时返回单文件；
        # 其余情况按标准包成 multipart/related。
        accept = request.headers.get("accept", "")
        path = Path(record["file_path"])
        if "application/dicom" in accept and "multipart" not in accept:
            return Response(content=Path(os_path(path)).read_bytes(), media_type="application/dicom")
        return _multipart([path])

    @router.get("/studies/{study_uid}/series/{series_uid}")
    def retrieve_series(study_uid: str, series_uid: str) -> Response:
        records = [
            row
            for row in store.all_instances()
            if row["study_uid"] == study_uid and row["series_uid"] == series_uid
        ]
        paths = _existing_paths(records)
        if not paths:
            raise HTTPException(status_code=404, detail="series not found")
        return _multipart(paths)

    @router.get("/studies/{study_uid}")
    def retrieve_study(study_uid: str) -> Response:
        records = [row for row in store.all_instances() if row["study_uid"] == study_uid]
        paths = _existing_paths(records)
        if not paths:
            raise HTTPException(status_code=404, detail="study not found")
        return _multipart(paths)

    # ---- STOW-RS：接收并入库实例 ----
    @router.post("/studies")
    async def stow_study(request: Request) -> Response:
        body = await request.body()
        return _store_payloads(request, store, _stow_payloads(request, body), None)

    @router.post("/studies/{study_uid}")
    async def stow_study_instances(study_uid: str, request: Request) -> Response:
        body = await request.body()
        return _store_payloads(request, store, _stow_payloads(request, body), study_uid)

    @router.get(
        "/studies/{study_uid}/series/{series_uid}/instances/{sop_uid}/frames/{frame}"
    )
    def retrieve_frame(
        study_uid: str,
        series_uid: str,
        sop_uid: str,
        frame: int,
        request: Request,
    ) -> Response:
        record = _instance_path(store, sop_uid)
        if record["study_uid"] != study_uid or record["series_uid"] != series_uid:
            raise HTTPException(status_code=404, detail="instance not found")

        dataset = read_dataset(Path(record["file_path"]))
        # URL 中帧号从 1 开始（DICOMweb 约定），而 to_pil_image 用 0 基索引。
        if frame < 1 or frame > frame_count(dataset):
            raise HTTPException(status_code=404, detail="frame out of range")
        try:
            image = to_pil_image(dataset, frame=frame - 1)
        except ValueError as exc:
            # 无像素数据或解码失败时返回 415（不支持的媒体类型）。
            raise HTTPException(status_code=415, detail=str(exc)) from exc

        # Accept 含 image/png 时返回无损 PNG；其余情况默认 JPEG（体积更小）。
        if "image/png" in request.headers.get("accept", ""):
            image_format, media_type = "PNG", "image/png"
        else:
            image_format, media_type = "JPEG", "image/jpeg"

        buffer = BytesIO()
        image.save(buffer, format=image_format)
        return Response(content=buffer.getvalue(), media_type=media_type)

    return router
