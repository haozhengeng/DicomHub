"""命令行入口：运行 DICOM SCP、Web API，或两者同时运行。"""

from __future__ import annotations

import argparse
import threading
import time
import urllib.error
import urllib.request
import webbrowser

import uvicorn
from pydicom.dataset import Dataset

from . import __version__, appconfig, query
from .config import Settings
from .jobs import TERMINAL_STATES, RetrieveManager
from .logs import setup_logging
from .scp import StoreSCP
from .scu import send
from .storage import InstanceStore
from .web import create_app


def _print_endpoints(settings: Settings, with_scp: bool = True) -> None:
    """打印访问入口，方便在三个平台上直接复制到浏览器。"""
    print(f"Web 界面：http://127.0.0.1:{settings.web_port}/")
    if with_scp:
        print(
            f"DICOM SCP：{settings.bind_address}:{settings.dicom_port} "
            f"(AE Title {settings.ae_title})"
        )


def _open_browser_when_ready(settings: Settings) -> None:
    """等待 HTTP 服务就绪后在默认浏览器打开页面；失败不影响服务运行。"""
    url = f"http://127.0.0.1:{settings.web_port}/"

    def worker() -> None:
        deadline = time.time() + 10
        while time.time() < deadline:
            try:
                # 健康检查可达说明路由已注册，此时打开页面不会出现连接失败。
                with urllib.request.urlopen(f"{url}api/health", timeout=0.5):
                    break
            except (OSError, urllib.error.URLError):
                time.sleep(0.2)
        try:
            webbrowser.open(url)
        except Exception:
            # 无图形环境（如 Linux 服务器）时静默忽略，服务继续运行。
            pass

    threading.Thread(target=worker, daemon=True).start()


def _serve_scp(settings: Settings, store: InstanceStore) -> None:
    """前台运行 DICOM SCP，处理 C-STORE/C-FIND/C-MOVE/C-GET。"""
    try:
        StoreSCP(settings, store).serve_forever()
    except OSError as exc:
        raise SystemExit(
            f"DICOM SCP 启动失败（{settings.bind_address}:{settings.dicom_port}）：{exc}"
        ) from exc


def _run_get(args: argparse.Namespace, settings: Settings, store: InstanceStore) -> None:
    """以 C-GET 从远程 AE 拉取数据：提交任务后轮询直到终态。

    C-GET 在接收端（本进程）异步落盘，因此 CLI 需要等待任务结束；
    成功输出统计，失败以退出码 1 结束。
    """
    manager = RetrieveManager(store, settings)
    try:
        try:
            job = manager.submit(
                args.source,
                args.level,
                {
                    "PatientID": args.patient_id or "",
                    "StudyInstanceUID": args.study_uid or "",
                    "SeriesInstanceUID": args.series_uid or "",
                    "SOPInstanceUID": args.sop_uid or "",
                },
            )
        except ValueError as exc:
            # 参数/目的地不合法：直接带消息退出。
            raise SystemExit(str(exc)) from exc

        # 轮询任务状态，间隔 0.2s，直到进入 completed/failed/canceled。
        while True:
            current = manager.get_job(job.id)
            if current is None:
                raise SystemExit(f"job {job.id} disappeared")
            if current.status in TERMINAL_STATES:
                break
            time.sleep(0.2)

        print(
            f"status=0x{(current.status_code or 0):04X} "
            f"completed={current.completed} failed={current.failed} "
            f"warning={current.warning} received={current.received}"
        )
        # 只要没有真正完成（含失败/取消）就以退出码 1 表示失败。
        if current.status != "completed":
            raise SystemExit(1)
    finally:
        manager.shutdown()


def _send_target(
    args: argparse.Namespace, settings: Settings
) -> tuple[str, int, str]:
    """解析发送目标：优先用 --host/--port，否则查 DICOMHUB_DESTINATIONS。

    返回 ``(主机, 端口, 目标 AE Title)``；缺少必要参数时直接退出。
    """
    if args.host:
        if args.port is None:
            raise SystemExit("--host 需要同时指定 --port")
        return args.host, args.port, (args.called_ae or "ANY-SCP").upper()[:16]

    if not args.source:
        raise SystemExit("请用 --source 指定已配置的目的地，或提供 --host 与 --port")
    name = args.source.strip().upper()
    destination = settings.destinations.get(name)
    if destination is None:
        raise SystemExit(f"unknown source {args.source!r}")
    return destination.host, destination.port, (args.called_ae or name).upper()[:16]


def _send_paths(args: argparse.Namespace, store: InstanceStore) -> list[str]:
    """收集待发送文件：显式 --file 优先，否则按 UID 从本地索引里挑选。"""
    if args.file:
        return list(args.file)

    if not (args.study_uid or args.series_uid or args.sop_uid):
        raise SystemExit(
            "请用 --study-uid/--series-uid/--sop-uid 选择本地实例，或用 --file 指定 DICOM 文件"
        )

    # 复用查询匹配规则：空值表示不限，非空值按精确值匹配。
    identifier = Dataset()
    identifier.QueryRetrieveLevel = "IMAGE"
    for keyword, value in (
        ("StudyInstanceUID", args.study_uid),
        ("SeriesInstanceUID", args.series_uid),
        ("SOPInstanceUID", args.sop_uid),
    ):
        if value:
            setattr(identifier, keyword, value)

    rows = query.select_instances(store.all_instances(), identifier)
    paths = [str(row["file_path"]) for row in rows if row.get("file_path")]
    if not paths:
        raise SystemExit("没有匹配的本地实例")
    return paths


def _run_send(args: argparse.Namespace, settings: Settings, store: InstanceStore) -> None:
    """把本地实例或指定 .dcm 文件推送到目标 AE，并逐个打印状态。

    任一实例失败时以退出码 1 结束，便于脚本判断整体结果。
    """
    host, port, called_ae = _send_target(args, settings)
    paths = _send_paths(args, store)

    try:
        result = send(
            host,
            port,
            called_ae,
            paths,
            calling_aet=args.calling_ae or settings.ae_title,
        )
    except (OSError, RuntimeError, ValueError) as exc:
        raise SystemExit(f"发送失败：{exc}") from exc

    for item in result.items:
        print(
            f"{item.outcome:7s} {item.sop_instance_uid} "
            f"status=0x{(item.status or 0):04X}"
        )
    print(
        f"sent={result.sent} warning={result.warning} failed={result.failed}"
    )
    if result.failed:
        raise SystemExit(1)


def main(argv: list[str] | None = None) -> None:
    """解析命令行并分派子命令。

    - ``all``（默认）：同时运行 DICOM SCP 与 Web；
    - ``scp``：仅运行 DICOM SCP；
    - ``web``：仅运行 HTTP API；
    - ``get``：提交 C-GET 任务并等待结果；
    - ``send``：以 C-STORE 把本地实例推送到远端 AE。

    退出码约定：正常结束为 0；参数错误、检索未完成或发送失败时非 0（``SystemExit``）。
    """
    parser = argparse.ArgumentParser(prog="dicomhub")
    parser.add_argument(
        "command",
        nargs="?",
        default="all",
        choices=["scp", "web", "all", "get", "send"],
        help=(
            "scp: DICOM SCP only (C-STORE/C-FIND/C-MOVE/C-GET), web: API only, "
            "all: both (default), get: pull from a remote AE with C-GET, "
            "send: push local instances to a remote AE with C-STORE. Remote AEs "
            "come from DICOMHUB_DESTINATIONS='AET=host:port,...'"
        ),
    )
    parser.add_argument(
        "--open",
        action="store_true",
        help="服务就绪后用默认浏览器打开 Web 页面（all/web 模式）",
    )
    parser.add_argument("--log-level", default="INFO")
    parser.add_argument("--version", action="version", version=f"dicomhub {__version__}")
    parser.add_argument("--source", help="remote AE name for get/send (from DICOMHUB_DESTINATIONS)")
    parser.add_argument(
        "--level",
        default="STUDY",
        choices=["PATIENT", "STUDY", "SERIES", "IMAGE"],
        help="query/retrieve level for get",
    )
    # get 的查询过滤条件；未提供的项在任务中以空串表示“不限”。
    parser.add_argument("--patient-id")
    parser.add_argument("--study-uid")
    parser.add_argument("--series-uid")
    parser.add_argument("--sop-uid")
    # send 的目标与选择条件；--host/--port 与 --source 二选一。
    parser.add_argument("--host", help="send 目标主机（与 --port 一起使用）")
    parser.add_argument("--port", type=int, help="send 目标端口")
    parser.add_argument("--called-ae", help="send 目标 AE Title；默认取 --source")
    parser.add_argument("--calling-ae", help="send 本机 AE Title；默认取 DICOMHUB_AE_TITLE")
    parser.add_argument(
        "--file",
        action="append",
        help="send 要发送的 .dcm 文件路径，可重复指定",
    )
    args = parser.parse_args(argv)

    settings = Settings.from_env()
    # 前端保存过的配置优先于环境变量，CLI 各子命令使用同一份配置。
    appconfig.load(settings)
    settings.ensure_dirs()
    # 终端输出之外，同时按日写入 data/logs 供网页集中查看。
    setup_logging(settings, args.log_level)
    store = InstanceStore(
        settings.storage_dir,
        settings.db_path,
        settings.deid_replacement,
        settings.transcode_target,
    )
    store.init_db()

    if args.command == "scp":
        # 仅 DICOM 服务，阻塞在 SCP 循环中。
        _serve_scp(settings, store)
        return

    if args.command == "get":
        # 一次性检索任务，完成后退出进程。
        _run_get(args, settings, store)
        return

    if args.command == "send":
        # 一次性 C-STORE 推送，完成后退出进程。
        _run_send(args, settings, store)
        return

    if args.command == "web":
        # 仅 HTTP 服务。
        _print_endpoints(settings, with_scp=False)
        if args.open:
            _open_browser_when_ready(settings)
        uvicorn.run(
            create_app(settings, store), host=settings.web_host, port=settings.web_port
        )
        return

    # all：SCP 在 pynetdicom 自己的后台线程中监听，主线程运行 uvicorn。
    # 把 scp 交给 Web 层，配置页修改 AE Title/端口后可以原地重启监听。
    scp = StoreSCP(settings, store)
    try:
        scp.start()
    except OSError as exc:
        raise SystemExit(
            f"DICOM SCP 启动失败（{settings.bind_address}:{settings.dicom_port}）：{exc}"
        ) from exc
    _print_endpoints(settings)
    if args.open:
        _open_browser_when_ready(settings)
    try:
        uvicorn.run(
            create_app(settings, store, scp=scp),
            host=settings.web_host,
            port=settings.web_port,
        )
    finally:
        scp.stop()


if __name__ == "__main__":
    main()
