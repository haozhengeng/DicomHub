"""系统设置接口：查看和修改本机 AE、端口与远程 PACS 目标。"""

from __future__ import annotations

import logging
from typing import Any, Optional

from fastapi import APIRouter, HTTPException

from . import appconfig
from .config import Settings
from .scp import StoreSCP

logger = logging.getLogger(__name__)


def build_router(settings: Settings, scp: Optional[StoreSCP] = None) -> APIRouter:
    """构造系统设置接口：GET/PUT /api/system/config。

    ``scp`` 仅在 all 模式传入；修改本机 AE/端口后可以原地重启监听。
    """
    router = APIRouter(prefix="/api/system", tags=["system"])

    def _response(restart_required: bool = False) -> dict[str, Any]:
        running = bool(scp is not None and scp.running)
        return {
            **appconfig.snapshot(settings),
            "scp_running": running,
            "restart_required": restart_required,
        }

    @router.get("/config")
    def get_config() -> dict[str, Any]:
        """返回当前生效的配置。"""
        return _response()

    @router.put("/config")
    def update_config(payload: dict[str, Any]) -> dict[str, Any]:
        """保存配置：远程目标立即生效；AE/端口变更时重启监听。"""
        old_ae = settings.ae_title
        old_port = settings.dicom_port
        old_destinations = dict(settings.destinations)

        try:
            appconfig.apply(settings, payload)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

        local_changed = (
            settings.ae_title != old_ae or settings.dicom_port != old_port
        )
        restarted = False
        if local_changed and scp is not None and scp.running:
            try:
                scp.restart()
                restarted = True
            except Exception as exc:  # 端口被占用等：恢复旧配置并尝试恢复旧监听
                settings.ae_title = old_ae
                settings.dicom_port = old_port
                settings.destinations = old_destinations
                try:
                    scp.start()
                except Exception:
                    logger.exception(
                        "failed to restore DICOM SCP on %s:%d",
                        old_ae,
                        old_port,
                    )
                logger.exception("failed to restart DICOM SCP")
                raise HTTPException(
                    status_code=400, detail=f"应用新配置失败：{exc}"
                ) from exc

        try:
            appconfig.save(settings)
        except OSError as exc:
            raise HTTPException(
                status_code=500, detail=f"配置已生效但写入文件失败：{exc}"
            ) from exc

        # web 模式下没有运行中的监听，保存后需重启进程才会生效。
        restart_required = local_changed and not restarted
        return _response(restart_required=restart_required)

    return router
