# DicomHub 容器镜像：DICOM SCP + Web 服务
FROM python:3.11-slim

# 关闭 .pyc 与输出缓冲，日志能实时进入 docker logs；
# 数据目录固定为 /data，便于在 compose 中声明卷。
ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    DICOMHUB_DATA_DIR=/data

WORKDIR /app

# 只拷打包所需文件；前端已作为 package-data 随包安装。
COPY pyproject.toml README.md ./
COPY dicomhub ./dicomhub

# 构建期需要联网安装依赖；运行期可完全离线。
RUN pip install --no-cache-dir .

# 以非 root 用户运行，降低容器被利用后的影响面。
RUN useradd --create-home --uid 10001 dicomhub \
    && mkdir -p /data \
    && chown -R dicomhub:dicomhub /data

USER dicomhub

# Web 页面/API 与 DICOM SCP 端口。
EXPOSE 8000 11112

# 容器内没有浏览器，不要追加 --open 参数。
ENTRYPOINT ["python", "-m", "dicomhub"]
CMD ["all"]

# 健康检查走 Web 接口；仅以 scp 模式运行时可用 --no-healthcheck 关闭。
HEALTHCHECK --interval=30s --timeout=5s --start-period=15s --retries=3 \
    CMD ["python", "-c", "import sys, urllib.request; sys.exit(0 if urllib.request.urlopen('http://127.0.0.1:8000/api/health', timeout=3).status == 200 else 1)"]
