# DicomHub

DicomHub 是一个面向单机/内网部署的 DICOM 工具集：同时提供 **DIMSE 服务端（SCP）**、**Web API** 和**浏览器端影像查看器**。
接收、查询、取回、推送、登记工作列表都可以在同一个进程里完成，适合做 PACS 联调、影像归档和小型科室工作流验证。

- 后端：Python + [pynetdicom](https://pynetdicom.com/) + [pydicom](https://pydicom.github.io/) + FastAPI
- 前端：原生 ES Module + Cornerstone3D（已本地静态化，离线可用）
- 数据：本地文件 + SQLite，无需额外数据库

---

## 功能特性

| 模块 | 能力 |
| --- | --- |
| DIMSE SCP | C-ECHO、C-STORE、C-FIND、C-MOVE、C-GET，支持 SCU/SCP 双角色（C-GET 回传） |
| 工作列表（MWL） | 本机登记检查、状态流转（预约/到达/检查中/完成/取消）、MWL SCP（供设备 C-FIND）、MWL SCU 查询对端 |
| 影像接收 | 自动入库、按患者/检查/序列/实例建立索引，可选脱敏与入库转码 |
| 影像浏览 | QIDO 检索、缩略浏览、Cornerstone3D 查看器（窗宽窗位/平移/缩放/翻页）、原始 DICOM 下载 |
| 影像发送 | 网页或 CLI 以 C-STORE 把检查/序列推送到目标 PACS |
| 查询取回 | C-GET / C-MOVE 检索任务，支持排队、取消、历史记录 |
| 对端查询 | 推送前先用 C-FIND 浏览远端患者/检查/序列/实例，并可 C-ECHO 检测连通性 |
| DICOMweb | QIDO-RS、WADO-RS、STOW-RS |
| 标签编辑 | 查看/修改实例标签，改后写回本地存储 |
| 批处理 | 批量转码、匿名化、转图、原始像素转 DICOM |
| 系统设置 | 网页修改本机 AE Title、DICOM 端口、远程 PACS 目标，配置持久化到数据目录 |
| 日志 | 终端输出 + 按日文件留存，网页集中查看、按级别/关键字过滤 |

---

## 环境要求

- Python **3.9+**（建议 3.10 及以上）
- 可用的网络端口：DICOM **11112**、Web **8000**（均可在配置中修改，均为非特权端口）
- 首次安装依赖需要联网；之后可离线运行

Windows、Linux、macOS 均适用，代码中已处理 Windows 长路径、跨平台路径分隔符与虚拟环境差异。

---

## 快速开始

### 方式一：一键启动脚本（推荐）

脚本会自动创建 `.venv`、安装依赖并启动服务，首次运行较慢，后续直接启动。

**Windows（PowerShell）**

```powershell
powershell -ExecutionPolicy Bypass -File scripts\start.ps1
```

也可以在命令提示符或资源管理器中双击运行：

```bat
scripts\start.bat
```

**Linux / macOS**

```sh
sh scripts/start.sh
```

启动成功后打开 <http://127.0.0.1:8000/>。传参给脚本即可透传给 DicomHub，例如启动后自动打开浏览器：

```powershell
scripts\start.ps1 all --open      # Windows
sh scripts/start.sh all --open    # Linux / macOS
```

### 方式二：手动安装

```bash
# 1. 创建并激活虚拟环境
python -m venv .venv

# Windows
.venv\Scripts\activate
# Linux / macOS
. .venv/bin/activate

# 2. 安装本项目（含依赖）
pip install -e .

# 3. 启动（默认同时启动 DICOM SCP 与 Web）
python -m dicomhub
# 或使用安装后的命令
dicomhub all --open
```

访问 <http://127.0.0.1:8000/>，Web 界面中包含全部功能入口。

### 方式三：Docker

仓库自带 `Dockerfile`、`.dockerignore` 与 `docker-compose.yml`，镜像内已包含前端静态资源，无需额外挂载文件。

```bash
# 构建并后台启动
docker compose up -d --build

# 查看启动日志（含 Web 与 SCP 地址）
docker compose logs -f dicomhub
```

访问 <http://127.0.0.1:8000/>。默认端口映射：

| 宿主机 | 容器 | 用途 |
| --- | --- | --- |
| `8000` | `8000` | Web 页面与 API |
| `11112` | `11112` | DICOM SCP（C-STORE / C-FIND / C-MOVE / C-GET / MWL） |

不使用 Compose 时：

```bash
docker build -t dicomhub .
docker run -d --name dicomhub \
  -p 8000:8000 -p 11112:11112 \
  -e DICOMHUB_DATA_DIR=/data \
  -v dicomhub-data:/data \
  dicomhub
```

容器约定：

- 数据目录固定为 `/data`（即 `DICOMHUB_DATA_DIR`），请务必挂载卷；否则删除容器后影像、工作列表与设置都会丢失。
- 镜像以 UID `10001` 的非 root 用户运行。若改用宿主机目录挂载（如 `./data:/data`），需先执行 `sudo chown -R 10001:10001 ./data`，否则容器无法写入。
- 其余配置通过 `-e DICOMHUB_*` 注入，与本地部署一致；网页「系统设置」保存的内容仍写入 `/data/settings.json`。
- **C-MOVE 需要远端 PACS 回连本机**，`11112` 必须映射到对端可访问的地址；宿主机位于 NAT 后时，Linux 可改用 `--network host`，或在路由器上做端口转发。
- 容器内没有浏览器，不要追加 `--open`；日志可同时用 `docker logs dicomhub` 和 `/data/logs` 查看。
- 修改代码后执行 `docker compose up -d --build` 重建镜像即可生效。

---

## 启动命令

```text
dicomhub [命令] [选项]
```

命令省略时默认为 `all`。

| 命令 | 说明 |
| --- | --- |
| `all` | 同时运行 DICOM SCP 与 Web（默认） |
| `scp` | 仅运行 DICOM SCP（接收/查询/取回） |
| `web` | 仅运行 Web API 与页面 |
| `get` | 以 C-GET 从远端 AE 拉取数据，完成后退出 |
| `send` | 以 C-STORE 把本地实例推送到远端 AE |

常用选项：

| 选项 | 说明 |
| --- | --- |
| `--open` | 服务就绪后用默认浏览器打开页面（`all`/`web`） |
| `--log-level LEVEL` | 终端与文件日志级别，默认 `INFO` |
| `--version` | 显示版本号 |

按 `Ctrl+C` 结束，SCP 与 Web 会一起关闭并释放端口。

### CLI 示例

```bash
# 从已配置的目标 PACS（名为 PACS1）按检查拉取
dicomhub get --source PACS1 --level STUDY --study-uid 1.2.840.113619.2.55.3

# 把本地某个检查推送到目标 PACS
dicomhub send --source PACS1 --study-uid 1.2.840.113619.2.55.3

# 直接指定地址推送指定的 .dcm 文件
dicomhub send --host 10.0.0.20 --port 11112 --called-ae PACS --file a.dcm --file b.dcm

# 仅启动 DICOM 服务
dicomhub scp
```

远端目标可用环境变量 `DICOMHUB_DESTINATIONS="PACS1=10.0.0.20:11112,PACS2=10.0.0.21:11112"` 配置，
也可以在网页「系统设置」里维护，网页保存的配置优先。

---

## 网页功能导览

| 页签 | 用途 |
| --- | --- |
| 影像浏览 | 上传 DICOM、按患者/日期/模态检索、序列列表、查看器、发送与原始影像下载 |
| 工作列表 | 登记检查、查看/修改状态、查询对端 MWL；页面会显示本机可供设备查询的 AE |
| 检索任务 | 新建 C-GET/C-MOVE 任务、查看进度与历史、取消任务 |
| 标签编辑 | 选择实例查看标签并修改写回 |
| 批处理 | 批量转码、匿名化、转图、原始像素转 DICOM |
| 系统设置 | 本机 AE Title、DICOM 端口、远程 PACS 目标（保存后立即生效，SCP 自动重启） |
| 日志 | 按日期、级别、关键字查看应用与通信日志 |

MWL 使用方式：

1. 在「工作列表」左侧登记检查（患者 ID、姓名、预约日期、模态等为必填）。
2. 设备以本机 AE Title（默认 `DICOMHUB`）和端口（默认 `11112`）发起 MWL C-FIND 即可取到登记项。
3. 在右侧「查询对端工作列表」选择来源 PACS，可按日期、执行 AE、模态、患者 ID 查询远端工作列表。

---

## 配置

所有配置都可用环境变量覆盖；网页「系统设置」保存过的 AE Title、DICOM 端口和远程目标会写入
`<数据目录>/settings.json`，并在启动时覆盖环境变量中的同名项。

| 环境变量 | 默认值 | 说明 |
| --- | --- | --- |
| `DICOMHUB_AE_TITLE` | `DICOMHUB` | 本机 AE Title（最长 16 字符） |
| `DICOMHUB_BIND_ADDRESS` | `0.0.0.0` | DICOM 监听地址 |
| `DICOMHUB_DICOM_PORT` | `11112` | DICOM 监听端口 |
| `DICOMHUB_WEB_HOST` | `0.0.0.0` | Web 监听地址 |
| `DICOMHUB_WEB_PORT` | `8000` | Web 监听端口（不能与 DICOM 端口相同） |
| `DICOMHUB_DATA_DIR` | `data` | 数据根目录；长期部署建议使用绝对路径 |
| `DICOMHUB_DESTINATIONS` | 空 | 远程目标，格式 `AET=host:port,...` |
| `DICOMHUB_MOVE_DESTINATION` | 空 | 本机发起 C-MOVE 时对端登记的 AE；空表示使用本机 AE |
| `DICOMHUB_RETRIEVE_WORKERS` | `2` | 检索任务并发线程数 |
| `DICOMHUB_RETRIEVE_QUEUE_SIZE` | `100` | 检索任务队列上限 |
| `DICOMHUB_RETRIEVE_HISTORY` | `500` | 检索任务历史保留条数 |
| `DICOMHUB_DEID` | `1` | 入库是否自动脱敏（`0/false/off` 关闭） |
| `DICOMHUB_DEID_NAME` | `ANONYMOUS` | 脱敏后替换的患者姓名 |
| `DICOMHUB_TRANSCODE` | 空 | 入库转码目标：`explicit-vr-le`、`rle`、`jpeg-ls`、`jpeg2000`；空表示不转码 |
| `DICOMHUB_LOG_RETENTION_DAYS` | `14` | 日志保留天数，按自然日清理 |

示例（Linux/macOS）：

```sh
export DICOMHUB_AE_TITLE=CTHUB
export DICOMHUB_DATA_DIR=/srv/dicomhub/data
export DICOMHUB_DESTINATIONS="PACS1=10.0.0.20:11112"
dicomhub all
```

示例（Windows PowerShell）：

```powershell
$env:DICOMHUB_AE_TITLE = "CTHUB"
$env:DICOMHUB_DATA_DIR = "D:\dicomhub\data"
dicomhub all
```

> 默认开启脱敏，接收的影像患者姓名会被替换为 `ANONYMOUS`。如需保留原始信息，请设置 `DICOMHUB_DEID=0`。

---

## 数据目录

`DICOMHUB_DATA_DIR`（默认 `./data`）下：

```text
data/
├── dicom/             # 原始 DICOM 文件
├── index.sqlite3      # 检查/序列/实例索引
├── jobs.sqlite3       # C-GET/C-MOVE 检索任务与历史
├── worklist.sqlite3   # 检查登记与工作列表
├── settings.json      # 网页保存的 AE / 端口 / 目标
└── logs/              # 按日日志 dicomhub-YYYY-MM-DD.log
```

备份时整体复制该目录即可；删除 `index.sqlite3` 后可通过重新接收或批处理重建索引。

---

## HTTP 接口概览

| 前缀 | 说明 |
| --- | --- |
| `/dicomweb/...` | DICOMweb：QIDO-RS（检索）、WADO-RS（取回）、STOW-RS（上传） |
| `/api/retrieves` | 检索任务：提交、列表、详情、取消 |
| `/api/remote/find`、`/api/remote/echo`、`/api/remote/send` | 对端查询、连通性检测、本地实例推送 |
| `/api/worklist` | 工作列表登记 CRUD；`POST /api/worklist/query` 查询对端 MWL |
| `/api/instances/{uid}/pixels`、`/api/instances/{uid}/file` | 查看器原始像素、单实例下载 |
| `/api/studies/{study}/series/{series}/download` | 序列打包 ZIP 下载 |
| `/api/system/config`、`/api/system/logs` | 系统设置、日志查询 |
| `/api/health`、`/api/stats` | 健康检查、索引统计 |

交互式接口文档：启动后访问 <http://127.0.0.1:8000/docs>。

---

## 开发与测试

```bash
pip install -e ".[dev]"
python -m pytest
```

测试覆盖 DIMSE 收发、查询匹配、DICOMweb、检索任务、标签编辑、脱敏/转码、工作列表与日志。
测试使用临时目录，不会污染 `data/`。

---

## 目录结构

```text
DicomHub/
├── dicomhub/              # 后端包
│   ├── cli.py             # 命令行入口与启动模式
│   ├── config.py          # 环境变量配置
│   ├── appconfig.py       # 网页配置持久化
│   ├── scp.py             # DIMSE SCP（C-STORE/C-FIND/C-MOVE/C-GET/MWL）
│   ├── scu.py             # C-STORE SCU 发送
│   ├── query.py           # 查询匹配规则
│   ├── retrieve.py        # C-GET/C-MOVE 取回实现
│   ├── jobs.py            # 检索任务管理与 API
│   ├── remote.py          # 对端查询 / 连通性 / 推送 API
│   ├── dicomweb.py        # DICOMweb（QIDO/WADO/STOW）
│   ├── pixels.py          # 查看器像素接口
│   ├── editing.py         # 标签编辑与批处理
│   ├── storage.py         # 文件存储与 SQLite 索引
│   ├── worklist.py        # 工作列表存储、MWL SCU、API
│   ├── logs.py            # 日志文件与查询
│   ├── web.py             # FastAPI 装配与静态页面托管
│   ├── frontend/          # 前端页面（随包安装）
│   └── ...
├── scripts/               # 三平台一键启动脚本
├── tests/                 # pytest 测试
├── Dockerfile             # 容器镜像（Web + SCP）
├── docker-compose.yml     # 单机部署编排
├── .dockerignore
├── pyproject.toml
└── README.md
```

---

## 跨平台说明与常见问题

**端口被占用（Windows 10048 / Linux EADDRINUSE）**
换一个端口，或在网页「系统设置」修改 DICOM 端口后保存（SCP 会自动重启，Web 端口需重启进程）：

```powershell
$env:DICOMHUB_DICOM_PORT = "11113"; dicomhub all
```

**其他机器访问不到**
Web 默认监听 `0.0.0.0`，请检查系统防火墙是否放行 8000/tcp 与 11112/tcp；设备端配置的 AE 地址应是本机局域网 IP。

**Windows 提示无法运行脚本**
PowerShell 默认禁止执行脚本，用 `powershell -ExecutionPolicy Bypass -File scripts\start.ps1`，或直接运行 `scripts\start.bat`。

**Windows 长路径**
DICOM 层级 UID 容易超过 260 字符，程序已自动为超长路径加 `\\?\` 前缀；仍建议把数据目录放在较短的路径下（如 `D:\dicomhub\data`）。

**Linux/macOS 端口权限**
11112 与 8000 均为非特权端口，普通用户即可监听；若改用 1024 以下端口才需要 root 或 `CAP_NET_BIND_SERVICE`。

**macOS 首次启动较慢**
首次安装 `numpy`、`pylibjpeg` 等二进制依赖需要编译轮子或下载预编译包，属于正常现象；后续启动很快。

**中文显示**
日志文件统一使用 UTF-8；若终端中文乱码，可在启动前设置 `PYTHONUTF8=1`。

**后台运行（Linux 服务器）**

```sh
nohup sh scripts/start.sh > dicomhub.out 2>&1 &
```

生产环境建议用 systemd 托管，并显式设置 `DICOMHUB_DATA_DIR` 为绝对路径。
