"""DIMSE SCP：接收 C-STORE，并提供 C-FIND / C-MOVE / C-GET 查询检索服务。

本模块只处理 DICOM 协议层：把收到的实例写入本地存储，并用索引库回答
查询/检索请求；具体的匹配规则见 ``query`` 模块。
"""

from __future__ import annotations

import logging
from pathlib import Path
from typing import Any, Iterator

from pynetdicom import (
    AE,
    AllStoragePresentationContexts,
    QueryRetrievePresentationContexts,
    evt,
)
from pynetdicom.presentation import build_context
from pynetdicom.sop_class import (
    ModalityWorklistInformationFind,
    Verification,
)

from . import query, worklist
from .config import Settings
from .dicomio import os_path, read_dataset
from .storage import InstanceStore
from .worklist import WorklistStore

logger = logging.getLogger(__name__)

# DIMSE 通用状态码（见 DICOM PS3.7 Annex C）。
SUCCESS = 0x0000
# 匹配/检索过程中的中间响应，后面还会继续返回数据集。
PENDING = 0xFF00
# C-FIND 的 Identifier 不合法（如 QueryRetrieveLevel 缺失或未知）。
INVALID_IDENTIFIER = 0xA900
# 操作无法完成（如写盘失败）。
FAILURE = 0xC000


class StoreSCP:
    """DICOM SCP 服务端：持有 AE 配置，并通过事件回调处理各类 DIMSE 请求。"""

    def __init__(self, settings: Settings, store: InstanceStore) -> None:
        self._settings = settings
        self._store = store
        # 工作列表库与影像索引分开，登记和 MWL 查询共用同一份数据。
        self._worklist = WorklistStore(settings.worklist_db_path)
        # start() 之前为 None，stop() 依赖它判断是否已启动。
        self._server: Any = None

    def _handle_store(self, event: Any) -> int:
        """处理 C-STORE：把对端推送的实例写入本地存储。"""
        ds = event.dataset
        # pynetdicom 把 File Meta 单独放在 event 上，需挂回数据集才能完整落盘。
        ds.file_meta = event.file_meta
        try:
            path = self._store.save(ds)
        except Exception:
            logger.exception("failed to store SOP instance %s", ds.get("SOPInstanceUID"))
            # 返回失败状态，对端会把该子操作计入 NumberOfFailedSuboperations。
            return FAILURE
        logger.info("stored %s -> %s", ds.SOPInstanceUID, path)
        return SUCCESS

    def _handle_echo(self, event: Any) -> int:
        """处理 C-ECHO（连通性验证），只需返回成功状态。"""
        return SUCCESS

    def _handle_find(self, event: Any) -> Iterator[tuple[int, Any]]:
        """处理 C-FIND：按层级逐条 yield 匹配结果。

        同一个事件既用于查询/检索（带 QueryRetrieveLevel），也用于
        模态工作列表（无 QueryRetrieveLevel），因此先按表示上下文区分。
        每 yield 一个匹配项，pynetdicom 就向对端发送一条 PENDING 响应；
        循环结束后框架会自动补发 SUCCESS 作为最终状态。
        """
        context = getattr(event, "context", None)
        abstract_syntax = getattr(context, "abstract_syntax", None)
        if abstract_syntax == ModalityWorklistInformationFind:
            yield from self._handle_worklist_find(event)
            return

        identifier = event.identifier
        level = str(identifier.get("QueryRetrieveLevel") or "").strip().upper()
        # QueryRetrieveLevel 必须显式给出且为已知层级，否则返回非法标识符状态。
        if level not in query.LEVELS:
            logger.error("C-FIND with invalid QueryRetrieveLevel %r", level)
            yield INVALID_IDENTIFIER, None
            return

        matches = 0
        for result in query.find(self._store.all_instances(), identifier, level):
            matches += 1
            yield PENDING, result
        logger.info("C-FIND %s returned %d match(es)", level, matches)

    def _handle_worklist_find(self, event: Any) -> Iterator[tuple[int, Any]]:
        """处理 MWL C-FIND：按查询条件返回本机登记的工作项。"""
        try:
            rows = self._worklist.match(event.identifier)
        except Exception:
            logger.exception("MWL C-FIND failed to match identifier")
            yield FAILURE, None
            return

        for row in rows:
            yield PENDING, worklist.to_dataset(row)
        logger.info("MWL C-FIND returned %d item(s)", len(rows))

    def _handle_move(self, event: Any) -> Iterator[Any]:
        """处理 C-MOVE：由 SCP 主动与目标 AE 建立子关联并推送匹配实例。

        yield 顺序遵循 pynetdicom 约定：
        1. (host, port[, {"contexts": [...]}]) —— 目标地址，None 表示目标未知；
        2. 整数 —— 预计发送的子操作数量；
        3. (PENDING, dataset) —— 逐个待发送的实例；
        4. (SUCCESS, None) —— 全部发送完毕。
        """
        identifier = event.identifier
        destination_name = (event.move_destination or "").strip().upper()
        destination = self._settings.destinations.get(destination_name)
        if destination is None:
            logger.error("C-MOVE to unknown destination %r", destination_name)
            # 首个 yield 为 (地址, 端口)，返回 None 表示目标 AE 未知。
            yield None, None
            return

        rows = query.select_instances(self._store.all_instances(), identifier)
        paths = [Path(row["file_path"]) for row in rows if row.get("file_path")]
        paths = [path for path in paths if Path(os_path(path)).is_file()]
        sop_classes = sorted({str(row["sop_class_uid"]) for row in rows if row["sop_class_uid"]})
        # 有可发送文件却缺少 SOP Class UID 时，无法为子关联协商表示上下文。
        if paths and not sop_classes:
            logger.error("C-MOVE matched instances without a SOP Class UID")
            yield None, None
            return

        # 按匹配到的 SOP Class 为子关联准备表示上下文。
        contexts = [build_context(uid) for uid in sop_classes]
        yield destination.host, destination.port, {"contexts": contexts}
        yield len(paths)

        for path in paths:
            try:
                dataset = read_dataset(path)
            except Exception:
                logger.exception("C-MOVE could not read %s", path)
                continue
            yield PENDING, dataset

        logger.info(
            "C-MOVE sent %d instance(s) to %s (%s:%d)",
            len(paths),
            destination_name,
            destination.host,
            destination.port,
        )
        yield SUCCESS, None

    def _handle_get(self, event: Any) -> Iterator[Any]:
        """处理 C-GET：对端在本关联上以 C-STORE 子操作回传实例。

        与 C-MOVE 不同，C-GET 不需要目标地址，直接把本地能提供的实例
        作为数据集 yield 回去即可。
        """
        identifier = event.identifier
        rows = query.select_instances(self._store.all_instances(), identifier)
        paths = [Path(row["file_path"]) for row in rows if row.get("file_path")]
        paths = [path for path in paths if Path(os_path(path)).is_file()]

        # 首个 yield 必须是预期的 C-STORE 子操作数量，对端据此初始化计数。
        yield len(paths)
        for path in paths:
            try:
                # 每 yield 一个数据集，对端就发起一次 C-STORE 子操作。
                yield PENDING, read_dataset(path)
            except Exception:
                # 读取失败则跳过该实例，实际子操作数会少于前面声明的数量。
                logger.exception("C-GET could not read %s", path)

        logger.info("C-GET sent %d instance(s)", len(paths))

    def start(self) -> Any:
        """配置 AE 并启动 DICOM 监听（非阻塞），返回 server 对象。"""
        self._settings.ensure_dirs()
        # 工作列表表结构可能在旧数据目录中不存在，启动时补齐。
        self._worklist.init_db()
        ae = AE(ae_title=self._settings.ae_title)
        # 查询/检索（C-FIND / C-MOVE / C-GET）所需的表示上下文。
        ae.supported_contexts = QueryRetrievePresentationContexts
        # 模态工作列表：对端用 MWL C-FIND 拉取本机登记信息。
        ae.add_supported_context(ModalityWorklistInformationFind)
        # 显式声明 SCU/SCP 双角色：C-GET 的子操作要在同一条关联上反向回传
        # 实例，此时我们作为 SCU 发送 C-STORE，对端作为 SCP 接收。
        for context in AllStoragePresentationContexts:
            ae.add_supported_context(
                context.abstract_syntax, scu_role=True, scp_role=True
            )
        # C-ECHO 用于连通性验证。
        ae.add_supported_context(Verification)

        # block=False 让监听在后台线程运行，便于与 Web 服务共用进程。
        self._server = ae.start_server(
            (self._settings.bind_address, self._settings.dicom_port),
            block=False,
            evt_handlers=[
                (evt.EVT_C_STORE, self._handle_store),
                (evt.EVT_C_ECHO, self._handle_echo),
                (evt.EVT_C_FIND, self._handle_find),
                (evt.EVT_C_MOVE, self._handle_move),
                (evt.EVT_C_GET, self._handle_get),
            ],
        )
        logger.info(
            "DICOM SCP listening on %s:%d (AE title %r)",
            self._settings.bind_address,
            self._settings.dicom_port,
            self._settings.ae_title,
        )
        return self._server

    def serve_forever(self) -> None:
        """前台运行直到中断，退出时确保关闭 server 释放端口。"""
        server = self.start()
        try:
            server.serve_forever()
        finally:
            self.stop()

    @property
    def running(self) -> bool:
        """监听是否已启动且尚未关闭。"""
        return self._server is not None

    def restart(self) -> None:
        """按当前配置重启监听；AE Title 或端口变更后由 Web 配置接口调用。"""
        self.stop()
        self.start()

    def stop(self) -> None:
        """关闭监听并清空引用，使 stop() 可安全重复调用。"""
        if self._server is not None:
            self._server.shutdown()
            self._server.server_close()
            self._server = None
