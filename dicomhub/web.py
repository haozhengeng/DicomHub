"""FastAPI 应用：通过 HTTP 对外提供已接收的检查（study）数据。"""

from __future__ import annotations

import os
import tempfile
import zipfile
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Optional

from fastapi import FastAPI, HTTPException
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
from starlette.background import BackgroundTask

from . import __version__, appconfig
from .config import Settings
from .dicomio import os_path
from .dicomweb import build_router
from .editing import build_router as build_editing_router
from .jobs import RetrieveManager
from .jobs import build_router as build_retrieve_router
from .logs import build_router as build_logs_router
from .pixels import build_router as build_pixels_router
from .remote import build_router as build_remote_router
from .scp import StoreSCP
from .storage import InstanceStore
from .system import build_router as build_system_router
from .worklist import WorklistStore
from .worklist import build_router as build_worklist_router


def create_app(
    settings: Optional[Settings] = None,
    store: Optional[InstanceStore] = None,
    scp: Optional[StoreSCP] = None,
) -> FastAPI:
    """装配应用：配置、存储、DICOMweb 路由、检索任务管理器和原生 REST 接口。

    ``settings``/``store`` 可注入，便于测试时复用临时目录或已有索引；
    ``scp`` 为 all 模式下的 DICOM 监听，交给系统设置接口做热重启。
    """
    if settings is None:
        settings = Settings.from_env()
        # 前端保存过的配置优先于环境变量；文件不存在时保持默认值。
        appconfig.load(settings)
    if store is None:
        store = InstanceStore(
            settings.storage_dir,
            settings.db_path,
            settings.deid_replacement,
            settings.transcode_target,
        )
    store.init_db()

    manager = RetrieveManager(store, settings)

    @asynccontextmanager
    async def lifespan(_: FastAPI):
        # 应用退出时关闭 C-GET 的线程池，避免残留工作线程阻止进程结束。
        yield
        manager.shutdown()

    app = FastAPI(title="DicomHub", version=__version__, lifespan=lifespan)
    app.state.settings = settings
    app.state.store = store
    # DICOMweb 标准接口（QIDO/WADO/STOW）。
    app.include_router(build_router(store))

    app.state.retrieve_manager = manager
    # C-GET/C-MOVE 检索任务接口（提交/查询/取消）。
    app.include_router(build_retrieve_router(manager))

    # 远端查询接口（C-FIND SCU），供前端在推送前先浏览对端数据。
    # 远端查询、连通性检测与本地实例 C-STORE 发送。
    app.include_router(build_remote_router(settings, store))

    # 原始像素接口，供前端 Cornerstone3D 做窗宽窗位/缩放/平移。
    app.include_router(build_pixels_router(store))

    # 标签编辑与批量处理（转图、转码、匿名化、原始像素转 DICOM）。
    app.include_router(build_editing_router(store))

    # 系统设置：本机 AE / DICOM 端口 / 远程 PACS 目标。
    app.include_router(build_system_router(settings, scp))

    # 工作列表：检查登记 CRUD、MWL 查询对端；与 SCP 共用同一份 SQLite。
    worklist_store = WorklistStore(settings.worklist_db_path)
    worklist_store.init_db()
    app.include_router(build_worklist_router(settings, worklist_store))

    # 日志集中查看：按日读取 data/logs 下的应用与通信日志。
    app.include_router(build_logs_router(settings))

    @app.get("/api/health")
    def health() -> dict:
        """健康检查：返回版本、AE 标题、端口与已配置的远程目的地。"""
        return {
            "status": "ok",
            "version": __version__,
            "ae_title": settings.ae_title,
            "dicom_port": settings.dicom_port,
            "retrieve_workers": settings.retrieve_workers,
            "destinations": sorted(settings.destinations),
            # C-MOVE 推送目标 AE（远端需要登记该 AE 的地址与端口）。
            "move_destination": settings.move_ae,
            # 当前入库转码目标；未配置时为 off（默认不转码）。
            "transcode": settings.transcode or "off",
        }

    @app.get("/api/stats")
    def stats() -> dict:
        """索引统计：患者/研究/序列/实例数量等。"""
        return store.stats()

    @app.get("/api/studies")
    def list_studies() -> list[dict]:
        """列出所有研究。"""
        return store.studies()

    @app.get("/api/studies/{study_uid}/series")
    def list_series(study_uid: str) -> list[dict]:
        """列出指定研究下的序列。"""
        return store.series(study_uid)

    @app.get("/api/studies/{study_uid}/instances")
    def list_instances(study_uid: str, series_uid: Optional[str] = None) -> list[dict]:
        """列出研究下的实例；给出 series_uid 时进一步限定到序列。"""
        return store.instances(study_uid, series_uid)

    @app.get("/api/instances/{sop_instance_uid}/file")
    def instance_file(sop_instance_uid: str) -> FileResponse:
        """下载单个实例的原始 DICOM 文件。"""
        record = store.get_instance(sop_instance_uid)
        if record is None:
            raise HTTPException(status_code=404, detail="instance not found")
        path = Path(record["file_path"])
        if not Path(os_path(path)).is_file():
            raise HTTPException(status_code=404, detail="file missing on disk")
        return FileResponse(
            os_path(path),
            media_type="application/dicom",
            filename=f"{sop_instance_uid}.dcm",
        )

    @app.get("/api/studies/{study_uid}/series/{series_uid}/download")
    def download_series(study_uid: str, series_uid: str) -> FileResponse:
        """把整个序列的原始 DICOM 文件打包成 ZIP 下载。"""
        rows = store.instances(study_uid, series_uid)
        paths = [
            Path(row["file_path"])
            for row in rows
            if row.get("file_path") and Path(os_path(row["file_path"])).is_file()
        ]
        if not paths:
            raise HTTPException(status_code=404, detail="series not found")

        # 先写临时文件再交给 FileResponse，避免大序列占用内存；
        # 响应结束后由后台任务删除临时文件。
        fd, temp_name = tempfile.mkstemp(suffix=".zip")
        os.close(fd)
        try:
            with zipfile.ZipFile(temp_name, "w", compression=zipfile.ZIP_STORED) as archive:
                for index, path in enumerate(paths, start=1):
                    archive.write(os_path(path), arcname=f"{index:04d}-{path.name}")
        except Exception:
            os.unlink(temp_name)
            raise

        return FileResponse(
            temp_name,
            media_type="application/zip",
            filename=f"{series_uid}.zip",
            background=BackgroundTask(os.remove, temp_name),
        )

    # 前端静态页面随包分发（dicomhub/frontend），安装后无需额外拷贝；
    # 必须在全部 API/DICOMweb 路由之后挂载，否则根路径的 StaticFiles 会抢先匹配 /api、/dicomweb 等前缀。
    frontend_dir = Path(__file__).resolve().parent / "frontend"
    if frontend_dir.is_dir():
        app.mount("/", StaticFiles(directory=frontend_dir, html=True), name="frontend")

    return app
